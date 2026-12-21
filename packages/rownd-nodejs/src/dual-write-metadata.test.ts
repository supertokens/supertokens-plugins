import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SuperTokens from "supertokens-node";
import EmailVerification from "supertokens-node/recipe/emailverification";
import Multitenancy from "supertokens-node/recipe/multitenancy";
import UserMetadata from "supertokens-node/recipe/usermetadata";
import { resolveCanonicalEmailForTenant } from "./canonical-email";
import { getPluginConfig, setPluginConfig } from "./config";
import { init } from "./plugin";
import { handleUpdateUser, handleUpdateUserField, handleUpdateUserMeta } from "./pluginImplementation";
import {
  buildConfiguredSessionClaims,
  buildRowndOAuthPayload,
  buildRowndSessionClaimPayload,
  appVariantKey,
  canUpdateUserDataField,
  getCanonicalPresentationMetadata,
  getPrimaryUserMetadata,
  inspectLinkedUserMetadata,
  inspectUserPresentationMetadata,
  isCanonicalReservedMetadataKey,
  updatePrimaryUserMetadata,
  updateUserPresentationMetadata,
  type RowndMetadata,
  type RowndPendingVerification,
  type SuperTokensUser,
} from "./rownd-compatibility";
import {
  assembleUserProfile,
  recordRowndAppVariantForUser,
  startPendingEmailVerification,
  updateUserMetadata,
} from "./supertokens-repository";
import { mergeDonorMetadataIntoCanonicalOwner } from "./canonical-republish";
import type { RowndAppVariantStorage, RowndMetadataMode, RowndPluginConfig } from "./types";
import type { JsonRecord } from "./utils";

const internalId = "internal-owner";
const externalId = "rownd-owner";
const tenants = ["public", "other"];
const schema: NonNullable<RowndPluginConfig["schema"]> = {
  first_name: { display_name: "First", type: "string", user_visible: true, include_in_session_claims: true },
  last_name: { display_name: "Last", type: "string", user_visible: true, include_in_session_claims: true },
  custom: { display_name: "Custom", type: "object", user_visible: true, include_in_session_claims: true, session_claim_name: "custom_claim" },
  deleted: { display_name: "Deleted", type: "string", user_visible: true, include_in_session_claims: true },
  phone_number: { display_name: "Phone", type: "string", user_visible: true },
};
const initialConfig = getPluginConfig();

type Store = Map<string, RowndMetadata>;
type Fixture = { mapped: boolean; source: "internal" | "alias" | "recipe" | "wrong-source"; linked: boolean };
type Writer = { name: string; run: (sdkId: string, context: JsonRecord) => Promise<unknown>; linkedOnly?: boolean };

function configure(metadataMode: RowndMetadataMode, appVariantStorage?: RowndAppVariantStorage) {
  init({ disableRowndUserMigration: true, metadataMode, appVariantStorage, schema, subBrands: { blue: {}, green: {}, red: {} } });
}

function method(id: string, email: string, tenantIds: string[], timeJoined: number, recipeId = "passwordless") {
  return {
    recipeUserId: SuperTokens.convertToRecipeUserId(id), recipeId, email, verified: true, tenantIds, timeJoined,
    hasSameEmailAs: (candidate: string | undefined) => candidate?.toLowerCase() === email,
    hasSamePhoneNumberAs: () => false,
    hasSameThirdPartyInfoAs: () => false,
  };
}

function makeUser({ mapped, linked }: Fixture): SuperTokensUser {
  return {
    id: mapped ? externalId : internalId, isPrimaryUser: true, timeJoined: 1000, tenantIds: tenants,
    emails: ["owner@example.com", "linked@example.com", "other@example.com"], phoneNumbers: [], thirdParty: [],
    loginMethods: [
      method(internalId, "owner@example.com", ["public"], 1000),
      ...(linked ? [method("linked-recipe", "linked@example.com", ["public"], 2000),
        method("other-recipe", "other@example.com", ["other"], 3000)] : []),
    ],
  } as unknown as SuperTokensUser;
}

function originalFor(userId: string, firstName = "Original first") {
  return {
    data: { user_id: userId, first_name: firstName, last_name: "Original last", deleted: "Original deleted",
      custom: { original: true } },
    state: "enabled", auth_level: "verified", verified_data: { custom: true }, groups: [{ id: "group" }],
    attributes: { "rownd:app_variants": ["blue"], "rownd:app_variants_by_tenant": { other: ["green"] } },
    meta: { not_presented: true },
  };
}

// Compatibility state before any copy, covering each place that can source the Rownd user.
function seed(fixture: Fixture): Store {
  const sdkId = fixture.mapped ? externalId : internalId;
  const primary: RowndMetadata = {
    first_name: "Live first", custom: { live: true }, overlay: "primary", deleted: "Live deleted",
    rownd_profile_authoritative_fields: ["deleted"], rownd_migration_complete: true,
  };
  delete primary.deleted;
  if (fixture.linked) primary.rownd_email_recipe_user_ids = { public: internalId, other: "other-recipe" };
  const alias: RowndMetadata = { alias_only: "alias", first_name: "Alias first", custom: { alias: true } };
  const recipe: RowndMetadata = { linked_only: "linked", custom: { linked: true } };
  if (fixture.source === "internal") primary.original_rownd_user = originalFor(sdkId);
  if (fixture.source === "wrong-source") {
    primary.original_rownd_user = originalFor("superseded-rownd-user", "Wrong source");
    alias.original_rownd_user = originalFor(sdkId);
  }
  if (fixture.source === "alias") alias.original_rownd_user = originalFor(sdkId);
  if (fixture.source === "recipe") recipe.original_rownd_user = originalFor(sdkId);
  return new Map<string, RowndMetadata>([
    [internalId, primary],
    ...(fixture.mapped ? [[externalId, alias] as const] : []),
    ...(fixture.linked ? [["linked-recipe", recipe] as const] : []),
  ]);
}

const fixtures: Fixture[] = [false, true].flatMap((mapped) => [false, true].flatMap((linked) =>
  (mapped ? ["internal", "alias", "wrong-source", ...(linked ? ["recipe"] : [])] as const
    : ["internal", ...(linked ? ["recipe"] : [])] as const)
    .map((source) => ({ mapped, linked, source }))));

