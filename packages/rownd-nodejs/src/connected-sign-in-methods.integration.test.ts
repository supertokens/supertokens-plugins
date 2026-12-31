import { randomUUID } from "node:crypto";
import { execFile } from "node:child_process";
import { resolve } from "node:path";
import { promisify } from "node:util";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import SuperTokens from "supertokens-node";
import AccountLinking from "supertokens-node/recipe/accountlinking";
import Passwordless from "supertokens-node/recipe/passwordless";
import ThirdParty from "supertokens-node/recipe/thirdparty";
import ThirdPartyRecipe from "supertokens-node/lib/build/recipe/thirdparty/recipe";
import Session from "supertokens-node/recipe/session";
import EmailVerification from "supertokens-node/recipe/emailverification";
import UserMetadata from "supertokens-node/recipe/usermetadata";
import UserRoles from "supertokens-node/recipe/userroles";
import { CollectingResponse, PreParsedRequest, middleware, errorHandler } from "supertokens-node/framework/custom";
import { getUserContext } from "supertokens-node/lib/build/utils";
import Multitenancy from "supertokens-node/recipe/multitenancy";
import { init } from "./plugin";
import { getPluginConfig } from "./config";
import { assertNoDisconnectedSignInMethods, assertSignInIdentityNotIndexed, getDisconnectedSignInMethods, hasSignInMethodPolicy, inspectSignInMethodPolicy,
  isDisconnectedSignInMethodMetadataKey, publishSignInMethodPolicy, repairSignInMethodPolicy, signInIdentityHash } from "./disconnected-sign-in-identities";
import { republishAfterMigration } from "./canonical-republish";
import { setRowndClient, setRowndTokenValidator } from "./rownd-repository";
import { getAdministrativeRepairMetadata } from "./migration-admin-email";
import { authenticateRowndMigration } from "./migration-email";
import { discoverMigrationById, planMigration } from "./migration-plan";
import { configureConnectedSignInMethodsTestLicense, startConnectedSignInMethodsCore } from "./connected-sign-in-methods-core.test-fixture";

