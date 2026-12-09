import { randomUUID } from "node:crypto";
import { isDeepStrictEqual } from "node:util";
import SuperTokens from "supertokens-node";
import Session from "supertokens-node/recipe/session";
import UserMetadata from "supertokens-node/recipe/usermetadata";
import {
  connectedSignInMethodsAreAvailable, disconnectedMethodId, readSignInMethodState, retainedFactorBlockReason,
  type ConnectedSignInMethodInput,
} from "./connected-sign-in-methods";
import {
  assertReconnectIndexAllowed, DisconnectedSignInMethodError, liftReconnectPolicy, readReconnectState,
  signInIdentityHash, writeReconnectRecord, type DisconnectedSignInMethod,
} from "./disconnected-sign-in-identities";
import { RowndSignInMethodError } from "./errors";
import { assertRetainedPasswordlessAuthentication, assertRetainedPasswordlessAuthenticationFresh } from "./session-authentication";
import { logSignInMethodPolicy, signInMethodPolicyFailureLevel } from "./sign-in-method-policy-log";
import { clearSuperTokensCoreCallCache, createUncachedUserContext, hasOwn, isRecord, type JsonRecord } from "./utils";

const RECONNECT = Symbol("rownd.reconnectAuthorization");

type Marker = { methodId: string; expectedUserId: string };
export type ReconnectIdentity = { tenantId: string; providerId: string; providerUserId: string };
type User = NonNullable<Awaited<ReturnType<typeof SuperTokens.getUser>>>;
type State = Awaited<ReturnType<typeof readSignInMethodState>>;
type Reason =
  | "SIGN_IN_METHOD_RECONNECT_UNAVAILABLE" | "SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST"
  | "SIGN_IN_METHOD_ACCOUNT_CHANGED" | "SIGN_IN_METHOD_RECONNECT_NOT_FOUND" | "SIGN_IN_METHOD_DISCONNECT_PENDING"
  | "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED" | "SIGN_IN_METHOD_EMAIL_CHANGE_PENDING" | "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED"
  | "SIGN_IN_METHOD_RECONNECT_IDENTITY_MISMATCH" | "SIGN_IN_METHOD_RECONNECT_CONFLICT" | "SIGN_IN_METHOD_OPERATION_INCOMPLETE"
  | "DISCONNECT_OWNER_CHANGED" | "DISCONNECT_POLICY_INVALID";
type Step = "authorize" | "link" | "verify" | "lift_index" | "lift_policy" | "lift_record" | "cleanup";

export type ReconnectAuthorization = Readonly<{
  ownerId: string;
  sdkUserId: string;
  tenantId: string;
  providerId: string;
  identityHash: string;
  attemptId: string;
  record: Readonly<DisconnectedSignInMethod>;
  existingRecipeUserId?: string;
  createdRecipeUserId?: string;
  mapping: string;
  retained: string;
}>;

export function readReconnectMarker(body: unknown): Marker | undefined | "invalid" {
  if (!isRecord(body) || !hasOwn(body, "reconnect")) return undefined;
  const marker = body.reconnect;
  if (!isRecord(marker) || Object.keys(marker).length !== 2 || !hasOwn(marker, "method_id") || !hasOwn(marker, "expected_user_id") ||
    typeof marker.method_id !== "string" || !marker.method_id.trim() ||
    typeof marker.expected_user_id !== "string" || !marker.expected_user_id.trim()) return "invalid";
  return { methodId: marker.method_id, expectedUserId: marker.expected_user_id };
}

export function reconnectFailure(reason: Reason): never {
  throw new RowndSignInMethodError(reason, 409, "This sign-in method could not be reconnected.");
}

