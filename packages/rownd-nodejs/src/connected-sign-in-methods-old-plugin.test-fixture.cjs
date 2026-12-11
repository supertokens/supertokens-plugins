const assert = require("node:assert/strict");
const SuperTokens = require("supertokens-node");
const AccountLinking = require("supertokens-node/recipe/accountlinking");
const Passwordless = require("supertokens-node/recipe/passwordless");
const ThirdParty = require("supertokens-node/recipe/thirdparty");
const Session = require("supertokens-node/recipe/session");
const UserMetadata = require("supertokens-node/recipe/usermetadata");
const { CollectingResponse, PreParsedRequest, middleware } = require("supertokens-node/framework/custom");
const oldPlugin = require(process.env.ROWND_NODE_PRE_RECONNECT_PACKAGE);

async function main() {
  const { connectionURI, token, body, blockedRecipeId, expectedUserId } = JSON.parse(process.env.ROWND_NODE_PRE_RECONNECT_FIXTURE);
  SuperTokens.init({
    framework: "custom",
    supertokens: { connectionURI },
    appInfo: { appName: "Connected methods", apiDomain: "http://localhost:3001", websiteDomain: "http://localhost:3000" },
    recipeList: [
      Session.init(), UserMetadata.init(), AccountLinking.init(),
      Passwordless.init({ contactMethod: "EMAIL", flowType: "MAGIC_LINK" }),
      ThirdParty.init({ signInAndUpFeature: { providers: [{
        config: { thirdPartyId: "google", thirdPartyImplementation: "custom", authorizationEndpoint: "https://provider.invalid/authorize",
          tokenEndpoint: "https://provider.invalid/token", userInfoEndpoint: "https://provider.invalid/user",
          clients: [{ clientId: "test", clientSecret: "test" }] },
        override: (original) => ({ ...original, getUserInfo: async ({ oAuthTokens }) => ({
          thirdPartyUserId: oAuthTokens.subject, email: { id: oAuthTokens.email, isVerified: true }, rawUserInfoFromProvider: {},
        }) }),
      }] } }),
    ],
    experimental: { plugins: [oldPlugin.init({ disableRowndUserMigration: true, metadataMode: "canonical", connectedSignInMethods: { enabled: true },
      appConfig: { signInMethods: [{ method: "email" }, { method: "google" }] } })] },
  });
  const req = new PreParsedRequest({
    url: "http://localhost:3001/auth/signinup", method: "post", cookies: {}, query: {},
    headers: new Headers({ rid: "thirdparty", "fdi-version": "3.1", "st-auth-mode": "header",
      ...(token ? { authorization: `Bearer ${token}` } : {}) }),
    getJSONBody: async () => body, getFormBody: async () => ({}),
  });
  const res = new CollectingResponse();
  const result = await middleware()(req, res);
  if (result.error) throw result.error;
  assert.equal(result.handled, true);
  assert.equal(res.statusCode, 200);
  const response = JSON.parse(res.body);
  if (expectedUserId) {
    assert.equal(response.status, "OK");
    assert.equal(response.user.id, expectedUserId);
    assert.ok(res.headers.get("st-access-token"));
  } else {
    assert.deepEqual(response, { status: "SIGN_IN_UP_NOT_ALLOWED", reason: "SIGN_IN_METHOD_DISCONNECTED" });
    assert.equal(res.headers.get("st-access-token"), null);
  }
  if (blockedRecipeId) {
    await assert.rejects(Session.createNewSessionWithoutRequestResponse("public", SuperTokens.convertToRecipeUserId(blockedRecipeId)),
      { type: Session.Error.UNAUTHORISED, message: "SIGN_IN_METHOD_DISCONNECTED" });
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
