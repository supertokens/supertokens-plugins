import { createHash } from "node:crypto";
import SuperTokens from "supertokens-node";
import Multitenancy from "supertokens-node/recipe/multitenancy";
import Session from "supertokens-node/recipe/session";
import ThirdParty from "supertokens-node/recipe/thirdparty";
// eslint-disable-next-line no-restricted-imports -- only the SDK exposes its effective provider merge rules
import { mergeProvidersFromCoreAndStatic } from "supertokens-node/lib/build/recipe/thirdparty/providers/configUtils";
// eslint-disable-next-line no-restricted-imports -- no public API exposes static provider inputs
import ThirdPartyRecipeExport from "supertokens-node/lib/build/recipe/thirdparty/recipe";
// No public API exposes the app's passwordless contactMethod/flowType.
// eslint-disable-next-line no-restricted-imports -- unwrapped with cjsDefaultExport below
import PasswordlessRecipeExport from "supertokens-node/lib/build/recipe/passwordless/recipe";
import type { SessionContainerInterface } from "supertokens-node/recipe/session/types";
import { isEmailSignInEnabled } from "./config";
import { isSyntheticEmail, resolveCanonicalEmailForTenant } from "./canonical-email";
import { getPrimaryUserMetadata, type SuperTokensLoginMethod } from "./rownd-compatibility";
import { completeDisconnectedSignInMethod, DisconnectedSignInMethodError, getDisconnectedSignInMethods, readReconnectState,
  recordDisconnectedSignInMethod, signInIdentityHash } from "./disconnected-sign-in-identities";
import { assertRetainedPasswordlessAuthentication, assertRetainedPasswordlessAuthenticationFresh, immutableRecipeUserId, SIGN_IN_METHOD_AUTHENTICATION_MAX_AGE_MS } from "./session-authentication";
import { logSignInMethodPolicy, signInMethodPolicyFailureLevel } from "./sign-in-method-policy-log";
import { RowndSignInMethodError } from "./errors";
import type { RowndPluginNormalisedConfig } from "./types";
import { cjsDefaultExport } from "./cjs-interop";
import { clearSuperTokensCoreCallCache, isRecord, type JsonRecord } from "./utils";
import { PUBLIC_TENANT_ID } from "./constants";

const PasswordlessRecipe = cjsDefaultExport(PasswordlessRecipeExport);
const ThirdPartyRecipe = cjsDefaultExport(ThirdPartyRecipeExport);

export type ConnectedSignInMethod = {
  id: string;
  kind: "email" | "phone" | "sso";
  provider?: string;
  identifier?: string;
  verified: boolean;
  can_disconnect: boolean;
  disconnect_block_reason?: string;
  pending_disconnect?: true;
  disconnected?: true;
  can_reconnect?: boolean;
  reconnect_block_reason?: string;
  pending_reconnect?: true;
};

export type ConnectedSignInMethodInput = {
  session: SessionContainerInterface;
  config: RowndPluginNormalisedConfig;
  appVariantId?: string;
  userContext: JsonRecord;
};

function conflict(message = "The account changed. Reload your sign-in methods before retrying."): never {
  throw new RowndSignInMethodError("SIGN_IN_METHOD_ACCOUNT_CHANGED", 409, message);
}

function methodId(owner: string, tenant: string, identity: string[]) {
  return createHash("sha256").update(JSON.stringify([owner, tenant, ...identity])).digest("hex");
}

export function disconnectedMethodId(owner: string, tenant: string, identityHash: string) {
  return methodId(owner, tenant, ["thirdparty", identityHash]);
}

function isRealSSO(method: SuperTokensLoginMethod) {
  return method.recipeId === "thirdparty" && !!method.thirdParty &&
    !["guest", "instant"].includes(method.thirdParty.id);
}

function ssoIdentityHash(tenantId: string, provider: NonNullable<SuperTokensLoginMethod["thirdParty"]>) {
  return signInIdentityHash({ tenantId, providerId: provider.id, providerUserId: provider.userId });
}