export function reconnectFailureReason(error: unknown): Reason | undefined {
  const code = error instanceof DisconnectedSignInMethodError ? error.code :
    error instanceof RowndSignInMethodError ? error.errorCode : undefined;
  switch (code) {
  case "SIGN_IN_METHOD_DISCONNECTED":
  case "DISCONNECT_RESTORATION_BLOCKED":
    return "SIGN_IN_METHOD_RECONNECT_CONFLICT";
  case "SIGN_IN_METHOD_AUTHENTICATION_UNPROVEN":
    return "SIGN_IN_METHOD_OPERATION_INCOMPLETE";
  case "SIGN_IN_METHOD_RECONNECT_UNAVAILABLE":
  case "SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST":
  case "SIGN_IN_METHOD_ACCOUNT_CHANGED":
  case "SIGN_IN_METHOD_RECONNECT_NOT_FOUND":
  case "SIGN_IN_METHOD_DISCONNECT_PENDING":
  case "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED":
  case "SIGN_IN_METHOD_EMAIL_CHANGE_PENDING":
  case "SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED":
  case "SIGN_IN_METHOD_RECONNECT_IDENTITY_MISMATCH":
  case "SIGN_IN_METHOD_RECONNECT_CONFLICT":
  case "SIGN_IN_METHOD_OPERATION_INCOMPLETE":
  case "DISCONNECT_OWNER_CHANGED":
  case "DISCONNECT_POLICY_INVALID":
    return code;
  }
}

type LogFields = { attemptId: string; ownerId?: string; tenantId: string; providerId: string };
export function logReconnectDenial(fields: LogFields, code: Reason) {
  logSignInMethodPolicy(signInMethodPolicyFailureLevel(code), "rownd_reconnect_denied", { ...fields, code, step: "authorize" });
}

export function logReconnectStepFailure(fields: LogFields, step: Step, code: Reason) {
  logSignInMethodPolicy(signInMethodPolicyFailureLevel(code), "rownd_reconnect_step_failed", {
    attemptId: fields.attemptId, ownerId: fields.ownerId, tenantId: fields.tenantId, providerId: fields.providerId, step, code,
  });
}

export function reconnectAuthorization(ctx: JsonRecord | undefined): ReconnectAuthorization | undefined {
  return ctx && Reflect.get(ctx, RECONNECT);
}

type Coverage = { ownerId?: string; primaryId?: string; recipeUserId?: string; identity?: ReconnectIdentity };
export function reconnectCovers(ctx: JsonRecord | undefined, query: Coverage): boolean {
  const auth = reconnectAuthorization(ctx);
  return !!auth && Object.keys(query).length > 0 &&
    (!("ownerId" in query) || query.ownerId === auth.ownerId) &&
    (!("primaryId" in query) || query.primaryId === auth.sdkUserId) &&
    (!("recipeUserId" in query) || query.recipeUserId !== undefined &&
      query.recipeUserId === (auth.existingRecipeUserId ?? auth.createdRecipeUserId)) &&
    (!("identity" in query) || query.identity !== undefined && query.identity.tenantId === auth.tenantId &&
      query.identity.providerId === auth.providerId && signInIdentityHash(query.identity) === auth.identityHash);
}

function matchingMethods(user: User, target: Pick<ReconnectAuthorization, "identityHash" | "tenantId" | "providerId">) {
  return user.loginMethods.filter((method) => method.recipeId === "thirdparty" && method.thirdParty?.id === target.providerId &&
    signInIdentityHash({ tenantId: target.tenantId, providerId: method.thirdParty.id, providerUserId: method.thirdParty.userId }) === target.identityHash);
}

function exactRecipe(user: User, target: Pick<ReconnectAuthorization, "identityHash" | "tenantId" | "providerId">) {
  const [method, ...others] = matchingMethods(user, target);
  return method && !others.length && method.tenantIds.length === 1 && method.tenantIds[0] === target.tenantId
    ? method.recipeUserId.getAsString() : undefined;
}

function isStandalone(user: User, recipeId: string) {
  return !user.isPrimaryUser && user.id === recipeId && user.loginMethods.length === 1;
}

async function findSubject(identity: ReconnectIdentity, ctx: JsonRecord) {
  return SuperTokens.listUsersByAccountInfo(identity.tenantId, {
    thirdParty: { id: identity.providerId, userId: identity.providerUserId },
  }, false, createUncachedUserContext(ctx));
}