describe("dual-write metadata transition mode", () => {
  let store: Store;
  let user: SuperTokensUser;
  let fixture: Fixture;
  let beforePut: ((id: string, patch: JsonRecord) => Promise<void>) | undefined;
  let puts: Array<{ id: string; patch: JsonRecord }>;

  function install(nextFixture: Fixture, nextStore = seed(nextFixture)) {
    fixture = nextFixture;
    store = nextStore;
    user = makeUser(nextFixture);
  }

  beforeEach(() => {
    beforePut = undefined;
    puts = [];
    vi.spyOn(SuperTokens, "getUser").mockImplementation(async (id) =>
      [user.id, ...user.loginMethods.map((entry) => entry.recipeUserId.getAsString())].includes(id) ? user : undefined);
    vi.spyOn(SuperTokens, "getUserIdMapping").mockImplementation(async ({ userId, userIdType }) =>
      fixture.mapped && ((userIdType === "SUPERTOKENS" && userId === internalId) ||
        (userIdType === "EXTERNAL" && userId === externalId))
        ? { status: "OK", superTokensUserId: internalId, externalUserId: externalId, externalUserIdInfo: undefined }
        : { status: "UNKNOWN_MAPPING_ERROR" });
    vi.spyOn(UserMetadata, "getUserMetadata").mockImplementation(async (id) => ({
      status: "OK", metadata: structuredClone(store.get(id) ?? {}),
    }));
    vi.spyOn(UserMetadata, "updateUserMetadata").mockImplementation(async (id, patch) => {
      await beforePut?.(id, patch as JsonRecord);
      puts.push({ id, patch: structuredClone(patch) as JsonRecord });
      // Core merges top-level keys and deletes nulls; nested values are stored verbatim.
      const next = { ...store.get(id) };
      for (const [key, value] of Object.entries(patch)) {
        if (value === null) delete next[key];
        else next[key] = structuredClone(value);
      }
      store.set(id, next);
      return { status: "OK", metadata: structuredClone(next) };
    });
    vi.spyOn(Multitenancy, "listAllTenants").mockResolvedValue({ status: "OK", tenants: [] } as never);
    vi.spyOn(SuperTokens, "listUsersByAccountInfo").mockResolvedValue([]);
    vi.spyOn(EmailVerification, "revokeEmailVerificationTokens").mockResolvedValue({ status: "OK" });
    vi.spyOn(EmailVerification, "unverifyEmail").mockResolvedValue({ status: "OK" });
    vi.spyOn(EmailVerification, "sendEmailVerificationEmail").mockResolvedValue({ status: "OK" });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    setPluginConfig(initialConfig!);
  });

  // Mirrors the offline copy: the SDK record's presentation keys become exactly the
  // canonical presentation, while its operational keys are left to compatibility.
  async function publish() {
    configure("compatibility");
    const sdkId = user.id;
    const presentation = getCanonicalPresentationMetadata((await inspectLinkedUserMetadata(sdkId)).combinedMetadata);
    const current = store.get(sdkId) ?? {};
    store.set(sdkId, { ...Object.fromEntries(Object.entries(current)
      .filter(([key]) => !Object.prototype.hasOwnProperty.call(getCanonicalPresentationMetadata({ [key]: current[key] }), key))),
    ...presentation });
  }

  async function projections(mode: "compatibility" | "canonical") {
    configure(mode);
    const config = getPluginConfig()!;
    const { user: inspected, combinedMetadata: metadata } = await inspectUserPresentationMetadata(user.id);
    if (!inspected) throw new Error("fixture user missing");
    return {
      profiles: tenants.map((tenantId) => assembleUserProfile(user.id, tenantId, inspected, metadata, config, "profile")),
      configuredClaims: buildConfiguredSessionClaims(metadata, config),
      sessionClaims: ["blue", "green"].map((appVariantId) => buildRowndSessionClaimPayload({
        userId: user.id, user: inspected, metadata, pluginConfig: config, appVariantId, authenticationOrigin: "authenticated",
      })),
      oauth: await buildRowndOAuthPayload({ user: inspected, scopes: ["openid", "email", "phone", "profile"] }),
      emails: tenants.map((tenantId) => resolveCanonicalEmailForTenant({ user: inspected, metadata, tenantId })),
    };
  }

  async function expectEqualPresentation() {
    expect(await projections("canonical")).toEqual(await projections("compatibility"));
  }

  const writers: Writer[] = [
    { name: "profile edit", run: (id) => updateUserPresentationMetadata(id, { first_name: "Edited" }) },
    { name: "profile deletion", run: (id) => updateUserPresentationMetadata(id, { first_name: null }) },
    { name: "deleted field restoration", run: (id) => updateUserPresentationMetadata(id, { deleted: "Restored" }) },
    { name: "object replacement with nested null",
      run: (id) => updateUserPresentationMetadata(id, { custom: { replacement: { nested_null: null } } }) },
    { name: "empty object replacement", run: (id) => updateUserPresentationMetadata(id, { custom: {} }) },
    { name: "new field", run: (id) => updateUserPresentationMetadata(id, { brand_new: ["x", { y: null }] }) },
    { name: "multi-field edit", run: (id) => updateUserPresentationMetadata(id, { first_name: "A", last_name: null }) },
    { name: "identity field", run: (id) => updateUserPresentationMetadata(id, { phone_number: "+15550000000" }) },
    { name: "identity field deletion", run: (id) => updateUserPresentationMetadata(id, { phone_number: null }) },
    { name: "meta PUT", run: (id) => updateUserMetadata(id, { overlay: { meta: true }, last_active: null }) },
    { name: "meta PUT deletion", run: (id) => updateUserMetadata(id, { overlay: null }) },
    { name: "public app variant", run: (id, context) => recordRowndAppVariantForUser(id, "green", context, "public") },
    { name: "existing app variant", run: (id, context) => recordRowndAppVariantForUser(id, "blue", context, "public") },
    { name: "tenant app variant", run: (id, context) => recordRowndAppVariantForUser(id, "blue", context, "other") },
    { name: "pending email start", run: (id, context) => startPendingEmailVerification({
      userId: id, recipeUserId: SuperTokens.convertToRecipeUserId(internalId), email: "pending@example.com",
      tenantId: "public", pendingVerificationId: "pending-id", initiatingSessionHandle: "handle", userContext: context,
    }) },
    { name: "current verified email publication", run: (id, context) => startPendingEmailVerification({
      userId: id, recipeUserId: SuperTokens.convertToRecipeUserId(internalId), email: "owner@example.com",
      tenantId: "public", pendingVerificationId: "pending-id", initiatingSessionHandle: "handle", userContext: context,
    }) },
    { name: "pending cleanup", run: async (id) => updatePrimaryUserMetadata(id, {
      rownd_pending_verification: [] }) },
    { name: "linked selector publication", linkedOnly: true, run: async (id) => {
      // Shape of the verified-email publication after a replacement selects a linked method.
      const metadata = await getPrimaryUserMetadata(id);
      return updatePrimaryUserMetadata(id, { ...metadata,
        original_rownd_user: metadata.original_rownd_user && { ...metadata.original_rownd_user,
          data: { ...metadata.original_rownd_user.data, email: "linked@example.com" },
          verified_data: { ...metadata.original_rownd_user.verified_data, email: "linked@example.com" } },
        rownd_email_recipe_user_id: "linked-recipe",
        rownd_email_recipe_user_ids: { ...metadata.rownd_email_recipe_user_ids, public: "linked-recipe" },
        rownd_pending_verification: [] });
    } },
  ];

  const cases = fixtures.flatMap((entry) => writers.filter((writer) => !writer.linkedOnly || entry.linked)
    .map((writer) => ({ ...entry, writer: writer.name })));

  it.each(cases)("keeps published owners equal: $writer (mapped=$mapped, linked=$linked, source=$source)", async (entry) => {
    const writer = writers.find(({ name }) => name === entry.writer)!;
    // Oracle: the same writer in compatibility mode on an identical published state.
    install(entry);
    await publish();
    const published = structuredClone(store);
    await expectEqualPresentation();
    configure("compatibility");
    await writer.run(user.id, {});
    const compatibilityOracle = await projections("compatibility");

    install(entry, structuredClone(published));
    puts = [];
    configure("dual-write");
    await writer.run(user.id, {});
    const compatibility = await projections("compatibility");
    // Mirrors never change what compatibility presents.
    expect(compatibility).toEqual(compatibilityOracle);
    expect(await projections("canonical")).toEqual(compatibility);
    for (const { patch } of puts) {
      expect(Object.keys(patch).some(isCanonicalReservedMetadataKey)).toBe(false);
    }
    if (entry.mapped) {
      // The SDK record only ever receives presentation keys (pending state stays internal).
      for (const { patch } of puts.filter(({ id }) => id === externalId)) {
        expect(Object.keys(getCanonicalPresentationMetadata(patch as RowndMetadata)).sort()).toEqual(Object.keys(patch).sort());
      }
    }
  });

  it.each(fixtures.filter(({ mapped }) => mapped))(
    "mirrors only the presentation of a mapped profile write (linked=$linked, source=$source)", async (entry) => {
      install(entry);
      await publish();
      configure("dual-write");
      puts = [];
      await updateUserPresentationMetadata(externalId, { first_name: null, custom: { next: true } });
      // Without an SDK snapshot, authoritative values ride the same PUT unconditionally.
      expect(puts).toEqual([
        { id: internalId, patch: { first_name: null, custom: { next: true },
          rownd_profile_authoritative_fields: ["deleted", "first_name", "custom"] } },
        { id: externalId, patch: { first_name: null, custom: { next: true },
          rownd_profile_authoritative_fields: ["deleted", "first_name", "custom"], deleted: null } },
      ]);
    },
  );

  it("never mirrors canonical-only keys written through the repository API", async () => {
    install({ mapped: true, linked: false, source: "internal" });
    configure("dual-write");
    await updateUserPresentationMetadata(externalId, { rownd_app_variants: { public: ["x"] }, first_name: "Edited" });
    expect(puts[puts.length - 1]).toEqual({ id: externalId, patch: { first_name: "Edited",
      rownd_profile_authoritative_fields: ["deleted", "rownd_app_variants", "first_name"], deleted: null } });
  });

  it("does not mirror unmapped writes or compatibility-mode writes", async () => {
    install({ mapped: false, linked: false, source: "internal" });
    configure("dual-write");
    await updateUserPresentationMetadata(internalId, { first_name: "Edited" });
    expect(puts.map(({ id }) => id)).toEqual([internalId]);
    install({ mapped: true, linked: false, source: "internal" });
    puts = [];
    configure("compatibility");
    await updateUserPresentationMetadata(externalId, { first_name: "Edited" });
    await recordRowndAppVariantForUser(externalId, "green", {}, "public");
    await updatePrimaryUserMetadata(externalId, { rownd_pending_verification: [] });
    expect(puts.map(({ id }) => id)).toEqual([internalId, internalId, internalId]);
  });

  it("mirrors variants written to an unmapped owner's linked recipe with no extra read", async () => {
    const entry: Fixture = { mapped: false, linked: true, source: "recipe" };
    install(entry);
    configure("compatibility");
    await recordRowndAppVariantForUser(internalId, "green", {}, "public");
    const reads = vi.mocked(UserMetadata.getUserMetadata).mock.calls.map(([id]) => id);
    const compatibility = await projections("compatibility");

    install(entry);
    puts = [];
    vi.mocked(UserMetadata.getUserMetadata).mockClear();
    configure("dual-write");
    await recordRowndAppVariantForUser(internalId, "green", {}, "public");
    expect(vi.mocked(UserMetadata.getUserMetadata).mock.calls.map(([id]) => id)).toEqual(reads);
    expect(puts.map(({ id }) => id)).toEqual(["linked-recipe", internalId]);
    expect(await projections("compatibility")).toEqual(compatibility);
    expect((await projections("canonical")).profiles[0]?.attributes?.["rownd:app_variants"]).toEqual(["blue", "green"]);
  });

  it("mirrors email selector state without operational pending state", async () => {
    install({ mapped: true, linked: true, source: "internal" });
    await publish();
    configure("dual-write");
    puts = [];
    await updatePrimaryUserMetadata(externalId, {
      rownd_email_recipe_user_ids: { public: "linked-recipe" },
      rownd_pending_verification: [{ id: "p", field: "email", value: "x@example.com", created_at: "2026-01-01T00:00:00.000Z" }],
    });
    // Keys already equal on the SDK record (here the absent scalar selector) are not rewritten.
    expect(puts[1]).toEqual({ id: externalId, patch: {
      rownd_email_metadata_version: 1, rownd_email_recipe_user_ids: { public: "linked-recipe" },
    } });
  });

  it("never copies a superseded primary original over the selected alias original", async () => {
    install({ mapped: true, linked: false, source: "wrong-source" });
    await publish();
    const aliasOriginal = store.get(externalId)?.original_rownd_user;
    configure("dual-write");
    await updatePrimaryUserMetadata(externalId, { ...store.get(internalId), rownd_pending_verification: [] });
    expect(store.get(externalId)?.original_rownd_user).toEqual(aliasOriginal);
    await expectEqualPresentation();
  });

  describe("concurrent different-field profile edits", () => {
    const reversedMirrors = ["A:internal", "B:internal", "B:sdk", "A:sdk"];
    const scenarios = [
      { order: ["A:internal", "A:sdk", "B:internal", "B:sdk"], repair: "none" },
      { order: ["A:internal", "B:internal", "A:sdk", "B:sdk"], repair: "none" },
      { order: reversedMirrors, repair: "none" },
      { order: reversedMirrors, repair: "new variant then pending cleanup" },
      { order: reversedMirrors, repair: "existing variant then pending cleanup" },
      { order: reversedMirrors, repair: "pending cleanup alone" },
    ];

    it.each(scenarios.flatMap((scenario) => [false, true].map((linked) => ({ ...scenario, linked }))))(
      "converges for $order with $repair (linked=$linked)", async ({ order, repair, linked }) => {
        install({ mapped: true, linked, source: "internal" });
        await publish();
        configure("dual-write");
        const waiting = new Map<string, () => void>();
        let next = 0;
        const step = () => {
          const release = waiting.get(order[next]!);
          if (!release) return;
          waiting.delete(order[next]!);
          next++;
          release();
        };
        beforePut = async (id, patch) => {
          // Writes after the scripted order are the older mirror's repair.
          if (next === order.length) return;
          const name = `${Object.prototype.hasOwnProperty.call(patch, "first_name") ? "A" : "B"}:${id === internalId ? "internal" : "sdk"}`;
          await new Promise<void>((resolve) => {
            waiting.set(name, resolve);
            step();
          });
          // Let the released write land before the next one is admitted.
          setImmediate(step);
        };
        await Promise.all([
          updateUserPresentationMetadata(externalId, { first_name: "A" }),
          updateUserPresentationMetadata(externalId, { last_name: "B" }),
        ]);
        beforePut = undefined;
        expect(next).toBe(4);
        expect(store.get(externalId)).toMatchObject({ first_name: "A", last_name: "B" });
        if (repair !== "none") {
          const expectedClaims = { first_name: "Original first", last_name: "B" };
          expect((await projections("compatibility")).configuredClaims).toMatchObject(expectedClaims);
          let afterVariant;
          if (repair.includes("variant")) {
            configure("dual-write");
            await recordRowndAppVariantForUser(externalId, repair.startsWith("new") ? "green" : "blue", {}, "public");
            afterVariant = (await projections("canonical")).configuredClaims;
          }
          configure("dual-write");
          await updatePrimaryUserMetadata(externalId, { rownd_pending_verification: [] });
          expect((await projections("canonical")).configuredClaims).toMatchObject(expectedClaims);
          if (afterVariant) expect(afterVariant).toMatchObject(expectedClaims);
        }
        await expectEqualPresentation();
      },
    );
  });

  it("repairs stale authority when the app variant is already on the SDK record", async () => {
    install({ mapped: true, linked: false, source: "alias" });
    await publish();
    store.set(externalId, { ...store.get(externalId), rownd_profile_authoritative_fields: ["first_name"] });
    configure("dual-write");
    await recordRowndAppVariantForUser(externalId, "blue", {}, "public");
    expect(puts).toEqual([{ id: externalId, patch: { rownd_profile_authoritative_fields: ["deleted"] } }]);
    await expectEqualPresentation();
  });

  describe("authoritative values on the SDK record", () => {
    // Pre-2.0 Hub clients echoed derived meta, so activity keys became authority on the
    // primary while `/user/meta` drops them from writes. This is the state earlier
    // mirrors left behind: the SDK record claims authority over values it lacks.
    function installStaleAuthority() {
      install({ mapped: true, linked: true, source: "internal" });
      const primary = store.get(internalId)!;
      store.set(internalId, { ...primary, last_active: "2026-01-02T00:00:00.000Z", created: "2025-01-01T00:00:00.000Z",
        rownd_profile_authoritative_fields: ["deleted", "last_active", "created", "custom"] });
    }

    async function publishStale() {
      await publish();
      const sdk = store.get(externalId)!;
      delete sdk.last_active;
      store.set(externalId, { ...sdk, created: "stale", deleted: "Stale" });
      expect(await projections("canonical")).not.toEqual(await projections("compatibility"));
    }

    function expectAuthoritativeValuesMirrored() {
      const primary = store.get(internalId)!;
      const sdk = store.get(externalId)!;
      expect(sdk.rownd_profile_authoritative_fields).toEqual(primary.rownd_profile_authoritative_fields);
      for (const key of primary.rownd_profile_authoritative_fields as string[]) {
        expect(Object.prototype.hasOwnProperty.call(sdk, key)).toBe(Object.prototype.hasOwnProperty.call(primary, key));
        expect(sdk[key]).toEqual(primary[key]);
      }
    }

    it("mirrors values a `/user/meta` write establishes authority over but drops", async () => {
      installStaleAuthority();
      await publishStale();
      configure("dual-write");
      puts = [];
      await updateUserMetadata(externalId, { overlay: "edited", last_active: "client echo", last_sign_in: null });
      expect(puts.map(({ id }) => id)).toEqual([internalId, externalId]);
      expect(puts[0]!.patch).not.toHaveProperty("last_active");
      expect(puts[1]!.patch).toMatchObject({ overlay: "edited", last_active: "2026-01-02T00:00:00.000Z",
        created: "2025-01-01T00:00:00.000Z", deleted: null });
      expectAuthoritativeValuesMirrored();
      expect(store.get(externalId)).not.toHaveProperty("deleted");
      await expectEqualPresentation();
    });

    it("repairs stale authoritative values on a non-profile write with one primary re-read", async () => {
      installStaleAuthority();
      await publishStale();
      configure("dual-write");
      puts = [];
      vi.mocked(UserMetadata.getUserMetadata).mockClear();
      await recordRowndAppVariantForUser(externalId, "blue", {}, "public");
      const reads = vi.mocked(UserMetadata.getUserMetadata).mock.calls.length;
      expect(puts).toEqual([{ id: externalId, patch: { last_active: "2026-01-02T00:00:00.000Z",
        created: "2025-01-01T00:00:00.000Z", deleted: null } }]);
      expectAuthoritativeValuesMirrored();
      await expectEqualPresentation();

      // Converged owners cost no write and skip the re-read that follows a mirror PUT.
      configure("dual-write");
      puts = [];
      vi.mocked(UserMetadata.getUserMetadata).mockClear();
      await recordRowndAppVariantForUser(externalId, "blue", {}, "public");
      expect(vi.mocked(UserMetadata.getUserMetadata).mock.calls.length).toBe(reads - 1);
      expect(puts).toEqual([]);
    });

    it("repairs its own delayed mirror that carries an older authoritative value", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      store.set(internalId, { ...store.get(internalId), rownd_profile_authoritative_fields: ["deleted", "first_name"] });
      await publish();
      configure("dual-write");
      // L's mirror carries the first_name L's primary write returned, landing after F's newer value.
      const order = ["L:internal", "F:internal", "F:sdk", "L:sdk"];
      const waiting = new Map<string, () => void>();
      let next = 0;
      const step = () => {
        const release = waiting.get(order[next]!);
        if (!release) return;
        waiting.delete(order[next]!);
        next++;
        release();
      };
      beforePut = async (id, patch) => {
        if (next === order.length) return;
        const name = `${Object.prototype.hasOwnProperty.call(patch, "last_name") ? "L" : "F"}:${id === internalId ? "internal" : "sdk"}`;
        await new Promise<void>((resolve) => {
          waiting.set(name, resolve);
          step();
        });
        setImmediate(step);
      };
      await Promise.all([
        updateUserPresentationMetadata(externalId, { last_name: "L" }),
        updateUserPresentationMetadata(externalId, { first_name: "F" }),
      ]);
      beforePut = undefined;
      expect(next).toBe(4);
      expect(store.get(internalId)?.first_name).toBe("F");
      expect(store.get(externalId)?.first_name).toBe("F");
      await expectEqualPresentation();
    });

    it("deletes an authoritative key absent on the primary even if its name is inherited", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      store.set(internalId, { ...store.get(internalId), rownd_profile_authoritative_fields: ["deleted", "toString"] });
      await publish();
      store.set(externalId, { ...store.get(externalId), toString: "Stale" } as RowndMetadata);
      configure("dual-write");
      puts = [];
      await recordRowndAppVariantForUser(externalId, "blue", {}, "public");
      expect(puts).toEqual([{ id: externalId, patch: { toString: null } }]);
      expect(Object.prototype.hasOwnProperty.call(store.get(externalId), "toString")).toBe(false);
    });

    it("does not rewrite authoritative keys already equal on the SDK record", async () => {
      installStaleAuthority();
      await publish();
      configure("dual-write");
      puts = [];
      // Pending cleanup publishes the email metadata version; nothing else differs.
      await updatePrimaryUserMetadata(externalId, { rownd_pending_verification: [] });
      expect(puts).toEqual([
        { id: internalId, patch: { rownd_pending_verification: [], rownd_email_metadata_version: 1 } },
        { id: externalId, patch: { rownd_email_metadata_version: 1 } },
      ]);
      await expectEqualPresentation();
    });
  });

  describe("overlapping writes for one owner", () => {
    const edit = (patch: JsonRecord) => updateUserPresentationMetadata(externalId, patch);
    const selectEmail = (id: string) => updatePrimaryUserMetadata(externalId, {
      rownd_email_recipe_user_id: id, rownd_email_recipe_user_ids: { public: id },
      original_rownd_user: { ...originalFor(externalId), data: { ...originalFor(externalId).data, email: `${id}@example.com` } },
    });

    async function publishedOwner(authority: string[], source: Fixture["source"] = "internal") {
      install({ mapped: true, linked: true, source });
      const primary = { ...store.get(internalId), last_name: "Live last", rownd_email_metadata_version: 1,
        rownd_profile_authoritative_fields: ["deleted", ...authority] } as RowndMetadata;
      store.set(internalId, primary);
      await publish();
      await expectEqualPresentation();
      configure("dual-write");
      puts = [];
    }

    /** Runs `newer` to completion while the first write of `older` to `heldId` waits. */
    async function overlap(older: () => Promise<unknown>, newer: () => Promise<unknown>, heldId = externalId) {
      let release!: () => void;
      let reached!: () => void;
      const released = new Promise<void>((resolve) => { release = resolve; });
      const held = new Promise<void>((resolve) => { reached = resolve; });
      beforePut = async (id) => {
        if (id !== heldId) return;
        beforePut = undefined;
        reached();
        await released;
      };
      const pending = older();
      await held;
      await newer();
      release();
      await pending;
    }

    it("converges recorded variant keys and a profile edit whose mirrors land out of order", async () => {
      await publishedOwner(both);
      configure("dual-write", "keys");
      const record = (variant: string, tenant: string) => recordRowndAppVariantForUser(externalId, variant, {}, tenant);
      await overlap(() => record("green", "public"), async () => {
        await edit({ first_name: "B" });
        await record("blue", "other");
      });
      expect(store.get(externalId)).toMatchObject({ first_name: "B",
        [appVariantKey("public", "green")]: true, [appVariantKey("other", "blue")]: true });
      for (const { id, patch } of puts) {
        if (id === externalId) expect(patch).not.toHaveProperty("original_rownd_user");
      }
      expectConverged();
      await expectEqualPresentation();
    });

    it("re-mirrors a recorded key the SDK record lost to a failed mirror on the next profile edit", async () => {
      await publishedOwner(both);
      configure("dual-write", "keys");
      beforePut = async (id) => {
        if (id === externalId) throw new Error("mirror unavailable");
      };
      await expect(recordRowndAppVariantForUser(externalId, "green", {}, "public")).rejects.toThrow("mirror unavailable");
      beforePut = undefined;
      configure("dual-write", "keys");
      await edit({ first_name: "B" });
      expect(store.get(externalId)?.[appVariantKey("public", "green")]).toBe(true);
      await expectEqualPresentation();
    });

    function expectConverged() {
      const primary = store.get(internalId)!;
      const sdk = store.get(externalId)!;
      for (const key of ["rownd_profile_authoritative_fields", "rownd_email_metadata_version", "rownd_email_recipe_user_id",
        "rownd_email_recipe_user_ids", ...primary.rownd_profile_authoritative_fields as string[]]) {
        expect({ [key]: sdk[key] }).toEqual({ [key]: primary[key] });
      }
      for (const { patch } of puts.filter(({ id }) => id === externalId)) {
        expect(Object.keys(getCanonicalPresentationMetadata(patch as RowndMetadata)).sort()).toEqual(Object.keys(patch).sort());
        expect(Object.keys(patch).some(isCanonicalReservedMetadataKey)).toBe(false);
      }
    }

    const both = ["first_name", "last_name"];
    it.each([
      { name: "the same field", authority: both, expected: { first_name: "B" },
        older: () => edit({ first_name: "A" }), newer: () => edit({ first_name: "B" }) },
      { name: "different authoritative fields", authority: both, expected: { first_name: "A", last_name: "B" },
        older: () => edit({ first_name: "A" }), newer: () => edit({ last_name: "B" }) },
      { name: "different fields that become authoritative", authority: [], expected: { first_name: "A", last_name: "B" },
        older: () => edit({ first_name: "A" }), newer: () => edit({ last_name: "B" }) },
      { name: "a deletion, then a restoration", authority: both, expected: { first_name: "B" },
        older: () => edit({ first_name: null }), newer: () => edit({ first_name: "B" }) },
      { name: "an edit, then a deletion", authority: both, expected: { first_name: undefined },
        older: () => edit({ first_name: "A" }), newer: () => edit({ first_name: null }) },
      { name: "an object, then a smaller object", authority: both, expected: { custom: { b: null } },
        older: () => edit({ custom: { a: 1 } }), newer: () => edit({ custom: { b: null } }) },
      { name: "email selectors and the original", authority: both, expected: { rownd_email_recipe_user_id: "linked-recipe" },
        older: () => selectEmail(internalId), newer: () => selectEmail("linked-recipe") },
      { name: "a new app variant, then an edit", authority: both, expected: { first_name: "B" },
        older: () => recordRowndAppVariantForUser(externalId, "green", {}, "public"), newer: () => edit({ first_name: "B" }) },
    ])("converges for $name", async ({ authority, older, newer, expected }) => {
      await publishedOwner(authority);
      await overlap(older, newer);
      expect(store.get(externalId)).toMatchObject(Object.fromEntries(Object.entries(expected).filter(([, value]) => value !== undefined)));
      for (const [key, value] of Object.entries(expected)) if (value === undefined) expect(store.get(externalId)).not.toHaveProperty(key);
      expectConverged();
      await expectEqualPresentation();
    });

    it("converges when an edit lands between a sign-in's inspection and its mirror to an SDK-sourced owner", async () => {
      await publishedOwner(both, "alias");
      // Leaves the sign-in something to mirror, which then carries its older inspection.
      store.set(externalId, { ...store.get(externalId), last_name: "Stale" });
      const read = vi.mocked(UserMetadata.getUserMetadata).getMockImplementation()!;
      let edited = false;
      vi.mocked(UserMetadata.getUserMetadata).mockImplementation(async (...args) => {
        const result = await read(...args);
        if (args[0] === internalId && !edited) {
          edited = true;
          await edit({ first_name: "B" });
        }
        return result;
      });
      await recordRowndAppVariantForUser(externalId, "blue", {}, "public");
      expect(store.get(externalId)?.first_name).toBe("B");
      expectConverged();
      await expectEqualPresentation();
    });

    it("does not skip a mirror because of an SDK snapshot older than its own primary write", async () => {
      await publishedOwner(both);
      // Email writers echo the metadata they read, so this one reverts the newer edit on the
      // primary while its SDK snapshot still shows the value it is about to restore.
      const echoed = await getPrimaryUserMetadata(externalId);
      await overlap(() => updatePrimaryUserMetadata(externalId, { ...echoed, rownd_pending_verification: [] }),
        () => edit({ first_name: "B" }), internalId);
      expect(store.get(internalId)?.first_name).toBe("Live first");
      expect(store.get(externalId)?.first_name).toBe("Live first");
      expectConverged();
      await expectEqualPresentation();
    });

    it("keeps repairing a field it mirrored after the primary loses authority over it", async () => {
      await publishedOwner(both);
      // Overlapping edits read and replace the authority list, so one can drop another's field.
      const newer = { first_name: "Newer", rownd_profile_authoritative_fields: ["deleted", "last_name"] };
      await overlap(() => edit({ last_name: "A" }), async () => {
        for (const id of [internalId, externalId]) store.set(id, { ...store.get(id), ...newer } as RowndMetadata);
      });
      expect(store.get(externalId)?.first_name).toBe("Newer");
      await expectEqualPresentation();
    });

    it("does not restore original members the primary dropped after its first mirror", async () => {
      await publishedOwner(both);
      const before = store.get(internalId)!.original_rownd_user;
      await overlap(() => recordRowndAppVariantForUser(externalId, "green", {}, "public"), async () => {
        store.set(internalId, { ...store.get(internalId), original_rownd_user: { ...before!, attributes: { "rownd:other": ["x"] } } });
      });
      expect(store.get(externalId)?.original_rownd_user?.attributes).toMatchObject({ "rownd:other": ["x"], "rownd:app_variants": ["blue"] });
      await expectEqualPresentation();
    });

    it("keeps a variant another sign-in adds to the SDK record before the repair", async () => {
      await publishedOwner(both);
      let reads = 0;
      const read = vi.mocked(UserMetadata.getUserMetadata).getMockImplementation()!;
      await overlap(() => recordRowndAppVariantForUser(externalId, "green", {}, "public"), async () => {
        const primary = store.get(internalId)!;
        store.set(internalId, { ...primary, original_rownd_user: { ...primary.original_rownd_user!, auth_level: "newer" } });
        vi.mocked(UserMetadata.getUserMetadata).mockImplementation(async (...args) => {
          const result = await read(...args);
          // The repair's primary re-read: the SDK-side variant lands right after it.
          if (args[0] === internalId && reads++ === 0) {
            const sdk = store.get(externalId)!;
            const original = sdk.original_rownd_user!;
            store.set(externalId, { ...sdk, original_rownd_user: { ...original,
              attributes: { ...original.attributes, "rownd:app_variants_by_tenant": { other: ["green"], third: ["blue"] } } } });
          }
          return result;
        });
      });
      expect(store.get(externalId)?.original_rownd_user).toMatchObject({ auth_level: "newer", attributes: {
        "rownd:app_variants": ["blue", "green"], "rownd:app_variants_by_tenant": { third: ["blue"] } } });
      await expectEqualPresentation();
    });

    it("adds no read when a new variant is written to the SDK record itself", async () => {
      await publishedOwner(both, "alias");
      vi.mocked(UserMetadata.getUserMetadata).mockClear();
      await recordRowndAppVariantForUser(externalId, "green", {}, "public");
      expect(puts.map(({ id }) => id)).toEqual([externalId]);
      // Three owner records in the inspection, then the fresh read of the write source.
      expect(vi.mocked(UserMetadata.getUserMetadata).mock.calls.slice(-1)[0]![0]).toBe(externalId);
      expect(vi.mocked(UserMetadata.getUserMetadata)).toHaveBeenCalledTimes(5);
    });

    it("ignores a primary read cached while its mirror was in flight", async () => {
      await publishedOwner(both);
      const read = vi.mocked(UserMetadata.getUserMetadata).getMockImplementation()!;
      const context: JsonRecord = {};
      const cacheOf = () => (context._default as { coreCallCache: Record<string, RowndMetadata> } | undefined)?.coreCallCache ?? {};
      vi.mocked(UserMetadata.getUserMetadata).mockImplementation(async (id, userContext) => {
        const cached = userContext === context ? cacheOf()[id] : undefined;
        return cached ? { status: "OK", metadata: cached } : read(id, userContext);
      });
      await overlap(() => updateUserPresentationMetadata(externalId, { first_name: "A" }, context), async () => {
        context._default = { coreCallCache: { [internalId]: structuredClone(store.get(internalId)!) } } as unknown as JsonRecord;
        await edit({ first_name: "B" });
      });
      expect(store.get(externalId)?.first_name).toBe("B");
      expectConverged();
    });

    it("never repairs with values the mirror itself refuses", async () => {
      await publishedOwner(["phone_number", "first_name"]);
      await overlap(() => edit({ first_name: "A", phone_number: "+15550000000" }), async () => {
        const primary = { ...store.get(internalId), first_name: null, public_echo: "not written here",
          rownd_app_variants: { public: ["x"] }, rownd_pending_verification: [{ id: "pending" }],
          rownd_profile_authoritative_fields: ["deleted", "first_name", "rownd_app_variants", "late"], late: "Late" };
        delete (primary as RowndMetadata).phone_number;
        store.set(internalId, primary as unknown as RowndMetadata);
      });
      const repair = puts[puts.length - 1]!;
      expect(puts.filter(({ id }) => id === externalId)).toHaveLength(2);
      expect(repair).toEqual({ id: externalId, patch: { late: "Late",
        rownd_profile_authoritative_fields: ["deleted", "first_name", "rownd_app_variants", "late"] } });
    });

    it("stops after three mirror writes and leaves the compatibility write committed", async () => {
      await publishedOwner(both);
      const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
      let round = 0;
      beforePut = async (id) => {
        if (id === externalId) store.set(internalId, { ...store.get(internalId), last_name: `Other ${round++}` });
      };
      await edit({ first_name: "A" });
      beforePut = undefined;
      expect(puts.map(({ id }) => id)).toEqual([internalId, externalId, externalId, externalId]);
      expect(warn.mock.calls.flat().join(" ")).toContain("dual-write mirror kept racing other writes");
      expect(warn.mock.calls.flat().join(" ")).not.toContain(externalId);
      expect(store.get(internalId)).toMatchObject({ first_name: "A", last_name: "Other 2" });
      expect(store.get(externalId)).toMatchObject({ first_name: "A", last_name: "Other 1" });
      configure("dual-write");
      await edit({ first_name: "C" });
      await expectEqualPresentation();
    });

    it.each(["read", "write"] as const)("fails the request but keeps the compatibility write when the repair %s fails", async (step) => {
      await publishedOwner(both);
      const read = vi.mocked(UserMetadata.getUserMetadata).getMockImplementation()!;
      vi.mocked(UserMetadata.getUserMetadata).mockImplementation(async (...args) => {
        if (step === "read" && args[0] === internalId && puts.some(({ id }) => id === externalId)) throw new Error("repair unavailable");
        return read(...args);
      });
      beforePut = async (id) => {
        if (id !== externalId) return;
        if (step === "write" && puts.some((put) => put.id === externalId)) throw new Error("repair unavailable");
        store.set(internalId, { ...store.get(internalId), last_name: "Other" });
      };
      await expect(edit({ first_name: "A" })).rejects.toThrow("repair unavailable");
      beforePut = undefined;
      vi.mocked(UserMetadata.getUserMetadata).mockImplementation(read);
      expect(store.get(internalId)).toMatchObject({ first_name: "A", last_name: "Other" });
      configure("dual-write");
      await edit({ first_name: "A" });
      await expectEqualPresentation();
    });
  });

  it.each([false, true].flatMap((mapped) => (["meta", "profile", "field"] as const).map((route) => ({ mapped, route }))))(
    "rejects null identity keys in $route PUT without losing linked fallback (mapped=$mapped)", async ({ mapped, route }) => {
      install({ mapped, linked: true, source: "internal" });
      const field = route === "meta" ? "google_id" : "phone_number";
      const linkedValue = route === "meta" ? "g-linked" : "+15550000000";
      store.set("linked-recipe", { [field]: linkedValue });
      await publish();
      configure("dual-write");
      const deps: Parameters<typeof handleUpdateUser>[0] = {
        pluginConfig: getPluginConfig()!,
        stConfig: {} as Parameters<typeof handleUpdateUser>[0]["stConfig"],
        telemetryClient: { recordEvent: vi.fn(), recordSuccess: vi.fn(), recordError: vi.fn() },
      };
      const handler = route === "meta" ? handleUpdateUserMeta()
        : route === "profile" ? handleUpdateUser(deps) : handleUpdateUserField(deps);
      const patch = { [field]: null };
      const body = route === "meta" ? { meta: patch } : route === "profile" ? { data: patch } : { value: null };
      const result = await handler({
        getJSONBody: async () => body,
        getKeyValueFromQuery: (key: string) => key === "field" ? field : undefined,
      } as Parameters<typeof handler>[0], {} as Parameters<typeof handler>[1], {
        getUserId: () => user.id,
        getTenantId: () => "public",
      } as Parameters<typeof handler>[2], {});
      expect(result).toEqual({ status: "ERROR", code: 403, message: `field is not writable: ${field}` });
      expect(puts).toEqual([]);
      expect((await inspectUserPresentationMetadata(user.id)).combinedMetadata[field]).toBe(linkedValue);
      configure("canonical");
      expect((await inspectUserPresentationMetadata(user.id)).combinedMetadata[field]).toBe(linkedValue);
    },
  );

  describe("mirror failures", () => {
    function failSdkWrites() {
      beforePut = async (id) => {
        if (id === externalId) throw new Error("mirror unavailable");
      };
    }

    it.each([
      { name: "profile edit", run: () => updateUserPresentationMetadata(externalId, { first_name: "Edited" }) },
      { name: "app variant", run: () => recordRowndAppVariantForUser(externalId, "green", {}, "public") },
      { name: "email selector", run: () => updatePrimaryUserMetadata(externalId, { rownd_email_recipe_user_ids: { public: "linked-recipe" } }) },
    ])("fails the $name write, leaves compatibility reads unaffected and re-converges on replay", async ({ run }) => {
      install({ mapped: true, linked: true, source: "internal" });
      await publish();
      const published = structuredClone(store);
      configure("compatibility");
      await run();
      const compatibilityOracle = await projections("compatibility");

      install({ mapped: true, linked: true, source: "internal" }, published);
      configure("dual-write");
      const sdkBefore = structuredClone(store.get(externalId));
      failSdkWrites();
      await expect(run()).rejects.toThrow("mirror unavailable");
      beforePut = undefined;
      expect(store.get(externalId)).toEqual(sdkBefore);
      expect(await projections("compatibility")).toEqual(compatibilityOracle);

      configure("dual-write");
      await run();
      expect(await projections("compatibility")).toEqual(compatibilityOracle);
      await expectEqualPresentation();
    });

    it("leaves an unpublished owner no worse for a later copy", async () => {
      install({ mapped: true, linked: true, source: "internal" });
      configure("dual-write");
      await updateUserPresentationMetadata(externalId, { first_name: null, custom: { next: true } });
      await recordRowndAppVariantForUser(externalId, "green", {}, "public");
      const before = await projections("compatibility");
      // Every key a mirror wrote already holds its published value, so the copy only adds.
      const sdkBeforeCopy = structuredClone(store.get(externalId)!);
      await publish();
      for (const [key, value] of Object.entries(sdkBeforeCopy)) expect(store.get(externalId)?.[key]).toEqual(value);
      expect(await projections("compatibility")).toEqual(before);
      await expectEqualPresentation();
    });
  });

  describe("app variants recorded as separate keys", () => {
    const variantWriters = [
      { name: "account-wide", run: (id: string) => recordRowndAppVariantForUser(id, "green", {}, "public") },
      { name: "tenant with a list", run: (id: string) => recordRowndAppVariantForUser(id, "blue", {}, "other") },
      { name: "tenant without a list", unscoped: true, run: (id: string) => recordRowndAppVariantForUser(id, "green", {}, "other") },
    ];
    const withoutTenantLists = (records: Store) => {
      for (const metadata of records.values()) {
        const attributes = metadata.original_rownd_user?.attributes;
        if (attributes) delete attributes["rownd:app_variants_by_tenant"];
      }
      return records;
    };

    it.each(fixtures.flatMap((entry) => variantWriters.map((writer) => ({ ...entry, writer: writer.name }))))(
      "presents what original storage presents: $writer (mapped=$mapped, linked=$linked, source=$source)", async (entry) => {
        const writer = variantWriters.find(({ name }) => name === entry.writer)!;
        const seeded = () => writer.unscoped ? withoutTenantLists(seed(entry)) : seed(entry);
        install(entry, seeded());
        await publish();
        const published = structuredClone(store);
        configure("compatibility");
        await writer.run(user.id);
        const oracle = await projections("compatibility");

        for (const mode of ["compatibility", "dual-write"] as const) {
          install(entry, structuredClone(published));
          puts = [];
          configure(mode, "keys");
          await writer.run(user.id);
          for (const { patch } of puts) expect(patch).not.toHaveProperty("original_rownd_user");
          expect(await projections("compatibility")).toEqual(oracle);
          if (mode === "dual-write") expect(await projections("canonical")).toEqual(oracle);
          // An instance still storing originals reads the keys and records nothing new.
          puts = [];
          configure(mode, "original");
          await writer.run(user.id);
          expect(puts.filter(({ patch }) => Object.prototype.hasOwnProperty.call(patch, "original_rownd_user"))).toEqual([]);
        }
      },
    );

    const presentedVariants = async () =>
      (await projections("compatibility")).profiles[0]!.attributes?.["rownd:app_variants"];

    it("keeps an original another writer publishes while the variant write is in flight", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      await publish();
      configure("dual-write", "keys");
      const newer = { ...originalFor(externalId, "Published first"),
        attributes: { "rownd:app_variants": ["blue"] } };
      beforePut = async (id) => {
        if (id !== internalId) return;
        beforePut = undefined;
        // The other writer publishes its original to both records itself.
        for (const record of [internalId, externalId]) store.set(record, { ...store.get(record), original_rownd_user: newer });
      };
      await recordRowndAppVariantForUser(externalId, "green", {}, "public");
      expect(store.get(internalId)?.original_rownd_user).toEqual(newer);
      expect(await presentedVariants()).toEqual(["blue", "green"]);
      await expectEqualPresentation();
    });

    it("keeps a recorded variant when a later writer replaces the original from an older read", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      await publish();
      const older = structuredClone(store.get(internalId)!.original_rownd_user!);
      configure("dual-write", "keys");
      await recordRowndAppVariantForUser(externalId, "green", {}, "public");
      store.set(internalId, { ...store.get(internalId), original_rownd_user: older });
      expect(await presentedVariants()).toEqual(["blue", "green"]);
    });

    it("keeps both variants when two sign-ins record different variants at once", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      await publish();
      configure("dual-write", "keys");
      let release!: () => void;
      let reached!: () => void;
      const released = new Promise<void>((resolve) => { release = resolve; });
      const held = new Promise<void>((resolve) => { reached = resolve; });
      beforePut = async (id, patch) => {
        if (id !== internalId || !Object.prototype.hasOwnProperty.call(patch, appVariantKey("other", "blue"))) return;
        reached();
        await released;
      };
      const first = recordRowndAppVariantForUser(externalId, "blue", {}, "other");
      await Promise.race([held, first.then(() => { throw new Error("the first write missed the barrier"); })]);
      await recordRowndAppVariantForUser(externalId, "green", {}, "public");
      release();
      await first;
      beforePut = undefined;
      const profiles = (await projections("compatibility")).profiles;
      expect(profiles.map((profile) => profile.attributes?.["rownd:app_variants"])).toEqual([["blue", "green"], ["green", "blue"]]);
      await expectEqualPresentation();
    });

    it("never writes an original, not even the SDK record's copy", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      await publish();
      // The SDK record lags the primary, which a key-mode sign-in must not "repair".
      store.set(externalId, { ...store.get(externalId), original_rownd_user: originalFor(externalId, "Newer on SDK") });
      configure("dual-write", "keys");
      puts = [];
      await recordRowndAppVariantForUser(externalId, "green", {}, "public");
      await recordRowndAppVariantForUser(externalId, "green", {}, "public");
      expect(puts.map(({ id, patch }) => ({ id, keys: Object.keys(patch) }))).toEqual([
        { id: internalId, keys: [appVariantKey("public", "green")] },
        { id: externalId, keys: [appVariantKey("public", "green")] },
      ]);
    });

    it("keeps a tenant's list fixed when the account-wide list later grows", async () => {
      const fixture: Fixture = { mapped: true, linked: false, source: "internal" };
      const recordBoth = async (storage: RowndAppVariantStorage) => {
        install(fixture, withoutTenantLists(seed(fixture)));
        await publish();
        configure("dual-write", storage);
        await recordRowndAppVariantForUser(externalId, "green", {}, "other");
        await recordRowndAppVariantForUser(externalId, "red", {}, "public");
        return projections("compatibility");
      };
      const oracle = await recordBoth("original");
      expect(oracle.profiles.map((profile) => profile.attributes?.["rownd:app_variants"]))
        .toEqual([["blue", "red"], ["blue", "green"]]);
      expect(await recordBoth("keys")).toEqual(oracle);
    });

    it("adds a donor's recorded key to the owner's canonical overlay for that scope", async () => {
      install({ mapped: false, linked: false, source: "internal" });
      store.set(internalId, { ...store.get(internalId), rownd_app_variants: { public: ["blue"] } });
      configure("canonical");
      puts = [];
      await mergeDonorMetadataIntoCanonicalOwner({ primaryUserId: internalId, userContext: {},
        donorMetadata: { [appVariantKey("public", "green")]: true, [appVariantKey("other", "red")]: true,
          [appVariantKey("third", "green")]: true, rownd_app_variants: { third: ["blue"] } } });
      expect(puts).toEqual([{ id: internalId, patch: {
        rownd_app_variants: { public: ["blue", "green"], third: ["blue", "green"] },
        [appVariantKey("public", "green")]: true, [appVariantKey("other", "red")]: true, [appVariantKey("third", "green")]: true } }]);
    });

    it("copies keys held on other records to the SDK record on replay", async () => {
      install({ mapped: true, linked: true, source: "alias" });
      await publish();
      store.set("linked-recipe", { ...store.get("linked-recipe"), [appVariantKey("public", "green")]: true });
      configure("dual-write", "keys");
      puts = [];
      await recordRowndAppVariantForUser(externalId, "green", {}, "public");
      expect(puts).toEqual([{ id: externalId, patch: { [appVariantKey("public", "green")]: true } }]);
      await expectEqualPresentation();
    });

    it("ignores malformed keys", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      await publish();
      const before = await projections("compatibility");
      for (const key of ["rownd_app_variant:other", "rownd_app_variant:other:", "rownd_app_variant:%E0%A4:x", "rownd_app_variant:a:b:c"]) {
        store.set(internalId, { ...store.get(internalId), [key]: true });
      }
      store.set(internalId, { ...store.get(internalId), [appVariantKey("third", "green")]: "yes" });
      const after = await projections("compatibility");
      expect(after.profiles.map((profile) => profile.attributes)).toEqual(before.profiles.map((profile) => profile.attributes));
    });

    it("rejects the key prefix even for a schema-writable field", () => {
      const key = appVariantKey("public", "green");
      init({ disableRowndUserMigration: true, schema: { ...schema, [key]: { display_name: "Key", type: "string", user_visible: true } } });
      expect(canUpdateUserDataField(key)).toBe(false);
    });

    it("rejects an unknown storage setting", () => {
      expect(() => init({ disableRowndUserMigration: true, appVariantStorage: "attributes" as RowndAppVariantStorage }))
        .toThrow("appVariantStorage must be original or keys in plugin config");
    });

    it("hides recorded variant keys from profile meta and client writes", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      await publish();
      configure("dual-write", "keys");
      await recordRowndAppVariantForUser(externalId, "green", {}, "public");
      const key = appVariantKey("public", "green");
      for (const mode of ["compatibility", "canonical"] as const) {
        expect((await projections(mode)).profiles[0]!.meta).not.toHaveProperty(key);
      }
      configure("compatibility");
      expect(canUpdateUserDataField(key)).toBe(false);
    });

    it("folds recorded keys into the overlay when canonical mode records a variant", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      await publish();
      configure("dual-write", "keys");
      await recordRowndAppVariantForUser(externalId, "green", {}, "public");
      configure("canonical");
      puts = [];
      await recordRowndAppVariantForUser(externalId, "blue", {}, "other");
      expect(puts).toEqual([{ id: externalId, patch: { rownd_app_variants: { other: ["green", "blue"] } } }]);
    });
  });

  describe("saving the current verified email", () => {
    const saveCurrentEmail = (id: string) => startPendingEmailVerification({
      userId: id, recipeUserId: SuperTokens.convertToRecipeUserId(internalId), email: "owner@example.com",
      tenantId: "public", pendingVerificationId: "pending-id", initiatingSessionHandle: "handle", userContext: {},
    });

    it.each(["compatibility", "dual-write"] as const)("writes nothing once the email is published (%s)", async (mode) => {
      install({ mapped: true, linked: false, source: "internal" });
      configure(mode);
      await saveCurrentEmail(externalId);
      puts = [];
      await saveCurrentEmail(externalId);
      expect(puts).toEqual([]);
    });

    it("lets a concurrent email change win when the original must be republished", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      configure("compatibility");
      const read = vi.mocked(UserMetadata.getUserMetadata).getMockImplementation()!;
      let reads = 0;
      vi.mocked(UserMetadata.getUserMetadata).mockImplementation(async (...args) => {
        const result = await read(...args);
        // Just before the fresh read, another request completes a change to a new email.
        if (args[0] === internalId && ++reads === 2) {
          const primary = store.get(internalId)!;
          store.set(internalId, { ...primary, rownd_email_recipe_user_ids: { public: "linked-recipe" },
            rownd_email_recipe_user_id: "linked-recipe",
            original_rownd_user: { ...primary.original_rownd_user!,
              data: { ...primary.original_rownd_user!.data, email: "linked@example.com" },
              verified_data: { ...primary.original_rownd_user!.verified_data, email: "linked@example.com" } } });
        }
        return result;
      });
      await saveCurrentEmail(externalId);
      expect(store.get(internalId)).toMatchObject({ rownd_email_recipe_user_ids: { public: "linked-recipe" },
        original_rownd_user: { data: { email: "linked@example.com" }, verified_data: { email: "linked@example.com" } } });
    });

    it("leaves the original alone when another tenant's email change completes meanwhile", async () => {
      install({ mapped: true, linked: true, source: "internal" });
      configure("compatibility");
      const primary = store.get(internalId)!;
      // The shared original already shows the other tenant's newer email; this save would restore the old one.
      store.set(internalId, { ...primary, rownd_email_metadata_version: 1,
        rownd_email_recipe_user_ids: { public: internalId, other: "other-recipe" },
        original_rownd_user: { ...primary.original_rownd_user!,
          data: { ...primary.original_rownd_user!.data, email: "other@example.com" },
          verified_data: { ...primary.original_rownd_user!.verified_data, email: "other@example.com" } } });
      const read = vi.mocked(UserMetadata.getUserMetadata).getMockImplementation()!;
      let reads = 0;
      vi.mocked(UserMetadata.getUserMetadata).mockImplementation(async (...args) => {
        const result = await read(...args);
        // Completing this tenant's change moves only its selector; the original already matches.
        if (args[0] === internalId && ++reads === 2) {
          store.set(internalId, { ...store.get(internalId),
            rownd_email_recipe_user_ids: { public: "linked-recipe", other: "other-recipe" } });
        }
        return result;
      });
      await saveCurrentEmail(externalId);
      expect(store.get(internalId)?.original_rownd_user?.verified_data).toMatchObject({ email: "other@example.com" });
    });

    it("repairs a failed mirror even when the retry also clears pending state", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      await publish();
      configure("dual-write");
      beforePut = async (id) => {
        if (id === externalId) throw new Error("mirror unavailable");
      };
      await expect(saveCurrentEmail(externalId)).rejects.toThrow("mirror unavailable");
      beforePut = undefined;
      configure("dual-write");
      await startPendingEmailVerification({
        userId: externalId, recipeUserId: SuperTokens.convertToRecipeUserId(internalId), email: "next@example.com",
        tenantId: "public", pendingVerificationId: "next-id", initiatingSessionHandle: "handle", userContext: {},
      });
      configure("dual-write");
      await saveCurrentEmail(externalId);
      await expectEqualPresentation();
    });

    it("leaves a concurrently replaced pending change usable", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      configure("compatibility");
      await saveCurrentEmail(externalId);
      const pending = { id: "p", field: "email", value: "x@example.com", tenantId: "public", status: "PENDING",
        created_at: "2026-01-01T00:00:00Z" } as RowndPendingVerification;
      store.set(internalId, { ...store.get(internalId), rownd_pending_verification: [pending] });
      const read = vi.mocked(UserMetadata.getUserMetadata).getMockImplementation()!;
      let reads = 0;
      vi.mocked(UserMetadata.getUserMetadata).mockImplementation(async (...args) => {
        const result = await read(...args);
        if (args[0] === internalId && ++reads === 2) {
          store.set(internalId, { ...store.get(internalId), rownd_pending_verification: [{ ...pending, id: "newer" }] });
        }
        return result;
      });
      vi.mocked(EmailVerification.revokeEmailVerificationTokens).mockClear();
      await saveCurrentEmail(externalId);
      expect(store.get(internalId)?.rownd_pending_verification).toMatchObject([{ id: "newer" }]);
      expect(EmailVerification.revokeEmailVerificationTokens).not.toHaveBeenCalled();
    });

    it("mirrors again when an earlier mirror of the same save failed", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      await publish();
      configure("dual-write");
      beforePut = async (id) => {
        if (id === externalId) throw new Error("mirror unavailable");
      };
      await expect(saveCurrentEmail(externalId)).rejects.toThrow("mirror unavailable");
      beforePut = undefined;
      configure("dual-write");
      await saveCurrentEmail(externalId);
      await expectEqualPresentation();
      puts = [];
      await saveCurrentEmail(externalId);
      expect(puts).toEqual([]);
    });

    it("starts a different email change without writing the rest of the record", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      configure("compatibility");
      puts = [];
      await startPendingEmailVerification({
        userId: externalId, recipeUserId: SuperTokens.convertToRecipeUserId(internalId), email: "next@example.com",
        tenantId: "public", pendingVerificationId: "pending-id", initiatingSessionHandle: "handle", userContext: {},
      });
      expect(puts.map(({ id, patch }) => ({ id, keys: Object.keys(patch).sort() }))).toEqual([
        { id: internalId, keys: ["rownd_email_metadata_version", "rownd_pending_verification"] },
      ]);
    });

    it("does not write back keys another request changed meanwhile", async () => {
      install({ mapped: true, linked: false, source: "internal" });
      configure("compatibility");
      await saveCurrentEmail(externalId);
      const read = vi.mocked(UserMetadata.getUserMetadata).getMockImplementation()!;
      let edited = false;
      vi.mocked(UserMetadata.getUserMetadata).mockImplementation(async (...args) => {
        const result = await read(...args);
        if (args[0] === internalId && !edited) {
          edited = true;
          const primary = store.get(internalId)!;
          store.set(internalId, { ...primary, first_name: "Concurrent edit",
            original_rownd_user: { ...primary.original_rownd_user!,
              data: { ...primary.original_rownd_user!.data, email: "changed@example.com" },
              verified_data: { ...primary.original_rownd_user!.verified_data, email: "changed@example.com" } } });
        }
        return result;
      });
      await saveCurrentEmail(externalId);
      expect(store.get(internalId)).toMatchObject({ first_name: "Concurrent edit",
        original_rownd_user: { data: { email: "changed@example.com" }, verified_data: { email: "changed@example.com" } } });
      configure("compatibility");
      expect((await projections("compatibility")).oauth).toMatchObject({ email: "changed@example.com" });
    });

    it.each(fixtures.filter(({ source }) => source !== "internal"))(
      "keeps the selected original's identity and presentation (mapped=$mapped, linked=$linked, source=$source)", async (entry) => {
        install(entry);
        configure("compatibility");
        const before = await projections("compatibility");
        await saveCurrentEmail(user.id);
        const after = await projections("compatibility");
        for (const [index, profile] of after.profiles.entries()) {
          const prior = before.profiles[index]!;
          expect(profile.rownd_user).toBe(prior.rownd_user);
          expect({ ...profile, data: { ...profile.data, email: undefined }, verified_data: {} })
            .toEqual({ ...prior, data: { ...prior.data, email: undefined }, verified_data: {} });
        }
        expect(after.oauth).toMatchObject({ email: "owner@example.com", email_verified: true });
      },
    );
  });

  it.each(["rownd_app_variants", "rownd_profile_authority:first_name", "original_rownd_user"])(
    "rejects profile-writable %s in dual-write mode like canonical mode", (field) => {
      const writableSchema = { ...schema, [field]: { display_name: "Reserved", type: "string" as const, user_visible: true } };
      init({ disableRowndUserMigration: true, metadataMode: "dual-write", schema: writableSchema });
      expect(canUpdateUserDataField(field)).toBe(false);
      init({ disableRowndUserMigration: true, schema: writableSchema });
      expect(canUpdateUserDataField(field)).toBe(true);
    },
  );
});
