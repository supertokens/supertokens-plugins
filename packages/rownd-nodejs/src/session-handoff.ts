import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import SuperTokens from "supertokens-node";
import Session, { type SessionInformation } from "supertokens-node/recipe/session";
import type { SessionContainerInterface } from "supertokens-node/recipe/session/types";
import type { PluginRouteHandler, SuperTokensPublicConfig, User } from "supertokens-node/types";
import { z } from "zod";
import { bufferSessionResponse } from "./buffer-session-response";
import {
  getPluginConfig,
  getPluginTelemetryRecorder,
  getSuperTokensConfig,
  resolveConfirmationBypassTarget,
  resolvePluginConfigSnapshot,
} from "./config";
import { HUB_LOGIN_PAGE_PATH, PLUGIN_VERSION, PUBLIC_TENANT_ID } from "./constants";
import { RowndSessionHandoffError } from "./errors";
import { logDebugMessage } from "./logger";
import type { RowndRouteHandlerDeps } from "./pluginImplementation";
import { buildRowndAudience } from "./rownd-compatibility";
import {
  isAnonymousSessionUser,
  readSessionAuthenticationOrigin,
  SESSION_USER_SNAPSHOT_KEY,
  sessionAuthenticationOrigin,
  withSessionHandoffAuthentication,
} from "./session-authentication";
import type { RowndTelemetryClient, RowndTelemetryEvent } from "./types";
import {
  clearSuperTokensCoreCallCache,
  createDerivedUserContext,
  getAppInfoString,
  getErrorMessage,
  getJsonBody,
  getMagicLinkBootstrapParams,
  isRecord,
  rewriteLinkToBaseUrl,
  type JsonRecord,
} from "./utils";

type Request = Parameters<PluginRouteHandler["handler"]>[0];
type Response = Parameters<PluginRouteHandler["handler"]>[1];

export type CreateSessionHandoffLinkInput = {
  session: SessionContainerInterface;
  redirectToPath: string;
  clientDomain?: string;
  appVariantId?: string;
  displayContext?: "browser" | "mobile_app" | "customer_web_view";
  tenantId?: string;
  request?: Request;
  userContext?: JsonRecord;
};

export const SESSION_HANDOFF_SLOT_KEY = "rownd_session_handoff";
const TTL_MS = 120_000;
const INVALID_LINK_MESSAGE = "Invalid or expired handoff link";
const SOURCE_HANDLE_PATTERN = /^[A-Za-z0-9_-]{1,256}$/;
const HANDOFF_ID_PATTERN = /^[A-Za-z0-9_-]{22}$/;
const TOKEN_PATTERN = /^([A-Za-z0-9_-]{1,256})\.([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})$/;

const targetBody = z.object({
  clientDomain: z.string().min(1).optional(),
  redirectToPath: z.string().min(1).optional(),
  appVariantId: z.string().min(1).optional(),
});
const consumeBody = targetBody.extend({ confirmSwitch: z.boolean().optional() });

const handoffSlotData = z.object({
  version: z.literal(1),
  id: z.string().regex(HANDOFF_ID_PATTERN),
  secretHash: z.string().regex(/^[a-f0-9]{64}$/),
  userId: z.string().min(1),
  recipeUserId: z.string().min(1),
  tenantId: z.string().min(1),
  redirectToPath: z.string().min(1),
  clientDomain: z.string().min(1),
  appVariantId: z.string().min(1).optional(),
  displayContext: z.enum(["browser", "mobile_app", "customer_web_view"]).optional(),
  expiresAt: z.number().int(),
});

type HandoffSlotData = z.infer<typeof handoffSlotData>;
type SessionIdentity = Pick<HandoffSlotData, "userId" | "recipeUserId" | "tenantId"> & {
  sourceSessionHandle: string;
};
type RejectReason = "invalid_body" | "invalid_token" | "missing_slot" | "invalid_slot" |
  "wrong_secret" | "expired" | "invalid_target" | "target_mismatch" | "invalid_source" | "replay" | "internal_error";