async function standaloneState(id: string, context: JsonRecord) {
  const internal = await SuperTokens.getUserIdMapping({ userId: id, userIdType: "EXTERNAL", userContext: context });
  const ids = [...new Set([id, internal.status === "OK" ? internal.superTokensUserId : id])];
  const states = await Promise.all(ids.map(async (userId) => ({
    sessions: await Session.getAllSessionHandlesForUser(userId, false, undefined, context),
    metadata: (await UserMetadata.getUserMetadata(userId, context)).metadata,
  })));
  return { hasSessions: states.some(({ sessions }) => sessions.length > 0),
    hasMetadata: states.some(({ metadata }) => Object.keys(metadata ?? {}).length > 0),
    internalId: internal.status === "OK" ? internal.superTokensUserId : id };
}

async function findReconnectRecipe(identity: ReconnectIdentity, state: State, record: DisconnectedSignInMethod, ctx: JsonRecord):
Promise<{ existingRecipeUserId?: string; removeRecipeUserId?: string }> {
  const [user, ...others] = await findSubject(identity, ctx);
  if (!user) return {};
  if (others.length) reconnectFailure("SIGN_IN_METHOD_RECONNECT_CONFLICT");
  const recipeId = exactRecipe(user, record);
  if (!recipeId) reconnectFailure("SIGN_IN_METHOD_RECONNECT_CONFLICT");
  if (user.id === state.user.id && user.isPrimaryUser && exactRecipe(state.user, record) === recipeId) {
    return { existingRecipeUserId: recipeId };
  }
  if (!isStandalone(user, recipeId)) reconnectFailure("SIGN_IN_METHOD_RECONNECT_CONFLICT");
  const context = createUncachedUserContext(ctx);
  const leftover = await standaloneState(recipeId, context);
  if (leftover.hasSessions) reconnectFailure("SIGN_IN_METHOD_RECONNECT_CONFLICT");
  return leftover.hasMetadata ? { removeRecipeUserId: recipeId } : { existingRecipeUserId: recipeId };
}

