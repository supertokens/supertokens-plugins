import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SuperTokens from "supertokens-node";
import { LoginMethod } from "supertokens-node/lib/build/user";
import UserMetadata from "supertokens-node/recipe/usermetadata";
import type { RecipeInterface } from "supertokens-node/recipe/oauth2provider/types";
import { init } from "./plugin";
import { buildStandardOAuthClaims, mapRowndUserToSuperTokens } from "./rownd-compatibility";
import type { RowndMetadata, SuperTokensUser } from "./rownd-compatibility";
import type { RowndUser } from "./types";

type MethodInput = {
  recipeId?: "passwordless" | "thirdparty" | "emailpassword";
  email?: string;
  phoneNumber?: string;
  verified: boolean;
  thirdParty?: { id: string; userId: string };
  tenantIds?: string[];
};

function userWith(...methods: MethodInput[]): SuperTokensUser {
  return {
    id: "user",
    isPrimaryUser: true,
    timeJoined: 1,
    tenantIds: ["public"],
    emails: methods.flatMap(({ email }) => email ?? []),
    phoneNumbers: methods.flatMap(({ phoneNumber }) => phoneNumber ?? []),
    thirdParty: [],
    webauthn: { credentialIds: [] },
    loginMethods: methods.map((method, index) => new LoginMethod({
      recipeId: "passwordless", recipeUserId: `method-${index}`, tenantIds: ["public"], timeJoined: index, ...method,
    } as ConstructorParameters<typeof LoginMethod>[0])),
  } as unknown as SuperTokensUser;
}

function stored(data: Record<string, string>, verifiedData: Record<string, string | boolean>) {
  return {
    original_rownd_user: {
      state: "enabled", auth_level: "verified", data: { user_id: "rownd-user", ...data }, verified_data: verifiedData,
    },
  } as unknown as RowndMetadata;
}

const claimsFor = (user: SuperTokensUser, metadata: RowndMetadata) =>
  buildStandardOAuthClaims(user, ["email", "phone"], metadata);

describe("verified OAuth claims", () => {
  it.each([true, "stale@example.com"])("does not verify a stored email no login method has (marker %s)", (marker) => {
    expect(claimsFor(
      userWith({ email: "current@example.com", verified: true }),
      stored({ email: "stale@example.com" }, { email: marker }),
    )).toEqual({ email: "stale@example.com", email_verified: false });
  });

  it.each([true, "user@example.com"])("does not verify an unverified login method (marker %s)", (marker) => {
    expect(claimsFor(
      userWith({ email: "user@example.com", verified: false }, { email: "other@example.com", verified: true }),
      stored({ email: "user@example.com" }, { email: marker }),
    )).toEqual({ email: "user@example.com", email_verified: false });
  });

  it.each([
    ["passwordless", {}],
    ["emailpassword", { recipeId: "emailpassword" as const }],
    ["third-party", { recipeId: "thirdparty" as const, thirdParty: { id: "google", userId: "subject" } }],
    ["another tenant's", { tenantIds: ["other"] }],
  ])("verifies a verified %s login method without a stored marker", (_name, method) => {
    expect(claimsFor(
      userWith({ email: "user@example.com", verified: true, ...method }),
      stored({ email: " User@Example.com " }, {}),
    )).toMatchObject({ email_verified: true });
  });

  it.each([true, "+15551234567"])("does not verify a stored phone no login method has (marker %s)", (marker) => {
    expect(claimsFor(
      userWith({ phoneNumber: "+15557654321", verified: true }),
      stored({ phone_number: "+15551234567" }, { phone_number: marker }),
    )).toEqual({ phone_number: "+15551234567", phone_number_verified: false });
  });

  it.each([
    ["+15551234567", "+15551234567"],
    ["+1 (555) 123-4567", "+15551234567"],
    ["+5213312345678", "+523312345678"],
  ])("verifies stored phone %s against Core's %s", (storedPhone, corePhone) => {
    expect(claimsFor(
      userWith({ phoneNumber: corePhone, verified: true }),
      stored({ phone_number: storedPhone }, { phone_number: true }),
    )).toEqual({ phone_number: storedPhone, phone_number_verified: true });
  });

  it.each([
    ["marker true", { email: true }, true],
    ["matching marker", { email: "USER@example.com" }, true],
    ["another address", { email: "other@example.com" }, false],
    ["no marker", {}, false],
  ] as const)("agrees with import for a Google profile with %s", (_name, verifiedData, verified) => {
    const profile = {
      state: "enabled", auth_level: "verified",
      data: { user_id: "rownd-user", email: "user@example.com", google_id: "subject" },
      verified_data: { ...verifiedData, google_id: "subject" },
    } as RowndUser;
    const methods = mapRowndUserToSuperTokens(profile).loginMethods.map((method) => ({
      recipeId: method.recipeId as MethodInput["recipeId"],
      email: "email" in method ? method.email : undefined,
      verified: method.isVerified === true,
    }));
    expect(claimsFor(userWith(...methods), { original_rownd_user: profile } as RowndMetadata))
      .toEqual({ email: "user@example.com", email_verified: verified });
  });
});

describe.each(["compatibility", "dual-write", "canonical"] as const)("verified OAuth claims in %s mode", (metadataMode) => {
  beforeEach(() => {
    vi.spyOn(SuperTokens, "getUserIdMapping").mockResolvedValue({ status: "UNKNOWN_MAPPING_ERROR" });
    vi.spyOn(UserMetadata, "getUserMetadata").mockResolvedValue({
      status: "OK", metadata: stored({ email: "stale@example.com", phone_number: "+15551234567" }, { email: true, phone_number: true }),
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each(["buildAccessTokenPayload", "buildIdTokenPayload", "buildUserInfo"] as const)(
    "%s ignores stored verification", async (builder) => {
      const original = vi.fn().mockResolvedValue({});
      const plugin = init({ disableRowndUserMigration: true, metadataMode });
      const functions = plugin.overrideMap!.oauth2provider!.functions!({
        buildAccessTokenPayload: original, buildIdTokenPayload: original, buildUserInfo: original,
      } as unknown as RecipeInterface, {} as never);
      const payload = await functions[builder]({
        user: userWith({ email: "current@example.com", phoneNumber: "+15557654321", verified: true }),
        client: {}, sessionHandle: "session", accessTokenPayload: {}, tenantId: "public",
        scopes: ["email", "phone"], userContext: {},
      } as never);
      expect(payload).toMatchObject({
        email: "stale@example.com", email_verified: false,
        phone_number: "+15551234567", phone_number_verified: false,
      });
    },
  );
});
