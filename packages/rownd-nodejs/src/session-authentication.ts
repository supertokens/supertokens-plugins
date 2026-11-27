import SuperTokens from "supertokens-node";
import Session from "supertokens-node/recipe/session";
import { EmailVerificationClaim } from "supertokens-node/recipe/emailverification";
import type { SessionContainerInterface } from "supertokens-node/recipe/session/types";
import { RowndEmailChangeError } from "./errors";
import { AsyncLocalStorage } from "node:async_hooks";
import type { User } from "supertokens-node/types";
import type { JsonRecord } from "./utils";
import { getEffectiveAuthLevel, getRawUserMetadata } from "./rownd-compatibility";
import { readOwnerPlanCheckpoint, ambiguousOwnerSessionAliases } from "./migration-owner-plan";
import { assertCompletedPlan } from "./migration-consolidation";
import { GUEST_AUTH_METHOD_ID, INSTANT_AUTH_METHOD_ID } from "./constants";

export const SESSION_AUTHENTICATION_KEY = "rownd_session_authentication";
export const SESSION_USER_SNAPSHOT_KEY = Symbol("rowndSessionUserSnapshot");
export type SessionAuthenticationOrigin = "instant" | "authenticated" | "handoff";

export function readSessionUserSnapshot(
  userContext: Record<PropertyKey, unknown> | undefined,
  userId: string,
): User | undefined {
  const snapshot = userContext ? Reflect.get(userContext, SESSION_USER_SNAPSHOT_KEY) as User | undefined : undefined;
  return snapshot && snapshot.id === userId ? snapshot : undefined;
}

export async function assertEmailChangeSessionClaims(handle: string, userContext: JsonRecord) {
  const result = await Session.validateClaimsForSessionHandle(handle, (validators, info) => {
    if (readSessionAuthenticationOrigin(info.customClaimsInAccessTokenPayload) === "handoff") {
      throw new RowndEmailChangeError("CONFLICT", 403, "Recent authentication is required to change email.");
    }
    return validators.filter((validator) => !("claim" in validator) || validator.claim.key !== EmailVerificationClaim.key);
  }, userContext);
  if (result.status !== "OK" || result.invalidClaims.length) {
    throw new RowndEmailChangeError("CONFLICT", 403, "Session requirements are not satisfied.");
  }
}
const creationOrigin = new AsyncLocalStorage<"authenticated" | "handoff">();

// Credential-success paths can attest authentication when account linking keeps
// the session on the instant recipe. Metadata updates cannot mint this binding.
export async function withProvenSessionAuthentication<T>(action: () => Promise<T>) {
  return creationOrigin.run("authenticated", action);
}

export function withSessionHandoffAuthentication<T>(action: () => Promise<T>) {
  return creationOrigin.run("handoff", action);
}

export function readSessionAuthenticationOrigin(payload: JsonRecord): SessionAuthenticationOrigin | undefined {
  const origin = payload[SESSION_AUTHENTICATION_KEY];
  if (origin === "instant" || origin === "authenticated" || origin === "handoff") return origin;
}

export function isSessionHandoff(session: SessionContainerInterface | undefined): boolean {
  return session !== undefined && readSessionAuthenticationOrigin(session.getAccessTokenPayload()) === "handoff";
}

export function isAnonymousSessionUser(user: User | undefined, origin: SessionAuthenticationOrigin | undefined) {
  return origin === "instant" ||
    [GUEST_AUTH_METHOD_ID, INSTANT_AUTH_METHOD_ID].includes(getEffectiveAuthLevel(user));
}

export async function sessionAuthenticationOrigin(user: User | undefined, recipeUserId: string | undefined,
  payload: JsonRecord, context: JsonRecord, creating = false): Promise<SessionAuthenticationOrigin | undefined> {
  if (creating) {
    const origin = creationOrigin.getStore();
    if (origin) return origin;
  } else {
    const origin = readSessionAuthenticationOrigin(payload);
    if (origin) return origin;
    if (payload.auth_level === "instant") return "instant";
  }
  if (!user || !recipeUserId) return payload.auth_level === "instant" ? "instant" : undefined;
  const immutable = async (id: string) => {
    const mapping = await SuperTokens.getUserIdMapping({ userId: id, userIdType: "EXTERNAL", userContext: context });
    return mapping.status === "OK" ? mapping.superTokensUserId : id;
  };
  if (!creating) {
    const target = await immutable(user.id);
    const plan = readOwnerPlanCheckpoint(await getRawUserMetadata(target, context));
    if (plan && ambiguousOwnerSessionAliases(plan).includes(recipeUserId)) {
      await assertCompletedPlan(plan, context);
      // Old servers could issue verified claims for an instant-origin session.
      // A relocated alias cannot distinguish that session from real sign-in.
      // Require fresh authentication for these unmarked, ambiguous bindings.
      return "instant";
    }
  }
  const origin = (method: User["loginMethods"][number]) => {
    if (method.thirdParty?.id === "instant") return "instant";
    if (method.thirdParty?.id !== "guest") return "authenticated";
  };
  const exactIndex = user.loginMethods.findIndex((method) =>
    method.thirdParty?.id !== "guest" && method.recipeUserId.getAsString() === recipeUserId);
  const exactOrigin = exactIndex < 0 ? undefined : origin(user.loginMethods[exactIndex]!);
  let end = exactIndex < 0 ? user.loginMethods.length : exactIndex;
  // Forced mappings can make an earlier method match too. Check through the
  // last method that could disagree with the exact match, in the original order.
  if (exactOrigin) {
    while (end > 0) {
      const candidate = origin(user.loginMethods[end - 1]!);
      if (candidate && candidate !== exactOrigin) break;
      end--;
    }
  }
  let recipe: string | undefined;
  for (let i = 0; i < end; i++) {
    const method = user.loginMethods[i]!;
    const candidate = origin(method);
    if (!candidate) continue;
    recipe ??= await immutable(recipeUserId);
    if (await immutable(method.recipeUserId.getAsString()) === recipe) return candidate;
  }
  return exactOrigin;
}