export async function authorizeReconnect(input: Omit<ConnectedSignInMethodInput, "session"> & {
  session?: ConnectedSignInMethodInput["session"];
  shouldTryLinkingWithSessionUser?: boolean;
  identity: ReconnectIdentity;
  marker: Marker;
  attemptId?: string;
}): Promise<ReconnectAuthorization> {
  const { config, session, userContext, identity, marker } = input;
  const attemptId = input.attemptId ?? randomUUID();
  const fields: LogFields = { attemptId, tenantId: identity.tenantId, providerId: identity.providerId };
  try {
    if (!connectedSignInMethodsAreAvailable(config)) reconnectFailure("SIGN_IN_METHOD_RECONNECT_UNAVAILABLE");
    if (!session || input.shouldTryLinkingWithSessionUser !== true || session.getTenantId(userContext) !== identity.tenantId) {
      reconnectFailure("SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST");
    }
    const state = await readSignInMethodState({ ...input, session });
    fields.ownerId = state.owner;
    if (marker.expectedUserId !== state.user.id || state.user.id !== session.getUserId(userContext)) {
      reconnectFailure("SIGN_IN_METHOD_ACCOUNT_CHANGED");
    }
    const { records } = await readReconnectState(state.owner, state.records, userContext);
    const record = records.find((entry) => entry.tenantId === state.tenantId &&
      disconnectedMethodId(state.owner, state.tenantId, entry.identityHash) === marker.methodId);
    if (!record) reconnectFailure("SIGN_IN_METHOD_RECONNECT_NOT_FOUND");
    if (!record.completed) reconnectFailure("SIGN_IN_METHOD_DISCONNECT_PENDING");
    const reason = retainedFactorBlockReason(state);
    if (reason) reconnectFailure(reason);
    const retained = state.retained!;
    const proof = await assertRetainedPasswordlessAuthentication({ session, userId: state.owner, tenantId: state.tenantId,
      recipeUserId: retained.recipeUserId, email: retained.email, userContext });
    if (identity.providerId !== record.providerId) reconnectFailure("SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST");
    if (signInIdentityHash(identity) !== record.identityHash) reconnectFailure("SIGN_IN_METHOD_RECONNECT_IDENTITY_MISMATCH");
    if (!await assertReconnectIndexAllowed(record, userContext)) reconnectFailure("SIGN_IN_METHOD_RECONNECT_CONFLICT");
    // Index-only recovery needs a live link to prove it is already past the linking step.
    if (!state.records.some((entry) => entry.identityHash === record.identityHash) && !exactRecipe(state.user, record)) {
      reconnectFailure("SIGN_IN_METHOD_RECONNECT_CONFLICT");
    }
    const candidate = await findReconnectRecipe(identity, state, record, userContext);
    const auth = Object.freeze({ ownerId: state.owner, sdkUserId: state.user.id, tenantId: state.tenantId,
      providerId: record.providerId, identityHash: record.identityHash, record: Object.freeze(record), attemptId,
      mapping: JSON.stringify(state.mapping), retained: JSON.stringify(retained),
      existingRecipeUserId: candidate.existingRecipeUserId });
    const fresh = await assertReconnectOwnerUnchanged({ ...input, session }, auth);
    if (!fresh.records.some((entry) => entry.identityHash === auth.identityHash) &&
      !(await readReconnectState(auth.ownerId, [], userContext)).indexed.has(auth.identityHash)) {
      reconnectFailure("SIGN_IN_METHOD_RECONNECT_NOT_FOUND");
    }
    assertRetainedPasswordlessAuthenticationFresh(proof);
    await writeReconnectRecord(record, attemptId, userContext);
    if (candidate.removeRecipeUserId) {
      await deleteStandaloneRecipe(identity, auth, candidate.removeRecipeUserId, userContext, true);
      if ((await findSubject(identity, userContext)).length) reconnectFailure("SIGN_IN_METHOD_RECONNECT_CONFLICT");
      clearSuperTokensCoreCallCache(userContext);
    }
    Reflect.set(userContext, RECONNECT, auth);
    logSignInMethodPolicy("info", "rownd_reconnect_authorized", { ...fields, code: "OK", step: "authorize" });
    return auth;
  } catch (error) {
    const code = reconnectFailureReason(error);
    if (code) logReconnectDenial(fields, code);
    else logReconnectStepFailure(fields, "authorize", "SIGN_IN_METHOD_OPERATION_INCOMPLETE");
    throw error;
  }
}

async function assertReconnectOwnerUnchanged(input: ConnectedSignInMethodInput, auth: ReconnectAuthorization) {
  const state = await readSignInMethodState({ ...input, userContext: createUncachedUserContext(input.userContext) });
  if (state.owner !== auth.ownerId || state.user.id !== auth.sdkUserId || state.tenantId !== auth.tenantId ||
    !state.user.isPrimaryUser || JSON.stringify(state.mapping) !== auth.mapping ||
    JSON.stringify(state.retained) !== auth.retained || state.pendingEmail ||
    input.session.getUserId(input.userContext) !== auth.sdkUserId) reconnectFailure("SIGN_IN_METHOD_ACCOUNT_CHANGED");
  const policy = state.records.find((entry) => entry.identityHash === auth.identityHash);
  if (policy && !isDeepStrictEqual(policy, auth.record)) reconnectFailure("SIGN_IN_METHOD_ACCOUNT_CHANGED");
  return state;
}

export async function verifyReconnectLinkCandidate(context: JsonRecord, primaryId: string, recipeId: string) {
  const auth = reconnectAuthorization(context);
  if (!auth || !reconnectCovers(context, { primaryId }) ||
    (auth.existingRecipeUserId !== undefined && !reconnectCovers(context, { recipeUserId: recipeId }))) return false;
  const user = await SuperTokens.getUser(recipeId, createUncachedUserContext(context));
  return !!user && exactRecipe(user, auth) === recipeId &&
    (isStandalone(user, recipeId) || user.id === primaryId && user.isPrimaryUser);
}