describe("connected sign-in methods against Core", { timeout: 30000 }, () => {
  let coreFixture: Awaited<ReturnType<typeof startConnectedSignInMethodsCore>> | undefined;
  let recordedCoreGets: string[] | undefined;
  let interruptCoreRequest: ((path: string, method: string) => void) | undefined;
  const origin = "http://localhost:3001/auth";
  const providerClients = ["web", "native"].map((clientType) => ({ clientType, clientId: clientType, clientSecret: "test" }));

  beforeAll(async () => {
    coreFixture = await startConnectedSignInMethodsCore();
    const { connectionURI } = coreFixture;
    await configureConnectedSignInMethodsTestLicense(connectionURI);
    SuperTokens.init({
      framework: "custom",
      supertokens: { connectionURI, networkInterceptor: (request) => {
        // The SDK interceptor sees real outbound attempts, after its request-local cache check.
        if (request.method === "get") recordedCoreGets?.push(request.url);
        interruptCoreRequest?.(new URL(request.url).pathname, request.method);
        return request;
      } },
      appInfo: { appName: "Connected methods", apiDomain: "http://localhost:3001", websiteDomain: "http://localhost:3000" },
      recipeList: [AccountLinking.init({ shouldDoAutomaticAccountLinking: async () => ({ shouldAutomaticallyLink: false }) }),
        Session.init(), UserMetadata.init(), UserRoles.init(), EmailVerification.init({ mode: "OPTIONAL" }),
        Passwordless.init({ contactMethod: "EMAIL", flowType: "MAGIC_LINK" }), ThirdParty.init({ signInAndUpFeature: { providers: [...["google", "budget-sso"].map((thirdPartyId) => ({
          config: { thirdPartyId, thirdPartyImplementation: "custom", authorizationEndpoint: "https://provider.invalid/authorize",
            tokenEndpoint: "https://provider.invalid/token", userInfoEndpoint: "https://provider.invalid/user",
            clients: [{ clientId: "test", clientSecret: "test" }] },
          override: (original) => {
            if (original.type !== "oauth2") throw new Error("Expected the OAuth2 test provider");
            return { ...original, getUserInfo: async ({ oAuthTokens }: Parameters<typeof original.getUserInfo>[0]) => ({
              thirdPartyUserId: oAuthTokens.subject!, email: { id: oAuthTokens.email!, isVerified: true }, rawUserInfoFromProvider: {},
            }) };
          },
        })), ...["saml", "custom"].map((thirdPartyImplementation) => ({
          config: { thirdPartyId: `${thirdPartyImplementation}-multi`, thirdPartyImplementation,
            authorizationEndpoint: "https://provider.invalid/authorize", tokenEndpoint: "https://provider.invalid/token",
            userInfoEndpoint: "https://provider.invalid/user", clients: providerClients },
        }))] } })],
      experimental: { plugins: [init({ rowndAppId: "connected-methods-test", connectedSignInMethods: { enabled: true },
        appConfig: { signInMethods: [{ method: "email" }, { method: "google" }] } })] },
    });
  }, 120000);

  afterAll(async () => {
    await coreFixture?.stop();
  });

  async function request(url: string, options: RequestInit = {}) {
    const parsed = new URL(url);
    const req = new PreParsedRequest({
      url, method: options.method === "POST" ? "post" : options.method === "DELETE" ? "delete" : "get",
      headers: new Headers(options.headers), cookies: {},
      query: Object.fromEntries(parsed.searchParams),
      getJSONBody: async () => typeof options.body === "string" ? JSON.parse(options.body) : {},
      getFormBody: async () => ({}),
    });
    const res = new CollectingResponse();
    const result = await middleware()(req, res);
    if (result.error) {
      await errorHandler()(result.error, req, res, (error) => { if (error) throw error; });
    } else if (!result.handled) {
      res.setStatusCode(404);
    }
    return new Response(res.body ?? null, { status: res.statusCode, headers: res.headers });
  }

  async function emailSignIn(email: string, accessToken?: string) {
    const code = await Passwordless.createCode({ tenantId: "public", email });
    const response = await request(`${origin}/signinup/code/consume`, {
      method: "POST",
      headers: { rid: "passwordless", "content-type": "application/json", "fdi-version": "1.18", "st-auth-mode": "header",
        ...(accessToken ? { authorization: `Bearer ${accessToken}` } : {}) },
      body: JSON.stringify({ preAuthSessionId: code.preAuthSessionId, linkCode: code.linkCode }),
    });
    expect(await response.json()).toMatchObject({ status: "OK" });
    const token = response.headers.get("st-access-token") ?? accessToken;
    if (!token) throw new Error("Sign-in returned no access token");
    return { token, response, session: await Session.getSessionWithoutRequestResponse(token, undefined, { checkDatabase: true }) };
  }

  async function fixture(providerId = "google") {
    const rowndId = `rownd-${randomUUID()}`;
    const subject = randomUUID();
    const oldEmail = `${randomUUID()}@old.example.com`;
    const email = `${randomUUID()}@new.example.com`;
    const provider = await ThirdParty.manuallyCreateOrUpdateUser("public", providerId, subject, oldEmail, false);
    if (provider.status !== "OK") throw new Error("Provider seed failed");
    const internalId = provider.recipeUserId.getAsString();
    expect(await AccountLinking.createPrimaryUser(provider.recipeUserId)).toMatchObject({ status: "OK" });
    const passwordless = await Passwordless.signInUp({ tenantId: "public", email,
      userContext: { rowndDisableAutomaticAccountLinking: true } });
    expect(await AccountLinking.linkAccounts(passwordless.recipeUserId, internalId)).toMatchObject({ status: "OK" });
    expect(await SuperTokens.createUserIdMapping({ superTokensUserId: internalId, externalUserId: rowndId, force: true })).toMatchObject({ status: "OK" });
    await UserMetadata.updateUserMetadata(internalId, { customer_value: "preserved", rownd_migration_complete: true,
      original_rownd_user: { state: "enabled", auth_level: "verified", data: { user_id: rowndId, google_id: subject, email: oldEmail },
        verified_data: { google_id: subject, email: true } }, rownd_email_recipe_user_ids: { public: passwordless.recipeUserId.getAsString() } });
    const ssoSession = await Session.createNewSessionWithoutRequestResponse("public", SuperTokens.convertToRecipeUserId(rowndId));
    return { rowndId, internalId, subject, oldEmail, email, ssoSession, passwordless };
  }

  async function disconnect(f: { rowndId: string; email: string }) {
    const { token } = await emailSignIn(f.email);
    const headers = { authorization: `Bearer ${token}`, "st-auth-mode": "header", "content-type": "application/json" };
    const listed = await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers })).json();
    const method = listed.methods.find((entry: { kind: string }) => entry.kind === "sso");
    const response = await request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers,
      body: JSON.stringify({ method_id: method.id, expected_user_id: f.rowndId, expected_tenant_id: "public" }) });
    expect(await response.json()).toEqual({ status: "OK", signed_out: true });
    return { method_id: method.id, expected_user_id: f.rowndId };
  }

  async function googleSignIn(f: { subject: string; oldEmail: string }, accessToken?: string, options: {
    reconnect?: unknown; flag?: boolean; fdi?: string;
  } = {}) {
    return request(`${origin}/signinup`, { method: "POST",
      headers: { rid: "thirdparty", "content-type": "application/json", "fdi-version": options.fdi ?? "1.18", "st-auth-mode": "header",
        ...(accessToken ? { authorization: `Bearer ${accessToken}` } : {}) },
      body: JSON.stringify({ thirdPartyId: "google", oAuthTokens: { subject: f.subject, email: f.oldEmail },
        ...(accessToken ? { shouldTryLinkingWithSessionUser: options.flag ?? true } : {}),
        ...(options.reconnect !== undefined ? { reconnect: options.reconnect } : {}) }),
    });
  }

  async function listFor(accessToken: string, includeDisconnected = true) {
    return (await request(`${origin}/plugin/rownd/user/sign-in-methods${includeDisconnected ? "?include_disconnected=1" : ""}`, {
      headers: { authorization: `Bearer ${accessToken}`, "st-auth-mode": "header" },
    })).json();
  }

  const reason = (value: string) => ({ status: "SIGN_IN_UP_NOT_ALLOWED", reason: value });
  const disconnectedReason = reason("SIGN_IN_METHOD_DISCONNECTED");

  it("denies marked reconnect when the session-tenant provider lookup throws", async () => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const recipe = ThirdPartyRecipe.getInstanceOrThrowError().recipeInterfaceImpl;
    const lookup = recipe.getProvider.bind(recipe);
    const provider = vi.spyOn(recipe, "getProvider").mockImplementationOnce(lookup)
      .mockRejectedValueOnce(new Error("Could not find client config"));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const response = await googleSignIn(f, retained.token, { reconnect, fdi: "3.1" });
      expect(response.status).toBe(200);
      expect(await response.json()).toEqual(reason("SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST"));
      expect(response.headers.get("st-access-token")).toBeNull();
      expect(provider).toHaveBeenNthCalledWith(2, expect.objectContaining({ tenantId: "public", thirdPartyId: "google" }));
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('"event":"rownd_reconnect_denied"'));
      expect(await Session.getSessionInformation(retained.session.getHandle())).toBeDefined();
    } finally {
      provider.mockRestore();
      warn.mockRestore();
    }
  });

  it.each([
    ["saml-multi", false],
    ["custom-multi", true],
  ] as const)("lists the multi-client provider %s with can_reconnect=%s", async (providerId, available) => {
    const f = await fixture(providerId);
    const { method_id } = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const { methods } = await listFor(retained.token);
    expect(methods.find((method: { id: string }) => method.id === method_id)).toMatchObject({
      disconnected: true, can_reconnect: available,
      ...(!available ? { reconnect_block_reason: "SIGN_IN_METHOD_PROVIDER_UNAVAILABLE" } : {}),
    });
  });

  async function seedPreviouslyIssuedSession(recipeUserId: ReturnType<typeof SuperTokens.convertToRecipeUserId>) {
    const policy = await import("./disconnected-sign-in-identities");
    const gate = vi.spyOn(policy, "checkSignInMethodAuthentication").mockResolvedValueOnce({
      gate: { owner: { id: recipeUserId.getAsString(), user: undefined, mapping: undefined } }, method: undefined,
    });
    try {
      return await Session.createNewSessionWithoutRequestResponse("public", recipeUserId);
    } finally {
      gate.mockRestore();
    }
  }

  it.skipIf(!process.env.ROWND_NODE_PRE_RECONNECT_PACKAGE)("keeps packed v2.4.0 canonical auth blocked until the last lift write", async () => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const body = { thirdPartyId: "google", oAuthTokens: { subject: f.subject, email: f.oldEmail } };
    const checkPackedPlugin = (request: {
      body: unknown; token?: string; blockedRecipeId?: string; expectedUserId?: string;
    }) => promisify(execFile)(process.execPath, ["src/connected-sign-in-methods-old-plugin.test-fixture.cjs"], {
      env: { ...process.env, NODE_PATH: resolve("../../node_modules"), ROWND_NODE_PRE_RECONNECT_FIXTURE: JSON.stringify({
        connectionURI: coreFixture!.connectionURI, ...request,
      }) },
    });
    await checkPackedPlugin({ body: { ...body, reconnect, shouldTryLinkingWithSessionUser: true }, token: retained.token });
    expect(await SuperTokens.listUsersByAccountInfo("public", { thirdParty: { id: "google", userId: f.subject } }, false)).toEqual([]);

    const { metadata } = await UserMetadata.getUserMetadata(f.rowndId);
    const completion = Object.keys(metadata).find((key) => key.startsWith("rownd_disconnected_sign_in_identity_completion_"));
    if (!completion) throw new Error("Expected the SDK copy of the disconnect completion");
    await UserMetadata.updateUserMetadata(f.rowndId, { [completion]: null });

    const update = UserMetadata.updateUserMetadata.bind(UserMetadata);
    let rows = 0;
    const interruption = vi.spyOn(UserMetadata, "updateUserMetadata").mockImplementation(async (id, patch, context) => {
      if ((id === f.internalId || id === f.rowndId) &&
        Object.entries(patch).some(([key, value]) => value === null && isDisconnectedSignInMethodMetadataKey(key)) && ++rows === 2) {
        throw new Error("Interrupted before removing the second policy row");
      }
      return update(id, patch, context);
    });
    const options = { reconnect, fdi: "3.1" };
    try {
      expect(await (await googleSignIn(f, retained.token, options)).json()).toEqual(reason("SIGN_IN_METHOD_OPERATION_INCOMPLETE"));
    } finally {
      interruption.mockRestore();
    }
    expect(rows).toBe(2);
    const linked = (await SuperTokens.getUser(f.rowndId))?.loginMethods.find((method) => method.thirdParty?.userId === f.subject);
    expect(linked).toBeDefined();
    await checkPackedPlugin({ body, blockedRecipeId: linked!.recipeUserId.getAsString() });
    const split = await inspectSignInMethodPolicy({ userId: f.rowndId });
    expect(split.indexes.flatMap((index) => index.ownerEntryKeys)).toEqual([]);
    expect(split.rows.find((row) => row.ownerId === f.internalId)?.intents).toEqual([]);
    expect(split.rows.find((row) => row.ownerId === f.rowndId)?.intents).toEqual([expect.objectContaining({ completed: true })]);
    expect(await (await googleSignIn(f, retained.token, options)).json()).toMatchObject({ status: "OK", user: { id: f.rowndId } });
    await checkPackedPlugin({ body, expectedUserId: f.rowndId });
  });

  it("refuses reconnect if another primary claims the subject after preflight", async () => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const recipe = ThirdPartyRecipe.getInstanceOrThrowError().recipeInterfaceImpl;
    const signIn = recipe.signInUp.bind(recipe);
    let owner: string | undefined;
    const claim = vi.spyOn(recipe, "signInUp").mockImplementationOnce(async (input) => {
      const other = await ThirdParty.manuallyCreateOrUpdateUser("public", "google", f.subject, f.oldEmail, true);
      if (other.status !== "OK") throw new Error("Provider seed failed");
      expect(await AccountLinking.createPrimaryUser(other.recipeUserId)).toMatchObject({ status: "OK" });
      owner = other.user.id;
      return signIn(input);
    });
    try {
      const response = await googleSignIn(f, retained.token, { reconnect, fdi: "3.1" });
      expect(await response.json()).toEqual(reason("SIGN_IN_METHOD_RECONNECT_CONFLICT"));
      expect(response.headers.has("st-access-token")).toBe(false);
      expect(response.headers.has("st-refresh-token")).toBe(false);
      expect(owner).toBeDefined();
      expect(owner).not.toBe(f.rowndId);
      const users = await SuperTokens.listUsersByAccountInfo("public", { thirdParty: { id: "google", userId: f.subject } }, false);
      expect(users.map(({ id }) => id)).toEqual([owner]);
    } finally {
      claim.mockRestore();
    }
  });

  it("only reconnects marked requests for the exact subject with the owner's fresh passwordless receipt", async () => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const stale = await emailSignIn(f.email);
    const staleSessionData = await stale.session.getSessionDataFromDatabase();
    expect(staleSessionData.rownd_passwordless_authentication_receipt).toBeDefined();
    await stale.session.updateSessionDataInDatabase({ ...staleSessionData, rownd_passwordless_authentication_receipt: {
      ...staleSessionData.rownd_passwordless_authentication_receipt, authenticatedAt: Date.now() - 600_001,
    } });
    const retained = await emailSignIn(f.email);
    const other = await emailSignIn(`${randomUUID()}@example.test`);
    const google = { reconnect, fdi: "3.1" };
    const mismatch = { subject: randomUUID(), oldEmail: `${randomUUID()}@example.test` };
    const writes = vi.spyOn(UserMetadata, "updateUserMetadata");
    try {
      expect(await (await googleSignIn(f, retained.token, { fdi: "3.1" })).json()).toEqual(disconnectedReason);
      const staleResponse = await googleSignIn(f, stale.token, google);
      expect(await staleResponse.json()).toEqual(reason("SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED"));
      expect(staleResponse.headers.get("st-access-token")).toBeNull();
      expect(await Session.getSessionInformation(stale.session.getHandle())).toBeDefined();
      expect(await listFor(stale.token)).toMatchObject({ reauthentication: { method: "email", identifier: f.email },
        methods: expect.arrayContaining([expect.objectContaining({ id: reconnect.method_id, disconnected: true,
          can_reconnect: false, reconnect_block_reason: "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED" })]) });
      expect(await (await googleSignIn(mismatch, retained.token, google)).json()).toEqual(reason("SIGN_IN_METHOD_RECONNECT_IDENTITY_MISMATCH"));
      expect(await (await googleSignIn(f, other.token, google)).json()).toEqual(reason("SIGN_IN_METHOD_ACCOUNT_CHANGED"));
      expect(await (await googleSignIn(f, other.token, { ...google, reconnect: {
        ...reconnect, expected_user_id: other.session.getUserId(),
      } })).json()).toEqual(reason("SIGN_IN_METHOD_RECONNECT_NOT_FOUND"));
      expect(await (await googleSignIn(f, retained.token, { ...google, flag: false })).json()).toEqual(reason("SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST"));
      expect(await (await googleSignIn(f, retained.token, { ...google, fdi: "1.18" })).json()).toEqual(reason("SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST"));
      expect(writes).not.toHaveBeenCalled();
      for (const subject of [f.subject, mismatch.subject]) {
        expect(await SuperTokens.listUsersByAccountInfo("public", { thirdParty: { id: "google", userId: subject } }, false)).toEqual([]);
      }
    } finally {
      writes.mockRestore();
    }

    const listed = await listFor(retained.token);
    expect(listed.methods.find((entry: { id: string }) => entry.id === reconnect.method_id)).toEqual({
      id: reconnect.method_id, kind: "sso", provider: "google", verified: true, can_disconnect: false,
      disconnect_block_reason: "SIGN_IN_METHOD_ALREADY_DISCONNECTED", disconnected: true, can_reconnect: true,
    });
    const response = await googleSignIn(f, retained.token, google);
    expect(await response.json()).toMatchObject({ status: "OK", user: { id: f.rowndId }, createdNewRecipeUser: true });
    expect(response.headers.get("st-refresh-token")).toBeNull();
    const token = response.headers.get("st-access-token") ?? retained.token;
    const session = await Session.getSessionWithoutRequestResponse(token, undefined, { checkDatabase: true });
    expect(session.getHandle()).toBe(retained.session.getHandle());
    expect(session.getRecipeUserId().getAsString()).toBe(f.passwordless.recipeUserId.getAsString());
    expect((await listFor(token)).reauthentication_valid_for_ms).toBeGreaterThan(0);
    const policy = await inspectSignInMethodPolicy({ userId: f.rowndId });
    expect(policy.indexes).toEqual([]);
    expect(policy.rows.every(({ intents, completions, reconnects }) => !intents.length && !completions.length && !reconnects.length)).toBe(true);
    expect(policy.rows.filter((row) => [f.rowndId, f.internalId].includes(row.ownerId)).map((row) => row.retiredAnchor))
      .toEqual([expect.objectContaining({ userId: f.internalId }), expect.objectContaining({ userId: f.internalId })]);
    await expect(Session.createNewSessionWithoutRequestResponse("public", SuperTokens.convertToRecipeUserId(f.rowndId)))
      .rejects.toMatchObject({ type: Session.Error.UNAUTHORISED, message: "SIGN_IN_METHOD_DISCONNECTED" });
    expect(await (await googleSignIn(f)).json()).toMatchObject({ status: "OK", user: { id: f.rowndId } });
    expect(await disconnect(f)).toEqual(reconnect);
  });

  it.each(["index", "sdk-policy", "internal-policy", "attempt"] as const)(
    "restarts safely when reconnect stops before clearing %s metadata", async (step) => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const google = { reconnect, fdi: "3.1" };
    const config = getPluginConfig()!;
    const mode = config.metadataMode;
    config.metadataMode = "canonical";
    const update = UserMetadata.updateUserMetadata.bind(UserMetadata);
    const interruption = vi.spyOn(UserMetadata, "updateUserMetadata").mockImplementation(async (id, patch, context) => {
      const removals = Object.keys(patch).filter((key) => patch[key] === null);
      if ((step === "index" && id.startsWith("rownd_dsi:") && removals.length) ||
        (step === "sdk-policy" && id === f.rowndId && removals.some(isDisconnectedSignInMethodMetadataKey)) ||
        (step === "internal-policy" && id === f.internalId && removals.some(isDisconnectedSignInMethodMetadataKey)) ||
        (step === "attempt" && removals.some((key) => key.startsWith("rownd_sign_in_method_reconnect_")))) {
        throw new Error("Injected lift interruption");
      }
      return update(id, patch, context);
    });
    try {
      expect(await (await googleSignIn(f, retained.token, google)).json()).toEqual(reason("SIGN_IN_METHOD_OPERATION_INCOMPLETE"));
    } finally {
      interruption.mockRestore();
      config.metadataMode = mode;
    }
    const user = await SuperTokens.getUser(f.rowndId);
    const linked = user?.loginMethods.find((method) => method.thirdParty?.userId === f.subject);
    if (!linked) throw new Error("Expected the interrupted request to leave a linked method");
    const before = await inspectSignInMethodPolicy({ userId: f.rowndId });
    const attempt = before.rows.flatMap((row) => row.reconnects)[0]?.attemptId;
    expect(attempt).toBeTruthy();
    await expect(Session.createNewSessionWithoutRequestResponse("public", linked.recipeUserId))
      .rejects.toMatchObject({ type: Session.Error.UNAUTHORISED, message: "SIGN_IN_METHOD_DISCONNECTED" });
    expect(await (await googleSignIn(f)).json()).toEqual(disconnectedReason);
    expect(await (await googleSignIn(f, retained.token, { fdi: "3.1" })).json()).toEqual(disconnectedReason);
    if (step === "internal-policy") {
      config.metadataMode = "canonical";
      try {
        expect(await (await googleSignIn(f)).json()).toEqual(disconnectedReason);
      } finally {
        config.metadataMode = mode;
      }
    }
    expect((await listFor(retained.token, false)).methods.some((entry: { id: string }) => entry.id === reconnect.method_id)).toBe(false);
    expect((await listFor(retained.token)).methods.filter((entry: { id: string }) => entry.id === reconnect.method_id)).toEqual([
      expect.objectContaining({ disconnected: true, can_disconnect: false, can_reconnect: true, pending_reconnect: true }),
    ]);

    const writes = vi.spyOn(UserMetadata, "updateUserMetadata");
    try {
      const resumed = await googleSignIn(f, retained.token, google);
      expect(await resumed.json()).toMatchObject({ status: "OK", user: { id: f.rowndId }, createdNewRecipeUser: false });
      const attemptIds = writes.mock.calls.flatMap(([, patch]) => Object.entries(patch)
        .filter(([key, value]) => key.startsWith("rownd_sign_in_method_reconnect_") && value !== null)
        .map(([, value]) => (value as { attemptId: string }).attemptId));
      expect(attemptIds).not.toContain(attempt);
      expect(new Set(attemptIds).size).toBe(1);
      const session = await Session.getSessionWithoutRequestResponse(resumed.headers.get("st-access-token") ?? retained.token);
      expect(session.getHandle()).toBe(retained.session.getHandle());
    } finally {
      writes.mockRestore();
    }
    });

  it.each(["before-create", "before-link"] as const)("restarts after interruption %s", async (step) => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const google = { reconnect, fdi: "3.1" };
    interruptCoreRequest = (path, method) => {
      if (method === "post" && (step === "before-create" ? path.endsWith("/recipe/signinup") : path.endsWith("/recipe/accountlinking/user/link"))) {
        throw new Error("Injected Core interruption");
      }
    };
    const deletion = vi.spyOn(SuperTokens, "deleteUser").mockRejectedValue(new Error("Request interrupted before cleanup"));
    try {
      await expect(googleSignIn(f, retained.token, google)).rejects.toThrow("Injected Core interruption");
    } finally {
      interruptCoreRequest = undefined;
      deletion.mockRestore();
    }
    const users = await SuperTokens.listUsersByAccountInfo("public", { thirdParty: { id: "google", userId: f.subject } }, false);
    expect(users).toHaveLength(step === "before-create" ? 0 : 1);
    expect(await (await googleSignIn(f)).json()).toEqual(disconnectedReason);
    expect((await listFor(retained.token)).methods.find((entry: { id: string }) => entry.id === reconnect.method_id)).toMatchObject({
      disconnected: true, can_reconnect: true, pending_reconnect: true,
    });
    const resumed = await googleSignIn(f, retained.token, google);
    expect(await resumed.json()).toMatchObject({ status: "OK", user: { id: f.rowndId }, createdNewRecipeUser: step === "before-create" });
    expect(await Session.getSessionInformation(retained.session.getHandle())).toBeDefined();
  });

  it.each(["metadata", "delete failure", "session"] as const)("handles a leftover standalone subject with %s", async (leftover) => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const candidate = await ThirdParty.manuallyCreateOrUpdateUser("public", "google", f.subject, f.oldEmail, true, undefined, {
      rowndDisableAutomaticAccountLinking: true,
    });
    if (candidate.status !== "OK") throw new Error("Could not seed a standalone user");
    expect(candidate.user.isPrimaryUser).toBe(false);
    const id = candidate.recipeUserId.getAsString();
    const deletion = leftover === "delete failure" ? vi.spyOn(SuperTokens, "deleteUser").mockRejectedValue(new Error("Injected delete failure")) : undefined;
    try {
      if (leftover === "session") {
        await seedPreviouslyIssuedSession(candidate.recipeUserId);
      } else {
        await UserMetadata.updateUserMetadata(id, { abandoned: true });
      }
      const response = await googleSignIn(f, retained.token, { reconnect, fdi: "3.1" });
      if (leftover === "metadata") {
        expect(await response.json()).toMatchObject({ status: "OK", user: { id: f.rowndId }, createdNewRecipeUser: true });
        expect(await SuperTokens.getUser(id)).toBeUndefined();
      } else {
        expect(await response.json()).toEqual(reason("SIGN_IN_METHOD_RECONNECT_CONFLICT"));
        expect(await SuperTokens.getUser(id)).toMatchObject({ id });
      }
    } finally {
      deletion?.mockRestore();
    }
  });

  it("cleans up a new standalone recipe when the provider email belongs to another primary", async () => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const other = await Passwordless.signInUp({ tenantId: "public", email: f.oldEmail });
    expect(await AccountLinking.createPrimaryUser(other.recipeUserId)).toMatchObject({ status: "OK" });
    expect(await (await googleSignIn(f, retained.token, { reconnect, fdi: "3.1" })).json()).toEqual(reason("SIGN_IN_METHOD_RECONNECT_CONFLICT"));
    expect(await SuperTokens.listUsersByAccountInfo("public", { thirdParty: { id: "google", userId: f.subject } }, false)).toEqual([]);
    expect(await Session.getSessionInformation(retained.session.getHandle())).toBeDefined();
  });

  it("does not erase a newer attempt's checkpoint when the earlier attempt finishes", async () => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const google = { reconnect, fdi: "3.1" };
    const transport = await import("supertokens-node/lib/build/querier");
    const doFetch = transport.doFetch;
    let pauseFirstCreate = true;
    let release!: () => void;
    let reachedCreate!: () => void;
    const paused = new Promise<void>((ready) => { reachedCreate = ready; });
    const resume = new Promise<void>((ready) => { release = ready; });
    const network = vi.spyOn(transport, "doFetch").mockImplementation(async (url, options) => {
      if (pauseFirstCreate && options?.method === "POST" && new URL(String(url)).pathname.endsWith("/recipe/signinup")) {
        pauseFirstCreate = false;
        reachedCreate();
        await resume;
      }
      return doFetch(url, options);
    });
    const first = googleSignIn(f, retained.token, google);
    try {
      await Promise.race([paused, first.then(() => { throw new Error("First request did not reach recipe creation"); })]);
      const owner = await inspectSignInMethodPolicy({ userId: f.rowndId });
      const firstAttempt = owner.rows.flatMap((row) => row.reconnects)[0]?.attemptId;
      expect(firstAttempt).toBeTruthy();
      const update = UserMetadata.updateUserMetadata.bind(UserMetadata);
      const stopBeforeLift = vi.spyOn(UserMetadata, "updateUserMetadata").mockImplementation(async (id, patch, context) => {
        if (id.startsWith("rownd_dsi:") && Object.values(patch).includes(null)) throw new Error("Interrupt the newer lift");
        return update(id, patch, context);
      });
      try {
        expect(await (await googleSignIn(f, retained.token, google)).json()).toEqual(reason("SIGN_IN_METHOD_OPERATION_INCOMPLETE"));
      } finally {
        stopBeforeLift.mockRestore();
      }
      const competing = await inspectSignInMethodPolicy({ userId: f.rowndId });
      const secondAttempt = competing.rows.flatMap((row) => row.reconnects)[0]?.attemptId;
      expect(secondAttempt).toBeTruthy();
      expect(secondAttempt).not.toBe(firstAttempt);
      release();
      expect(await (await first).json()).toMatchObject({ status: "OK", user: { id: f.rowndId } });
      const lifted = await inspectSignInMethodPolicy({ userId: f.rowndId });
      expect(lifted.rows.flatMap((row) => row.reconnects.map((entry) => entry.attemptId)))
        .toEqual([secondAttempt, secondAttempt]);
      expect(await (await googleSignIn(f, retained.token, google)).json()).toEqual(reason("SIGN_IN_METHOD_RECONNECT_NOT_FOUND"));
    } finally {
      release();
      await first.catch(() => undefined);
      network.mockRestore();
    }
  });

  it("blocks restoration and erases the attempt and marker on full-account deletion", async () => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const update = UserMetadata.updateUserMetadata.bind(UserMetadata);
    const interrupt = vi.spyOn(UserMetadata, "updateUserMetadata").mockImplementation(async (id, patch, context) => {
      if (id.startsWith("rownd_dsi:") && Object.values(patch).includes(null)) throw new Error("Interrupted lift");
      return update(id, patch, context);
    });
    try {
      expect(await (await googleSignIn(f, retained.token, { reconnect, fdi: "3.1" })).json())
        .toEqual(reason("SIGN_IN_METHOD_OPERATION_INCOMPLETE"));
    } finally {
      interrupt.mockRestore();
    }
    await expect(assertNoDisconnectedSignInMethods(f.rowndId)).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    const during = await inspectSignInMethodPolicy({ userId: f.rowndId });
    const indexId = during.indexes[0]?.indexId;
    expect(indexId).toBeTruthy();
    expect(during.rows.some((row) => row.reconnects.length && row.retiredAnchor)).toBe(true);
    await SuperTokens.deleteUser(f.rowndId, true);
    const deleted = await inspectSignInMethodPolicy({ userId: f.internalId, indexId });
    expect(deleted).toMatchObject({ ownerAbsent: true, indexes: [{ indexId, ownerEntryKeys: [] }] });
    expect(deleted.rows.every((row) => !row.reconnects.length && !row.retiredAnchor)).toBe(true);
    expect((await UserMetadata.getUserMetadata(f.rowndId)).metadata).not.toHaveProperty("rownd_retired_primary_anchor");
  });

  it("does not reconnect when management is disabled", async () => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    const config = getPluginConfig()!;
    const previous = config.resolveConfig;
    config.resolveConfig = async ({ tenantId }) => tenantId === "public" ? { connectedSignInMethods: { enabled: false } } : {};
    try {
      expect(await (await googleSignIn(f, retained.token, { reconnect, fdi: "3.1" })).json())
        .toEqual(reason("SIGN_IN_METHOD_RECONNECT_UNAVAILABLE"));
      expect(await (await googleSignIn(f)).json()).toEqual(disconnectedReason);
    } finally {
      config.resolveConfig = previous;
    }
  });
  it.each(["compatibility", "dual-write", "canonical"] as const)(
    "refuses to move a detached policy-bearing Passwordless anchor in %s mode", async (metadataMode) => {
      const config = getPluginConfig()!;
      const previousMode = config.metadataMode;
      config.metadataMode = metadataMode;
      try {
        const [email, recipientEmail, oldEmail] = Array.from({ length: 3 }, () => `${randomUUID()}@example.test`) as [string, string, string];
        const subject = randomUUID();
        const donor = await Passwordless.signInUp({ tenantId: "public", email });
        const recipient = await Passwordless.signInUp({ tenantId: "public", email: recipientEmail });
        const sso = await ThirdParty.manuallyCreateOrUpdateUser("public", "google", subject, oldEmail, true);
        if (sso.status !== "OK") throw new Error("SSO seed failed");
        for (const id of [donor.recipeUserId, recipient.recipeUserId]) {
          expect(await AccountLinking.createPrimaryUser(id)).toMatchObject({ status: "OK" });
        }
        const rowndId = donor.user.id;
        expect(await AccountLinking.linkAccounts(sso.recipeUserId, rowndId)).toMatchObject({ status: "OK" });
        await disconnect({ rowndId, email });
        await expect(getDisconnectedSignInMethods(rowndId)).resolves.toMatchObject([{ completed: true }]);

        expect(await AccountLinking.unlinkAccount(donor.recipeUserId)).toMatchObject({ status: "OK" });
        expect(await SuperTokens.getUser(rowndId)).toMatchObject({ isPrimaryUser: false });
        await expect(AccountLinking.linkAccounts(donor.recipeUserId, recipient.user.id))
          .rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
        expect((await SuperTokens.getUser(recipient.user.id))?.loginMethods).toHaveLength(1);
        expect((await emailSignIn(recipientEmail)).session.getUserId()).toBe(recipient.user.id);
        expect((await emailSignIn(email)).session.getUserId()).toBe(rowndId);
      } finally {
        config.metadataMode = previousMode;
      }
    },
  );

  it.each(["route", "sdk"] as const)("erases owner and index metadata on full-account deletion via %s, then allows new Google sign-up", async (path) => {
    const f = await fixture();
    await disconnect(f);
    const before = await inspectSignInMethodPolicy({ userId: f.internalId });
    expect(before.indexes).toHaveLength(1);
    expect(before.indexes[0]?.ownerEntryKeys).toHaveLength(1);
    const indexId = before.indexes[0]!.indexId;
    if (path === "route") {
      const { token } = await emailSignIn(f.email);
      const deleted = await request(`${origin}/plugin/rownd/user`, { method: "DELETE",
        headers: { authorization: `Bearer ${token}`, "st-auth-mode": "header" },
      });
      expect(deleted.status).toBe(200);
      expect(await deleted.json()).toEqual({ status: "OK" });
    } else {
      await expect(SuperTokens.deleteUser(f.rowndId, true)).resolves.toEqual({ status: "OK" });
    }
    expect(await SuperTokens.getUser(f.internalId)).toBeUndefined();
    expect((await UserMetadata.getUserMetadata(f.internalId)).metadata).toEqual({});
    expect((await UserMetadata.getUserMetadata(indexId)).metadata).toEqual({});
    const fresh = await googleSignIn(f);
    expect(await fresh.json()).toMatchObject({ status: "OK", createdNewRecipeUser: true });
    const session = await Session.getSessionWithoutRequestResponse(fresh.headers.get("st-access-token")!);
    expect(session.getUserId()).not.toBe(f.rowndId);
  });

  it("denies Add-method while allowing valid Rownd JWT session migration onto the retained method without restoring SSO", async () => {
    const f = await fixture();
    await disconnect(f);
    const retained = await emailSignIn(f.email);
    const denied = await googleSignIn(f, retained.token);
    expect(denied.status).toBe(200);
    expect(await denied.json()).toEqual({ status: "SIGN_IN_UP_NOT_ALLOWED", reason: "SIGN_IN_METHOD_DISCONNECTED" });
    expect(denied.headers.get("st-access-token")).toBeNull();
    expect(await Session.getSessionInformation(retained.session.getHandle())).toBeDefined();
    setRowndTokenValidator(async () => ({ user_id: f.rowndId }));
    try {
      const migration = await request(`${origin}/plugin/rownd/migrate`, { method: "POST",
        headers: { authorization: "Bearer test-rownd-token" },
      });
      expect(migration.status).toBe(200);
      expect(await migration.json()).toEqual({ status: "OK" });
      const migratedAccessToken = migration.headers.get("st-access-token");
      expect(migratedAccessToken).toBeTruthy();
      const migratedSession = await Session.getSessionWithoutRequestResponse(migratedAccessToken!);
      expect(migratedSession.getUserId()).toBe(f.rowndId);
      const liveUser = await SuperTokens.getUser(f.rowndId);
      expect(liveUser?.loginMethods.map((method) => method.recipeId)).toEqual(["passwordless"]);
    } finally {
      setRowndTokenValidator(undefined);
    }
  });

  it.each([["NOOP", false], ["PLAN", true]] as const)(
    "migrates only the mapped session after a completed reconnect with a %s plan", async (expectedPlan, changedEmail) => {
      const f = await fixture();
      const reconnect = await disconnect(f);
      const retained = await emailSignIn(f.email);
      expect(await (await googleSignIn(f, retained.token, { reconnect, fdi: "3.1" })).json()).toMatchObject({ status: "OK" });
      const profile = {
        state: "enabled", auth_level: "verified", data: { user_id: f.rowndId, google_id: f.subject, email: f.email },
        verified_data: { google_id: f.subject, email: true },
      };
      if (changedEmail) {
        // A legacy migrated profile can lack the canonical pointer, requiring an email repair plan.
        await UserMetadata.updateUserMetadata(f.internalId, { original_rownd_user: profile, rownd_email_recipe_user_ids: null });
      }
      const before = (await UserMetadata.getUserMetadata(f.internalId)).metadata;
      const user = (await SuperTokens.getUser(f.rowndId))!.toJson();
      expect(before).toHaveProperty("rownd_retired_primary_anchor");
      expect(hasSignInMethodPolicy(before)).toBe(false);
      const fetchUserInfo = async () => ({ ...profile, data: { ...profile.data, email: changedEmail ? f.oldEmail : f.email } });
      const config = getPluginConfig()!;
      const previousSecret = config.rowndAppSecret;
      config.rowndAppSecret = "test-migration-secret";
      setRowndClient({ fetchUserInfo, validateToken: async () => ({ user_id: f.rowndId }) });
      setRowndTokenValidator(async () => ({ user_id: f.rowndId }));
      const writes = vi.spyOn(UserMetadata, "updateUserMetadata");
      const planner = vi.spyOn(await import("./migration-plan"), "planMigration");
      try {
        const { source } = await authenticateRowndMigration("test-rownd-token", "public", {});
        expect(planMigration(await discoverMigrationById(f.rowndId, "public", {}), source!).status).toBe(expectedPlan);
        planner.mockClear();
        const response = await request(`${origin}/plugin/rownd/migrate`, {
          method: "POST", headers: { authorization: "Bearer test-rownd-token", "st-auth-mode": "header" },
        });
        expect(await response.json()).toEqual({ status: "OK" });
        expect(response.status).toBe(200);
        const session = await Session.getSessionWithoutRequestResponse(response.headers.get("st-access-token")!);
        expect(session.getUserId()).toBe(f.rowndId);
        expect((await SuperTokens.getUser(f.rowndId))?.toJson()).toEqual(user);
        expect(planner).not.toHaveBeenCalled();
        expect(writes).not.toHaveBeenCalled();
        expect((await UserMetadata.getUserMetadata(f.internalId)).metadata).toEqual(before);
      } finally {
        config.rowndAppSecret = previousSecret;
        setRowndClient(undefined);
        planner.mockRestore();
        writes.mockRestore();
      }
    },
  );

  it("blocks administrative email repair after a completed reconnect", async () => {
    const f = await fixture();
    const reconnect = await disconnect(f);
    const retained = await emailSignIn(f.email);
    expect(await (await googleSignIn(f, retained.token, { reconnect, fdi: "3.1" })).json()).toMatchObject({ status: "OK" });
    await expect(getAdministrativeRepairMetadata(f.rowndId, f.rowndId, {}))
      .rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
  });

  it("fails closed on an owner lookup outage, but lets operators erase only a confirmed deleted owner", async () => {
    const f = await fixture();
    await disconnect(f);
    const input = { userId: f.internalId, remove: ["deleted-owner" as const] };
    const live = await inspectSignInMethodPolicy(input);
    expect(live.ownerAbsent).toBe(false);
    await expect(repairSignInMethodPolicy({ ...input, dryRun: false })).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
    const transport = await import("supertokens-node/lib/build/querier");
    const doFetch = transport.doFetch;
    const outage = vi.spyOn(transport, "doFetch").mockImplementation(async (url, options) => {
      const parsed = new URL(String(url));
      if (parsed.pathname === "/user/id" && parsed.searchParams.get("userId") === f.internalId) {
        throw new Error("Injected owner lookup outage");
      }
      return doFetch(url, options);
    });
    const writes = vi.spyOn(UserMetadata, "updateUserMetadata");
    try {
      const response = await googleSignIn(f);
      expect(await response.json()).toEqual({ status: "SIGN_IN_UP_NOT_ALLOWED", reason: "SIGN_IN_METHOD_DISCONNECTED" });
      expect(response.headers.get("st-access-token")).toBeNull();
      expect(writes).not.toHaveBeenCalled();
    } finally {
      outage.mockRestore();
      writes.mockRestore();
    }
    // Simulate a deletion outside the Node plugin using the existing Core fixture.
    const deleted = await fetch(`${coreFixture!.connectionURI}/user/remove`, { method: "POST",
      headers: { "content-type": "application/json", "cdi-version": "5.1" },
      body: JSON.stringify({ userId: f.rowndId, removeAllLinkedAccounts: true }),
    });
    expect(await deleted.json()).toMatchObject({ status: "OK" });
    const indexId = live.indexes[0]!.indexId;
    expect((await inspectSignInMethodPolicy({ ...input, indexId })).ownerAbsent).toBe(true);
    const indexBefore = (await UserMetadata.getUserMetadata(indexId)).metadata;
    expect(Object.keys(indexBefore)).toHaveLength(1);
    const fresh = await googleSignIn(f);
    expect(await fresh.json()).toMatchObject({ status: "OK", createdNewRecipeUser: true });
    expect((await UserMetadata.getUserMetadata(indexId)).metadata).toEqual(indexBefore);
    await expect(repairSignInMethodPolicy({ ...input, indexId, dryRun: true })).resolves.toMatchObject({ indexIds: [indexId] });
    expect((await UserMetadata.getUserMetadata(indexId)).metadata).toEqual(indexBefore);
    await expect(repairSignInMethodPolicy({ ...input, indexId, dryRun: false })).resolves.toMatchObject({ indexIds: [indexId] });
    expect((await UserMetadata.getUserMetadata(indexId)).metadata).toEqual({});
    expect((await UserMetadata.getUserMetadata(f.internalId)).metadata).toEqual({});
  });

  it("removes a mapped PRIMARY SSO anchor without changing the surviving account or canonical email", async () => {
    const f = await fixture();
    const role = `role-${randomUUID()}`;
    await UserRoles.createNewRoleOrAddPermissions(role, ["profile:read"]);
    await UserRoles.addRoleToUser("public", f.rowndId, role);
    const mapping = await SuperTokens.getUserIdMapping({ userId: f.rowndId, userIdType: "EXTERNAL" });
    const before = (await UserMetadata.getUserMetadata(f.internalId)).metadata;
    const signedIn = await emailSignIn(f.email);
    const otherSession = await Session.createNewSessionWithoutRequestResponse("public", f.passwordless.recipeUserId);
    const headers = { authorization: `Bearer ${signedIn.token}`, "st-auth-mode": "header", "content-type": "application/json" };
    const listed = await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers })).json() as any;
    expect(listed).toMatchObject({ status: "OK", user_id: f.rowndId, reauthentication: { method: "email", identifier: f.email } });
    expect(listed.reauthentication_valid_until).toBeGreaterThan(Date.now());
    expect(listed.reauthentication_valid_for_ms).toBeGreaterThan(0);
    expect(listed.reauthentication_valid_for_ms).toBeLessThanOrEqual(600_000);
    const method = listed.methods.find((entry: any) => entry.kind === "sso");
    expect(method).toMatchObject({ provider: "google", can_disconnect: true });
    const response = await request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers,
      body: JSON.stringify({ method_id: method.id, expected_user_id: f.rowndId, expected_tenant_id: "public" }) });
    expect(await response.json()).toEqual({ status: "OK", signed_out: true });
    expect(await SuperTokens.getUserIdMapping({ userId: f.rowndId, userIdType: "EXTERNAL" })).toEqual(mapping);
    const user = await SuperTokens.getUser(f.internalId);
    expect(user?.id).toBe(f.rowndId);
    expect(user?.loginMethods).toHaveLength(1);
    expect(user?.loginMethods[0]).toMatchObject({ recipeId: "passwordless", email: f.email, verified: true });
    const after = (await UserMetadata.getUserMetadata(f.internalId)).metadata;
    for (const [key, value] of Object.entries(before)) expect(after[key]).toEqual(value);
    expect(await UserRoles.getRolesForUser("public", f.rowndId)).toMatchObject({ status: "OK", roles: [role] });
    expect(await getDisconnectedSignInMethods(f.internalId)).toMatchObject([{ providerId: "google", completed: true }]);
    expect(await Session.getAllSessionHandlesForUser(f.internalId, true)).toEqual([]);
    for (const [index, old] of [f.ssoSession, signedIn.session, otherSession].entries()) {
      expect(await Session.getSessionInformation(old.getHandle()) === undefined, `session ${index} was revoked`).toBe(true);
      await expect(Session.getSessionWithoutRequestResponse(old.getAccessToken(), undefined, { checkDatabase: true })).rejects.toBeDefined();
    }
    await expect(Session.refreshSessionWithoutRequestResponse(f.ssoSession.getAllSessionTokensDangerously().refreshToken!, true)).rejects.toBeDefined();
    await expect(Session.getSessionWithoutRequestResponse(f.ssoSession.getAccessToken(), undefined, { checkDatabase: false })).resolves.toBeDefined();
    const retained = await emailSignIn(f.email);
    expect(retained.session.getUserId()).toBe(f.rowndId);
    expect(retained.session.getRecipeUserId().getAsString()).toBe(f.passwordless.recipeUserId.getAsString());
    const profile = await (await request(`${origin}/plugin/rownd/user`, {
      headers: { authorization: `Bearer ${retained.token}`, "st-auth-mode": "header" },
    })).json();
    expect(profile).toMatchObject({ status: "OK", data: { user_id: f.rowndId, email: f.email } });
    const oldSignIn = await ThirdPartyRecipe.getInstanceOrThrowError().recipeInterfaceImpl.signInUp({
      thirdPartyId: "google", thirdPartyUserId: f.subject, email: f.oldEmail, isVerified: false,
      tenantId: "public", session: undefined, shouldTryLinkingWithSessionUser: undefined,
      oAuthTokens: {}, rawUserInfoFromProvider: {}, userContext: getUserContext({}),
    });
    expect(oldSignIn).toEqual({ status: "SIGN_IN_UP_NOT_ALLOWED", reason: "SIGN_IN_METHOD_DISCONNECTED" });
    expect(await SuperTokens.listUsersByAccountInfo("public", { thirdParty: { id: "google", userId: f.subject } }, false)).toEqual([]);
    expect((await SuperTokens.getUser(f.internalId))?.loginMethods).toHaveLength(1);
  });

  it("mirrors new policy and republishes an internal-only checkpoint for canonical enforcement", async () => {
    const config = getPluginConfig()!;
    const previous = { metadataMode: config.metadataMode, connectedSignInMethods: config.connectedSignInMethods };
    Object.assign(config, { metadataMode: "dual-write" });
    try {
      const f = await fixture();
      const signedIn = await emailSignIn(f.email);
      const headers = { authorization: `Bearer ${signedIn.token}`, "st-auth-mode": "header", "content-type": "application/json" };
      const listed = await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers })).json();
      const method = listed.methods.find((entry: { kind: string }) => entry.kind === "sso");
      expect(await (await request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers,
        body: JSON.stringify({ method_id: method.id, expected_user_id: f.rowndId, expected_tenant_id: "public" }) })).json())
        .toEqual({ status: "OK", signed_out: true });

      const policyOn = async (id: string) => Object.fromEntries(
        Object.entries((await UserMetadata.getUserMetadata(id)).metadata).filter(([key]) => isDisconnectedSignInMethodMetadataKey(key)),
      );
      const before = await policyOn(f.internalId);
      expect(Object.keys(before)).toHaveLength(2); // intent and completion
      expect(await policyOn(f.rowndId)).toEqual(before);
      // Simulate a mapped owner disconnected on an earlier test build.
      const clearPublishedPolicy = () =>
        UserMetadata.updateUserMetadata(f.rowndId, Object.fromEntries(Object.keys(before).map((key) => [key, null])));
      await clearPublishedPolicy();
      expect(await policyOn(f.rowndId)).toEqual({});
      const publish = { userId: f.internalId };
      const preview = await publishSignInMethodPolicy({ ...publish, dryRun: true });
      expect(preview.userId).toBe(f.rowndId);
      expect(preview.keys.sort()).toEqual(Object.keys(before).sort());
      expect(await policyOn(f.rowndId)).toEqual({});
      await publishSignInMethodPolicy({ ...publish, dryRun: false });
      expect(await policyOn(f.rowndId)).toEqual(before);
      expect(await publishSignInMethodPolicy({ ...publish, dryRun: true })).toEqual({ userId: f.rowndId, keys: [] });
      await clearPublishedPolicy();
      await expect(republishAfterMigration({ userId: f.rowndId, userContext: {}, config })).resolves
        .toMatchObject({ status: "PUBLISHED" });
      expect((await UserMetadata.getUserMetadata(f.rowndId)).metadata).toMatchObject({
        customer_value: "preserved", rownd_email_recipe_user_ids: { public: f.passwordless.recipeUserId.getAsString() },
      });
      expect(await policyOn(f.internalId)).toEqual(before);
      expect(await policyOn(f.rowndId)).toEqual(before);
      const identity = { tenantId: "public", providerId: "google", providerUserId: f.subject };
      await expect(assertSignInIdentityNotIndexed(identity)).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED", ownerId: f.internalId });

      config.connectedSignInMethods = { enabled: false };
      for (const metadataMode of ["dual-write", "canonical"] as const) {
        config.metadataMode = metadataMode;
        const writes = vi.spyOn(UserMetadata, "updateUserMetadata");
        try {
          await expect(Session.createNewSessionWithoutRequestResponse("public", SuperTokens.convertToRecipeUserId(f.rowndId)))
            .rejects.toMatchObject({ type: Session.Error.UNAUTHORISED, message: "SIGN_IN_METHOD_DISCONNECTED" });
          const oldSignIn = await ThirdPartyRecipe.getInstanceOrThrowError().recipeInterfaceImpl.signInUp({
            thirdPartyId: identity.providerId, thirdPartyUserId: identity.providerUserId, email: f.oldEmail, isVerified: false,
            tenantId: identity.tenantId, session: undefined, shouldTryLinkingWithSessionUser: undefined,
            oAuthTokens: {}, rawUserInfoFromProvider: {}, userContext: getUserContext({}),
          });
          expect(oldSignIn).toEqual({ status: "SIGN_IN_UP_NOT_ALLOWED", reason: "SIGN_IN_METHOD_DISCONNECTED" });
          expect(await SuperTokens.listUsersByAccountInfo("public", { thirdParty: { id: "google", userId: f.subject } }, false)).toEqual([]);
          const retained = await emailSignIn(f.email);
          const refreshed = await Session.refreshSessionWithoutRequestResponse(retained.response.headers.get("st-refresh-token")!, true);
          expect(refreshed.getUserId()).toBe(f.rowndId);
          expect(writes).not.toHaveBeenCalled();
        } finally {
          writes.mockRestore();
        }
      }
    } finally {
      Object.assign(config, previous);
    }
  });

  it("refreshes with a single Core call, even while every metadata read fails", async () => {
    const f = await fixture();
    const transport = await import("supertokens-node/lib/build/querier");
    const doFetch = transport.doFetch;
    const calls: string[] = [];
    const network = vi.spyOn(transport, "doFetch").mockImplementation(async (url, options) => {
      const { pathname } = new URL(String(url));
      calls.push(pathname);
      if (pathname.endsWith("/user/metadata")) throw new Error("Injected metadata outage");
      return doFetch(url, options);
    });
    try {
      const response = await request(`${origin}/session/refresh`, { method: "POST", headers: { rid: "session", "st-auth-mode": "header",
        authorization: `Bearer ${f.ssoSession.getAllSessionTokensDangerously().refreshToken}` } });
      expect(response.status).toBe(200);
      expect(response.headers.get("st-refresh-token")).toBeTruthy();
      expect(calls).toEqual([expect.stringMatching(/\/recipe\/session\/refresh$/)]);
    } finally {
      network.mockRestore();
    }
  });

  /** Pauses the first Core request that matches, until released. */
  async function holdCoreRequest(matches: (path: string, method: string | undefined, body: string) => boolean) {
    const transport = await import("supertokens-node/lib/build/querier");
    const doFetch = transport.doFetch;
    let reach!: () => void;
    let release!: () => void;
    const reached = new Promise<void>((resolve) => { reach = resolve; });
    const released = new Promise<void>((resolve) => { release = resolve; });
    let held = false;
    const network = vi.spyOn(transport, "doFetch").mockImplementation(async (url, options) => {
      if (!held && matches(new URL(String(url)).pathname, options?.method, String(options?.body ?? ""))) {
        held = true;
        reach();
        await released;
      }
      return doFetch(url, options);
    });
    return { reached, release, restore: () => { release(); network.mockRestore(); } };
  }

  const createsSession = (path: string, method?: string) => method === "POST" && path.endsWith("/recipe/session");
  const liveSessions = async (f: { rowndId: string; internalId: string }, recipeId: string) =>
    (await Promise.all([f.rowndId, f.internalId, recipeId].map((id) => Session.getAllSessionHandlesForUser(id, true)))).flat();

  /** An account whose Google method is linked to an email account instead of being its primary ID. */
  async function linkedFixture() {
    const subject = randomUUID();
    const oldEmail = `${randomUUID()}@old.example.com`;
    const email = `${randomUUID()}@new.example.com`;
    const passwordless = await Passwordless.signInUp({ tenantId: "public", email });
    const internalId = passwordless.recipeUserId.getAsString();
    const provider = await ThirdParty.manuallyCreateOrUpdateUser("public", "google", subject, oldEmail, true);
    if (provider.status !== "OK") throw new Error("Provider seed failed");
    expect(await AccountLinking.createPrimaryUser(passwordless.recipeUserId)).toMatchObject({ status: "OK" });
    expect(await AccountLinking.linkAccounts(provider.recipeUserId, internalId)).toMatchObject({ status: "OK" });
    await UserMetadata.updateUserMetadata(internalId, { rownd_email_recipe_user_ids: { public: internalId } });
    return { rowndId: internalId, internalId, subject, oldEmail, email, googleRecipe: provider.recipeUserId };
  }
  const primaryFixture = async () => {
    const f = await fixture();
    return { ...f, googleRecipe: SuperTokens.convertToRecipeUserId(f.rowndId) };
  };

  describe.each([["primary", primaryFixture], ["linked", linkedFixture]] as const)("racing a disconnect of the %s Google method", (_name, seed) => {
    const issue: Array<[string, (f: Awaited<ReturnType<typeof seed>>, res: CollectingResponse) => Promise<unknown>]> = [
      ["createNewSession", (f, res) => Session.createNewSession(new PreParsedRequest({ url: `${origin}/custom`, method: "post",
        headers: new Headers({ "st-auth-mode": "header" }), cookies: {}, query: {}, getJSONBody: async () => ({}), getFormBody: async () => ({}) }),
      res, "public", f.googleRecipe)],
      ["createNewSessionWithoutRequestResponse", (f) => Session.createNewSessionWithoutRequestResponse("public", f.googleRecipe)],
    ];

    it.each(issue)("revokes a session Core creates after the final revocation (%s)", async (_api, create) => {
      const f = await seed();
      const res = new CollectingResponse();
      const creation = await holdCoreRequest(createsSession);
      try {
        const pending = create(f, res).then(() => "issued", (error: unknown) => error);
        await creation.reached;
        await disconnect(f);
        creation.release();
        expect(await pending).toMatchObject({ type: Session.Error.UNAUTHORISED, message: "SIGN_IN_METHOD_DISCONNECTED" });
        expect([...res.headers.keys()].filter((name) => /st-|front-token|cookie/.test(name))).toEqual([]);
        expect(await liveSessions(f, f.googleRecipe.getAsString())).toEqual([]);
      } finally {
        creation.restore();
      }
    });

    it("revokes a session Core creates between the intent and the first revocation", async () => {
      const f = await seed();
      const creation = await holdCoreRequest(createsSession);
      const pending = Session.createNewSessionWithoutRequestResponse("public", f.googleRecipe).then(() => "issued", (error: unknown) => error);
      await creation.reached;
      const revocation = await holdCoreRequest((path) => path.endsWith("/recipe/session/remove"));
      try {
        const disconnecting = disconnect(f);
        await revocation.reached;
        creation.release();
        expect(await pending).toMatchObject({ message: "SIGN_IN_METHOD_DISCONNECTED" });
        revocation.release();
        await disconnecting;
        expect(await liveSessions(f, f.googleRecipe.getAsString())).toEqual([]);
      } finally {
        revocation.restore();
        creation.restore();
      }
    });

    it("lets the disconnect revoke a session whose recheck ran before the index entry", async () => {
      const f = await seed();
      const creation = await holdCoreRequest(createsSession);
      const pending = Session.createNewSessionWithoutRequestResponse("public", f.googleRecipe);
      await creation.reached;
      const indexWrite = await holdCoreRequest((path, method, body) => method === "PUT" && path.endsWith("/user/metadata") && body.includes("rownd_dsi:"));
      try {
        const disconnecting = disconnect(f);
        await indexWrite.reached;
        creation.release();
        const session = await pending;
        expect(await Session.getSessionInformation(session.getHandle())).toBeDefined();
        indexWrite.release();
        await disconnecting;
        expect(await Session.getSessionInformation(session.getHandle())).toBeUndefined();
        await expect(Session.refreshSessionWithoutRequestResponse(session.getAllSessionTokensDangerously().refreshToken!, true))
          .rejects.toMatchObject({ type: Session.Error.UNAUTHORISED });
      } finally {
        indexWrite.restore();
        creation.restore();
      }
    });

    it("withholds the tokens of a Google sign-in that races the whole disconnect", async () => {
      const f = await seed();
      const creation = await holdCoreRequest(createsSession);
      try {
        const pending = googleSignIn(f);
        await creation.reached;
        await disconnect(f);
        creation.release();
        const response = await pending;
        expect(await response.json()).toMatchObject({ status: "SIGN_IN_UP_NOT_ALLOWED" });
        expect(response.headers.get("st-access-token")).toBeNull();
        expect(await liveSessions(f, f.googleRecipe.getAsString())).toEqual([]);
      } finally {
        creation.restore();
      }
    });
  });

  it.each([true, false])("withholds a /migrate session that races the whole disconnect (Rownd secret configured=%s)", async (configured) => {
    const f = await fixture();
    const config = getPluginConfig()!;
    const previousSecret = config.rowndAppSecret;
    config.rowndAppSecret = configured ? "test-migration-secret" : undefined;
    const { metadata } = await UserMetadata.getUserMetadata(f.internalId);
    setRowndClient({ fetchUserInfo: async () => metadata.original_rownd_user, validateToken: async () => ({ user_id: f.rowndId }) });
    setRowndTokenValidator(async () => ({ user_id: f.rowndId }));
    const creation = await holdCoreRequest(createsSession);
    try {
      const pending = request(`${origin}/plugin/rownd/migrate`, { method: "POST",
        headers: { authorization: "Bearer test-rownd-token", "st-auth-mode": "header" } });
      await Promise.race([creation.reached, pending.then(async (early) => { throw new Error(`No session requested: ${await early.text()}`); })]);
      await disconnect(f);
      creation.release();
      const response = await pending;
      expect(response.status).toBe(400);
      expect(response.headers.get("st-access-token")).toBeNull();
      expect(await liveSessions(f, f.rowndId)).toEqual([]);
    } finally {
      creation.restore();
      config.rowndAppSecret = previousSecret;
      setRowndClient(undefined);
    }
  });

  it("leaves a completed disconnect intact when an overlapping request for the same method fails", async () => {
    const f = await fixture();
    const { token } = await emailSignIn(f.email);
    const headers = { authorization: `Bearer ${token}`, "st-auth-mode": "header", "content-type": "application/json" };
    const method = (await listFor(token)).methods.find((entry: { kind: string }) => entry.kind === "sso");
    let reached!: () => void;
    let release!: () => void;
    const removing = new Promise<void>((resolve) => { reached = resolve; });
    const released = new Promise<void>((resolve) => { release = resolve; });
    const removal = vi.spyOn(SuperTokens, "deleteUser").mockImplementationOnce(async () => {
      reached();
      await released;
      throw new Error("Injected removal failure");
    });
    try {
      const first = request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers,
        body: JSON.stringify({ method_id: method.id, expected_user_id: f.rowndId, expected_tenant_id: "public" }) });
      await removing;
      const reconnect = await disconnect(f);
      release();
      expect((await first).status).toBe(409);
      expect(await getDisconnectedSignInMethods(f.rowndId)).toMatchObject([{ completed: true }]);
      const retained = await emailSignIn(f.email);
      expect(await (await googleSignIn(f, retained.token, { reconnect, fdi: "3.1" })).json()).toMatchObject({ status: "OK", user: { id: f.rowndId } });
    } finally {
      release();
      removal.mockRestore();
    }
  });

  const failures: Array<[string, string, () => { mockRestore: () => void }]> = [
    ["an ambiguous intent write", "intent", () => {
      const update = UserMetadata.updateUserMetadata.bind(UserMetadata);
      let failed = false;
      return vi.spyOn(UserMetadata, "updateUserMetadata").mockImplementation(async (id, patch, context) => {
        const result = await update(id, patch, context);
        if (!failed && Object.keys(patch).some(isDisconnectedSignInMethodMetadataKey)) {
          failed = true;
          throw new Error("Injected lost response");
        }
        return result;
      });
    }],
    ["the index write", "intent", () => {
      const update = UserMetadata.updateUserMetadata.bind(UserMetadata);
      return vi.spyOn(UserMetadata, "updateUserMetadata").mockImplementation(async (id, patch, context) => {
        if (id.startsWith("rownd_dsi:")) throw new Error("Injected index failure");
        return update(id, patch, context);
      });
    }],
    ["the first revocation", "revoke_before_removal", () =>
      vi.spyOn(Session, "revokeAllSessionsForUser").mockRejectedValueOnce(new Error("Injected revocation failure"))],
    ["recipe removal", "delete_recipe", () => vi.spyOn(SuperTokens, "deleteUser").mockRejectedValue(new Error("Injected removal failure"))],
    ["the later revocation", "revoke_after_removal", () => {
      const revoke = Session.revokeAllSessionsForUser.bind(Session);
      let removed = false;
      let failed = false;
      const remove = SuperTokens.deleteUser.bind(SuperTokens);
      const removal = vi.spyOn(SuperTokens, "deleteUser").mockImplementation(async (...args) => {
        const result = await remove(...args);
        removed = true;
        return result;
      });
      const revocation = vi.spyOn(Session, "revokeAllSessionsForUser").mockImplementation(async (...args) => {
        if (removed && !failed) {
          failed = true;
          throw new Error("Injected later revocation failure");
        }
        return revoke(...args);
      });
      return { mockRestore: () => { removal.mockRestore(); revocation.mockRestore(); } };
    }],
    ["completion", "complete", () => {
      const update = UserMetadata.updateUserMetadata.bind(UserMetadata);
      return vi.spyOn(UserMetadata, "updateUserMetadata").mockImplementation(async (id, patch, context) => {
        if (Object.keys(patch).some((key) => key.includes("_completion_"))) throw new Error("Injected completion failure");
        return update(id, patch, context);
      });
    }],
  ];
  it.each(failures)("ends every session when a disconnect fails at %s, and can be retried", async (_name, step, inject) => {
    const f = await fixture();
    const { token, session } = await emailSignIn(f.email);
    const headers = { authorization: `Bearer ${token}`, "st-auth-mode": "header", "content-type": "application/json" };
    const method = (await listFor(token)).methods.find((entry: { kind: string }) => entry.kind === "sso");
    const events: string[] = [];
    const log = vi.spyOn(console, "error").mockImplementation((line) => { events.push(String(line)); });
    const failure = inject();
    try {
      const response = await request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers,
        body: JSON.stringify({ method_id: method.id, expected_user_id: f.rowndId, expected_tenant_id: "public" }) });
      expect(response.status).toBe(409);
      expect(await response.json()).toMatchObject({ status: "ERROR", error_code: "SIGN_IN_METHOD_OPERATION_INCOMPLETE" });
      expect(events.map((line) => JSON.parse(line))).toContainEqual(expect.objectContaining({ event: "rownd_disconnect_step_failed", step }));
    } finally {
      failure.mockRestore();
      log.mockRestore();
    }
    await expect(Session.refreshSessionWithoutRequestResponse(f.ssoSession.getAllSessionTokensDangerously().refreshToken!, true))
      .rejects.toMatchObject({ type: Session.Error.UNAUTHORISED });
    expect(await Session.getSessionInformation(session.getHandle())).toBeUndefined();
    expect(await (await googleSignIn(f)).json()).toEqual(disconnectedReason);
    const pending = await inspectSignInMethodPolicy({ userId: f.rowndId });
    expect(pending.rows.flatMap((row) => row.intents)).not.toHaveLength(0);
    expect(pending.rows.flatMap((row) => row.intents).some((intent) => intent.completed)).toBe(false);

    await disconnect(f);
    expect((await getDisconnectedSignInMethods(f.rowndId))[0]).toMatchObject({ completed: true });
  });

  it("signs in with the retained email when the request still carries a revoked SSO access token", async () => {
    const f = await fixture();
    const staleToken = f.ssoSession.getAccessToken();
    const signedIn = await emailSignIn(f.email);
    const headers = { authorization: `Bearer ${signedIn.token}`, "st-auth-mode": "header", "content-type": "application/json" };
    const listed = await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers })).json() as any;
    const method = listed.methods.find((entry: any) => entry.kind === "sso");
    expect(await (await request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers,
      body: JSON.stringify({ method_id: method.id, expected_user_id: f.rowndId, expected_tenant_id: "public" }) })).json())
      .toEqual({ status: "OK", signed_out: true });
    await expect(Session.getSessionWithoutRequestResponse(staleToken)).resolves.toBeDefined();

    const retained = await emailSignIn(f.email, staleToken);
    expect(retained.response.headers.get("st-access-token")).toBeTruthy();
    expect(retained.session.getUserId()).toBe(f.rowndId);
    expect(retained.session.getRecipeUserId().getAsString()).toBe(f.passwordless.recipeUserId.getAsString());
    const fromRevokedEmailSession = await emailSignIn(f.email, signedIn.token);
    expect(fromRevokedEmailSession.session.getHandle()).not.toBe(signedIn.session.getHandle());
    expect(fromRevokedEmailSession.session.getUserId()).toBe(f.rowndId);
  });

  it("does not mint disconnect proof when email consumption reuses an SSO-bound session", async () => {
    const f = await fixture();
    const consumed = await emailSignIn(f.email, f.ssoSession.getAccessToken());
    expect(consumed.session.getRecipeUserId().getAsString()).toBe(f.rowndId);
    const headers = { authorization: `Bearer ${consumed.token}`, "st-auth-mode": "header", "content-type": "application/json" };
    const listed = await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers })).json() as any;
    expect(listed).not.toHaveProperty("reauthentication_valid_until");
    expect(listed).not.toHaveProperty("reauthentication_valid_for_ms");
    expect(listed.methods.find((entry: any) => entry.kind === "sso")).toMatchObject({
      can_disconnect: false, disconnect_block_reason: "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED",
    });
    const response = await request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers,
      body: JSON.stringify({ method_id: listed.methods.find((entry: any) => entry.kind === "sso").id,
        expected_user_id: f.rowndId, expected_tenant_id: "public" }) });
    expect(await response.json()).toMatchObject({ status: "ERROR", code: 403, error_code: "SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED" });
    expect(await getDisconnectedSignInMethods(f.internalId)).toEqual([]);
  });

  it("offers deleted-recipe cleanup after reauthentication, then completes it without clearing suppression", async () => {
    const f = await fixture();
    const signedIn = await emailSignIn(f.email);
    const headers = { authorization: `Bearer ${signedIn.token}`, "st-auth-mode": "header", "content-type": "application/json" };
    const listed = await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers })).json() as any;
    const method = listed.methods.find((entry: any) => entry.kind === "sso");
    const body = JSON.stringify({ method_id: method.id, expected_user_id: f.rowndId, expected_tenant_id: "public" });
    const revoke = Session.revokeAllSessionsForUser.bind(Session);
    let calls = 0;
    const failure = vi.spyOn(Session, "revokeAllSessionsForUser").mockImplementation(async (...args) => {
      if (args[0] === f.internalId && ++calls === 2) throw new Error("Injected final revocation interruption");
      return revoke(...args);
    });
    try {
      const response = await request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers, body });
      expect(await response.json()).toMatchObject({ status: "ERROR", code: 409, error_code: "SIGN_IN_METHOD_OPERATION_INCOMPLETE" });
    } finally {
      failure.mockRestore();
    }
    expect((await SuperTokens.getUser(f.internalId))?.loginMethods).toHaveLength(1);
    expect((await getDisconnectedSignInMethods(f.internalId))[0]?.completed).not.toBe(true);
    const reauthenticated = await emailSignIn(f.email);
    const retryHeaders = { ...headers, authorization: `Bearer ${reauthenticated.token}` };
    const reopened = await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers: retryHeaders })).json() as any;
    expect(reopened.methods.find((entry: any) => entry.id === method.id)).toMatchObject({
      kind: "sso", provider: "google", can_disconnect: true, pending_disconnect: true,
    });
    const retried = await request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers: retryHeaders, body });
    expect(await retried.json()).toEqual({ status: "OK", signed_out: true });
    expect(await getDisconnectedSignInMethods(f.internalId)).toMatchObject([{ providerId: "google", completed: true }]);
    const retained = await emailSignIn(f.email);
    const retainedHeaders = { ...headers, authorization: `Bearer ${retained.token}` };
    const completed = await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers: retainedHeaders })).json() as any;
    expect(completed.methods.some((entry: any) => entry.id === method.id)).toBe(false);
    const repeated = await request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers: retainedHeaders, body });
    expect(await repeated.json()).toMatchObject({ status: "ERROR", code: 409, error_code: "SIGN_IN_METHOD_ALREADY_DISCONNECTED" });
    expect(await Session.getSessionInformation(retained.session.getHandle())).toBeDefined();
    const blocked = await ThirdPartyRecipe.getInstanceOrThrowError().recipeInterfaceImpl.signInUp({
      thirdPartyId: "google", thirdPartyUserId: f.subject, email: f.oldEmail, isVerified: false,
      tenantId: "public", session: retained.session, shouldTryLinkingWithSessionUser: true,
      oAuthTokens: {}, rawUserInfoFromProvider: {}, userContext: getUserContext({}),
    });
    expect(blocked).toMatchObject({ status: "SIGN_IN_UP_NOT_ALLOWED" });
    expect((await SuperTokens.getUser(f.internalId))?.loginMethods).toHaveLength(1);
  });

  it("keeps durable enforcement after management is switched off", async () => {
    const f = await fixture();
    const signedIn = await emailSignIn(f.email);
    const headers = { authorization: `Bearer ${signedIn.token}`, "st-auth-mode": "header", "content-type": "application/json" };
    const listed = await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers })).json() as any;
    const disconnected = await request(`${origin}/plugin/rownd/user/sign-in-methods/disconnect`, { method: "POST", headers,
      body: JSON.stringify({ method_id: listed.methods.find((entry: any) => entry.kind === "sso").id,
        expected_user_id: f.rowndId, expected_tenant_id: "public" }) });
    expect(await disconnected.json()).toEqual({ status: "OK", signed_out: true });
    const config = getPluginConfig()!;
    config.connectedSignInMethods = { enabled: false };
    try {
      const appConfig = await (await request(`${origin}/plugin/rownd/app-config`)).json() as any;
      expect(appConfig).not.toHaveProperty("plugin_capabilities");
      const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
      const error = vi.spyOn(console, "error").mockImplementation(() => {});
      try {
        for (const id of [f.rowndId, f.internalId]) {
          await expect(Session.createNewSessionWithoutRequestResponse("public", SuperTokens.convertToRecipeUserId(id)))
            .rejects.toMatchObject({ type: Session.Error.UNAUTHORISED, message: "SIGN_IN_METHOD_DISCONNECTED" });
        }
        expect(warn.mock.calls.filter(([message]) => String(message).includes('"code":"SIGN_IN_METHOD_DISCONNECTED"'))).toHaveLength(2);
        expect(error).not.toHaveBeenCalled();
      } finally {
        warn.mockRestore();
        error.mockRestore();
      }
      const suppressed = await ThirdPartyRecipe.getInstanceOrThrowError().recipeInterfaceImpl.signInUp({
        thirdPartyId: "google", thirdPartyUserId: f.subject, email: f.oldEmail, isVerified: false,
        tenantId: "public", session: undefined, shouldTryLinkingWithSessionUser: undefined,
        oAuthTokens: {}, rawUserInfoFromProvider: {}, userContext: getUserContext({}),
      });
      expect(suppressed).toEqual({ status: "SIGN_IN_UP_NOT_ALLOWED", reason: "SIGN_IN_METHOD_DISCONNECTED" });
      const retained = await emailSignIn(f.email);
      const response = await request(`${origin}/plugin/rownd/user/sign-in-methods`, {
        headers: { authorization: `Bearer ${retained.token}`, "st-auth-mode": "header" },
      });
      expect(response.status).toBe(404);
      expect(await getDisconnectedSignInMethods(f.internalId)).toHaveLength(1);
    } finally {
      config.connectedSignInMethods = { enabled: true };
    }
  });

  it.each([false, true])("bounds the WHOLE returning one-method SSO flow with real policy checks (management enabled=%s)", async (enabled) => {
    const subject = randomUUID();
    const email = `${randomUUID()}@budget.example.com`;
    const seed = await ThirdParty.manuallyCreateOrUpdateUser("public", "budget-sso", subject, email, true);
    if (seed.status !== "OK") throw new Error("Returning SSO seed failed");
    expect(await AccountLinking.createPrimaryUser(seed.recipeUserId)).toMatchObject({ status: "OK" });
    const input = { method: "POST", headers: { rid: "thirdparty", "content-type": "application/json", "fdi-version": "1.18", "st-auth-mode": "header" },
      body: JSON.stringify({ thirdPartyId: "budget-sso", oAuthTokens: { subject, email } }) };
    expect(await (await request(`${origin}/signinup`, input)).json()).toMatchObject({ status: "OK" });
    const config = getPluginConfig()!;
    const previous = config.connectedSignInMethods;
    config.connectedSignInMethods = { enabled };
    // Only the external OAuth response is simulated above. Core, SDK auth,
    // account linking, session creation, claims and policy scans all run normally.
    const reads = [vi.spyOn(SuperTokens, "getUser"), vi.spyOn(SuperTokens, "getUserIdMapping"),
      vi.spyOn(SuperTokens, "listUsersByAccountInfo"), vi.spyOn(UserMetadata, "getUserMetadata"),
      vi.spyOn(Session, "getSessionInformation"), vi.spyOn(Session, "getAllSessionHandlesForUser"),
      vi.spyOn(EmailVerification, "isEmailVerified"), vi.spyOn(Multitenancy, "getTenant")];
    const coreGets: string[] = [];
    recordedCoreGets = coreGets;
    try {
      const response = await request(`${origin}/signinup`, input);
      expect(await response.json()).toMatchObject({ status: "OK", user: { id: seed.user.id } });
      expect(response.headers.get("st-access-token")).toBeTruthy();
      const sdkReads = reads.reduce((sum, spy) => sum + spy.mock.calls.length, 0);
      console.info("Whole returning SSO read budget", { enabled, sdkReads, coreGetAttempts: coreGets.length });
      expect(sdkReads, "Whole returning SSO SDK reads").toBeLessThanOrEqual(64);
      expect(coreGets.length, "Whole returning SSO observed Core GET attempts").toBeGreaterThan(0);
      expect(coreGets.length, "Whole returning SSO Core GET attempts").toBeLessThanOrEqual(32);
    } finally {
      for (const spy of reads) spy.mockRestore();
      recordedCoreGets = undefined;
      config.connectedSignInMethods = previous;
    }
  });
});