export function connectedSignInMethodsAreAvailable(config: RowndPluginNormalisedConfig) {
  return config.connectedSignInMethods?.enabled === true &&
    ["session", "usermetadata", "passwordless", "accountlinking", "multitenancy"].every((recipe) => SuperTokens.isRecipeInitialized(recipe));
}

export function assertConnectedSignInMethodsEnabled(config: RowndPluginNormalisedConfig) {
  if (!connectedSignInMethodsAreAvailable(config)) {
    throw new RowndSignInMethodError("SIGN_IN_METHODS_UNAVAILABLE", 404, "Connected sign-in methods are not available.");
  }
}

async function retainedEmailIsEnabled(input: ConnectedSignInMethodInput, tenantId: string) {
  if (!isEmailSignInEnabled(input.config, input.appVariantId) || !SuperTokens.isRecipeInitialized("passwordless")) return false;
  const { contactMethod, flowType } = PasswordlessRecipe.getInstanceOrThrowError().config;
  if (contactMethod === "PHONE") return false;
  const tenant = await Multitenancy.getTenant(tenantId, input.userContext);
  if (!tenant) return false;
  const factors = flowType === "MAGIC_LINK" ? ["link-email"] : flowType === "USER_INPUT_CODE" ? ["otp-email"] : ["link-email", "otp-email"];
  return tenant.firstFactors === undefined || tenant.firstFactors.some((factor) => factors.includes(factor));
}

export async function readSignInMethodState(input: ConnectedSignInMethodInput) {
  const { session, userContext } = input;
  clearSuperTokensCoreCallCache(userContext);
  const user = await SuperTokens.getUser(session.getUserId(userContext), userContext);
  if (!user) conflict();
  const owner = await immutableRecipeUserId(user.id, userContext);
  const mapping = await SuperTokens.getUserIdMapping({ userId: owner, userIdType: "SUPERTOKENS", userContext });
  if (mapping.status === "OK" && (mapping.superTokensUserId !== owner || mapping.externalUserId !== user.id)) conflict();
  const metadata = await getPrimaryUserMetadata(user.id, userContext, session.getTenantId(userContext));
  const tenantId = session.getTenantId(userContext);
  const canonical = resolveCanonicalEmailForTenant({ user, metadata, tenantId, passwordlessOnly: true });
  const canonicalMethods = canonical.status === "SELECTED" && canonical.recipeUserIds.length === 1
    ? user.loginMethods.filter((method) => canonical.recipeUserIds.includes(method.recipeUserId.getAsString()) &&
      method.recipeId === "passwordless" && method.verified && method.tenantIds.includes(tenantId) &&
      !!method.email && !isSyntheticEmail(method.email)) : [];
  const pending = metadata.rownd_pending_verification;
  const pendingEmail = pending !== undefined && (!Array.isArray(pending) || pending.some((entry) =>
    !isRecord(entry) || ((entry.tenantId ?? "public") === tenantId && entry.field === "email")));
  const canonicalMethod = canonicalMethods.length === 1 && await retainedEmailIsEnabled(input, tenantId)
    ? canonicalMethods[0] : undefined;
  const retained = canonicalMethod?.email ? { email: canonicalMethod.email,
    recipeUserId: await immutableRecipeUserId(canonicalMethod.recipeUserId.getAsString(), userContext) } : undefined;
  const records = await getDisconnectedSignInMethods(owner, userContext);
  return { user, owner, mapping, tenantId, retained, pendingEmail, records };
}

type State = Awaited<ReturnType<typeof readSignInMethodState>>;

