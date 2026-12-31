import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SuperTokens from "supertokens-node";
import Session from "supertokens-node/recipe/session";
import { CollectingResponse } from "supertokens-node/framework/custom";
import { init } from "./plugin";
import { buildRowndSessionAndAnonymousClaims } from "./supertokens-repository";
import { buildRowndSessionClaimPayload } from "./rownd-compatibility";
import {
  checkSignInMethodAuthentication,
  assertSignInIdentityNotIndexed,
  assertIdentityAllowedByOwner,
  assertSignInMethodLinkAllowed,
  assertSignInMethodTenantAssociationAllowed,
  readPolicyGate,
  SESSION_POLICY_CHECKED_BY_CALLER,
  DisconnectedSignInMethodError,
} from "./disconnected-sign-in-identities";

vi.mock("./disconnected-sign-in-identities", () => ({
  assertNoDisconnectedSignInMethods: vi.fn(),
  checkSignInMethodAuthentication: vi.fn(),
  assertSignInIdentityNotIndexed: vi.fn(),
  assertIdentityAllowedByOwner: vi.fn(),
  assertSignInMethodLinkAllowed: vi.fn(),
  assertSignInMethodTenantAssociationAllowed: vi.fn(),
  isSignInMethodOperationalMetadataKey: () => false,
  readPolicyGate: vi.fn(),
  SESSION_POLICY_CHECKED_BY_CALLER: Symbol("checked by caller"),
  realProvider: (id: string) => !["instant", "guest"].includes(id),
  recordDisconnectedSignInMethod: vi.fn(),
  completeDisconnectedSignInMethod: vi.fn(),
  DisconnectedSignInMethodError: class extends Error {
    constructor(readonly code: string) { super(code); }
  },
}));
vi.mock("./supertokens-repository", async (importOriginal) => {
  const original = await importOriginal<typeof import("./supertokens-repository")>();
  return { ...original, recordRowndAppVariantForUser: vi.fn(), buildRowndSessionAndAnonymousClaims: vi.fn() };
});

const recipe = { getAsString: () => "recipe" };
const gate = { reference: "owner", owner: { id: "owner" }, literalIds: [] };
const identity = { providerId: "google", providerUserId: "subject", tenantId: "public" };
let overrides: any;
let session: any;
beforeEach(() => {
  vi.resetAllMocks();
  overrides = (init({ disableRowndUserMigration: true, connectedSignInMethods: { enabled: false } }) as any).overrideMap;
  session = { getUserId: () => "owner", getRecipeUserId: () => recipe, getTenantId: () => "public", getHandle: () => "handle",
    getAccessTokenPayload: () => ({}), mergeIntoAccessTokenPayload: vi.fn(), revokeSession: vi.fn() };
  vi.mocked(readPolicyGate).mockResolvedValue(gate as any);
  vi.mocked(checkSignInMethodAuthentication).mockResolvedValue({ policy: [], gate } as any);
  vi.mocked(buildRowndSessionAndAnonymousClaims).mockResolvedValue({ rowndSessionClaims: buildRowndSessionClaimPayload({
    userId: "owner", user: undefined, currentPayload: { auth_level: "verified" }, authenticationOrigin: "authenticated",
  }), rowndIsAnonymousClaim: {}, inspection: { primaryUserId: "owner", primaryMetadata: {}, combinedMetadata: {} } });
});
afterEach(() => { vi.restoreAllMocks(); });

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

