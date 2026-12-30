import { createHash } from "node:crypto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SuperTokens from "supertokens-node";
import UserMetadata from "supertokens-node/recipe/usermetadata";
import Session from "supertokens-node/recipe/session";
import ThirdParty from "supertokens-node/recipe/thirdparty";
import { LoginMethod, User as SuperTokensUserFixture } from "supertokens-node/lib/build/user";
import {
  assertNoDisconnectedSignInMethods,
  assertNoDisconnectedSignInMethodsAtInternalOwner,
  checkSignInMethodAuthentication,
  checkSignInMethodRefresh,
  assertSignInIdentityNotIndexed,
  assertSignInMethodLinkAllowed,
  assertSignInMethodTenantAssociationAllowed,
  getDisconnectedSignInMethods,
  isDisconnectedSignInMethodMetadataKey,
  inspectSignInMethodPolicy,
  recordDisconnectedSignInMethod,
  completeDisconnectedSignInMethod,
  repairSignInMethodPolicy,
  signInIdentityHash,
} from "./disconnected-sign-in-identities";
import { reconciliationReadRevision, withReadOnlyReconciliationReads, withReconciliationReads } from "./reconciliation-reads";
import { buildConfiguredSessionClaims, buildRowndUserMetadata, combineLinkedMetadata, getCombinedUserMetadata,
  isInternalMetadataField, mapRowndUserToSuperTokens, mergeMissingProfileMetadata, updatePrimaryUserMetadata } from "./rownd-compatibility";
import { previewReconciliation } from "./reconcile-preview";
import { createMissingLoginMethod, importUser, reconcileRowndUserWithExistingLoginMethods, updateUserData, updateUserMetadata } from "./supertokens-repository";
import type { JsonRecord } from "./utils";
import { fetchAdministrativeMigrationSource } from "./migration-email";
import { prepareOwnerConsolidation } from "./migration-consolidation";
import { setRowndClient } from "./rownd-repository";
import { getPluginConfig, setPluginConfig } from "./config";
import { OWNER_PLAN_KEY, readOwnerPlanCheckpoint, type OwnerPlanCheckpoint } from "./migration-owner-plan";

type User = NonNullable<Awaited<ReturnType<typeof SuperTokens.getUser>>>;
const recipe = (id: string) => SuperTokens.convertToRecipeUserId(id);
async function assertSignInMethodAuthenticationAllowed(...input: Parameters<typeof checkSignInMethodAuthentication>) {
  const { gate, method } = await checkSignInMethodAuthentication(...input);
  const policy = gate.policy?.methods ?? [];
  return method ? { method, policy } : { policy };
}
const thirdparty = (id = "google-old", providerId = "google", subject = "subject", tenantIds = ["public"]) =>
  new LoginMethod({ recipeId: "thirdparty", recipeUserId: id, thirdParty: { id: providerId, userId: subject },
    email: "old@example.com", verified: true, tenantIds, timeJoined: 1 });
const passwordless = () => new LoginMethod({ recipeId: "passwordless", recipeUserId: "owner", email: "retained@example.com",
  verified: true, tenantIds: ["public"], timeJoined: 0 });
const user = (id: string, loginMethods: User["loginMethods"], primary = true) => new SuperTokensUserFixture({ id, isPrimaryUser: primary,
  timeJoined: 0, tenantIds: [...new Set(loginMethods.flatMap((method) => method.tenantIds))],
  emails: loginMethods.flatMap((method) => method.email ? [method.email] : []), phoneNumbers: [],
  thirdParty: loginMethods.flatMap((method) => method.thirdParty ? [method.thirdParty] : []), webauthn: { credentialIds: [] },
  loginMethods: loginMethods.map((method) => ({ recipeId: method.recipeId, recipeUserId: method.recipeUserId.getAsString(),
    tenantIds: method.tenantIds, email: method.email, phoneNumber: method.phoneNumber, thirdParty: method.thirdParty,
    verified: method.verified, timeJoined: method.timeJoined })),
});
const input = { userId: "owner", tenantId: "public", recipeUserId: "google-old", providerId: "google", providerUserId: "subject" };
const record = { userId: input.userId, tenantId: input.tenantId, recipeUserId: input.recipeUserId,
  providerId: input.providerId, identityHash: signInIdentityHash(input), version: 1 };