type MintRejectReason = RowndSessionHandoffError["reason"] | "internal_error";

class HandoffRejected extends Error {
  constructor(readonly reason: RejectReason) {
    super(INVALID_LINK_MESSAGE);
  }
}

type SourceLockEntry = {
  tail: Promise<void>;
  pendingCount: number;
  consumedHandoffIds: Set<string>;
};

const sourceSessionLocks = new Map<string, SourceLockEntry>();

async function withSourceSessionLock<T>(
  sourceSessionHandle: string,
  action: (entry: SourceLockEntry) => Promise<T>,
): Promise<T> {
  let entry = sourceSessionLocks.get(sourceSessionHandle);
  if (!entry) {
    entry = { tail: Promise.resolve(), pendingCount: 0, consumedHandoffIds: new Set() };
    sourceSessionLocks.set(sourceSessionHandle, entry);
  }
  entry.pendingCount += 1;
  const previous = entry.tail;
  let release!: () => void;
  entry.tail = new Promise<void>((resolve) => { release = resolve; });
  await previous;
  try {
    return await action(entry);
  } finally {
    release();
    entry.pendingCount -= 1;
    if (entry.pendingCount === 0 && sourceSessionLocks.get(sourceSessionHandle) === entry) {
      sourceSessionLocks.delete(sourceSessionHandle);
    }
  }
}

function isCanonicalBase64Url(value: string, expectedBytes: number) {
  const decoded = Buffer.from(value, "base64url");
  return decoded.length === expectedBytes && decoded.toString("base64url") === value;
}

function emit(
  record: RowndTelemetryClient["recordEvent"] | undefined,
  startedAt: number,
  handoffEvent: NonNullable<RowndTelemetryEvent["handoffEvent"]>,
  reason?: RejectReason | MintRejectReason,
) {
  const details = {
    operation: "session_handoff" as const,
    eventType: "terminal" as const,
    durationMs: Date.now() - startedAt,
    pluginVersion: PLUGIN_VERSION,
    handoffEvent,
    reason,
  };
  if (reason) {
    logDebugMessage(`Session handoff rejected: ${reason}`);
    record?.({ ...details, outcome: "error", error: {
      message: handoffEvent === "mint_reject" ? "Session handoff link could not be created" : INVALID_LINK_MESSAGE,
    } });
  } else {
    record?.({ ...details, outcome: "success" });
  }
}

function hashSecret(secret: string) {
  return createHash("sha256").update(secret).digest();
}

async function writeSessionHandoffSlot(
  sessionHandle: string,
  existingData: unknown,
  slot: HandoffSlotData | null,
  userContext: JsonRecord,
) {
  const nextData = isRecord(existingData) ? { ...existingData } : {};
  if (slot === null) {
    delete nextData[SESSION_HANDOFF_SLOT_KEY];
  } else {
    nextData[SESSION_HANDOFF_SLOT_KEY] = slot;
  }
  return Session.updateSessionDataInDatabase(sessionHandle, nextData, userContext);
}

async function sameUserId(first: string, second: string, userContext: JsonRecord) {
  if (first === second) return true;
  if (getPluginConfig()?.metadataMode === "canonical") return false;
  // Browser and Core sessions can expose IDs from different sides of a Rownd mapping.
  const coreId = async (userId: string) => {
    const mapping = await SuperTokens.getUserIdMapping({ userId, userIdType: "EXTERNAL", userContext });
    return mapping.status === "OK" ? mapping.superTokensUserId : userId;
  };
  const [firstCoreId, secondCoreId] = await Promise.all([coreId(first), coreId(second)]);
  return firstCoreId === secondCoreId;
}

async function matchesIdentity(info: SessionInformation, identity: SessionIdentity, userContext: JsonRecord) {
  return info.tenantId === identity.tenantId && await sameUserId(info.userId, identity.userId, userContext) &&
    await sameUserId(info.recipeUserId.getAsString(), identity.recipeUserId, userContext);
}

