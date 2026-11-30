import { randomUUID } from "node:crypto";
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
import { assertSignInIdentityNotIndexed, getDisconnectedSignInMethods, inspectSignInMethodPolicy,
  isDisconnectedSignInMethodMetadataKey, publishSignInMethodPolicy, repairSignInMethodPolicy } from "./disconnected-sign-in-identities";
import { republishAfterMigration } from "./canonical-republish";
import { setRowndTokenValidator } from "./rownd-repository";
import { configureConnectedSignInMethodsTestLicense, startConnectedSignInMethodsCore } from "./connected-sign-in-methods-core.test-fixture";

describe("connected sign-in methods against Core", { timeout: 30000 }, () => {
  let coreFixture: Awaited<ReturnType<typeof startConnectedSignInMethodsCore>> | undefined;
  let recordedCoreGets: string[] | undefined;
  const sms = new Map<string, string>();
  const origin = "http://localhost:3001/auth";

  beforeAll(async () => {
    coreFixture = await startConnectedSignInMethodsCore();
    const { connectionURI } = coreFixture;
    await configureConnectedSignInMethodsTestLicense(connectionURI);
    SuperTokens.init({
      framework: "custom",
      supertokens: { connectionURI, networkInterceptor: (request) => {
        // The SDK interceptor sees real outbound attempts, after its request-local cache check.
        if (request.method === "get") recordedCoreGets?.push(request.url);
        return request;
      } },
      appInfo: { appName: "Connected methods", apiDomain: "http://localhost:3001", websiteDomain: "http://localhost:3000" },
      recipeList: [AccountLinking.init({ shouldDoAutomaticAccountLinking: async () => ({ shouldAutomaticallyLink: false }) }),
        Session.init(), UserMetadata.init(), UserRoles.init(), EmailVerification.init({ mode: "OPTIONAL" }),
        Passwordless.init({ contactMethod: "EMAIL_OR_PHONE", flowType: "USER_INPUT_CODE_AND_MAGIC_LINK",
          smsDelivery: { service: { sendSms: async (input) => {
            if (input.userInputCode) sms.set(input.phoneNumber, input.userInputCode);
          } } } }), ThirdParty.init({ signInAndUpFeature: { providers: ["google", "budget-sso"].map((thirdPartyId) => ({
          config: { thirdPartyId, thirdPartyImplementation: "custom", authorizationEndpoint: "https://provider.invalid/authorize",
            tokenEndpoint: "https://provider.invalid/token", userInfoEndpoint: "https://provider.invalid/user",
            clients: [{ clientId: "test", clientSecret: "test" }] },
          override: (original) => {
            if (original.type !== "oauth2") throw new Error("Expected the OAuth2 test provider");
            return { ...original, getUserInfo: async ({ oAuthTokens }: Parameters<typeof original.getUserInfo>[0]) => ({
              thirdPartyUserId: oAuthTokens.subject!, email: { id: oAuthTokens.email!, isVerified: true }, rawUserInfoFromProvider: {},
            }) };
          },
        })) } })],
      experimental: { plugins: [init({ rowndAppId: "connected-methods-test", connectedSignInMethods: { enabled: true },
        schema: { phone_number: { display_name: "Phone number", type: "string", user_visible: true } },
        appConfig: { signInMethods: [{ method: "email" }, { method: "google" }, { method: "phone" }] } })] },
    });
  }, 120000);

  afterAll(async () => {
    await coreFixture?.stop();
  });

  async function request(url: string, options: RequestInit = {}) {
    const parsed = new URL(url);
    const req = new PreParsedRequest({
      url, method: options.method === "POST" ? "post" : options.method === "PUT" ? "put" : options.method === "DELETE" ? "delete" : "get",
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

  async function fixture() {
    const rowndId = `rownd-${randomUUID()}`;
    const subject = randomUUID();
    const oldEmail = `${randomUUID()}@old.example.com`;
    const email = `${randomUUID()}@new.example.com`;
    const provider = await ThirdParty.manuallyCreateOrUpdateUser("public", "google", subject, oldEmail, false);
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
  }

  async function googleSignIn(f: Awaited<ReturnType<typeof fixture>>, accessToken?: string) {
    return request(`${origin}/signinup`, { method: "POST",
      headers: { rid: "thirdparty", "content-type": "application/json", "fdi-version": "1.18", "st-auth-mode": "header",
        ...(accessToken ? { authorization: `Bearer ${accessToken}` } : {}) },
      body: JSON.stringify({ thirdPartyId: "google", oAuthTokens: { subject: f.subject, email: f.oldEmail },
        ...(accessToken ? { shouldTryLinkingWithSessionUser: true } : {}) }),
    });
  }

  async function phoneEnrollment(action: "start" | "verify", token: string | undefined, body: Record<string, unknown>) {
    return request(`${origin}/plugin/rownd/user/sign-in-methods/phone/${action}`, {
      method: "POST", body: JSON.stringify(body),
      headers: { "st-auth-mode": "header", "content-type": "application/json", ...(token ? { authorization: `Bearer ${token}` } : {}) },
    });
  }

  it("adds a verified phone to the same signed-in email account only after SMS proof", async () => {
    const phoneNumber = "+12025550147";
    const email = "add-phone@example.test";
    const signedIn = await emailSignIn(email);
    const owner = signedIn.session.getUserId();
    const headers = { authorization: `Bearer ${signedIn.token}`, "st-auth-mode": "header", "content-type": "application/json" };
    const inventory = async () => await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers })).json() as {
      methods: { kind: string; identifier?: string }[];
    };
    const snapshot = await inventory();
    expect(snapshot).toMatchObject({ user_id: owner, phone_enrollment: { version: 1 } });
    const scope = { expected_user_id: owner, expected_tenant_id: "public" };
    const contactNumber = "+12025550148";
    const profile = await request(`${origin}/plugin/rownd/user`, { method: "PUT", headers,
      body: JSON.stringify({ data: { phone_number: contactNumber } }) });
    expect(await profile.json()).toMatchObject({ status: "OK", data: { phone_number: contactNumber } });
    expect(await inventory()).toMatchObject({ methods: snapshot.methods });

    const started = await phoneEnrollment("start", signedIn.token, { ...scope, phone_number: phoneNumber });
    const challenge = await started.json() as { challenge_id: string };
    expect(challenge).toMatchObject({ status: "OK", challenge_id: expect.any(String) });
    expect(await inventory()).toMatchObject({ methods: snapshot.methods });
    const submitted = { ...scope, challenge_id: challenge.challenge_id, code: sms.get(phoneNumber) };
    expect(submitted.code).toMatch(/^\d+$/);
    const wrongCode = submitted.code!.replace(/^\d/, (first) => first === "0" ? "1" : "0");
    expect(await (await phoneEnrollment("verify", signedIn.token, { ...submitted, code: wrongCode })).json()).toMatchObject({
      status: "ERROR", error_code: "PHONE_ENROLLMENT_INCORRECT_CODE",
    });
    expect(await inventory()).toMatchObject({ methods: snapshot.methods });
    const second = await emailSignIn(email);
    expect(await (await phoneEnrollment("verify", second.token, submitted)).json()).toMatchObject({
      status: "ERROR", error_code: "PHONE_ENROLLMENT_RESTART",
    });
    expect(await inventory()).toMatchObject({ methods: snapshot.methods });

    const finished = await phoneEnrollment("verify", signedIn.token, submitted);
    expect(await finished.json()).toMatchObject({ status: "OK", user_id: owner, tenant_id: "public" });
    expect(finished.headers.get("st-access-token")).toBeNull();
    expect(await inventory()).toMatchObject({ user_id: owner, methods: [
      expect.objectContaining({ kind: "email", identifier: email }),
      expect.objectContaining({ kind: "phone", identifier: phoneNumber, verified: true, can_disconnect: false }),
    ] });
    expect(await inventory()).not.toHaveProperty("phone_enrollment");
    const profileAfter = await (await request(`${origin}/plugin/rownd/user`, { headers })).json();
    expect(profileAfter).toMatchObject({
      data: { phone_number: contactNumber },
    });
    expect(profileAfter).not.toHaveProperty("verified_data.phone_number");

    const signInCode = await Passwordless.createCode({ tenantId: "public", phoneNumber });
    const signIn = await request(`${origin}/signinup/code/consume`, {
      method: "POST",
      headers: { rid: "passwordless", "content-type": "application/json", "fdi-version": "1.18", "st-auth-mode": "header" },
      body: JSON.stringify({ preAuthSessionId: signInCode.preAuthSessionId, deviceId: signInCode.deviceId, userInputCode: signInCode.userInputCode }),
    });
    expect(await signIn.json()).toMatchObject({ status: "OK" });
    const phoneSession = await Session.getSessionWithoutRequestResponse(signIn.headers.get("st-access-token")!, undefined, { checkDatabase: true });
    expect(phoneSession.getUserId()).toBe(owner);
  });

  it("does not send enrollment SMS for a number already belonging to another account", async () => {
    const phoneNumber = "+12025550149";
    const claimed = await Passwordless.signInUp({ tenantId: "public", phoneNumber });
    expect(claimed.status).toBe("OK");
    const { session, token } = await emailSignIn("number-conflict@example.test");
    const owner = session.getUserId();
    expect(await (await phoneEnrollment("start", token, {
      phone_number: phoneNumber, expected_user_id: owner, expected_tenant_id: "public",
    })).json()).toMatchObject({ status: "ERROR", error_code: "PHONE_ENROLLMENT_NUMBER_UNAVAILABLE" });
    expect(sms.has(phoneNumber)).toBe(false);
    expect((await SuperTokens.listUsersByAccountInfo("public", { phoneNumber })).map((user) => user.id)).toEqual([claimed.user.id]);
    expect(await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, {
      headers: { authorization: `Bearer ${token}`, "st-auth-mode": "header" },
    })).json()).toMatchObject({ user_id: owner, methods: [expect.objectContaining({ kind: "email" })] });
  });

  it("rejects phone enrollment without a session or for a different tenant", async () => {
    const phoneNumber = "+12025550150";
    const signedIn = await emailSignIn("phone-enrollment-session@example.test");
    const body = { phone_number: phoneNumber, expected_user_id: signedIn.session.getUserId(), expected_tenant_id: "public" };
    expect((await phoneEnrollment("start", undefined, body)).status).toBe(401);
    expect(await (await phoneEnrollment("start", signedIn.token, { ...body, expected_tenant_id: "another-tenant" })).json())
      .toMatchObject({ status: "ERROR", error_code: "PHONE_ENROLLMENT_RESTART" });
    expect(sms.has(phoneNumber)).toBe(false);
  });

  it("only advertises enrollment when phone sign-in and sign-in method management are enabled", async () => {
    const signedIn = await emailSignIn("phone-enrollment-opt-in@example.test");
    const config = getPluginConfig()!;
    const methods = config.appConfig!.signInMethods;
    const phoneNumber = "+12025550151";
    const body = { phone_number: phoneNumber, expected_user_id: signedIn.session.getUserId(), expected_tenant_id: "public" };
    const headers = { authorization: `Bearer ${signedIn.token}`, "st-auth-mode": "header" };
    try {
      config.appConfig!.signInMethods = [{ method: "email" }];
      expect(await (await request(`${origin}/plugin/rownd/user/sign-in-methods`, { headers })).json())
        .not.toHaveProperty("phone_enrollment");
      expect(await (await phoneEnrollment("start", signedIn.token, body)).json()).toMatchObject({
        status: "ERROR", error_code: "PHONE_ENROLLMENT_UNAVAILABLE",
      });
      config.appConfig!.signInMethods = methods;
      config.connectedSignInMethods = { enabled: false };
      expect((await phoneEnrollment("start", signedIn.token, body)).status).toBe(404);
      expect(sms.has(phoneNumber)).toBe(false);
    } finally {
      config.connectedSignInMethods = { enabled: true };
      config.appConfig!.signInMethods = methods;
    }
  });

  it("retains a mapped email owner and limits the new credential to the initiating tenant", async () => {
    const f = await fixture();
    const tenantId = "phone-enrollment";
    await Multitenancy.createOrUpdateTenant(tenantId, { firstFactors: ["otp-email", "otp-phone"] });
    expect(await Multitenancy.associateUserToTenant(tenantId, f.passwordless.recipeUserId)).toMatchObject({ status: "OK" });
    const tenantSession = await Session.createNewSessionWithoutRequestResponse(tenantId, f.passwordless.recipeUserId);
    const token = tenantSession.getAccessToken();
    const phoneNumber = "+12025550152";
    const scope = { expected_user_id: f.rowndId, expected_tenant_id: tenantId };
    const started = await (await phoneEnrollment("start", token, { ...scope, phone_number: phoneNumber }))
      .json() as { status: string; challenge_id: string };
    expect(started.status).toBe("OK");
    expect(await (await phoneEnrollment("verify", token, { ...scope, challenge_id: started.challenge_id, code: sms.get(phoneNumber) }))
      .json()).toMatchObject({ status: "OK", user_id: f.rowndId, tenant_id: tenantId });
    const user = await SuperTokens.getUser(f.rowndId);
    expect(user?.id).toBe(f.rowndId);
    expect(user?.loginMethods).toHaveLength(3);
    expect(user?.loginMethods.find((method) => method.phoneNumber === phoneNumber)?.tenantIds).toEqual([tenantId]);
    expect(user?.loginMethods.find((method) => method.email === f.email)?.tenantIds).toEqual(expect.arrayContaining(["public", tenantId]));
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