function blockReason(state: State, method: SuperTokensLoginMethod) {
  if (!isRealSSO(method)) return "SIGN_IN_METHOD_READ_ONLY";
  if (state.records.some((record) => record.tenantId === state.tenantId && record.providerId === method.thirdParty!.id &&
    record.identityHash === ssoIdentityHash(state.tenantId, method.thirdParty!) && record.completed === true)) return "SIGN_IN_METHOD_ALREADY_DISCONNECTED";
  if (!isPendingDisconnect(state, method) && (method.tenantIds.length !== 1 || method.tenantIds[0] !== state.tenantId)) {
    return "SIGN_IN_METHOD_MULTIPLE_TENANTS";
  }
  return retainedFactorBlockReason(state);
}

export function retainedFactorBlockReason(state: State) {
  if (state.pendingEmail) return "SIGN_IN_METHOD_EMAIL_CHANGE_PENDING";
  if (!state.retained || !state.user.isPrimaryUser) return "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED";
  return undefined;
}

function isPendingDisconnect(state: State, method: SuperTokensLoginMethod) {
  return isRealSSO(method) && method.tenantIds.length === 0 && state.records.some((record) => record.tenantId === state.tenantId &&
    record.identityHash === ssoIdentityHash(state.tenantId, method.thirdParty!));
}

function idForMethod(state: State, method: SuperTokensLoginMethod, kind: ConnectedSignInMethod["kind"]) {
  return methodId(state.owner, state.tenantId, isRealSSO(method)
    ? ["thirdparty", ssoIdentityHash(state.tenantId, method.thirdParty!)]
    : [method.recipeId, method.recipeUserId.getAsString(), kind]);
}

function reauthentication(state: State): { method: "email"; identifier: string } | null {
  return state.retained?.email ? { method: "email", identifier: state.retained.email } : null;
}