async function getBrowserSession(req: Request, res: Response, userContext: JsonRecord) {
  try {
    // This probe identifies a browser session; it does not authorize a protected operation.
    const session = await Session.getSession(req, bufferSessionResponse(res).response, {
      sessionRequired: false, checkDatabase: true, antiCsrfCheck: false,
      overrideGlobalClaimValidators: () => [],
    }, userContext);
    return { session, needsRefresh: false };
  } catch (error) {
    if (error instanceof Session.Error) {
      if (error.type === Session.Error.TRY_REFRESH_TOKEN) return { needsRefresh: true };
      if (error.type === Session.Error.UNAUTHORISED) return { needsRefresh: false };
    }
    throw error;
  }
}

async function classifyBrowserSession(
  session: SessionContainerInterface,
  target: Pick<SessionIdentity, "userId" | "tenantId">,
  userContext: JsonRecord,
  targetUser?: User,
) {
  const userId = session.getUserId(userContext);
  const user = targetUser && targetUser.id === userId
    ? targetUser
    : await SuperTokens.getUser(userId, userContext);
  const origin = await sessionAuthenticationOrigin(
    user, session.getRecipeUserId(userContext).getAsString(), session.getAccessTokenPayload(userContext), userContext,
  );
  if (isAnonymousSessionUser(user, origin)) return "anonymous";
  if (!await sameUserId(user?.id ?? userId, target.userId, userContext)) return "different_user";
  return session.getTenantId(userContext) === target.tenantId ? "same_user" : "different_tenant";
}

async function validateSource(
  source: SessionInformation | undefined,
  identity: SessionIdentity,
  context: JsonRecord,
) {
  if (!source || source.expiry <= Date.now() || !await matchesIdentity(source, identity, context)) {
    throw new RowndSessionHandoffError("inactive_source");
  }
  const user = await SuperTokens.getUser(identity.userId, context);
  const method = user?.loginMethods.find((candidate) => candidate.recipeUserId.getAsString() === identity.recipeUserId &&
    candidate.tenantIds.includes(identity.tenantId));
  if (!user || user.id !== identity.userId || !method) throw new RowndSessionHandoffError("inactive_source");
  const origin = await sessionAuthenticationOrigin(user, identity.recipeUserId, source.customClaimsInAccessTokenPayload, context);
  if (origin === "handoff") throw new RowndSessionHandoffError("handoff_source");
  if (isAnonymousSessionUser(user, origin)) throw new RowndSessionHandoffError("anonymous_source");
  return { source, user, recipeUserId: method.recipeUserId };
}

async function checkSource(identity: SessionIdentity, context: JsonRecord) {
  clearSuperTokensCoreCallCache(context);
  const source = await Session.getSessionInformation(identity.sourceSessionHandle, context);
  return validateSource(source, identity, context);
}

async function resolveTarget(
  config: NonNullable<ReturnType<typeof getPluginConfig>>,
  stConfig: SuperTokensPublicConfig,
  target: z.infer<typeof targetBody>,
  tenantId: string,
  request: Request | undefined,
  userContext: JsonRecord,
) {
  const resolved = await resolvePluginConfigSnapshot(config, { tenantId, request, userContext });
  let normalized: ReturnType<typeof resolveConfirmationBypassTarget>;
  try {
    normalized = resolveConfirmationBypassTarget({
      ...target, pluginConfig: resolved.config, stConfig, request, userContext: resolved.userContext,
    });
  } catch (error) {
    throw new RowndSessionHandoffError("invalid_target", getErrorMessage(error));
  }
  if (normalized.redirectToPath === "NATIVE_APP") throw new RowndSessionHandoffError("invalid_target");
  if (!normalized.clientDomain.startsWith("https://")) throw new RowndSessionHandoffError("insecure_client_domain");
  return { ...resolved, ...normalized };
}