describe("durable policy recipe seams", () => {
  it("rejects suppressed session creation before issuance even when management is disabled", async () => {
    vi.mocked(checkSignInMethodAuthentication).mockRejectedValueOnce(new DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED"));
    const original = { createNewSession: vi.fn() };
    await expect(overrides.session.functions(original).createNewSession({ userId: "owner", recipeUserId: recipe, tenantId: "public", userContext: {} }))
      .rejects.toMatchObject({ type: Session.Error.UNAUTHORISED });
    expect(original.createNewSession).not.toHaveBeenCalled();
  });

  it.each([false, true])("leaves JWT verification entirely to the SDK with checkDatabase=%s", async (checkDatabase) => {
    const original = { getSession: vi.fn(async () => session) };
    await expect(overrides.session.functions(original).getSession({ options: { checkDatabase }, userContext: {} })).resolves.toBe(session);
    expect(session.revokeSession).not.toHaveBeenCalled();
    expect(readPolicyGate).not.toHaveBeenCalled();
    expect(checkSignInMethodAuthentication).not.toHaveBeenCalled();
  });

  it("does not add a session-database read for users without policy", async () => {
    const original = { getSession: vi.fn(async () => session), getSessionInformation: vi.fn() };
    expect(await overrides.session.functions(original).getSession({ userContext: {} })).toBe(session);
    expect(original.getSessionInformation).not.toHaveBeenCalled();
  });

  it("leaves refresh entirely to the SDK", () => {
    const original = { refreshSession: vi.fn() };
    expect(overrides.session.functions(original).refreshSession).toBe(original.refreshSession);
  });

  describe("recheck after creating a session", () => {
    const denied = () => new DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED");
    let events: Array<Record<string, unknown>>;
    let revoke: any;
    beforeEach(() => {
      events = [];
      for (const level of ["warn", "error"] as const) {
        vi.spyOn(console, level).mockImplementation((line) => { events.push(JSON.parse(String(line))); });
      }
      revoke = vi.spyOn(Session, "revokeSession").mockResolvedValue(true);
      vi.mocked(checkSignInMethodAuthentication).mockResolvedValue({
        gate, method: { thirdParty: { id: "google", userId: "subject" } } } as any);
    });
    const create = (userContext: Record<string, unknown> = {}) => overrides.session.functions({ createNewSession: vi.fn(async () => session) })
      .createNewSession({ userId: "owner", recipeUserId: recipe, tenantId: "public", userContext });

    it("reads the identity index once, after creation and outside the request's Core cache", async () => {
      const cache = { stale: true };
      const steps: string[] = [];
      vi.mocked(assertSignInIdentityNotIndexed).mockImplementation(async (_identity, context) => {
        steps.push("recheck");
        expect(context!.coreRegion).toBe("eu");
        expect(context!._default.coreCallCache).toBeUndefined();
      });
      const original = { createNewSession: async () => { steps.push("create"); return session; } };
      const userContext = { coreRegion: "eu", _default: { coreCallCache: cache } };
      await expect(overrides.session.functions(original).createNewSession({ userId: "owner", recipeUserId: recipe, tenantId: "public", userContext }))
        .resolves.toBe(session);
      expect(steps).toEqual(["create", "recheck"]);
      expect(vi.mocked(assertSignInIdentityNotIndexed).mock.calls[0]![0]).toEqual(identity);
      expect(revoke).not.toHaveBeenCalled();
    });

    it.each([
      ["passwordless", { recipeId: "passwordless" }], ["guest", { thirdParty: { id: "guest", userId: "guest" } }], ["an unknown method", undefined],
    ])("adds no read for %s", async (_name, method) => {
      vi.mocked(checkSignInMethodAuthentication).mockResolvedValue({ gate, method } as any);
      await expect(create()).resolves.toBe(session);
      expect(assertSignInIdentityNotIndexed).not.toHaveBeenCalled();
    });

    it("skips the read when the caller checks policy before publishing", async () => {
      await expect(create({ [SESSION_POLICY_CHECKED_BY_CALLER]: true })).resolves.toBe(session);
      expect(assertSignInIdentityNotIndexed).not.toHaveBeenCalled();
    });

    it("logs, revokes by handle and rejects a method disconnected during creation", async () => {
      vi.mocked(assertSignInIdentityNotIndexed).mockRejectedValue(denied());
      await expect(create()).rejects.toMatchObject({ type: Session.Error.UNAUTHORISED, message: "SIGN_IN_METHOD_DISCONNECTED", payload: { clearTokens: true } });
      expect(revoke.mock.calls).toEqual([["handle", expect.anything()]]);
      expect(events).toMatchObject([{ event: "rownd_disconnect_auth_denied", step: "create_session" }]);
    });

    it("gives /migrate the policy error it maps to its own response", async () => {
      const error = denied();
      vi.mocked(assertSignInIdentityNotIndexed).mockRejectedValue(error);
      await expect(create({ rowndMigrationRequestId: "request" })).rejects.toBe(error);
      expect(revoke).toHaveBeenCalledOnce();
    });

    it("revokes the session and rethrows when the recheck cannot read Core", async () => {
      vi.mocked(assertSignInIdentityNotIndexed).mockRejectedValue(new Error("Core unavailable"));
      await expect(create()).rejects.toThrow("Core unavailable");
      expect(revoke).toHaveBeenCalledOnce();
      expect(events).toEqual([]);
    });

    it.each([
      ["a denial", denied, { type: Session.Error.UNAUTHORISED }, "SIGN_IN_METHOD_DISCONNECTED"],
      ["a failed read", () => new Error("Core unavailable"), { message: "Core unavailable" }, "POLICY_CHECK_FAILED"],
    ])("keeps the original error and logs when revoking after %s fails", async (_name, error, expected, code) => {
      vi.mocked(assertSignInIdentityNotIndexed).mockRejectedValue(error());
      revoke.mockRejectedValue(new Error("Core rejected handle"));
      await expect(create()).rejects.toMatchObject(expected);
      expect(events.at(-1)).toEqual({ event: "rownd_disconnect_revocation_failed", code, step: "create_session",
        owner_hash: expect.stringMatching(/^[a-f0-9]{64}$/) });
    });
  });

  it("blocks explicit linking and tenant reassociation before Core writes", async () => {
    vi.mocked(assertSignInMethodLinkAllowed).mockRejectedValueOnce(new DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED"));
    vi.mocked(assertSignInMethodTenantAssociationAllowed).mockRejectedValueOnce(new DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED"));
    const linking = { linkAccounts: vi.fn() };
    const tenant = { associateUserToTenant: vi.fn() };
    await expect(overrides.accountlinking.functions(linking).linkAccounts({ primaryUserId: "owner", recipeUserId: recipe, userContext: {} })).rejects.toBeDefined();
    await expect(overrides.multitenancy.functions(tenant).associateUserToTenant({ recipeUserId: recipe, tenantId: "public", userContext: {} })).rejects.toBeDefined();
    expect(linking.linkAccounts).not.toHaveBeenCalled();
    expect(tenant.associateUserToTenant).not.toHaveBeenCalled();
  });

  it("denies automatic linking before the application's permissive fallback", async () => {
    vi.mocked(readPolicyGate).mockResolvedValueOnce({ ...gate, policy: { identities: [identity] } } as any);
    vi.mocked(assertIdentityAllowedByOwner).mockImplementationOnce(() => { throw new DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED"); });
    const fallback = vi.fn(async () => ({ shouldAutomaticallyLink: true }));
    const config = overrides.accountlinking.config({ shouldDoAutomaticAccountLinking: fallback });
    expect(await config.shouldDoAutomaticAccountLinking({ recipeId: "thirdparty", thirdParty: { id: "google", userId: "subject" } },
      { id: "owner" }, undefined, "public", {})).toMatchObject({ shouldAutomaticallyLink: false });
    expect(fallback).not.toHaveBeenCalled();
  });

  it("rejects native SSO authentication even when the SDK would reuse a retained-email session", async () => {
    vi.mocked(readPolicyGate).mockResolvedValueOnce({ ...gate, policy: { identities: [identity] } } as any);
    vi.mocked(assertIdentityAllowedByOwner).mockImplementationOnce(() => { throw new DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED"); });
    const original = { signInUp: vi.fn() };
    expect(await overrides.thirdparty.functions(original).signInUp({ thirdPartyId: "google", thirdPartyUserId: "subject", session,
      tenantId: "public", userContext: {} })).toMatchObject({ status: "SIGN_IN_UP_NOT_ALLOWED" });
    expect(original.signInUp).not.toHaveBeenCalled();
  });

  it("returns the stable code when the successful SDK response cannot prove the SSO identity", async () => {
    const api = overrides.thirdparty.apis({ signInUpPOST: async () => ({ status: "OK", user: { id: "owner" }, session }) });
    const result = await api.signInUpPOST({ provider: { id: "google" }, tenantId: "public", session,
      options: { req: { getKeyValueFromQuery: () => undefined }, res: new CollectingResponse() }, userContext: {} });
    expect(result).toEqual({ status: "SIGN_IN_UP_NOT_ALLOWED", reason: "SIGN_IN_METHOD_AUTHENTICATION_UNPROVEN" });
  });

  it("publishes an allowed SSO response using one final policy snapshot without a following lookup", async () => {
    vi.spyOn(SuperTokens, "listUsersByAccountInfo").mockResolvedValue([]);
    const response = { setHeader: vi.fn(), removeHeader: vi.fn(), setCookie: vi.fn(), setStatusCode: vi.fn(),
      sendJSONResponse: vi.fn(), sendHTMLResponse: vi.fn() };
    const responseSpies = { ...response };
    const recipeFunctions = overrides.thirdparty.functions({ signInUp: async () => ({ status: "OK", user: { id: "owner" },
      recipeUserId: { getAsString: () => "actual-sso" } }) });
    const api = overrides.thirdparty.apis({ signInUpPOST: async (input: any) => {
      await recipeFunctions.signInUp({ thirdPartyId: "google", thirdPartyUserId: "subject", tenantId: "public",
        session: input.session, userContext: input.userContext });
      input.options.res.setHeader("st-access-token", "allowed-token", false);
      expect(responseSpies.setHeader).not.toHaveBeenCalled();
      return { status: "OK", user: { id: "owner" }, session };
    } });
    expect(await api.signInUpPOST({ provider: { id: "google" }, tenantId: "public", session,
      options: { req: { getKeyValueFromQuery: () => undefined }, res: response }, userContext: {} })).toMatchObject({ status: "OK" });
    expect(responseSpies.setHeader).toHaveBeenCalledWith("st-access-token", "allowed-token", false);
    expect(checkSignInMethodAuthentication).toHaveBeenCalledTimes(2);
    expect(assertSignInIdentityNotIndexed).toHaveBeenCalledTimes(1);
    expect(readPolicyGate).toHaveBeenCalledTimes(1);
  });

  it.each([
    { reused: true, revokeFails: true }, { reused: true, revokeFails: false },
    { reused: false, revokeFails: true }, { reused: false, revokeFails: false },
  ])("checks the actual SSO factor at API completion and buffers credentials (reuse=$reused, revokeFails=$revokeFails)", async ({ reused, revokeFails }) => {
    let suppressed = false;
    const recipeChecked = deferred();
    const finishPostAuth = deferred();
    const revokeEntered = deferred();
    const finishRevocation = deferred();
    vi.spyOn(SuperTokens, "listUsersByAccountInfo").mockResolvedValue([]);
    vi.mocked(checkSignInMethodAuthentication).mockImplementation(async () => {
      if (suppressed) throw new DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED");
      return { policy: [], gate } as any;
    });
    const revoke = vi.spyOn(Session, "revokeSession").mockImplementation(async () => {
      revokeEntered.resolve();
      if (revokeFails) throw new Error("Injected revocation failure");
      await finishRevocation.promise;
      return true;
    });
    const actualRecipe = { getAsString: () => "actual-sso" };
    session.getRecipeUserId = () => ({ getAsString: () => "canonical-email" });
    const response = { setHeader: vi.fn(), removeHeader: vi.fn(), setCookie: vi.fn(), setStatusCode: vi.fn(),
      sendJSONResponse: vi.fn(), sendHTMLResponse: vi.fn() };
    const responseSpies = { ...response };
    session.mergeIntoAccessTokenPayload = vi.fn(async () => response.setHeader("st-access-token", "buffered-claims", false));
    const recipeFunctions = overrides.thirdparty.functions({ signInUp: async () => ({ status: "OK", user: { id: "owner" }, recipeUserId: actualRecipe }) });
    const api = overrides.thirdparty.apis({ signInUpPOST: async (input: any) => {
      expect(await recipeFunctions.signInUp({ thirdPartyId: "google", thirdPartyUserId: "subject", tenantId: "public",
        session: input.session, userContext: input.userContext })).toMatchObject({ status: "OK" });
      recipeChecked.resolve();
      await finishPostAuth.promise;
      input.options.res.setHeader("st-access-token", "must-not-escape", false);
      input.options.res.setCookie("sAccessToken", "must-not-escape", undefined, false, true, Date.now() + 1000, "/", "lax");
      input.options.res.sendJSONResponse({ status: "OK", token: "must-not-escape" });
      return { status: "OK", user: { id: "owner" }, session };
    } });
    const result = api.signInUpPOST({ provider: { id: "google" }, tenantId: "public", session: reused ? session : undefined,
      options: { req: { getKeyValueFromQuery: () => undefined }, res: response }, userContext: {} });
    await recipeChecked.promise;
    suppressed = true;
    finishPostAuth.resolve();
    if (!reused) await revokeEntered.promise;
    expect(responseSpies.setHeader).not.toHaveBeenCalled();
    expect(responseSpies.setCookie).not.toHaveBeenCalled();
    expect(responseSpies.sendJSONResponse).not.toHaveBeenCalled();
    finishRevocation.resolve();
    expect(await result).toMatchObject({ status: "SIGN_IN_UP_NOT_ALLOWED", reason: "SIGN_IN_METHOD_DISCONNECTED" });
    if (reused) expect(revoke).not.toHaveBeenCalled();
    else expect(revoke).toHaveBeenCalledWith("handle", expect.anything());
    expect(session.mergeIntoAccessTokenPayload).not.toHaveBeenCalled();
    expect(checkSignInMethodAuthentication).toHaveBeenCalledTimes(1);
    const checks = vi.mocked(checkSignInMethodAuthentication).mock.calls;
    const lastCheck = checks[checks.length - 1];
    expect(lastCheck?.[1].getAsString()).toBe("actual-sso");
    expect(responseSpies.setHeader).not.toHaveBeenCalled();
    expect(responseSpies.setCookie).not.toHaveBeenCalled();
    expect(responseSpies.sendJSONResponse).not.toHaveBeenCalled();
  });
});