describe("owner-scoped disconnected sign-in policy", () => {
  let owners: Map<string, User>;
  let records: Map<string, JsonRecord>;
  let mappings: Map<string, string>;

  beforeEach(() => {
    owners = new Map([["owner", user("owner", [passwordless(), thirdparty()])]]);
    records = new Map();
    mappings = new Map();
    vi.spyOn(SuperTokens, "getUserIdMapping").mockImplementation(async ({ userId, userIdType }) => {
      const match = (userIdType !== "EXTERNAL" && [...mappings].find(([id]) => userId === id)) ||
        (userIdType !== "SUPERTOKENS" && [...mappings].find(([, alias]) => userId === alias));
      return match ? { status: "OK", superTokensUserId: match[0], externalUserId: match[1], externalUserIdInfo: undefined } : { status: "UNKNOWN_MAPPING_ERROR" };
    });
    vi.spyOn(SuperTokens, "getUser").mockImplementation(async (id) => {
      const internal = [...mappings].find(([, alias]) => alias === id)?.[0] ?? id;
      const entry = [...owners].find(([ownerId, graph]) => ownerId === internal ||
        graph.loginMethods.some((method) => method.recipeUserId.getAsString() === internal));
      return entry ? user(mappings.get(entry[0]) ?? entry[0], entry[1].loginMethods, entry[1].isPrimaryUser) : undefined;
    });
    vi.spyOn(SuperTokens, "listUsersByAccountInfo").mockImplementation(async (tenantId, accountInfo) =>
      [...owners.values()].filter((graph) => graph.loginMethods.some((method) => method.tenantIds.includes(tenantId) &&
        (accountInfo.email ? method.email === accountInfo.email : accountInfo.thirdParty ?
          method.thirdParty?.id === accountInfo.thirdParty.id && method.thirdParty.userId === accountInfo.thirdParty.userId : false))));
    vi.spyOn(UserMetadata, "getUserMetadata").mockImplementation(async (id) => ({ status: "OK", metadata: structuredClone(records.get(id) ?? {}) }));
    vi.spyOn(UserMetadata, "clearUserMetadata").mockImplementation(async (id) => {
      records.delete(id);
      return { status: "OK" };
    });
    vi.spyOn(UserMetadata, "updateUserMetadata").mockImplementation(async (id, update) => {
      const metadata = { ...records.get(id), ...structuredClone(update) };
      for (const [key, value] of Object.entries(metadata)) if (value === null) delete metadata[key];
      records.set(id, metadata);
      return { status: "OK", metadata };
    });
  });

  afterEach(() => { setRowndClient(undefined); vi.restoreAllMocks(); });

  const checkpoint = async () => {
    await recordDisconnectedSignInMethod(input);
    const key = Object.keys(records.get("owner")!).find(isDisconnectedSignInMethodMetadataKey)!;
    return { key, value: records.get("owner")![key] };
  };

  it("preserves legacy behavior without policy and accepts retained authentication", async () => {
    await expect(getDisconnectedSignInMethods("owner")).resolves.toEqual([]);
    await expect(assertNoDisconnectedSignInMethods("owner")).resolves.toBeUndefined();
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("google-old"), "public")).resolves.toEqual({ policy: [] });
    await checkpoint();
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("owner"), "public")).resolves.toMatchObject({
      policy: [record], method: { recipeId: "passwordless" },
    });
    await expect(assertNoDisconnectedSignInMethods("owner")).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
  });

  it("leaves absent-owner handling to the SDK when no policy exists", async () => {
    mappings.set("absent", "orphan");
    await expect(assertNoDisconnectedSignInMethods("orphan")).resolves.toBeUndefined();
    await expect(assertSignInMethodAuthenticationAllowed("orphan", recipe("absent"), "public")).resolves.toEqual({ policy: [] });
  });

  it("does not read Core when the existing presentation snapshot has no policy", async () => {
    owners.set("owner", user("owner", [thirdparty("owner")]));
    const context = {};
    expect(await assertSignInMethodAuthenticationAllowed("owner", recipe("owner"), "public", context, {
      presence: { user: owners.get("owner"), primaryUserId: "owner", primaryMetadata: {} },
    })).toEqual({ policy: [] });
    expect(SuperTokens.getUser).not.toHaveBeenCalled();
    expect(SuperTokens.getUserIdMapping).not.toHaveBeenCalled();
    expect(UserMetadata.getUserMetadata).not.toHaveBeenCalled();
    await recordDisconnectedSignInMethod({ ...input, recipeUserId: "owner" }, context);
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("owner"), "public", context)).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
  });

  it("returns the final protected-method snapshot without caching it across decisions", async () => {
    await checkpoint();
    const decision = await assertSignInMethodAuthenticationAllowed("owner", recipe("owner"), "public");
    expect(decision.policy).toEqual([record]);
    expect(decision.method?.recipeUserId.getAsString()).toBe("owner");
    decision.policy.length = 0;
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("google-old"), "public")).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
  });

  it("checks pinned historical owners on the strict policy path", async () => {
    const { key, value } = await checkpoint();
    owners.delete("owner");
    owners.set("survivor", user("survivor", [thirdparty("survivor", "apple", "separate")]));
    const plan: OwnerPlanCheckpoint = {
      version: 2, id: "pinned-owner-plan", sourceId: "rownd", target: "survivor", status: "READY", cursor: 0,
      candidates: [{ rownd_user_id: "rownd", supertokens_user_id: "survivor" }], absentAliases: [],
      recipes: [{ id: "owner", identity: "donor", verified: true }, { id: "survivor", identity: "survivor", verified: true }],
      aliases: [{ id: "rownd", to: "survivor" }],
      initial: { graph: [{ id: "owner", owner: "owner", primary: true }, { id: "survivor", owner: "survivor", primary: true }],
        mappings: [{ id: "owner" }, { id: "survivor" }], markers: ["owner", "survivor", "rownd"].map((id) => ({ id, values: {} })), verifications: [] },
      operations: [{ kind: "detach", id: "owner" }, { kind: "link", id: "owner" }, { kind: "create_mapping", id: "survivor", alias: "rownd" }],
    };
    const survivorRecord = { ...record, userId: "survivor" };
    records.set("survivor", { [OWNER_PLAN_KEY]: plan, [key]: survivorRecord });
    expect(readOwnerPlanCheckpoint(records.get("survivor")!)).toEqual(plan);
    await expect(assertSignInMethodAuthenticationAllowed("survivor", recipe("survivor"), "public")).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
    expect(records.get("owner")![key]).toEqual(value);
    expect(records.get("survivor")![key]).toEqual(survivorRecord);

    // Only the pinned owner's row still holds a valid record for this identity.
    vi.spyOn(console, "error").mockImplementation(() => {});
    owners.set("survivor", user("survivor", [thirdparty("survivor", "apple", "separate"), thirdparty("google-new")]));
    records.set("survivor", { [OWNER_PLAN_KEY]: plan, rownd_disconnected_sign_in_identity_bad: {} });
    await expect(checkSignInMethodRefresh("survivor", recipe("google-new"), "public", {})).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
    await expect(checkSignInMethodRefresh("survivor", recipe("survivor"), "public", {})).resolves.toBeUndefined();
  });

  it("writes a hashed top-level owner checkpoint and is idempotent after credential removal", async () => {
    const { key } = await checkpoint();
    expect(key).toMatch(/^rownd_disconnected_sign_in_identity_[a-f0-9]{64}$/);
    expect(key).not.toContain("subject");
    expect(await getDisconnectedSignInMethods("owner")).toEqual([record]);
    expect(records.get("owner")![key]).not.toHaveProperty("providerUserId");
    owners.set("owner", user("owner", [passwordless()]));
    await recordDisconnectedSignInMethod(input);
    expect(UserMetadata.updateUserMetadata).toHaveBeenCalledTimes(2);
    expect(records.has("google-old")).toBe(false);
  });

  it("keeps a deleted credential retryable until explicit completion without clearing suppression", async () => {
    const { key, value } = await checkpoint();
    owners.set("owner", user("owner", [passwordless()]));
    expect(await getDisconnectedSignInMethods("owner")).toEqual([record]);
    await completeDisconnectedSignInMethod(input);
    expect(await getDisconnectedSignInMethods("owner")).toEqual([{ ...record, completed: true }]);
    expect(records.get("owner")![key]).toEqual(value);
    expect(Object.keys(records.get("owner")!).some((field) => field.startsWith("rownd_disconnected_sign_in_identity_completion_"))).toBe(true);
    const writes = vi.mocked(UserMetadata.updateUserMetadata).mock.calls.length;
    await completeDisconnectedSignInMethod(input);
    await recordDisconnectedSignInMethod(input);
    expect(UserMetadata.updateUserMetadata).toHaveBeenCalledTimes(writes);
    await expect(assertNoDisconnectedSignInMethods("owner")).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    owners.set("owner", user("owner", [passwordless(), thirdparty("recreated")]));
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("recreated"), "public")).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
  });

  it("cannot complete an absent checkpoint or a different credential receipt", async () => {
    await expect(completeDisconnectedSignInMethod(input)).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
    await checkpoint();
    await expect(completeDisconnectedSignInMethod({ ...input, recipeUserId: "other-recipe" })).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
    expect(await getDisconnectedSignInMethods("owner")).toEqual([record]);
  });

  it("preserves completion when an earlier intent write resumes after another request completes", async () => {
    const write = vi.mocked(UserMetadata.updateUserMetadata);
    const original = write.getMockImplementation()!;
    let resume!: () => void;
    let signal!: () => void;
    const stalled = new Promise<void>((resolve) => { resume = resolve; });
    const atWrite = new Promise<void>((resolve) => { signal = resolve; });
    let first = true;
    write.mockImplementation(async (...args) => {
      if (first) {
        first = false;
        signal();
        await stalled;
        await original(...args);
        throw new Error("Delayed intent response lost");
      }
      return original(...args);
    });
    const delayed = recordDisconnectedSignInMethod(input).then(() => undefined, (error: unknown) => error);
    await atWrite;
    let completedSnapshot: JsonRecord | undefined;
    try {
      await recordDisconnectedSignInMethod(input);
      await completeDisconnectedSignInMethod(input);
      expect(await getDisconnectedSignInMethods("owner")).toEqual([{ ...record, completed: true }]);
      completedSnapshot = structuredClone(records.get("owner")!);
    } finally {
      resume();
    }
    expect(await delayed).toMatchObject({ message: "Delayed intent response lost" });
    expect(records.get("owner")).toEqual(completedSnapshot);
    expect(await getDisconnectedSignInMethods("owner")).toEqual([{ ...record, completed: true }]);
    const updates = write.mock.calls.filter(([id]) => id === "owner").map(([, update]) => Object.keys(update));
    expect(updates).toHaveLength(3);
    expect(updates.every((keys) => keys.length === 1)).toBe(true);
    expect(updates[0]).toEqual(updates[1]);
    expect(updates[2]![0]).toMatch(/^rownd_disconnected_sign_in_identity_completion_[a-f0-9]{64}$/);
  });

  it.each([{ completed: false }, { completed: null }, { completed: undefined },
    { userId: "other-owner" }, { tenantId: "other" }, { providerId: "other-issuer" },
    { providerUserId: "other-subject" }, { recipeUserId: "other-recipe" }])("rejects malformed or unbound completion markers %j", async (change) => {
    await checkpoint();
    await completeDisconnectedSignInMethod(input);
    const metadata = records.get("owner")!;
    const key = Object.keys(metadata).find((field) => field.startsWith("rownd_disconnected_sign_in_identity_completion_"))!;
    metadata[key] = { ...(metadata[key] as JsonRecord), ...change };
    await expect(getDisconnectedSignInMethods("owner")).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("owner"), "public")).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
  });

  it("rejects an orphaned completion marker without its matching intent", async () => {
    const { key } = await checkpoint();
    await completeDisconnectedSignInMethod(input);
    delete records.get("owner")![key];
    await expect(getDisconnectedSignInMethods("owner")).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
    await expect(assertNoDisconnectedSignInMethods("owner")).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
  });

  it("does not persist new intent when the final proof callback rejects", async () => {
    const beforeCommit = vi.fn(async () => { throw new Error("Initiating session expired"); });
    await expect(recordDisconnectedSignInMethod(input, {}, beforeCommit)).rejects.toThrow("Initiating session expired");
    expect(beforeCommit).toHaveBeenCalledOnce();
    expect(UserMetadata.updateUserMetadata).not.toHaveBeenCalled();
    expect(await getDisconnectedSignInMethods("owner")).toEqual([]);
  });

  it("checks final proof on idempotent intent without replacing the checkpoint", async () => {
    const { key, value } = await checkpoint();
    const beforeCommit = vi.fn(async () => { throw new Error("Reauthentication required"); });
    await expect(recordDisconnectedSignInMethod(input, {}, beforeCommit)).rejects.toThrow("Reauthentication required");
    expect(beforeCommit).toHaveBeenCalledOnce();
    expect(UserMetadata.updateUserMetadata).toHaveBeenCalledTimes(2);
    expect(records.get("owner")![key]).toEqual(value);
  });

  it("keeps identical internal and SDK copies bound to the immutable owner", async () => {
    mappings.set("owner", "rownd-owner");
    await recordDisconnectedSignInMethod({ ...input, userId: "rownd-owner" });
    expect(await getDisconnectedSignInMethods("rownd-owner")).toEqual([record]);
    expect(records.get("rownd-owner")).toEqual(records.get("owner"));
    await expect(assertSignInMethodAuthenticationAllowed("rownd-owner", recipe("rownd-owner"), "public")).resolves.toMatchObject({ policy: [record], method: { recipeId: "passwordless" } });
  });

  it("blocks the same provider subject with a recreated recipe ID", async () => {
    await checkpoint();
    owners.set("owner", user("owner", [passwordless(), thirdparty("google-new")]));
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("google-new"), "public")).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
    await expect(assertSignInMethodLinkAllowed("owner", recipe("google-new"))).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
    await expect(recordDisconnectedSignInMethod({ ...input, recipeUserId: "google-new" })).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
  });

  it("matches exact configured provider namespaces, subjects and tenants", async () => {
    await checkpoint();
    owners.set("owner", user("owner", [passwordless(), thirdparty("namespaced", "google-issuer-b"),
      thirdparty("new-subject", "google", "other-subject"), thirdparty("other-tenant", "google", "subject", ["other"])]));
    for (const [id, tenant] of [["namespaced", "public"], ["new-subject", "public"], ["other-tenant", "other"]]) {
      await expect(assertSignInMethodAuthenticationAllowed("owner", recipe(id!), tenant!)).resolves.toMatchObject({ policy: [record], method: { recipeId: "thirdparty" } });
    }
    await expect(assertSignInMethodTenantAssociationAllowed(recipe("other-tenant"), "public")).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
  });

  it("supports Apple and custom provider checkpoints", async () => {
    for (const providerId of ["apple", "oidc:issuer-a"]) {
      const id = `recipe-${providerId}`;
      owners.get("owner")!.loginMethods.push(thirdparty(id, providerId));
      await recordDisconnectedSignInMethod({ ...input, recipeUserId: id, providerId });
      await expect(assertSignInMethodAuthenticationAllowed("owner", recipe(id), "public")).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
    }
  });

  it("indexes the disconnected subject only in its original tenant and blocks reattachment", async () => {
    await checkpoint();
    await expect(assertSignInIdentityNotIndexed(input)).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
    await expect(assertSignInIdentityNotIndexed({ ...input, tenantId: "other" })).resolves.toBeUndefined();
    owners.set("owner", user("owner", [passwordless()]));
    owners.set("new-owner", user("new-owner", [thirdparty("google-new")], false));
    await expect(assertSignInMethodAuthenticationAllowed("new-owner", recipe("google-new"), "public")).resolves.toEqual({ policy: [] });
    await expect(assertSignInMethodLinkAllowed("owner", recipe("google-new"))).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("google-new"), "public")).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
  });

  it("erases only the deleted owner's entry when a newer live owner disconnects the same identity", async () => {
    await checkpoint();
    const indexId = (await inspectSignInMethodPolicy({ userId: "owner" })).indexes[0]!.indexId;
    owners.delete("owner");
    await expect(assertSignInIdentityNotIndexed(input)).resolves.toBeUndefined();
    owners.set("new-owner", user("new-owner", [thirdparty("google-new")]));
    await recordDisconnectedSignInMethod({ ...input, userId: "new-owner", recipeUserId: "google-new" });
    expect(Object.keys(records.get(indexId)!)).toHaveLength(2);
    await repairSignInMethodPolicy({ userId: "owner", indexId, remove: ["deleted-owner"], dryRun: false });
    expect(Object.keys(records.get(indexId)!)).toHaveLength(1);
    await expect(assertSignInIdentityNotIndexed(input))
      .rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED", ownerId: "new-owner" });
  });

  it("does not lapse a missing user with a remaining owner mapping", async () => {
    await checkpoint();
    owners.delete("owner");
    mappings.set("owner", "still-mapped");
    await expect(assertSignInIdentityNotIndexed(input)).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
    await expect(repairSignInMethodPolicy({ userId: "owner", remove: ["deleted-owner"], dryRun: false }))
      .rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
  });

  it("denies creation of an indexed provider recipe before reconciliation calls Core", async () => {
    await checkpoint();
    const create = vi.spyOn(ThirdParty, "manuallyCreateOrUpdateUser");
    await expect(createMissingLoginMethod({
      recipeId: "thirdparty", thirdPartyId: input.providerId, thirdPartyUserId: input.providerUserId,
      email: "another@example.com", isVerified: true,
    }, input.tenantId, "another-owner", {})).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
    expect(create).not.toHaveBeenCalled();
  });

  it("refuses importing a donor graph's policy or suppressed identity into another owner", async () => {
    await checkpoint();
    owners.set("destination", user("destination", [thirdparty("destination", "apple", "different")]));
    await expect(assertSignInMethodLinkAllowed("destination", recipe("owner"))).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    owners.set("donor", user("donor", [thirdparty("allowed", "apple", "different"), thirdparty("restored")]));
    await expect(assertSignInMethodLinkAllowed("owner", recipe("allowed"))).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
  });

  it("does not inherit linked policy and fails closed for a malformed SDK copy", async () => {
    const { key, value } = await checkpoint();
    records.set("owner", {});
    records.set("google-old", { [key]: value });
    mappings.set("owner", "rownd-owner");
    expect(await getDisconnectedSignInMethods("rownd-owner")).toEqual([]);
    expect((await getCombinedUserMetadata("owner"))[key]).toBeUndefined();
    await expect(assertSignInMethodAuthenticationAllowed("rownd-owner", recipe("google-old"), "public")).resolves.toEqual({ policy: [] });
    records.set("rownd-owner", { [key]: null });
    await expect(getDisconnectedSignInMethods("rownd-owner")).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
    await expect(assertSignInMethodAuthenticationAllowed("rownd-owner", recipe("google-old"), "public"))
      .rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
  });

  it.each([null, {}, [], { userId: "different-owner" }, { tenantId: "" },
    { recipeUserId: 42 }, { providerId: "instant" }, { providerUserId: "different-subject" },
    { completed: true }, { completed: false }, { completed: null }, { completed: "true" }, { completed: undefined }])("fails closed for malformed present policy %j", async (bad) => {
    const { key, value } = await checkpoint();
    records.set("owner", { [key]: bad && !Array.isArray(bad) && Object.keys(bad).length > 0
      ? { ...(value as JsonRecord), ...bad } : bad });
    await expect(getDisconnectedSignInMethods("owner")).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("owner"), "public")).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
    await expect(assertSignInMethodLinkAllowed("owner", recipe("google-old"))).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
    await expect(assertNoDisconnectedSignInMethods("owner")).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
  });

  it("enforces readable future versions without failing retained auth or allowing management", async () => {
    const { key, value } = await checkpoint();
    records.set("owner", { [key]: { ...(value as JsonRecord), version: 2 } });
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("owner"), "public")).resolves.toMatchObject({ policy: [] });
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("google-old"), "public")).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
    await expect(getDisconnectedSignInMethods("owner")).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
    await expect(assertNoDisconnectedSignInMethods("owner")).rejects.toMatchObject({ code: "DISCONNECT_POLICY_INVALID" });
    await expect(repairSignInMethodPolicy({ userId: "owner", remove: ["invalid"], dryRun: false }))
      .resolves.toMatchObject({ keys: [] });
  });

  it("keeps simultaneous checkpoints for different identities", async () => {
    owners.get("owner")!.loginMethods.push(thirdparty("apple", "apple", "apple-subject"));
    await Promise.all([recordDisconnectedSignInMethod(input), recordDisconnectedSignInMethod({ ...input,
      recipeUserId: "apple", providerId: "apple", providerUserId: "apple-subject" })]);
    expect(await getDisconnectedSignInMethods("owner")).toHaveLength(2);
    for (const [, update] of vi.mocked(UserMetadata.updateUserMetadata).mock.calls) expect(Object.keys(update)).toHaveLength(1);
  });

  it("does not invalidate adjacent reconciliation evidence on policy reads, but does after a checkpoint write", async () => {
    await withReconciliationReads(async () => {
      const revision = reconciliationReadRevision();
      expect(await getDisconnectedSignInMethods("owner")).toEqual([]);
      expect(reconciliationReadRevision()).toBe(revision);
      await assertNoDisconnectedSignInMethods("owner");
      expect(reconciliationReadRevision()).toBe(revision);
      await recordDisconnectedSignInMethod(input);
      expect(reconciliationReadRevision()).not.toBe(revision);
      const writtenRevision = reconciliationReadRevision();
      expect(await getDisconnectedSignInMethods("owner")).toEqual([record]);
      expect(reconciliationReadRevision()).toBe(writtenRevision);
    });
  });

  it("checks the later publication snapshot instead of reusing the initial negative gate", async () => {
    const { key, value } = await checkpoint();
    const initial = { user: owners.get("owner"), primaryUserId: "owner", primaryMetadata: {} };
    const check = (primaryMetadata: JsonRecord) => assertSignInMethodAuthenticationAllowed("owner", recipe("google-old"), "public", {},
      { presence: { ...initial, primaryMetadata } });
    await expect(check({})).resolves.toEqual({ policy: [] });
    await expect(check({ [key]: value })).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
  });

  it("rejects reassociation of the expected owner and never moves its policy", async () => {
    const { key, value } = await checkpoint();
    const graph = owners.get("owner")!;
    owners.delete("owner");
    owners.set("other", user("other", graph.loginMethods));
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("owner"), "public")).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
    await expect(assertNoDisconnectedSignInMethods("owner")).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    await expect(assertNoDisconnectedSignInMethodsAtInternalOwner("owner", {}, "other")).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    await expect(recordDisconnectedSignInMethod(input)).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
    expect(records.get("owner")![key]).toEqual(value);
    expect(records.get("other")![key]).toBeUndefined();
    await expect(assertSignInMethodAuthenticationAllowed("other", recipe("google-old"), "public")).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
    owners.set("other", user("other", [thirdparty("survivor", "apple", "separate")]));
    await expect(assertSignInMethodAuthenticationAllowed("other", recipe("survivor"), "public")).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
  });

  it("denies protected owner conflicts without writes during read-only inspection", async () => {
    await checkpoint();
    const graph = owners.get("owner")!;
    owners.delete("owner");
    owners.set("other", user("other", graph.loginMethods));
    const writes = vi.mocked(UserMetadata.updateUserMetadata).mock.calls.length;
    await withReadOnlyReconciliationReads(async () => {
      await expect(assertSignInMethodAuthenticationAllowed("other", recipe("google-old"), "public")).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
      await expect(assertNoDisconnectedSignInMethodsAtInternalOwner("owner", {}, "other")).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    });
    expect(UserMetadata.updateUserMetadata).toHaveBeenCalledTimes(writes);
    expect(records.has("other")).toBe(false);
  });

  it("denies a live reassociated graph without fencing from authentication", async () => {
    const { key } = await checkpoint();
    const graph = owners.get("owner")!;
    owners.delete("owner");
    owners.set("survivor", user("survivor", graph.loginMethods));
    await expect(assertSignInMethodAuthenticationAllowed("survivor", recipe("google-old"), "public")).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
    expect(records.get("survivor")?.[key]).toBeUndefined();
    owners.set("survivor", user("survivor", [thirdparty("fresh", "apple", "fresh-subject")]));
    await expect(assertSignInMethodAuthenticationAllowed("survivor", recipe("fresh"), "public")).resolves.toEqual({ policy: [] });
  });

  it("resolves retired migration aliases without restoring the removed provider", async () => {
    await checkpoint();
    records.set("retired-rownd", { rownd_migration_canonical_target: "owner" });
    await expect(assertNoDisconnectedSignInMethods("retired-rownd")).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("retired-rownd"), "public")).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
  });

  it("does not roll back committed intent after an ambiguous write response", async () => {
    const write = vi.mocked(UserMetadata.updateUserMetadata);
    const original = write.getMockImplementation()!;
    write.mockImplementationOnce(async (...args) => { await original(...args); throw new Error("response lost"); });
    await expect(recordDisconnectedSignInMethod(input)).rejects.toThrow("response lost");
    expect(await getDisconnectedSignInMethods("owner")).toEqual([record]);
    await expect(assertSignInMethodAuthenticationAllowed("owner", recipe("google-old"), "public")).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
    await expect(assertSignInIdentityNotIndexed(input)).resolves.toBeUndefined();
    await recordDisconnectedSignInMethod(input);
    await expect(assertSignInIdentityNotIndexed(input)).rejects.toMatchObject({ code: "SIGN_IN_METHOD_DISCONNECTED" });
  });

  it("protects every reserved prefix key from operational and schema-independent profile writes", async () => {
    vi.spyOn(Session, "getAllSessionHandlesForUser").mockResolvedValue([]);
    const { key, value } = await checkpoint();
    await completeDisconnectedSignInMethod(input);
    const completionField = Object.keys(records.get("owner")!).find((field) => field.startsWith("rownd_disconnected_sign_in_identity_completion_"))!;
    const completion = structuredClone(records.get("owner")![completionField]);
    const unknownKey = "rownd_disconnected_sign_in_identity_future";
    await updatePrimaryUserMetadata("owner", { [key]: null, [completionField]: null, [unknownKey]: {} });
    await updateUserMetadata("owner", { [key]: null, [completionField]: {}, [unknownKey]: null, preference: "keep" });
    await updateUserData("owner", { [key]: null, [completionField]: false, [unknownKey]: {}, preference: "changed" });
    expect(records.get("owner")![key]).toEqual(value);
    expect(records.get("owner")![completionField]).toEqual(completion);
    expect(records.get("owner")![unknownKey]).toBeUndefined();
    expect(isInternalMetadataField(unknownKey)).toBe(true);
    expect(records.get("owner")!.rownd_profile_authoritative_fields).toEqual(["preference"]);
  });

  it("keeps checkpoint authority out of linked merges, external snapshots and configured claims", async () => {
    const { key, value } = await checkpoint();
    const unknownKey = "rownd_disconnected_sign_in_identity_future";
    expect(isInternalMetadataField(unknownKey)).toBe(true);
    const linked = combineLinkedMetadata({ primaryUserId: "owner", primaryMetadata: { [key]: value },
      linkedMetadata: [{ userId: "google-old", metadata: { [key]: null, [unknownKey]: value } }] });
    expect(linked.metadataUpdate).toEqual({});
    expect(linked.combinedMetadata[key]).toEqual(value);
    expect(mergeMissingProfileMetadata({ [key]: value }, { [key]: null, [unknownKey]: value })).toEqual({ [key]: value });
    const imported = buildRowndUserMetadata({ state: "enabled", auth_level: "verified", verified_data: {},
      data: { user_id: "external", [key]: null, [unknownKey]: value },
      meta: { [key]: value, [unknownKey]: null } });
    expect(imported[key]).toBeUndefined();
    expect(imported[unknownKey]).toBeUndefined();
    expect(imported.original_rownd_user).toEqual({ state: "enabled", auth_level: "verified", verified_data: {},
      data: { user_id: "external" }, meta: {} });
    expect(buildConfiguredSessionClaims({ [key]: value }, { schema: {
      [key]: { include_in_session_claims: true }, [unknownKey]: { include_in_session_claims: true },
    } } as any)).toEqual({});
    await updatePrimaryUserMetadata("owner", { [key]: null, [unknownKey]: value });
    expect(records.get("owner")![key]).toEqual(value);
    expect(records.get("owner")![unknownKey]).toBeUndefined();
  });

  it("also excludes separate completion markers from snapshots, linked inheritance and session claims", async () => {
    await checkpoint();
    await completeDisconnectedSignInMethod(input);
    const protectedFields = Object.fromEntries(Object.entries(records.get("owner")!).filter(([key]) => isDisconnectedSignInMethodMetadataKey(key)));
    expect(Object.keys(protectedFields)).toHaveLength(2);
    expect(combineLinkedMetadata({ primaryUserId: "destination", primaryMetadata: {},
      linkedMetadata: [{ userId: "owner", metadata: protectedFields }] }).combinedMetadata).toEqual({});
    expect(mergeMissingProfileMetadata({}, protectedFields)).toEqual({});
    const imported = buildRowndUserMetadata({ state: "enabled", auth_level: "verified", verified_data: {},
      data: { user_id: "external", ...protectedFields }, meta: protectedFields });
    for (const key of Object.keys(protectedFields)) expect(imported[key]).toBeUndefined();
    expect(imported.original_rownd_user).toEqual({ state: "enabled", auth_level: "verified", verified_data: {},
      data: { user_id: "external" }, meta: {} });
    expect(buildConfiguredSessionClaims(protectedFields, { schema: Object.fromEntries(Object.keys(protectedFields)
      .map((key) => [key, { include_in_session_claims: true }])) } as any)).toEqual({});
  });

  it("blocks direct bulk import before HTTP, including a retained-method-only legacy source", async () => {
    await checkpoint();
    mappings.set("owner", "rownd-owner");
    const request = vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error("Unexpected Core import"));
    const source = mapRowndUserToSuperTokens({ state: "enabled", auth_level: "verified", verified_data: {},
      data: { user_id: "rownd-owner", email: "retained@example.com" } });
    await expect(importUser(source, { connectionURI: "http://unused.invalid" })).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    await expect(importUser({ ...source, externalUserId: undefined }, { connectionURI: "http://unused.invalid" })).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    await expect(importUser({ loginMethods: source.loginMethods, userMetadata: {} }, { connectionURI: "http://unused.invalid" })).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    expect(request).not.toHaveBeenCalled();
  });

  it("rejects reserved policy imports before the direct Core request", async () => {
    const { key, value } = await checkpoint();
    await completeDisconnectedSignInMethod(input);
    const completionField = Object.keys(records.get("owner")!).find((field) => field.startsWith("rownd_disconnected_sign_in_identity_completion_"))!;
    const request = vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error("Unexpected Core import"));
    await expect(importUser({ loginMethods: [], userMetadata: { [key]: value } },
      { connectionURI: "http://unused.invalid" })).rejects.toThrow("Reserved sign-in method policy cannot be imported");
    await expect(importUser({ loginMethods: [], userMetadata: { [completionField]: records.get("owner")![completionField] } },
      { connectionURI: "http://unused.invalid" })).rejects.toThrow("Reserved sign-in method policy cannot be imported");
    expect(request).not.toHaveBeenCalled();
  });

  it("reserves reconnect and retired-anchor metadata without treating attempts as disconnect policy", async () => {
    const operational = {
      [`rownd_sign_in_method_reconnect_${signInIdentityHash(input)}`]: { version: 1, attemptId: "attempt", userId: "owner" },
      rownd_retired_primary_anchor: { version: 1, userId: "owner", at: 1 },
    };
    const request = vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error("Unexpected Core import"));
    await updatePrimaryUserMetadata("owner", { ...operational, preference: "kept" });
    expect(records.get("owner")).toEqual({ preference: "kept" });
    expect(mergeMissingProfileMetadata({}, operational)).toEqual({});
    expect(buildConfiguredSessionClaims(operational, { schema: Object.fromEntries(Object.keys(operational)
      .map((key) => [key, { include_in_session_claims: true }])) } as any)).toEqual({});
    expect(Object.keys(operational).some(isDisconnectedSignInMethodMetadataKey)).toBe(false);
    await expect(importUser({ loginMethods: [], userMetadata: operational }, { connectionURI: "http://unused.invalid" }))
      .rejects.toThrow("Reserved sign-in method policy cannot be imported");
    expect(request).not.toHaveBeenCalled();
  });

  it("denies import completion when a checkpoint commits during the Core request", async () => {
    const { key, value } = await checkpoint();
    records.set("owner", {});
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => {
      records.set("owner", { [key]: value });
      return new Response(JSON.stringify({ status: "OK", user: { id: "owner", loginMethods: [{ recipeUserId: "google-old" }] } }), { status: 200 });
    });
    const source = mapRowndUserToSuperTokens({ state: "enabled", auth_level: "verified", verified_data: {},
      data: { user_id: "owner", email: "retained@example.com" } });
    await expect(importUser(source, { connectionURI: "http://unused.invalid" })).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    expect(records.get("owner")![key]).toEqual(value);
    expect(UserMetadata.updateUserMetadata).toHaveBeenCalledTimes(2);
  });

  it("blocks existing-owner reconciliation and returns a blocked preview before mutation", async () => {
    await checkpoint();
    const source = mapRowndUserToSuperTokens({ state: "enabled", auth_level: "verified", verified_data: {},
      data: { user_id: "owner", email: "retained@example.com" } });
    const writes = vi.mocked(UserMetadata.updateUserMetadata).mock.calls.length;
    await expect(reconcileRowndUserWithExistingLoginMethods(source, "public", {})).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    expect(await previewReconciliation({ source, selected: owners.get("owner"), tenantId: "public", restoreMapping: false,
      userContext: {} })).toMatchObject({ status: "BLOCKED", canReconcile: false,
      blockers: [{ code: "DISCONNECT_RESTORATION_BLOCKED" }], proposedActions: [] });
    expect(UserMetadata.updateUserMetadata).toHaveBeenCalledTimes(writes);
  });

  it("refuses consolidation when either the survivor or a donor has policy", async () => {
    await checkpoint();
    owners.set("survivor", user("survivor", [thirdparty("survivor", "apple", "other-subject")]));
    setRowndClient({ validateToken: vi.fn(), fetchUserInfo: vi.fn().mockResolvedValue({ state: "enabled",
      data: { user_id: "rownd", email: "retained@example.com" }, verified_data: { email: true } }) });
    const source = (await fetchAdministrativeMigrationSource("rownd", "public", {}))!;
    for (const target of ["owner", "survivor"]) {
      await expect(prepareOwnerConsolidation({ source, target, tenantId: "public", userContext: {}, ownerIds: ["owner"],
        candidates: [{ rownd_user_id: "rownd", supertokens_user_id: "owner" }] })).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    }
  });

  it("blocks consolidation and authentication when a donor graph changes after discovery", async () => {
    const { key, value } = await checkpoint();
    records.set("owner", {});
    owners.set("survivor", user("survivor", [thirdparty("survivor", "apple", "separate")]));
    setRowndClient({ validateToken: vi.fn(), fetchUserInfo: vi.fn().mockResolvedValue({ state: "enabled", auth_level: "verified",
      data: { user_id: "rownd", email: "retained@example.com" }, verified_data: { email: true } }) });
    const source = (await fetchAdministrativeMigrationSource("rownd", "public", {}))!;
    const read = vi.mocked(UserMetadata.getUserMetadata);
    const original = read.getMockImplementation()!;
    let injected = false;
    read.mockImplementation(async (...args) => {
      const cleanSnapshot = await original(...args);
      if (args[0] === "owner" && !injected) {
        injected = true;
        records.set("owner", { [key]: value });
        const donor = owners.get("owner")!;
        owners.delete("owner");
        owners.set("survivor", user("survivor", [...owners.get("survivor")!.loginMethods, ...donor.loginMethods]));
      }
      return cleanSnapshot;
    });
    await expect(prepareOwnerConsolidation({ source, target: "survivor", tenantId: "public", userContext: {}, ownerIds: ["owner"],
      candidates: [{ rownd_user_id: "rownd", supertokens_user_id: "owner" }] })).rejects.toThrow();
    expect(injected).toBe(true);
    expect(records.get("owner")![key]).toEqual(value);
    expect(records.get("survivor")?.[key]).toBeUndefined();
    expect(owners.get("survivor")!.loginMethods.some((method) => method.recipeUserId.getAsString() === "owner")).toBe(true);
    await expect(assertSignInMethodAuthenticationAllowed("survivor", recipe("survivor"), "public")).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
    expect(records.has("survivor")).toBe(false);
    await expect(assertNoDisconnectedSignInMethodsAtInternalOwner("owner", {}, "survivor")).rejects.toMatchObject({ code: "DISCONNECT_RESTORATION_BLOCKED" });
    owners.set("survivor", user("survivor", [thirdparty("survivor", "apple", "separate")]));
    await expect(assertSignInMethodAuthenticationAllowed("survivor", recipe("survivor"), "public")).rejects.toMatchObject({ code: "DISCONNECT_OWNER_CHANGED" });
  });

  describe("refresh", () => {
    const prefix = "rownd_disconnected_sign_in_identity_";
    const intentKey = prefix + record.identityHash;
    const completionKey = `${prefix}completion_${record.identityHash}`;
    const malformedKey = `${prefix}bad`;
    const indexId = `rownd_dsi:${record.identityHash}`;
    const apple = () => thirdparty("apple", "apple", "apple-subject");
    const denied = { code: "SIGN_IN_METHOD_DISCONNECTED" };
    let events: Array<Record<string, unknown>>;
    let previousConfig: ReturnType<typeof getPluginConfig>;

    beforeEach(() => {
      events = [];
      previousConfig = getPluginConfig();
      owners.set("owner", user("owner", [passwordless(), thirdparty(), apple()]));
      for (const level of ["info", "warn", "error"] as const) {
        vi.spyOn(console, level).mockImplementation((line) => { events.push({ level, ...JSON.parse(String(line)) }); });
      }
    });
    afterEach(() => { setPluginConfig(previousConfig as Parameters<typeof setPluginConfig>[0]); });

    const refresh = (recipeUserId = "google-old", userId = "owner", tenantId = "public") =>
      checkSignInMethodRefresh(userId, recipe(recipeUserId), tenantId, {});
    const patch = (id: string, fields: JsonRecord) => { records.set(id, { ...records.get(id), ...fields }); };
    const inconsistencies = () => events.filter(({ event }) => event === "rownd_disconnect_refresh_inconsistent");
    const expectKept = async (code: string | undefined, ...session: Parameters<typeof refresh>) => {
      await expect(refresh(...session)).resolves.toBeUndefined();
      expect(inconsistencies()).toEqual(code ? [{ level: "error", event: "rownd_disconnect_refresh_inconsistent", code,
        step: "refresh_session", owner_hash: createHash("sha256").update("owner").digest("hex") }] : []);
    };
    const fence = () => ({ [`${prefix}owner_transition_conflict_${createHash("sha256").update("former").digest("hex")}`]:
      { version: 1, userId: "owner", previousOwnerId: "former" } });

    it.each([
      ["a live SSO recipe", () => {}, "google-old", "owner"],
      ["an unresolved recipe ID", () => {}, "ghost", "owner"],
      ["a mapped user", () => { mappings.set("owner", "rownd-owner"); }, "google-old", "rownd-owner"],
      ["conflicting mappings", () => { mappings.set("owner", "rownd-owner"); mappings.set("rownd-owner", "other"); }, "google-old", "rownd-owner"],
    ])("keeps %s without records", async (_name, arrange, recipeId, userId) => {
      arrange();
      await expectKept(undefined, recipeId, userId);
    });

    it("adds no reads for a non-SSO method or an account without records", async () => {
      await recordDisconnectedSignInMethod(input);
      vi.mocked(UserMetadata.getUserMetadata).mockClear();
      vi.mocked(SuperTokens.getUserIdMapping).mockClear();
      await expectKept(undefined, "owner");
      expect(UserMetadata.getUserMetadata).not.toHaveBeenCalled();
      expect(SuperTokens.getUserIdMapping).not.toHaveBeenCalled();
      records.clear();
      vi.mocked(SuperTokens.getUser).mockClear();
      await expectKept(undefined);
      expect(SuperTokens.getUser).toHaveBeenCalledTimes(1);
      // The owner, two other linked recipes, and the identity index.
      expect(UserMetadata.getUserMetadata).toHaveBeenCalledTimes(4);
      expect(SuperTokens.getUserIdMapping).toHaveBeenCalledTimes(1);
    });

    // The index is removed in these cases so that only the owner's records can deny.
    const inconsistentSiblings: Array<[string, () => void]> = [
      ["nothing else", () => {}],
      ["a malformed sibling", () => patch("owner", { [malformedKey]: {} })],
      ["a linked record of another owner", () => patch("apple", { [intentKey]: { ...record, userId: "former" } })],
      ["an owner-transition fence", () => patch("owner", fence())],
      ["a conflicting mapping", () => { mappings.set("owner", "rownd-owner"); mappings.set("rownd-owner", "other"); }],
      ["a malformed index entry", () => records.set(indexId, { rownd_disconnected_sign_in_identity_index: {} })],
    ];
    const confirmed: Array<[string, () => Promise<void> | void, string?]> = [
      ["a pending intent", () => {}],
      ["a completion", () => completeDisconnectedSignInMethod(input)],
      ["an intent for a removed recipe", () => { owners.set("owner", user("owner", [passwordless(), apple()])); }],
      ["the identity under a recreated recipe", () => {
        owners.set("owner", user("owner", [passwordless(), thirdparty("google-new"), apple()]));
      }, "google-new"],
      ["a readable unknown version", () => { records.set("owner", { [intentKey]: { ...record, version: 2 } }); }],
      ["a retired primary anchor", () => {
        records.set("owner", { rownd_retired_primary_anchor: { version: 1, userId: "owner", at: 1 } });
        owners.set("owner", user("owner", [thirdparty(), apple()]));
      }, "owner"],
    ];
    // Contradictory mappings hide a lone anchor from the owner lookup shared with sign-in, so neither path sees it.
    const cases = confirmed.flatMap(([match, arrange, recipeId]) => inconsistentSiblings
      .filter(([sibling]) => match !== "a retired primary anchor" || sibling !== "a conflicting mapping")
      .map(([sibling, add]) => ({ match, arrange, recipeId, sibling, add })));
    it.each(cases)("denies $match alongside $sibling", async ({ arrange, recipeId, add }) => {
      await recordDisconnectedSignInMethod(input);
      records.delete(indexId);
      await arrange();
      add();
      await expect(refresh(recipeId)).rejects.toMatchObject(denied);
      expect(inconsistencies()).toEqual([]);
    });

    it("denies a completion whose intent is gone", async () => {
      await recordDisconnectedSignInMethod(input);
      await completeDisconnectedSignInMethod(input);
      records.delete(indexId);
      delete records.get("owner")![intentKey];
      expect(records.get("owner")).toHaveProperty(completionKey);
      await expect(refresh()).rejects.toMatchObject(denied);
    });

    it("denies when only one of two conflicting owner copies is valid", async () => {
      mappings.set("owner", "rownd-owner");
      await recordDisconnectedSignInMethod({ ...input, userId: "rownd-owner" });
      records.delete(indexId);
      for (const id of ["owner", "rownd-owner"]) {
        const valid = records.get(id);
        records.set(id, { [intentKey]: {} });
        await expect(refresh("google-old", "rownd-owner")).rejects.toMatchObject(denied);
        records.set(id, valid!);
      }
    });

    it("denies a disconnected recipe that the session names by its external ID after removal", async () => {
      await recordDisconnectedSignInMethod(input);
      records.delete(indexId);
      owners.set("owner", user("owner", [passwordless(), apple()]));
      mappings.set("google-old", "external-google");
      await expect(refresh("external-google")).rejects.toMatchObject(denied);
      patch("owner", { [malformedKey]: {} });
      await expect(refresh("external-google")).rejects.toMatchObject(denied);
    });

    it("denies a retired primary recipe whose record is for another tenant, with or without a malformed sibling", async () => {
      const retired = { ...record, tenantId: "other", recipeUserId: "owner",
        identityHash: signInIdentityHash({ ...input, tenantId: "other" }) };
      owners.set("owner", user("owner", [thirdparty(), apple()]));
      records.set("owner", { [prefix + retired.identityHash]: retired });
      await expect(refresh("owner")).rejects.toMatchObject(denied);
      patch("owner", { [malformedKey]: {} });
      await expect(refresh("owner")).rejects.toMatchObject(denied);
    });

    it("keeps a session when the same identity was only disconnected in another tenant", async () => {
      owners.set("owner", user("owner", [passwordless(), thirdparty("google-old", "google", "subject", ["public", "other"]), apple()]));
      await recordDisconnectedSignInMethod({ ...input, tenantId: "other" });
      await expectKept(undefined);
      patch("owner", { [malformedKey]: {} });
      await expectKept("DISCONNECT_POLICY_INVALID");
      await expect(refresh("google-old", "owner", "other")).rejects.toMatchObject(denied);
    });

    it("denies an identity disconnected by a former owner that only a fence names", async () => {
      patch("owner", fence());
      await expectKept("DISCONNECT_OWNER_CHANGED");
      records.set("former", { [intentKey]: { ...record, userId: "former" } });
      await expect(refresh()).rejects.toMatchObject(denied);
      await expect(refresh("apple")).resolves.toBeUndefined();
    });

    it("follows fences between former owners without looping", async () => {
      const conflictKey = (id: string) => `${prefix}owner_transition_conflict_${createHash("sha256").update(id).digest("hex")}`;
      patch("owner", fence());
      records.set("former", { [conflictKey("first")]: { version: 1, userId: "former", previousOwnerId: "first" } });
      records.set("first", { [conflictKey("former")]: { version: 1, userId: "first", previousOwnerId: "former" } });
      await expectKept("DISCONNECT_OWNER_CHANGED");
      patch("first", { [intentKey]: { ...record, userId: "first" } });
      await expect(refresh()).rejects.toMatchObject(denied);
    });

    it("denies the identity a linked former owner disconnected", async () => {
      owners.set("other", user("other", [thirdparty("other", "google", "other-subject")]));
      const factor = { ...input, userId: "other", recipeUserId: "other", providerUserId: "other-subject" };
      await recordDisconnectedSignInMethod(factor);
      records.delete(`rownd_dsi:${signInIdentityHash(factor)}`);
      owners.delete("other");
      owners.set("owner", user("owner", [passwordless(), thirdparty("other", "google", "other-subject"), apple()]));
      await expect(refresh("other")).rejects.toMatchObject(denied);
      await expectKept("DISCONNECT_OWNER_CHANGED", "apple");
    });

    it.each(["compatibility", "dual-write", "canonical"] as const)("applies the same decisions in %s mode", async (metadataMode) => {
      setPluginConfig({ metadataMode } as Parameters<typeof setPluginConfig>[0]);
      mappings.set("owner", "rownd-owner");
      await expectKept(undefined, "google-old", "rownd-owner");
      await recordDisconnectedSignInMethod({ ...input, userId: "rownd-owner" });
      await expect(refresh("google-old", "rownd-owner")).rejects.toMatchObject(denied);
      await expectKept(undefined, "apple", "rownd-owner");
      for (const id of ["owner", "rownd-owner"]) patch(id, { [malformedKey]: {} });
      records.delete(indexId);
      await expect(refresh("google-old", "rownd-owner")).rejects.toMatchObject(denied);
      await expectKept("DISCONNECT_POLICY_INVALID", "apple", "rownd-owner");
    });

    it("denies an interrupted canonical reconnect whose remaining policy is only on the internal owner", async () => {
      setPluginConfig({ metadataMode: "canonical" } as Parameters<typeof setPluginConfig>[0]);
      mappings.set("owner", "rownd-owner");
      await recordDisconnectedSignInMethod({ ...input, userId: "rownd-owner" });
      records.delete(indexId);
      records.set("rownd-owner", { [`rownd_sign_in_method_reconnect_${record.identityHash}`]: { version: 1, attemptId: "attempt",
        userId: "owner", tenantId: "public", providerId: "google", identityHash: record.identityHash,
        disconnectedRecipeUserId: "google-old", startedAt: 1 } });
      await expect(refresh("google-old", "rownd-owner")).rejects.toMatchObject(denied);
      patch("rownd-owner", { [malformedKey]: {} });
      await expect(refresh("google-old", "rownd-owner")).rejects.toMatchObject(denied);
    });

    it.each<[string, string, () => void, string?, string?]>([
      ["a malformed record", "DISCONNECT_POLICY_INVALID", () => patch("owner", { [malformedKey]: {} })],
      ["an owner-transition fence", "DISCONNECT_OWNER_CHANGED", () => patch("owner", fence())],
      ["a linked record of another owner", "DISCONNECT_OWNER_CHANGED", () => patch("google-old", { [intentKey]: { ...record, userId: "former" } })],
      ["an unresolvable recipe ID", "DISCONNECT_OWNER_CHANGED", () => {}, "ghost"],
      ["a tenant the recipe is not in", "DISCONNECT_OWNER_CHANGED", () => {}, "apple", "other"],
    ])("keeps and logs %s without a match", async (_name, code, arrange, recipeId = "apple", tenantId) => {
      await recordDisconnectedSignInMethod(input);
      arrange();
      await expectKept(code, recipeId, "owner", tenantId);
      expect(JSON.stringify(events)).not.toMatch(/google-old|ghost|subject|former|"owner"/);
      if (recipeId === "apple" && !tenantId) {
        await expect(assertSignInMethodAuthenticationAllowed("owner", recipe(recipeId), "public")).rejects.toMatchObject({ code });
      }
    });

    describe("identity index", () => {
      beforeEach(async () => {
        owners.set("other", user("other", [thirdparty("other-google")]));
        owners.set("owner", user("owner", [passwordless(), apple()]));
        await recordDisconnectedSignInMethod({ ...input, userId: "other", recipeUserId: "other-google" });
        owners.set("other", user("other", [passwordless()]));
        owners.set("owner", user("owner", [passwordless(), thirdparty(), apple()]));
      });
      const indexEntry = () => Object.entries(records.get(indexId)!)[0]! as [string, JsonRecord];

      it("denies while the indexed owner exists, with or without inconsistent records", async () => {
        await expect(refresh()).rejects.toMatchObject(denied);
        patch(indexId, { rownd_disconnected_sign_in_identity_index: {} });
        await expect(refresh()).rejects.toMatchObject(denied);
        patch("owner", { [malformedKey]: {} });
        await expect(refresh()).rejects.toMatchObject(denied);
        expect(inconsistencies()).toEqual([]);
      });

      it("keeps the session once the indexed owner is deleted", async () => {
        owners.delete("other");
        await expectKept(undefined);
      });

      it("denies when a missing owner was moved to a live account", async () => {
        owners.delete("other");
        owners.set("target", user("target", [passwordless()]));
        records.set("other", { rownd_migration_canonical_target: "target" });
        await expect(refresh()).rejects.toMatchObject(denied);
      });

      it.each<[string, (key: string, value: JsonRecord) => JsonRecord]>([
        ["of an unknown version", (key, value) => ({ [key]: { ...value, version: 2 } })],
        ["under the wrong key", (key, value) => ({ [`${key}0`]: value })],
      ])("denies an entry %s that still names a live owner", async (_name, change) => {
        records.set(indexId, change(...indexEntry()));
        await expect(refresh()).rejects.toMatchObject(denied);
      });

      it.each<[string, string, () => void]>([
        ["a malformed entry", "DISCONNECT_POLICY_INVALID", () => records.set(indexId, { [indexEntry()[0]]: {} })],
        ["an entry for another tenant", "DISCONNECT_POLICY_INVALID", () => {
          const [key, value] = indexEntry();
          records.set(indexId, { [key]: { ...value, tenantId: "other" } });
        }],
        ["a missing owner that is still mapped", "DISCONNECT_OWNER_CHANGED", () => {
          owners.delete("other");
          mappings.set("other", "still-mapped");
        }],
      ])("keeps and logs %s, while sign-in still denies it", async (_name, code, arrange) => {
        arrange();
        await expectKept(code);
        await expect(assertSignInIdentityNotIndexed(input)).rejects.toMatchObject(denied);
      });

      it("keeps the session when only the owner lookup for the log fails", async () => {
        records.set(indexId, { [indexEntry()[0]]: {} });
        const getMapping = vi.mocked(SuperTokens.getUserIdMapping).getMockImplementation()!;
        vi.mocked(SuperTokens.getUserIdMapping).mockImplementation(async (lookup) => {
          // The policy check maps the owner once, before the index is read.
          if (vi.mocked(UserMetadata.getUserMetadata).mock.calls.some(([id]) => id === indexId)) throw new Error("Core unavailable");
          return getMapping(lookup);
        });
        vi.mocked(UserMetadata.getUserMetadata).mockClear();
        await expectKept("DISCONNECT_POLICY_INVALID");
      });

      it("fails without a policy decision when the owner lookup keeps failing", async () => {
        const getUser = vi.mocked(SuperTokens.getUser).getMockImplementation()!;
        vi.mocked(SuperTokens.getUser).mockImplementation(async (id, context) => {
          if (id === "other") throw new Error("Core unavailable");
          return getUser(id, context);
        });
        await expect(refresh()).rejects.toThrow("Core unavailable");
        await expect(assertSignInIdentityNotIndexed(input)).rejects.toMatchObject(denied);
      });
    });

    it("retries a transient read with a fresh Core cache and then decides", async () => {
      const read = vi.mocked(UserMetadata.getUserMetadata);
      const cached = { _default: { coreCallCache: { stale: true } } };
      read.mockRejectedValueOnce(new Error("Core unavailable"));
      await expect(checkSignInMethodRefresh("owner", recipe("google-old"), "public", cached)).resolves.toBeUndefined();
      expect(read.mock.calls[0]![1]).toBe(cached);
      expect(read.mock.calls[read.mock.calls.length - 1]![1]).toMatchObject({ _default: { coreCallCache: {} } });
      expect(read.mock.calls[read.mock.calls.length - 1]![1]!._default.coreCallCache).not.toHaveProperty("stale");
      expect(cached._default.coreCallCache).toEqual({ stale: true });
      await recordDisconnectedSignInMethod(input);
      read.mockRejectedValueOnce(new Error("Core unavailable"));
      await expect(refresh()).rejects.toMatchObject(denied);
    });

    it("stops after two retries and never retries a policy decision", async () => {
      const getUser = vi.mocked(SuperTokens.getUser);
      vi.mocked(UserMetadata.getUserMetadata).mockRejectedValue(new Error("Core unavailable"));
      await expect(refresh()).rejects.toThrow("Core unavailable");
      expect(getUser).toHaveBeenCalledTimes(3);
      vi.mocked(UserMetadata.getUserMetadata).mockImplementation(async (id) =>
        ({ status: "OK", metadata: structuredClone(records.get(id) ?? {}) }));
      records.set("owner", { rownd_retired_primary_anchor: { version: 1, userId: "owner", at: 1 } });
      owners.set("owner", user("owner", [thirdparty()]));
      getUser.mockClear();
      await expect(refresh("owner")).rejects.toMatchObject(denied);
      expect(getUser.mock.calls.length).toBeLessThan(3);
    });

    it("does not retry after a slow failure", async () => {
      const now = vi.spyOn(Date, "now").mockReturnValueOnce(0).mockReturnValue(5000);
      vi.mocked(UserMetadata.getUserMetadata).mockRejectedValue(new Error("Core timed out"));
      await expect(refresh()).rejects.toThrow("Core timed out");
      expect(SuperTokens.getUser).toHaveBeenCalledTimes(1);
      now.mockRestore();
    });
  });
});