export async function createSessionHandoffLink(input: CreateSessionHandoffLinkInput): Promise<string> {
  const startedAt = Date.now();
  const record = getPluginTelemetryRecorder();
  try {
    const link = await mintSessionHandoffLink(input);
    emit(record, startedAt, "mint");
    return link;
  } catch (error) {
    emit(record, startedAt, "mint_reject", error instanceof RowndSessionHandoffError ? error.reason : "internal_error");
    throw error;
  }
}

async function mintSessionHandoffLink(input: CreateSessionHandoffLinkInput): Promise<string> {
  const stConfig = getSuperTokensConfig();
  if (!stConfig) throw new Error("SuperTokens config is not initialized");
  const config = getPluginConfig();
  if (!config) throw new Error("Rownd plugin config is not initialized");

  const { session, request, appVariantId, displayContext } = input;
  const context = input.userContext ?? {};
  const identity: SessionIdentity = {
    sourceSessionHandle: session.getHandle(context),
    userId: session.getUserId(context),
    recipeUserId: session.getRecipeUserId(context).getAsString(),
    tenantId: session.getTenantId(context),
  };
  if (!SOURCE_HANDLE_PATTERN.test(identity.sourceSessionHandle)) {
    throw new RowndSessionHandoffError("inactive_source");
  }
  if (input.tenantId !== undefined && input.tenantId !== identity.tenantId) {
    throw new RowndSessionHandoffError("tenant_mismatch");
  }
  const presentedOrigin = readSessionAuthenticationOrigin(session.getAccessTokenPayload(context));
  if (presentedOrigin === "instant") throw new RowndSessionHandoffError("anonymous_source");
  if (presentedOrigin === "handoff") throw new RowndSessionHandoffError("handoff_source");
  const parsedTarget = targetBody.safeParse(input);
  if (!parsedTarget.success) throw new RowndSessionHandoffError("invalid_target");
  const target = await resolveTarget(config, stConfig, parsedTarget.data, identity.tenantId, request, context);
  const { clientDomain, redirectToPath, userContext } = target;
  const bootstrap = getMagicLinkBootstrapParams({
    appKey: target.config.rowndAppKey,
    apiDomain: getAppInfoString(stConfig.appInfo.apiDomain),
    apiBasePath: getAppInfoString(stConfig.appInfo.apiBasePath),
    appVariantId,
    displayContext,
    redirectToPath,
    clientDomainKey: input.clientDomain,
  });

  const { handoffId, secret } = await withSourceSessionLock(identity.sourceSessionHandle, async () => {
    const { source } = await checkSource(identity, userContext);
    const id = randomBytes(16).toString("base64url");
    const rawSecret = randomBytes(32).toString("base64url");
    const slot: HandoffSlotData = {
      version: 1,
      id,
      secretHash: hashSecret(rawSecret).toString("hex"),
      userId: identity.userId,
      recipeUserId: identity.recipeUserId,
      tenantId: identity.tenantId,
      redirectToPath,
      clientDomain,
      ...(appVariantId !== undefined ? { appVariantId } : {}),
      ...(displayContext !== undefined ? { displayContext } : {}),
      expiresAt: Date.now() + TTL_MS,
    };
    const updated = await writeSessionHandoffSlot(identity.sourceSessionHandle, source.sessionDataInDatabase, slot, userContext);
    if (!updated) throw new RowndSessionHandoffError("inactive_source");
    return { handoffId: id, secret: rawSecret };
  });

  return rewriteLinkToBaseUrl(`#${identity.sourceSessionHandle}.${handoffId}.${secret}`, HUB_LOGIN_PAGE_PATH, clientDomain, {
    rownd_handoff: "1",
    ...bootstrap,
    ...(identity.tenantId !== PUBLIC_TENANT_ID ? { tenantId: identity.tenantId } : {}),
  });
}

