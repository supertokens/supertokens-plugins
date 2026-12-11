import { beforeEach, describe, expect, it, vi } from "vitest";
import SuperTokens from "supertokens-node";
import {
  connectedSignInMethodsAreAvailable, disconnectedMethodId, readSignInMethodState, retainedFactorBlockReason,
  type ConnectedSignInMethodInput,
} from "./connected-sign-in-methods";
import {
  assertReconnectIndexAllowed, DisconnectedSignInMethodError, readReconnectState, signInIdentityHash, writeReconnectRecord,
  type DisconnectedSignInMethod,
} from "./disconnected-sign-in-identities";
import { RowndSignInMethodError } from "./errors";
import { authorizeReconnect, readReconnectMarker, reconnectAuthorization, reconnectCovers, verifyReconnectLinkCandidate } from "./reconnect-sign-in-method";
import { assertRetainedPasswordlessAuthentication, assertRetainedPasswordlessAuthenticationFresh } from "./session-authentication";

vi.mock("./connected-sign-in-methods", async (importOriginal) => ({
  ...await importOriginal<typeof import("./connected-sign-in-methods")>(),
  connectedSignInMethodsAreAvailable: vi.fn(),
  readSignInMethodState: vi.fn(),
  retainedFactorBlockReason: vi.fn(),
}));
vi.mock("./disconnected-sign-in-identities", async (importOriginal) => ({
  ...await importOriginal<typeof import("./disconnected-sign-in-identities")>(),
  assertReconnectIndexAllowed: vi.fn(), readReconnectState: vi.fn(), writeReconnectRecord: vi.fn(),
}));
vi.mock("./session-authentication", () => ({
  assertRetainedPasswordlessAuthentication: vi.fn(), assertRetainedPasswordlessAuthenticationFresh: vi.fn(),
}));

const userId = "mapped-owner";
const owner = "owner";
const tenantId = "public";
const providerId = "google";
const identity = { tenantId, providerId, providerUserId: "subject" };
const identityHash = signInIdentityHash(identity);
const expectedMarker = { methodId: disconnectedMethodId(owner, tenantId, identityHash), expectedUserId: userId };
const user = { id: userId, isPrimaryUser: true, loginMethods: [] };
const retained = { recipeUserId: "retained", email: "retained@example.test" };
let input: Parameters<typeof authorizeReconnect>[0];
let record: DisconnectedSignInMethod;

beforeEach(() => {
  vi.resetAllMocks();
  vi.restoreAllMocks();
  record = { version: 1, userId: owner, tenantId, providerId, identityHash, recipeUserId: "disconnected", completed: true };
  input = {
    session: { getUserId: () => userId, getTenantId: () => tenantId } as ConnectedSignInMethodInput["session"],
    config: {} as ConnectedSignInMethodInput["config"], userContext: {}, identity: { ...identity },
    marker: { ...expectedMarker }, shouldTryLinkingWithSessionUser: true,
  };
  vi.mocked(connectedSignInMethodsAreAvailable).mockReturnValue(true);
  vi.mocked(readSignInMethodState).mockResolvedValue({ owner, tenantId, user, retained, records: [record],
    pendingEmail: false, mapping: { status: "OK", superTokensUserId: owner, externalUserId: userId }, } as Awaited<ReturnType<typeof readSignInMethodState>>);
  vi.mocked(readReconnectState).mockImplementation(async (_owner, policy) => ({
    records: policy, attempts: [], indexed: new Set(policy.map((item) => item.identityHash)),
  }));
  vi.mocked(assertReconnectIndexAllowed).mockResolvedValue(true);
  vi.mocked(assertRetainedPasswordlessAuthentication).mockResolvedValue({
    userId, tenantId, recipeUserId: retained.recipeUserId, email: retained.email,
    sessionHandle: "session", authenticatedAt: Date.now(), sessionExpiresAt: Date.now() + 3600000,
  });
  vi.spyOn(SuperTokens, "listUsersByAccountInfo").mockResolvedValue([]);
});

describe("reconnect marker", () => {
  it("distinguishes a missing marker from a malformed one", () => {
    expect(readReconnectMarker({ thirdPartyId: "google" })).toBeUndefined();
    expect(readReconnectMarker({ reconnect: { method_id: "method", expected_user_id: "user" } }))
      .toEqual({ methodId: "method", expectedUserId: "user" });
    for (const reconnect of [null, [], false, undefined, "marker", {}, { method_id: "method" },
      { method_id: " ", expected_user_id: "user" },
      { method_id: "method", expected_user_id: "user", expected_tenant_id: "public" }]) {
      expect(readReconnectMarker({ reconnect })).toBe("invalid");
    }
  });
});