export async function listConnectedSignInMethods(input: ConnectedSignInMethodInput & { includeDisconnected?: boolean }) {
  assertConnectedSignInMethodsEnabled(input.config);
  const state = await readSignInMethodState(input);
  const { records, attempts, indexed } = await readReconnectState(state.owner, state.records, input.userContext);
  const disconnected = records.filter((record) => record.tenantId === state.tenantId && record.completed);
  const hidden = new Set(disconnected.map((record) => record.identityHash));
  let validUntil: number | undefined;
  if (state.retained) {
    try {
      const proof = await assertRetainedPasswordlessAuthentication({ session: input.session,
        userId: state.owner, tenantId: state.tenantId, recipeUserId: state.retained.recipeUserId,
        email: state.retained.email, userContext: input.userContext });
      validUntil = Math.min(proof.authenticatedAt + SIGN_IN_METHOD_AUTHENTICATION_MAX_AGE_MS, proof.sessionExpiresAt);
    } catch (error) {
      if (!(error instanceof RowndSignInMethodError) || error.errorCode !== "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED") throw error;
    }
  }
  const validFor = validUntil === undefined ? 0 : Math.max(0, validUntil - Date.now());
  const reauthReason = validFor > 0 ? undefined : "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED";
  const methods = state.user.loginMethods.flatMap<ConnectedSignInMethod>((method) => {
    if (!method.tenantIds.includes(state.tenantId) && !isPendingDisconnect(state, method)) return [];
    const reason = blockReason(state, method) ?? reauthReason;
    const base = { verified: method.verified, can_disconnect: reason === undefined,
      ...(reason ? { disconnect_block_reason: reason } : {}) };
    if (isRealSSO(method)) {
      if (hidden.has(ssoIdentityHash(state.tenantId, method.thirdParty!))) return [];
      const pending = state.records.some((record) => record.tenantId === state.tenantId && !record.completed &&
        record.identityHash === ssoIdentityHash(state.tenantId, method.thirdParty!));
      return [{ ...base, verified: pending || method.verified, id: idForMethod(state, method, "sso"), kind: "sso", provider: method.thirdParty!.id,
        ...(pending ? { pending_disconnect: true } : {}),
        ...(method.email && !isSyntheticEmail(method.email) ? { identifier: method.email } : {}) }];
    }
    const rows: ConnectedSignInMethod[] = [];
    if (["passwordless", "emailpassword"].includes(method.recipeId) && method.email && !isSyntheticEmail(method.email)) {
      rows.push({ ...base, id: idForMethod(state, method, "email"), kind: "email", identifier: method.email });
    }
    if (method.recipeId === "passwordless" && method.phoneNumber) {
      rows.push({ ...base, id: idForMethod(state, method, "phone"), kind: "phone", identifier: method.phoneNumber });
    }
    return rows;
  });
  for (const record of state.records) {
    if (record.tenantId !== state.tenantId || record.completed === true) continue;
    const id = disconnectedMethodId(state.owner, state.tenantId, record.identityHash);
    if (methods.some((method) => method.id === id)) continue;
    const live = state.user.loginMethods.find((method) => isRealSSO(method) &&
      ssoIdentityHash(state.tenantId, method.thirdParty!) === record.identityHash);
    const reason = (live ? blockReason(state, live) : retainedFactorBlockReason(state)) ?? reauthReason;
    // A deleted recipe can still owe revocation or final verification. Only
    // unfinished checkpoints become recovery rows; permanent suppression stays.
    methods.push({ id, kind: "sso", provider: record.providerId, verified: true, pending_disconnect: true, can_disconnect: reason === undefined,
      ...(reason ? { disconnect_block_reason: reason } : {}) });
  }
  if (input.includeDisconnected) {
    const providers = new Map<string, Promise<boolean>>();
    for (const record of disconnected) {
      const { identityHash, providerId } = record;
      const linked = state.user.loginMethods.some((method) => method.tenantIds.includes(state.tenantId) && isRealSSO(method) &&
        ssoIdentityHash(state.tenantId, method.thirdParty!) === identityHash);
      let reason = retainedFactorBlockReason(state) ?? reauthReason;
      if (!reason) {
        let providerAvailable = providers.get(providerId);
        if (!providerAvailable) {
          providerAvailable = reconnectProviderAvailable(state.tenantId, providerId, input.userContext);
          providers.set(providerId, providerAvailable);
        }
        if (!await providerAvailable) reason = "SIGN_IN_METHOD_PROVIDER_UNAVAILABLE";
      }
      methods.push({ id: disconnectedMethodId(state.owner, state.tenantId, identityHash), kind: "sso",
        provider: providerId, verified: true, can_disconnect: false, disconnect_block_reason: "SIGN_IN_METHOD_ALREADY_DISCONNECTED",
        disconnected: true, can_reconnect: reason === undefined, ...(reason ? { reconnect_block_reason: reason } : {}),
        ...(linked || !indexed.has(identityHash) || attempts.some((attempt) => attempt.identityHash === identityHash)
          ? { pending_reconnect: true } : {}) });
    }
  }
  return { status: "OK" as const, user_id: state.user.id, tenant_id: state.tenantId, methods,
    reauthentication: reauthentication(state),
    ...(validFor > 0 ? { reauthentication_valid_until: validUntil!, reauthentication_valid_for_ms: validFor } : {}) };
}

async function reconnectProviderAvailable(tenantId: string, providerId: string, context: JsonRecord) {
  if (!SuperTokens.isRecipeInitialized("thirdparty")) return false;
  try {
    return (await ThirdParty.getProvider(tenantId, providerId, undefined, context))?.type === "oauth2";
  } catch (error) {
    if (!(error instanceof Error) || error.message !== "please provide exactly one client config or pass clientType or tenantId") throw error;
    // Both OAuth2 and SAML can require a client type. Resolve one configured client to check the actual provider type.
    const tenant = await Multitenancy.getTenant(tenantId, context);
    if (!tenant) return false;
    const providers = mergeProvidersFromCoreAndStatic(tenant.thirdParty.providers,
      ThirdPartyRecipe.getInstanceOrThrowError().providers, tenantId === PUBLIC_TENANT_ID);
    const clientType = providers.find(({ config }) => config.thirdPartyId === providerId)?.config.clients
      ?.find((client) => client.clientType !== undefined)?.clientType;
    return clientType !== undefined && (await ThirdParty.getProvider(tenantId, providerId, clientType, context))?.type === "oauth2";
  }
}