export function handleSessionHandoffConsume(deps: RowndRouteHandlerDeps): PluginRouteHandler["handler"] {
  return async (req, res, _session, userContext) => {
    const startedAt = Date.now();
    let token = "";
    let handoffId: string | undefined;
    let secret: string | undefined;
    res.setHeader("Cache-Control", "no-store", false);
    const consume = async () => {
      const mediaType = req.getHeaderValue("content-type")?.split(";", 1)[0]?.trim().toLowerCase();
      if (mediaType !== "application/json") throw new HandoffRejected("invalid_body");
      const body = await getJsonBody(req).catch(() => { throw new HandoffRejected("invalid_body"); });
      token = isRecord(body) && typeof body.token === "string" ? body.token : "";
      const [, sourceSessionHandle, tokenHandoffId, tokenSecret] = TOKEN_PATTERN.exec(token) ?? [];
      handoffId = tokenHandoffId;
      secret = tokenSecret;
      if (
        !sourceSessionHandle ||
        !handoffId ||
        !secret ||
        !isCanonicalBase64Url(handoffId, 16) ||
        !isCanonicalBase64Url(secret, 32)
      ) {
        throw new HandoffRejected("invalid_token");
      }

      const locked = await withSourceSessionLock(sourceSessionHandle, async (lockEntry) => {
        if (lockEntry.consumedHandoffIds.has(handoffId!)) {
          throw new HandoffRejected("replay");
        }
        clearSuperTokensCoreCallCache(userContext);
        const source = await Session.getSessionInformation(sourceSessionHandle, userContext);
        if (!source) throw new HandoffRejected("missing_slot");
        const rawSlot = isRecord(source.sessionDataInDatabase)
          ? source.sessionDataInDatabase[SESSION_HANDOFF_SLOT_KEY]
          : undefined;
        if (rawSlot === undefined) throw new HandoffRejected("missing_slot");
        const parsed = handoffSlotData.safeParse(rawSlot);
        if (!parsed.success) {
          await writeSessionHandoffSlot(sourceSessionHandle, source.sessionDataInDatabase, null, userContext).catch(() => {
            logDebugMessage("Could not clear malformed session handoff slot");
          });
          throw new HandoffRejected("invalid_slot");
        }
        const data = parsed.data;
        if (!timingSafeEqual(Buffer.from(handoffId!), Buffer.from(data.id))) {
          throw new HandoffRejected("missing_slot");
        }

        let burnOnFailure = true;
        try {
          if (!timingSafeEqual(hashSecret(secret!), Buffer.from(data.secretHash, "hex"))) {
            throw new HandoffRejected("wrong_secret");
          }
          const expiresAt = Math.min(source.expiry, data.expiresAt);
          if (expiresAt <= Date.now()) throw new HandoffRejected("expired");
          const bodyTarget = consumeBody.safeParse(body);
          if (!bodyTarget.success) throw new HandoffRejected("invalid_body");
          const target = await resolveTarget(deps.pluginConfig, deps.stConfig, bodyTarget.data, data.tenantId, req, userContext)
            .catch((error: unknown) => {
              if (error instanceof RowndSessionHandoffError) throw new HandoffRejected("invalid_target");
              throw error;
            });
          if (target.clientDomain !== data.clientDomain || target.redirectToPath !== data.redirectToPath ||
              bodyTarget.data.appVariantId !== data.appVariantId) {
            throw new HandoffRejected("target_mismatch");
          }
          const context = createDerivedUserContext(target.userContext, { rowndAppVariantId: data.appVariantId });
          const sourceIdentity: SessionIdentity = {
            sourceSessionHandle,
            userId: data.userId,
            recipeUserId: data.recipeUserId,
            tenantId: data.tenantId,
          };
          const { user, recipeUserId } = await validateSource(source, sourceIdentity, context);
          if (expiresAt <= Date.now()) throw new HandoffRejected("expired");
          const browser = await getBrowserSession(req, res, userContext);
          if (browser.needsRefresh) {
            burnOnFailure = false;
            emit(deps.telemetryClient.recordEvent, startedAt, "session_refresh_required");
            return { outcome: "early" as const, response: { status: "SESSION_REFRESH_REQUIRED" } };
          }
          const browserAccount = browser.session
            ? await classifyBrowserSession(browser.session, data, context, user)
            : undefined;
          if (expiresAt <= Date.now()) throw new HandoffRejected("expired");
          if (browserAccount === "different_user" && bodyTarget.data.confirmSwitch !== true) {
            burnOnFailure = false;
            logDebugMessage("Session handoff confirmation required");
            emit(deps.telemetryClient.recordEvent, startedAt, "confirmation_required");
            return { outcome: "early" as const, response: { status: "CONFIRMATION_REQUIRED" } };
          }

          const burned = await writeSessionHandoffSlot(sourceSessionHandle, source.sessionDataInDatabase, null, context);
          burnOnFailure = false;
          if (!burned) throw new HandoffRejected("invalid_source");
          lockEntry.consumedHandoffIds.add(handoffId!);
          return {
            outcome: "burned" as const,
            data,
            sourceIdentity,
            targetConfig: target.config,
            context,
            user,
            recipeUserId,
            browserSession: browser.session,
            browserAccount,
          };
        } finally {
          if (burnOnFailure) {
            await writeSessionHandoffSlot(sourceSessionHandle, source.sessionDataInDatabase, null, userContext).catch(() => {
              logDebugMessage("Could not clear session handoff slot after failure");
            });
          }
        }
      });

      if (locked.outcome === "early") return locked.response;

      const success = () => {
        emit(deps.telemetryClient.recordEvent, startedAt, "consume_ok");
        return { status: "OK", redirectToPath: locked.data.redirectToPath };
      };
      if (locked.browserAccount === "same_user") return success();

      const createContext = createDerivedUserContext(locked.context, {
        [SESSION_USER_SNAPSHOT_KEY]: locked.user,
      });
      const buffered = bufferSessionResponse(res);
      const created = await withSessionHandoffAuthentication(() => Session.createNewSession(
        req, buffered.response, locked.data.tenantId, locked.recipeUserId,
        buildRowndAudience({}, locked.data.appVariantId, locked.targetConfig), {}, createContext,
      ));
      try {
        if (created.getUserId(locked.context) !== locked.data.userId ||
            created.getTenantId(locked.context) !== locked.data.tenantId ||
            created.getRecipeUserId(locked.context).getAsString() !== locked.data.recipeUserId ||
            readSessionAuthenticationOrigin(created.getAccessTokenPayload(locked.context)) !== "handoff") {
          throw new HandoffRejected("invalid_source");
        }
        await checkSource(locked.sourceIdentity, locked.context);
      } catch (error) {
        await Session.revokeSession(created.getHandle(locked.context), locked.context).catch(() => {
          logDebugMessage("Could not revoke unconfirmed handoff session");
        });
        throw error;
      }
      buffered.flush();
      if (locked.browserSession) {
        // Once the new credentials are published, a cleanup failure must not turn success into a 401.
        await Session.revokeSession(locked.browserSession.getHandle(userContext), userContext).catch(() => {
          logDebugMessage("Could not revoke the previous browser session after handoff");
        });
      }
      return success();
    };
    try {
      const result = await consume();
      res.setStatusCode(200);
      res.sendJSONResponse(result);
      return null;
    } catch (error) {
      const reason = error instanceof HandoffRejected ? error.reason
        : error instanceof RowndSessionHandoffError ? "invalid_source" : "internal_error";
      if (reason === "internal_error") {
        let details = error instanceof Error ? `${error.name}: ${error.message}` : "Unexpected non-Error exception";
        for (const credential of [token, secret, handoffId]) {
          if (credential) details = details.split(credential).join("[redacted]");
        }
        logDebugMessage(`Session handoff consume failed: ${details}`);
      }
      emit(deps.telemetryClient.recordEvent, startedAt, reason === "replay" ? "replay" : "reject", reason);
      res.setStatusCode(401);
      res.sendJSONResponse({ status: "ERROR", message: INVALID_LINK_MESSAGE });
      return null;
    }
  };
}