export function verifyReconnectLinkResult(user: User, recipeId: string, context: JsonRecord) {
  const auth = reconnectAuthorization(context)!;
  if (user.id !== auth.sdkUserId || !user.isPrimaryUser || exactRecipe(user, auth) !== recipeId ||
    (auth.existingRecipeUserId !== undefined && !reconnectCovers(context, { recipeUserId: recipeId }))) {
    reconnectFailure("SIGN_IN_METHOD_RECONNECT_CONFLICT");
  }
}

export function recordReconnectLink(user: User, recipeId: string, context: JsonRecord) {
  verifyReconnectLinkResult(user, recipeId, context);
  const auth = reconnectAuthorization(context)!;
  if (!auth.existingRecipeUserId) Reflect.set(context, RECONNECT, Object.freeze({ ...auth, createdRecipeUserId: recipeId }));
}

export async function finishReconnect(input: ConnectedSignInMethodInput, recipeId: string) {
  const auth = reconnectAuthorization(input.userContext)!;
  let step: Step = "verify";
  const verify = async () => {
    const state = await assertReconnectOwnerUnchanged(input, auth);
    if (exactRecipe(state.user, auth) !== recipeId || !reconnectCovers(input.userContext, { recipeUserId: recipeId })) {
      reconnectFailure("SIGN_IN_METHOD_RECONNECT_CONFLICT");
    }
  };
  try {
    await verify();
    await liftReconnectPolicy(auth.record, auth.attemptId, input.userContext, verify, (next) => { step = next; });
    clearSuperTokensCoreCallCache(input.userContext);
  } catch {
    logReconnectStepFailure(auth, step, "SIGN_IN_METHOD_OPERATION_INCOMPLETE");
    reconnectFailure("SIGN_IN_METHOD_OPERATION_INCOMPLETE");
  }
}

export async function cleanupFailedReconnect(identity: ReconnectIdentity, context: JsonRecord) {
  const auth = reconnectAuthorization(context);
  if (!auth || auth.existingRecipeUserId) return;
  try {
    const [user, ...others] = await findSubject(identity, context);
    if (!user || others.length) return;
    const recipeId = exactRecipe(user, auth);
    if (!recipeId || !isStandalone(user, recipeId) ||
      (auth.createdRecipeUserId !== undefined && auth.createdRecipeUserId !== recipeId)) return;
    await deleteStandaloneRecipe(identity, auth, recipeId, context, false);
  } catch {
    logReconnectCleanupFailure(auth);
  }
}

async function deleteStandaloneRecipe(identity: ReconnectIdentity, auth: ReconnectAuthorization, recipeId: string,
  context: JsonRecord, allowMetadata: boolean) {
  const { attempts } = await readReconnectState(auth.ownerId, [], context);
  const currentAttempts = attempts.filter((entry) => entry.identityHash === auth.identityHash);
  if (!currentAttempts.length || currentAttempts.some((entry) => entry.attemptId !== auth.attemptId)) return;
  const fresh = createUncachedUserContext(context);
  const leftover = await standaloneState(recipeId, fresh);
  if (leftover.hasSessions || (leftover.hasMetadata && !allowMetadata)) return;
  const [current, ...others] = await findSubject(identity, fresh);
  if (!current || others.length || !isStandalone(current, recipeId) || exactRecipe(current, auth) !== recipeId) return;
  try {
    const result = await SuperTokens.deleteUser(leftover.internalId, false, fresh);
    if (result.status !== "OK") reconnectFailure("SIGN_IN_METHOD_RECONNECT_CONFLICT");
    logReconnectCleanup("info", auth, "OK");
  } catch {
    logReconnectCleanupFailure(auth);
  }
}

function logReconnectCleanup(level: "info" | "error", auth: ReconnectAuthorization, code: string) {
  logSignInMethodPolicy(level, "rownd_reconnect_cleanup", { attemptId: auth.attemptId,
    ownerId: auth.ownerId, tenantId: auth.tenantId, providerId: auth.providerId, code, step: "cleanup" });
}

function logReconnectCleanupFailure(auth: ReconnectAuthorization) {
  const reason = "SIGN_IN_METHOD_RECONNECT_CONFLICT";
  logReconnectStepFailure(auth, "cleanup", reason);
  logReconnectCleanup("error", auth, reason);
}