describe("reconnect authorization", () => {
  it.each([
    ["SIGN_IN_METHOD_RECONNECT_UNAVAILABLE", () => vi.mocked(connectedSignInMethodsAreAvailable).mockReturnValue(false)],
    ["SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST", () => { input.shouldTryLinkingWithSessionUser = undefined; }],
    ["SIGN_IN_METHOD_ACCOUNT_CHANGED", () => { input.marker.expectedUserId = "different"; }],
    ["SIGN_IN_METHOD_RECONNECT_NOT_FOUND", () => { input.marker.methodId = "unknown"; }],
    ["SIGN_IN_METHOD_DISCONNECT_PENDING", () => { delete record.completed; }],
    ["SIGN_IN_METHOD_EMAIL_CHANGE_PENDING", () => vi.mocked(retainedFactorBlockReason).mockReturnValue("SIGN_IN_METHOD_EMAIL_CHANGE_PENDING")],
    ["SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED", () => vi.mocked(retainedFactorBlockReason).mockReturnValue("SIGN_IN_METHOD_RETAINED_EMAIL_REQUIRED")],
    ["SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED", () => vi.mocked(assertRetainedPasswordlessAuthentication)
      .mockRejectedValue(new RowndSignInMethodError("SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED", 403, "Stale proof"))],
    ["SIGN_IN_METHOD_RECONNECT_IDENTITY_MISMATCH", () => { input.identity.providerUserId = "other-subject"; }],
    ["SIGN_IN_METHOD_RECONNECT_CONFLICT", () => vi.mocked(assertReconnectIndexAllowed).mockResolvedValue(false)],
  ] as const)("fails closed with %s", async (errorCode, arrange) => {
    arrange();
    await expect(authorizeReconnect(input)).rejects.toMatchObject({ errorCode });
    expect(writeReconnectRecord).not.toHaveBeenCalled();
    expect(reconnectAuthorization(input.userContext)).toBeUndefined();
  });

  it.each(["DISCONNECT_OWNER_CHANGED", "DISCONNECT_POLICY_INVALID"] as const)("does not swallow %s", async (code) => {
    vi.mocked(readSignInMethodState).mockRejectedValue(new DisconnectedSignInMethodError(code));
    await expect(authorizeReconnect(input)).rejects.toMatchObject({ code });
    expect(writeReconnectRecord).not.toHaveBeenCalled();
  });

  it("checks reauthentication before comparing the provider subject", async () => {
    input.identity.providerUserId = "mismatch";
    vi.mocked(assertRetainedPasswordlessAuthentication).mockRejectedValue(new RowndSignInMethodError(
      "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED", 403, "Stale proof",
    ));
    await expect(authorizeReconnect(input)).rejects.toMatchObject({ errorCode: "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED" });
    expect(assertReconnectIndexAllowed).not.toHaveBeenCalled();
  });

  it("grants capability only to the exact owner, primary, tenant and recipe identity", async () => {
    expect(reconnectCovers({ reconnect: { ownerId: owner } }, { ownerId: owner })).toBe(false);
    const auth = await authorizeReconnect(input);
    expect(assertRetainedPasswordlessAuthenticationFresh).toHaveBeenCalledWith(expect.objectContaining({ sessionHandle: "session" }));
    expect(writeReconnectRecord).toHaveBeenCalledWith(record, auth.attemptId, input.userContext);
    expect(Object.isFrozen(auth)).toBe(true);
    expect(Object.isFrozen(auth.record)).toBe(true);
    expect(Object.keys(input.userContext)).toEqual([]);
    expect(reconnectCovers(input.userContext, { ownerId: owner, primaryId: userId, identity })).toBe(true);
    for (const mismatch of [{ ownerId: "other" }, { primaryId: "other" }, { primaryId: undefined },
      { recipeUserId: "other" }, { identity: { ...identity, providerId: "apple" } },
      { identity: { ...identity, tenantId: "other" } }, { identity: { ...identity, providerUserId: "other" } }]) {
      expect(reconnectCovers(input.userContext, mismatch)).toBe(false);
    }
    expect(await verifyReconnectLinkCandidate(input.userContext, "not-owner", "recipe")).toBe(false);
    vi.spyOn(SuperTokens, "getUser").mockResolvedValueOnce({ id: "recipe", isPrimaryUser: false, loginMethods: [
      { recipeId: "thirdparty", tenantIds: [tenantId, "another"], recipeUserId: { getAsString: () => "recipe" },
        thirdParty: { id: providerId, userId: identity.providerUserId } },
    ] } as NonNullable<Awaited<ReturnType<typeof SuperTokens.getUser>>>);
    expect(await verifyReconnectLinkCandidate(input.userContext, userId, "recipe")).toBe(false);
  });
});