export async function disconnectConnectedSignInMethod(input: ConnectedSignInMethodInput & { body: unknown }) {
  assertConnectedSignInMethodsEnabled(input.config);
  const { body, session, userContext } = input;
  if (!isRecord(body) || [body.method_id, body.expected_user_id, body.expected_tenant_id].some((value) =>
    typeof value !== "string" || !value)) {
    throw new RowndSignInMethodError("SIGN_IN_METHOD_INVALID_REQUEST", 409, "Method and expected account and tenant are required.");
  }
  const state = await readSignInMethodState(input);
  if (body.expected_user_id !== state.user.id || body.expected_tenant_id !== state.tenantId) conflict();
  const selected = state.user.loginMethods.find((method) => (method.tenantIds.includes(state.tenantId) || isPendingDisconnect(state, method)) &&
    (isRealSSO(method) ? idForMethod(state, method, "sso") === body.method_id :
      !!method.email && idForMethod(state, method, "email") === body.method_id ||
      !!method.phoneNumber && idForMethod(state, method, "phone") === body.method_id));
  const { records } = await readReconnectState(state.owner, state.records, userContext);
  const checkpoint = records.find((record) => record.tenantId === state.tenantId &&
    disconnectedMethodId(state.owner, state.tenantId, record.identityHash) === body.method_id);
  if (!selected && !checkpoint) {
    throw new RowndSignInMethodError("SIGN_IN_METHOD_NOT_FOUND", 409, "This sign-in method does not belong to the current account.");
  }
  if (checkpoint?.completed === true) {
    throw new RowndSignInMethodError("SIGN_IN_METHOD_ALREADY_DISCONNECTED", 409, "This sign-in method was already disconnected.");
  }
  const retained = state.retained;
  const reason = selected ? blockReason(state, selected) : retainedFactorBlockReason(state);
  if (reason) throw new RowndSignInMethodError(reason, 409, "This sign-in method cannot be disconnected.");
  if (!retained) conflict();
  const { email: retainedEmail, recipeUserId: retainedRecipe } = retained;
  const sdkUserId = state.user.id;
  const mappingSnapshot = JSON.stringify(state.mapping);
  const proofInput = { session, userId: state.owner, tenantId: state.tenantId,
    recipeUserId: retainedRecipe, email: retainedEmail, userContext };
  let proof = await assertRetainedPasswordlessAuthentication(proofInput);
  const target = {
    userId: state.owner, tenantId: state.tenantId,
    recipeUserId: checkpoint?.recipeUserId ?? await immutableRecipeUserId(selected!.recipeUserId.getAsString(), userContext),
    providerId: checkpoint?.providerId ?? selected!.thirdParty!.id,
    identityHash: checkpoint?.identityHash ?? ssoIdentityHash(state.tenantId, selected!.thirdParty!),
  };
  const verify = async () => {
    const fresh = await readSignInMethodState(input);
    if (fresh.owner !== state.owner || fresh.user.id !== sdkUserId || !fresh.user.isPrimaryUser ||
      JSON.stringify(fresh.mapping) !== mappingSnapshot || fresh.retained?.recipeUserId !== retainedRecipe ||
      fresh.retained?.email !== retainedEmail || fresh.pendingEmail) conflict();
    const matching = fresh.user.loginMethods.filter((method) => isRealSSO(method) &&
      ssoIdentityHash(state.tenantId, method.thirdParty!) === target.identityHash);
    if (matching.length > 1) conflict();
    const method = matching[0];
    if (method && (method.tenantIds.some((tenant) => tenant !== state.tenantId) ||
      await immutableRecipeUserId(method.recipeUserId.getAsString(), userContext) !== target.recipeUserId)) conflict();
    const targetOwner = await SuperTokens.getUser(target.recipeUserId, userContext);
    if (targetOwner && await immutableRecipeUserId(targetOwner.id, userContext) !== state.owner) conflict();
    return method;
  };
  const logFields = { ownerId: state.owner, tenantId: state.tenantId, providerId: target.providerId };
  const sessionOwnerIds = new Set([state.owner, sdkUserId]);
  const sessionUserIds = new Set([...sessionOwnerIds, target.recipeUserId,
    ...state.user.loginMethods.map((method) => method.recipeUserId.getAsString())]);
  const revokeAccountSessions = async () => {
    // Cover both owner ID namespaces and literal recipe sessions. Only the
    // owner IDs may fan out to every linked recipe.
    for (const id of sessionUserIds) {
      await Session.revokeAllSessionsForUser(id, sessionOwnerIds.has(id), undefined, userContext);
    }
  };
  let step = "intent";
  let intentMayBeSaved = false;
  try {
    // Intent precedes every destructive call and survives an ambiguous response.
    await recordDisconnectedSignInMethod(target, userContext, async () => {
      await verify();
      proof = await assertRetainedPasswordlessAuthentication(proofInput);
      intentMayBeSaved = true;
    });
    step = "revoke_before_removal";
    assertRetainedPasswordlessAuthenticationFresh(proof);
    await revokeAccountSessions();
    step = "disassociate";
    let method = await verify();
    if (target.recipeUserId !== state.owner) {
      if (method?.tenantIds.includes(state.tenantId)) {
        assertRetainedPasswordlessAuthenticationFresh(proof);
        const removed = await Multitenancy.disassociateUserFromTenant(state.tenantId, method.recipeUserId, userContext);
        if (removed.status !== "OK") conflict("Credential tenant removal did not complete; retry after signing in with email.");
      }
      method = await verify();
      if (method?.tenantIds.includes(state.tenantId)) conflict("Credential tenant removal is incomplete.");
    }
    step = "delete_recipe";
    if (method) {
      // Recipe-only deletion preserves the primary anchor's tenant roles and TOTP.
      assertRetainedPasswordlessAuthenticationFresh(proof);
      await SuperTokens.deleteUser(target.recipeUserId, false, userContext);
    }
    if (await verify()) conflict("Credential removal is incomplete.");
    step = "revoke_after_removal";
    assertRetainedPasswordlessAuthenticationFresh(proof);
    await revokeAccountSessions();
    await session.revokeSession(userContext);
    for (const id of sessionUserIds) {
      if ((await Session.getAllSessionHandlesForUser(id, sessionOwnerIds.has(id), undefined, userContext)).length) {
        conflict("Account session revocation is incomplete; retry after signing in with email.");
      }
    }
    step = "complete";
    if (await verify()) conflict("Credential removal is incomplete.");
    await completeDisconnectedSignInMethod(target, userContext);
    logSignInMethodPolicy("info", "rownd_disconnect_completed", { ...logFields, step, code: "OK" });
  } catch (error) {
    const code = error instanceof DisconnectedSignInMethodError ? error.code : error instanceof RowndSignInMethodError
      ? error.errorCode : "SIGN_IN_METHOD_OPERATION_INCOMPLETE";
    logSignInMethodPolicy(signInMethodPolicyFailureLevel(code), "rownd_disconnect_step_failed", { ...logFields, step, code });
    if (intentMayBeSaved) {
      // The intent already blocks this method from signing in, but nothing else ends its existing sessions.
      const revocations = await Promise.allSettled([...sessionUserIds].map(async (id) =>
        Session.revokeAllSessionsForUser(id, sessionOwnerIds.has(id), undefined, userContext)));
      const failed = revocations.filter(({ status }) => status === "rejected").length;
      if (failed) {
        logSignInMethodPolicy("error", "rownd_disconnect_revocation_failed", { ...logFields, step, code, count: failed });
      }
    }
    throw error;
  }
  return { status: "OK" as const, signed_out: true as const };
}
