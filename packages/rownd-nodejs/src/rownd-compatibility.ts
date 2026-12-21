import { createHash } from "node:crypto";
import { isDeepStrictEqual } from "node:util";
import { normalizeOptionalRowndIdentities, resolveRowndProviderSubject } from "./provider-identity";

import { reconciliationSuperTokens as SuperTokens, reconciliationAccountLinking as AccountLinking, reconciliationUserMetadata as UserMetadata } from "./reconciliation-sdk";
import type { JSONObject, UserContext } from "supertokens-node/types";
import type { SessionContainerInterface } from "supertokens-node/recipe/session/types";

import {
  DEFAULT_ROWND_SCHEMA,
  GUEST_AUTH_METHOD_ID,
  INSTANT_AUTH_METHOD_ID,
  PUBLIC_TENANT_ID,
  RESERVED_SESSION_CLAIMS,
  ROWND_JWT_CLAIMS,
} from "./constants";
import { getConfigForUserContext, getPluginConfig } from "./config";
import {
  isSyntheticEmail,
  resolveEmailForAuthentication,
  SUPERTOKENS_FAKE_EMAIL_DOMAIN,
} from "./canonical-email";
import type {
  RowndPluginNormalisedConfig,
  RowndUser,
  RowndUserMetadata,
  SuperTokensUserImport,
} from "./types";
import type { JsonRecord, JsonValue } from "./utils";
import { clearSuperTokensCoreCallCache, getStringList, isJsonRecord } from "./utils";
import { hasReconciliationReads, invalidateReconciliationReads } from "./reconciliation-reads";
import { readOwnerPlanCheckpoint } from "./migration-owner-plan";
import { RowndEmailChangeError, RowndMigrationPolicyError, RowndPluginError } from "./errors";
import { isSignInMethodOperationalMetadataKey } from "./disconnected-sign-in-identities";
import type { ProfileReader } from "./profile-read";

export type RowndMetadata = RowndUserMetadata & JsonRecord;

export type LinkedUserMetadataInspection = {
  user?: SuperTokensUser;
  mapping?: { superTokensUserId: string; externalUserId: string };
  primaryUserId: string;
  linkedUserIds: string[];
  linkedMetadata: Array<{ userId: string; metadata: RowndMetadata }>;
  primaryMetadata: RowndMetadata;
  combinedMetadata: RowndMetadata;
  metadataUpdate: JsonRecord;
  rowndMetadataSourceUserId?: string;
  rowndMetadataSourceMetadata?: RowndMetadata;
};

export type RowndVerifiableField = string;

export type RowndPendingVerification = {
  id: string;
  field: RowndVerifiableField;
  value: string;
  created_at: string;
  tenantId?: string;
  purpose?: "UPDATE_PASSWORDLESS" | "ADD_PASSWORDLESS";
  initiatingSessionHandle?: string;
  verificationRecipeUserId?: string;
  status?: "PENDING" | "COMMITTING";
  targetCanonicalRecipeUserId?: string;
  retiredMethods?: Array<{ recipeUserId: string; email: string }>;
};

export type RowndCompatUserResponse = {
  rownd_user: string;
  data: JsonRecord;
  meta: JsonRecord;
  verified_data: JsonRecord;
  state: string;
  auth_level: string;
  redacted: string[];
  groups: JSONObject[];
  attributes?: JsonRecord;
};

export type SuperTokensUser = NonNullable<
  Awaited<ReturnType<typeof SuperTokens.getUser>>
>;
export type SuperTokensLoginMethod = SuperTokensUser["loginMethods"][number];

const IDENTITY_USER_DATA_FIELDS = new Set([
  "user_id",
  "email",
  "phone_number",
  "google_id",
  "apple_id",
]);

export const ROWND_PROFILE_AUTHORITY_PREFIX = "rownd_profile_authority:";
export const ROWND_APP_VARIANTS_KEY = "rownd_app_variants";

const ROWND_APP_VARIANT_PREFIX = "rownd_app_variant:";

/**
 * One top-level key per recorded app variant. Core merges top-level keys, so
 * recording a variant this way never rewrites `original_rownd_user` and cannot
 * lose, or be lost to, a concurrent write of the original.
 */
export function appVariantKey(scope: string, appVariantId: string) {
  return `${ROWND_APP_VARIANT_PREFIX}${encodeURIComponent(scope)}:${encodeURIComponent(appVariantId)}`;
}

export function isAppVariantKey(key: string) {
  return key.startsWith(ROWND_APP_VARIANT_PREFIX);
}

/** Variants recorded with {@link appVariantKey} for one scope (a tenant ID, or "public"). */
export function getRecordedAppVariants(metadata: JsonRecord, scope: string): string[] {
  const variants: string[] = [];
  for (const [key, value] of Object.entries(metadata)) {
    const parsed = value === true ? parseAppVariantKey(key) : undefined;
    if (parsed?.scope === scope) variants.push(parsed.appVariantId);
  }
  return variants.sort();
}

export function parseAppVariantKey(key: string) {
  if (!isAppVariantKey(key)) return undefined;
  const parts = key.slice(ROWND_APP_VARIANT_PREFIX.length).split(":");
  if (parts.length !== 2 || !parts[0] || !parts[1]) return undefined;
  try {
    return { scope: decodeURIComponent(parts[0]), appVariantId: decodeURIComponent(parts[1]) };
  } catch {
    return undefined;
  }
}

export function unionAppVariants(...lists: unknown[]): string[] {
  return [...new Set(lists.flatMap((list) => getStringList(list)))];
}

/**
 * Folds variants recorded with {@link appVariantKey} into `original_rownd_user`
 * attributes, in the shape the legacy writer would have produced: public keys
 * join the account-wide list, and a tenant's keys form or extend its own list.
 */
export function withRecordedAppVariants(attributes: JsonRecord, metadata: JsonRecord): JsonRecord {
  const scopes = new Set<string>();
  for (const key of Object.keys(metadata)) {
    const parsed = metadata[key] === true ? parseAppVariantKey(key) : undefined;
    if (parsed) scopes.add(parsed.scope);
  }
  if (scopes.size === 0) return attributes;
  const folded: JsonRecord = { ...attributes };
  if (scopes.has(PUBLIC_TENANT_ID)) {
    folded["rownd:app_variants"] = unionAppVariants(attributes["rownd:app_variants"],
      getRecordedAppVariants(metadata, PUBLIC_TENANT_ID));
  }
  const byTenant: JsonRecord = isJsonRecord(attributes["rownd:app_variants_by_tenant"])
    ? { ...attributes["rownd:app_variants_by_tenant"] } : {};
  let tenantScoped = false;
  for (const scope of scopes) {
    if (scope === PUBLIC_TENANT_ID) continue;
    tenantScoped = true;
    // The recorder copies the account-wide list into the tenant's first keys, as the
    // legacy writer copies it into the tenant list, so later account-wide changes stay out.
    byTenant[scope] = unionAppVariants(byTenant[scope], getRecordedAppVariants(metadata, scope));
  }
  if (tenantScoped) folded["rownd:app_variants_by_tenant"] = byTenant;
  return folded;
}

export function isCanonicalReservedMetadataKey(key: string) {
  return key === ROWND_APP_VARIANTS_KEY || key.startsWith(ROWND_PROFILE_AUTHORITY_PREFIX);
}

function isReservedMetadataField(field: string, config = getPluginConfig()) {
  return config?.metadataMode === "canonical" && isCanonicalReservedMetadataKey(field);
}

const INTERNAL_METADATA_FIELDS = new Set([
  "rownd_profile_authoritative_fields",
  "rownd_email_metadata_version",
  "rownd_migration_placeholder_provenance_override",
  "original_rownd_user",
  "rownd_email_recipe_user_id",
  "rownd_email_recipe_user_ids",
  "rownd_migration_complete",
  "rownd_migration_email_retirements",
  "rownd_migration_provider_retirements",
  "rownd_migration_provider_introductions",
  "rownd_migration_provider_introduction",
  "rownd_pending_verification",
  "rownd_migration_superseded",
  "rownd_migration_target",
  "rownd_migration_canonical_target",
  "rownd_migration_reconciliation",
  "rownd_migration_owner_consolidation",
  "rownd_migration_owner_recovery",
  "rownd_migration_admin_donor_sessions",
  "rownd_migration_mapping_publication",
]);

const LINKED_OPERATIONAL_METADATA_FIELDS = new Set([
  "rownd_profile_authoritative_fields",
  "rownd_email_metadata_version",
  "rownd_migration_placeholder_provenance_override",
  "rownd_migration_owner_consolidation",
  "rownd_migration_owner_recovery",
  "rownd_migration_admin_donor_sessions",
  "rownd_migration_mapping_publication",
  "rownd_migration_superseded",
  "rownd_migration_target",
  "rownd_migration_canonical_target",
  "rownd_migration_reconciliation",
  "rownd_email_recipe_user_id",
  "rownd_email_recipe_user_ids",
  "rownd_migration_complete",
  "rownd_migration_email_retirements",
  "rownd_pending_verification",
]);

export async function getRawUserMetadata(
  userId: string,
  userContext?: Record<string, any>,
): Promise<RowndMetadata> {
  const result = await UserMetadata.getUserMetadata(userId, userContext);
  return (result.metadata || {}) as RowndMetadata;
}

function getOriginalRowndUserId(metadata: { original_rownd_user?: JsonValue }) {
  const originalRowndUser = metadata.original_rownd_user;
  const data = isJsonRecord(originalRowndUser)
    ? originalRowndUser.data
    : undefined;
  return isJsonRecord(data) && typeof data.user_id === "string"
    ? data.user_id
    : undefined;
}

export function mergeMissingValues(primary: JsonRecord, secondary: JsonRecord) {
  const merged: JsonRecord = { ...primary };

  for (const [key, secondaryValue] of Object.entries(secondary)) {
    const primaryValue = merged[key];
    if (primaryValue === undefined) {
      merged[key] = secondaryValue;
    } else if (isJsonRecord(primaryValue) && isJsonRecord(secondaryValue)) {
      merged[key] = mergeMissingValues(primaryValue, secondaryValue);
    }
  }

  return merged;
}

export function combineLinkedMetadata(input: {
  primaryUserId: string;
  primaryMetadata: RowndMetadata;
  linkedMetadata: Array<{ userId: string; metadata: RowndMetadata }>;
  canonicalRowndUserId?: string;
}): LinkedUserMetadataInspection {
  const authoritativeFields = new Set(getAuthoritativeProfileFields(input.primaryMetadata));
  const linkedMetadata = [...input.linkedMetadata].sort((a, b) => {
    const aMatchesCanonical =
      input.canonicalRowndUserId !== undefined &&
      getOriginalRowndUserId(a.metadata) === input.canonicalRowndUserId;
    const bMatchesCanonical =
      input.canonicalRowndUserId !== undefined &&
      getOriginalRowndUserId(b.metadata) === input.canonicalRowndUserId;
    if (aMatchesCanonical !== bMatchesCanonical) {
      return aMatchesCanonical ? -1 : 1;
    }
    return a.userId.localeCompare(b.userId);
  });
  const primaryRowndUserId = getOriginalRowndUserId(input.primaryMetadata);
  const canonicalLinkedMetadata =
    input.canonicalRowndUserId === undefined
      ? undefined
      : linkedMetadata.find(
        ({ metadata }) =>
          getOriginalRowndUserId(metadata) === input.canonicalRowndUserId,
      );
  const canonicalMetadataReplacesPrimary =
    canonicalLinkedMetadata !== undefined &&
    primaryRowndUserId !== input.canonicalRowndUserId;

  const metadataUpdate: JsonRecord = canonicalMetadataReplacesPrimary
    ? {
      original_rownd_user:
          canonicalLinkedMetadata.metadata.original_rownd_user!,
    }
    : {};
  for (const { metadata } of linkedMetadata) {
    for (const [key, value] of Object.entries(metadata)) {
      if (LINKED_OPERATIONAL_METADATA_FIELDS.has(key) || isReservedMetadataField(key) ||
          isSignInMethodOperationalMetadataKey(key) ||
          authoritativeFields.has(key)) {
        continue;
      }
      if (
        key === "original_rownd_user" &&
        input.canonicalRowndUserId !== undefined &&
        (primaryRowndUserId === input.canonicalRowndUserId ||
          canonicalLinkedMetadata !== undefined) &&
        getOriginalRowndUserId(metadata) !== input.canonicalRowndUserId
      ) {
        continue;
      }

      const currentValue = Object.prototype.hasOwnProperty.call(
        metadataUpdate,
        key,
      )
        ? metadataUpdate[key]
        : input.primaryMetadata[key];
      if (currentValue === undefined) {
        metadataUpdate[key] = value;
      } else if (isJsonRecord(currentValue) && isJsonRecord(value)) {
        const mergedValue = mergeMissingValues(currentValue, value);
        if (JSON.stringify(mergedValue) !== JSON.stringify(currentValue)) {
          metadataUpdate[key] = mergedValue;
        }
      }
    }
  }

  return {
    primaryUserId: input.primaryUserId,
    linkedUserIds: linkedMetadata.map(({ userId }) => userId),
    linkedMetadata,
    primaryMetadata: input.primaryMetadata,
    combinedMetadata: {
      ...input.primaryMetadata,
      ...metadataUpdate,
    } as RowndMetadata,
    metadataUpdate,
    rowndMetadataSourceUserId:
      primaryRowndUserId !== undefined &&
      (input.canonicalRowndUserId === undefined ||
        primaryRowndUserId === input.canonicalRowndUserId ||
        canonicalLinkedMetadata === undefined)
        ? input.primaryUserId
        : (canonicalLinkedMetadata?.userId ??
          linkedMetadata.find(
            ({ metadata }) => getOriginalRowndUserId(metadata) !== undefined,
          )?.userId),
    rowndMetadataSourceMetadata:
      primaryRowndUserId !== undefined &&
      (input.canonicalRowndUserId === undefined ||
        primaryRowndUserId === input.canonicalRowndUserId ||
        canonicalLinkedMetadata === undefined)
        ? input.primaryMetadata
        : (canonicalLinkedMetadata?.metadata ??
          linkedMetadata.find(
            ({ metadata }) => getOriginalRowndUserId(metadata) !== undefined,
          )?.metadata),
  };
}

async function getPrimaryUserMapping(
  userId: string,
  userContext?: Record<string, any>,
  read: ProfileReader = (_kind, _key, load) => load(),
) {
  const lookup = (userIdType: "SUPERTOKENS" | "EXTERNAL" | "ANY") =>
    read("mapping", JSON.stringify([userIdType, userId]), () => SuperTokens.getUserIdMapping({ userId, userIdType, userContext }));
  // Reconciliation already caches directional proofs. ANY is only for record discovery.
  const reconciling = hasReconciliationReads();
  const first = await lookup(reconciling ? "SUPERTOKENS" : "ANY");
  const mapping = reconciling && first.status !== "OK" ? await lookup("EXTERNAL") : first;
  return mapping.status === "OK" ? mapping : undefined;
}

function getMappedEmailPointerFallback(
  primary: RowndMetadata,
  alias: RowndMetadata | undefined,
  user: SuperTokensUser,
): JsonRecord {
  // Pointer families are indivisible: a scoped map (even empty) suppresses
  // legacy scalar fallback. No timestamps exist to resolve populated conflicts.
  if (!alias || primary.rownd_email_metadata_version !== undefined ||
    primary.rownd_email_recipe_user_ids !== undefined ||
    primary.rownd_email_recipe_user_id !== undefined) return {};
  const ownsMethod = (id: unknown, tenantId?: string) => user.loginMethods.some((method) =>
    method.recipeUserId.getAsString() === id && method.email && !isSyntheticEmail(method.email) &&
    (tenantId === undefined || method.tenantIds.includes(tenantId)));
  if (alias.rownd_email_recipe_user_ids !== undefined) {
    if (!isJsonRecord(alias.rownd_email_recipe_user_ids)) return {};
    return { rownd_email_recipe_user_ids: Object.fromEntries(
      Object.entries(alias.rownd_email_recipe_user_ids).filter(([tenantId, id]) => ownsMethod(id, tenantId)),
    ) };
  }
  return ownsMethod(alias.rownd_email_recipe_user_id)
    ? { rownd_email_recipe_user_id: alias.rownd_email_recipe_user_id! } : {};
}

export async function getPrimaryUserMetadata(
  userId: string,
  userContext?: Record<string, any>,
  startingEmailChangeInTenant?: string,
): Promise<RowndMetadata> {
  return (await inspectPrimaryUserMetadata(userId, userContext, startingEmailChangeInTenant)).metadata;
}

export async function inspectPrimaryUserMetadata(
  userId: string,
  userContext?: Record<string, any>,
  startingEmailChangeInTenant?: string,
) {
  const user = await SuperTokens.getUser(userId, userContext);
  const mapping = user ? await getPrimaryUserMapping(user.id, userContext) : undefined;
  const primaryUserId = mapping?.superTokensUserId ?? user?.id ?? userId;
  const primary = await getRawUserMetadata(primaryUserId, userContext);
  if (!mapping || !user) return { primaryUserId, rawMetadata: primary, metadata: primary };
  const alias = await getRawUserMetadata(mapping.externalUserId, userContext);
  if (startingEmailChangeInTenant !== undefined && primary.rownd_email_metadata_version === undefined) {
    const pending = alias.rownd_pending_verification;
    // Legacy alias plans have no reliable ordering against internal state. Never
    // replay destructive cleanup; an operator must resolve ambiguous commits.
    if (pending !== undefined && (!Array.isArray(pending) || pending.some((plan) =>
      isJsonRecord(plan) && (plan.tenantId ?? PUBLIC_TENANT_ID) === startingEmailChangeInTenant &&
      (plan.status === "COMMITTING" || "retiredMethods" in plan || "targetCanonicalRecipeUserId" in plan)))) {
      throw new RowndEmailChangeError("CONFLICT", 409,
        "email change cleanup incomplete; account reconciliation is required");
    }
  }
  return {
    primaryUserId,
    rawMetadata: primary,
    metadata: { ...primary, ...getMappedEmailPointerFallback(primary, alias, user) } as RowndMetadata,
  };
}

export async function inspectLinkedUserMetadata(
  userId: string,
  userContext?: Record<string, any>,
  userSnapshot?: SuperTokensUser,
  read: ProfileReader = (_kind, _key, load) => load(),
): Promise<LinkedUserMetadataInspection> {
  const readUser = (id: string) => read("user", id, () => SuperTokens.getUser(id, userContext));
  const readMetadata = (id: string) => read("metadata", id, () => getRawUserMetadata(id, userContext));
  let user = userSnapshot ?? (await readUser(userId));
  const references = new Set<string>([userId]);
  let referenceId = userId;
  // Retired aliases are literal metadata records, not SDK users. Resolve their
  // profile references here only; migration checkpoints must keep using raw reads.
  while (!user) {
    const metadata = await readMetadata(referenceId);
    const target = metadata.rownd_migration_canonical_target ?? metadata.rownd_migration_target;
    if (typeof target !== "string" || !target || references.has(target)) break;
    references.add(target);
    referenceId = target;
    user = await readUser(target);
  }
  if (!user) {
    const metadata = await readMetadata(userId);
    return {
      user: undefined,
      primaryUserId: userId,
      linkedUserIds: [],
      linkedMetadata: [],
      primaryMetadata: metadata,
      combinedMetadata: metadata,
      metadataUpdate: {},
      rowndMetadataSourceUserId:
        getOriginalRowndUserId(metadata) === undefined ? undefined : userId,
      rowndMetadataSourceMetadata:
        getOriginalRowndUserId(metadata) === undefined ? undefined : metadata,
    };
  }

  const mapping = await getPrimaryUserMapping(user.id, userContext, read);
  const primaryUserId = mapping?.superTokensUserId ?? user.id;
  const linkedUserIds = [
    ...new Set(
      [...references, ...(mapping ? [mapping.externalUserId] : []),
        ...user.loginMethods.map((method) => method.recipeUserId.getAsString())]
        .filter((id) => id !== primaryUserId),
    ),
  ];
  const [primaryMetadata, linkedMetadata] = await Promise.all([
    readMetadata(primaryUserId),
    Promise.all(
      linkedUserIds.map(async (linkedUserId) => ({
        userId: linkedUserId,
        metadata: await readMetadata(linkedUserId),
      })),
    ),
  ]);

  // Retired aliases no longer appear in the SDK graph, but their application
  // metadata still belongs to the preserved owner. Checkpoint provenance keeps
  // these literal records discoverable without restoring their login mapping.
  let plan: ReturnType<typeof readOwnerPlanCheckpoint>;
  try {
    plan = readOwnerPlanCheckpoint(primaryMetadata);
  } catch (error) {
    // Profile enrichment must not turn administrative checkpoint drift into a
    // native-login gate. Reconciliation validates these checkpoints separately.
    if (!(error instanceof RowndMigrationPolicyError)) throw error;
  }
  if (plan?.target === primaryUserId)
    for (const alias of plan.retiredAliases ?? []) {
      if (linkedUserIds.includes(alias.id)) continue;
      const metadata = await readMetadata(alias.id);
      const retirement = metadata.rownd_migration_superseded;
      if (!isJsonRecord(retirement) || retirement.rowndUserId !== plan.sourceId ||
        retirement.targetUserId !== primaryUserId) continue;
      linkedUserIds.push(alias.id);
      linkedMetadata.push({ userId: alias.id, metadata });
    }

  const combined = combineLinkedMetadata({
    primaryUserId,
    primaryMetadata,
    linkedMetadata,
    canonicalRowndUserId: mapping?.externalUserId,
  });
  return {
    ...combined,
    combinedMetadata: {
      ...combined.combinedMetadata,
      ...getMappedEmailPointerFallback(primaryMetadata,
        mapping ? linkedMetadata.find(({ userId }) => userId === mapping.externalUserId)?.metadata : undefined,
        user),
    } as RowndMetadata,
    user,
    mapping,
  };
}

export async function getCombinedUserMetadata(
  userId: string,
  userContext?: Record<string, any>,
) {
  return (await inspectLinkedUserMetadata(userId, userContext))
    .combinedMetadata;
}

export type PolicyPresence = Pick<LinkedUserMetadataInspection, "user" | "primaryUserId" | "primaryMetadata"> &
  Partial<Pick<LinkedUserMetadataInspection, "linkedMetadata">>;

export async function inspectUserPresentationMetadata(
  userId: string,
  userContext?: Record<string, any>,
  userSnapshot?: SuperTokensUser,
  read: ProfileReader = (_kind, _key, load) => load(),
): Promise<PolicyPresence & { combinedMetadata: RowndMetadata }> {
  if (getPluginConfig()?.metadataMode !== "canonical") {
    return inspectLinkedUserMetadata(userId, userContext, userSnapshot, read);
  }
  const user = userSnapshot ?? await read("user", userId, () => SuperTokens.getUser(userId, userContext));
  if (!user) return { user, primaryUserId: userId, primaryMetadata: {}, combinedMetadata: {} };
  const combinedMetadata = await read("metadata", user.id, () => getRawUserMetadata(user.id, userContext));
  return { user, primaryUserId: user.id, primaryMetadata: combinedMetadata, combinedMetadata };
}

export const PRESENTATION_EMAIL_STATE_FIELDS = [
  "rownd_email_metadata_version",
  "rownd_email_recipe_user_id",
  "rownd_email_recipe_user_ids",
] as const;

function getCanonicalOriginalRowndUser(original: JsonValue) {
  return isJsonRecord(original)
    ? Object.fromEntries(Object.entries(original).filter(([key]) =>
      ["data", "state", "auth_level", "verified_data", "groups", "attributes"].includes(key))) as RowndUser
    : original;
}

// Offline publication preserves projection inputs, never migration or credential authority.
export function getCanonicalPresentationMetadata(metadata: RowndMetadata): RowndMetadata {
  const presentation = Object.fromEntries(Object.entries(metadata).filter(([key]) =>
    (!INTERNAL_METADATA_FIELDS.has(key) && !isSignInMethodOperationalMetadataKey(key)) || key === "rownd_profile_authoritative_fields" ||
    (PRESENTATION_EMAIL_STATE_FIELDS as readonly string[]).includes(key))) as RowndMetadata;
  const original = metadata.original_rownd_user;
  if (original !== undefined) {
    presentation.original_rownd_user = getCanonicalOriginalRowndUser(original) as RowndUser;
  }
  return presentation;
}

export function isDualWriteMetadataMode(config = getPluginConfig()) {
  return config?.metadataMode === "dual-write";
}

const MAX_MIRROR_WRITES = 3;

/**
 * Re-reads a record another request may have changed since this one last read it.
 * Later reads in the same request reuse the result.
 */
export async function rereadUserMetadata(userId: string, userContext?: Record<string, any>) {
  // The SDK clears its cache before a PUT, so a parallel read can fill it while the PUT is in flight.
  if (userContext) clearSuperTokensCoreCallCache(userContext);
  invalidateReconciliationReads("metadata", userId);
  return getRawUserMetadata(userId, userContext);
}

type CompatibilityMirrorInput = {
  sdkUserId: string;
  primaryUserId: string;
  primaryMetadata: RowndMetadata;
  writtenUserId: string;
  profileFields?: JsonRecord;
  updatesEmailState?: boolean;
  originalRowndUser?: JsonValue;
  sdkMetadata?: RowndMetadata;
  /** The SDK snapshot was read before this request wrote the primary record. */
  sdkMetadataPredatesWrite?: boolean;
  userContext?: Record<string, any>;
};

/**
 * Applies a compatibility write's presentation effect to the SDK-visible record
 * that canonical mode reads, so a published owner stays equal across modes.
 *
 * Every mirrored key receives the value the compatibility view now presents:
 * - authority, and every authoritative key's value, follows the current primary
 *   metadata, even on non-profile writes;
 * - email selectors follow the written record once it carries a metadata version;
 * - `original_rownd_user` is merged with the SDK record's original exactly as the
 *   view merges them, and skipped when the SDK record's original shadows it.
 *
 * Non-authoritative public keys that operational writers echo back unchanged are
 * never mirrored: replacing a linked copy could change the compatibility merge.
 * Canonical-only keys are never written because compatibility treats them as
 * public metadata. Keys already equal in the SDK snapshot are skipped.
 *
 * Core has no conditional update, so overlapping mirrors can land out of order.
 * Whoever writes the SDK record therefore re-reads the primary afterwards and
 * repairs what it left stale, and whoever writes the primary never skips its
 * mirror based on an SDK snapshot older than that write.
 */
export async function mirrorCompatibilityPresentationWrite(input: CompatibilityMirrorInput) {
  if (!isDualWriteMetadataMode()) return;
  const mirrorsAuthority = input.sdkUserId !== input.primaryUserId;
  if (!mirrorsAuthority && input.sdkUserId === input.writtenUserId) return;

  const source: MirrorSource = {
    primaryMetadata: input.primaryMetadata,
    keys: new Set(Object.keys(input.profileFields ?? {})),
    original: input.sdkUserId !== input.writtenUserId && isJsonRecord(input.originalRowndUser) ? input.originalRowndUser : undefined,
  };
  let sdkMetadata = input.sdkMetadata;
  // If a PUT is already needed, include authority without a separate comparison read.
  if (!sdkMetadata && (source.original || Object.keys(getWrittenMirrorKeys(input, source)).length === 0)) {
    sdkMetadata = await getRawUserMetadata(input.sdkUserId, input.userContext);
  }
  source.sdkOriginalRecord = sdkMetadata;
  let mirror = buildCompatibilityMirror(input, source, sdkMetadata);
  if (Object.keys(mirror).length === 0 && input.sdkMetadataPredatesWrite) {
    sdkMetadata = await rereadUserMetadata(input.sdkUserId, input.userContext);
    source.sdkOriginalRecord = sdkMetadata;
    mirror = buildCompatibilityMirror(input, source, sdkMetadata);
  }
  if (Object.keys(mirror).length === 0) return;

  for (let write = 0; write < MAX_MIRROR_WRITES; write++) {
    const written = await UserMetadata.updateUserMetadata(input.sdkUserId, mirror as JSONObject, input.userContext);
    if (!mirrorsAuthority) return;
    // Keep checking every key written here, even if the primary stops claiming authority over it.
    for (const key of Object.keys(mirror)) source.keys.add(key);
    source.primaryMetadata = await rereadUserMetadata(input.primaryUserId, input.userContext);
    if (source.original) {
      // An original written to a linked record cannot be checked against the primary.
      const original = input.writtenUserId === input.primaryUserId ? source.primaryMetadata.original_rownd_user : undefined;
      source.original = isJsonRecord(original) ? original : undefined;
    }
    const writtenMetadata = written.metadata as RowndMetadata;
    // Repairs merge with the original found before this mirror, because merging with the
    // one it wrote could restore members the primary has since dropped.
    if (!Object.prototype.hasOwnProperty.call(mirror, "original_rownd_user")) source.sdkOriginalRecord = writtenMetadata;
    mirror = buildCompatibilityMirror(input, source, writtenMetadata);
    if (Object.prototype.hasOwnProperty.call(mirror, "original_rownd_user")) {
      // Sign-ins can add variants directly to the SDK record's original; keep them.
      const current = await rereadUserMetadata(input.sdkUserId, input.userContext);
      if (!isDeepStrictEqual(current.original_rownd_user, writtenMetadata.original_rownd_user)) source.sdkOriginalRecord = current;
      mirror = buildCompatibilityMirror(input, source, current);
    }
    if (Object.keys(mirror).length === 0) return;
  }
  console.warn("RowndMigrationPlugin: dual-write mirror kept racing other writes; owner is left for a later write or the final canonical check.");
}

type MirrorSource = {
  primaryMetadata: RowndMetadata;
  /** Profile keys to mirror even when they are not authoritative on the primary. */
  keys: Set<string>;
  original?: JsonRecord;
  sdkOriginalRecord?: RowndMetadata;
};

function getWrittenMirrorKeys(input: CompatibilityMirrorInput, { primaryMetadata, keys }: MirrorSource, sdkMetadata?: RowndMetadata) {
  const mirror: JsonRecord = {};
  const authoritative = new Set(getAuthoritativeProfileFields(primaryMetadata));
  for (const key of keys) {
    if (isInternalMetadataField(key) || isCanonicalReservedMetadataKey(key)) continue;
    const value = getOwnValue(primaryMetadata, key);
    if (authoritative.has(key)) {
      // Core cannot store a top-level null; leave it to the offline copy's refusal.
      if (value !== null) mirror[key] = value ?? null;
      continue;
    }
    // Without authority the view falls back to the linked copy of an absent key and
    // fills missing object members from it, so neither may be dropped here.
    if (value === undefined || value === null) continue;
    const sdkValue = sdkMetadata && getOwnValue(sdkMetadata, key);
    mirror[key] = isJsonRecord(value) && isJsonRecord(sdkValue) ? mergeMissingValues(value, sdkValue) : value;
  }
  if (input.updatesEmailState) {
    for (const key of PRESENTATION_EMAIL_STATE_FIELDS) mirror[key] = primaryMetadata[key] ?? null;
  }
  return mirror;
}

function buildCompatibilityMirror(input: CompatibilityMirrorInput, source: MirrorSource, sdkMetadata: RowndMetadata | undefined): JsonRecord {
  const { primaryMetadata, original, sdkOriginalRecord } = source;
  const mirror = getWrittenMirrorKeys(input, source, sdkMetadata);
  if (original && sdkOriginalRecord) {
    // A mapped SDK ID is the selected Rownd ID. Selected originals deep-merge in the
    // view and shadow unselected ones; with none selected, every original merges.
    const sdkSelected = getOriginalRowndUserId(sdkOriginalRecord) === input.sdkUserId;
    const writtenSelected = getOriginalRowndUserId({ original_rownd_user: original }) === input.sdkUserId;
    if (writtenSelected || !sdkSelected) {
      const sdkOriginal = sdkOriginalRecord.original_rownd_user;
      mirror.original_rownd_user = getCanonicalOriginalRowndUser(mergeMissingValues(original,
        isJsonRecord(sdkOriginal) && (sdkSelected || !writtenSelected) ? sdkOriginal : {}));
    }
  }
  if (input.sdkUserId !== input.primaryUserId) {
    mirror.rownd_profile_authoritative_fields = primaryMetadata.rownd_profile_authoritative_fields ?? null;
    // The view takes authoritative values from the primary alone, and a write can
    // establish authority without carrying the value (e.g. dropped activity keys).
    for (const key of getAuthoritativeProfileFields(primaryMetadata)) {
      if (isCanonicalReservedMetadataKey(key)) continue;
      const value = getOwnValue(primaryMetadata, key);
      if (value !== null) mirror[key] = value ?? null;
    }
    // Recorded variant keys only ever appear, so they are copied and never deleted.
    for (const [key, value] of Object.entries(primaryMetadata)) {
      if (isAppVariantKey(key) && value === true) mirror[key] = true;
    }
  }
  if (sdkMetadata) {
    for (const [key, value] of Object.entries(mirror)) {
      if (isDeepStrictEqual(value ?? undefined, getOwnValue(sdkMetadata, key))) delete mirror[key];
    }
  }
  return mirror;
}

// Profile keys are client-chosen and can collide with Object.prototype members.
function getOwnValue(record: JsonRecord, key: string): JsonValue | undefined {
  return Object.prototype.hasOwnProperty.call(record, key) ? record[key] : undefined;
}

export async function updateUserPresentationMetadata(
  userId: string,
  metadataUpdate: JsonRecord,
  userContext?: Record<string, any>,
) {
  if (getPluginConfig()?.metadataMode !== "canonical") {
    return updatePrimaryUserMetadata(userId, metadataUpdate, userContext, true);
  }
  const user = await SuperTokens.getUser(userId, userContext);
  if (!user) throw new RowndPluginError("ROWND_USER_NOT_FOUND");
  const profileFields = Object.keys(metadataUpdate).filter((key) =>
    !isInternalMetadataField(key) && !isIdentityField(key));
  const updates = Object.fromEntries(Object.entries(metadataUpdate).filter(([key]) =>
    key !== "rownd_profile_authoritative_fields" && !isCanonicalReservedMetadataKey(key) &&
    !isSignInMethodOperationalMetadataKey(key)));
  // Core merges top-level keys atomically: independent edits must not replace a shared authority array.
  for (const field of profileFields) updates[`${ROWND_PROFILE_AUTHORITY_PREFIX}${field}`] = true;
  const result = await UserMetadata.updateUserMetadata(user.id, updates as JSONObject, userContext);
  return { user, primaryUserId: user.id, sdkUserId: user.id, metadata: result.metadata as RowndMetadata };
}

export async function updatePrimaryUserMetadata(
  userId: string,
  metadataUpdate: JsonRecord,
  userContext?: Record<string, any>,
  profileUpdate = false,
) {
  const user = await SuperTokens.getUser(userId, userContext);
  const mapping = user ? await getPrimaryUserMapping(user.id, userContext) : undefined;
  const primaryUserId = mapping?.superTokensUserId ?? user?.id ?? userId;
  // Only explicit profile edits establish authority. Operational writes often
  // carry combined metadata and must not freeze incidental fallback values.
  const profileFields = profileUpdate
    ? Object.keys(metadataUpdate).filter((key) => !isInternalMetadataField(key) && !isIdentityField(key))
    : [];
  const profileAuthority = profileFields.length ? {
    rownd_profile_authoritative_fields: [...new Set([
      ...getAuthoritativeProfileFields(await getRawUserMetadata(primaryUserId, userContext)),
      ...profileFields,
    ])],
  } : {};
  const updates = Object.fromEntries(Object.entries(metadataUpdate).filter(([key]) =>
    key !== "rownd_profile_authoritative_fields" && !isSignInMethodOperationalMetadataKey(key)));
  if (profileUpdate) {
    for (const key of Object.keys(updates)) if (isReservedMetadataField(key)) delete updates[key];
  }
  const updatesEmailState = ["rownd_pending_verification", "rownd_email_recipe_user_ids", "rownd_email_recipe_user_id"]
    .some((key) => Object.prototype.hasOwnProperty.call(metadataUpdate, key));
  let pointerFallback: JsonRecord = {};
  let aliasMetadata: RowndMetadata | undefined;
  if (mapping && user && updatesEmailState) {
    const primaryMetadata = await getRawUserMetadata(primaryUserId, userContext);
    aliasMetadata = await getRawUserMetadata(mapping.externalUserId, userContext);
    pointerFallback = getMappedEmailPointerFallback(primaryMetadata, aliasMetadata, user);
  }
  const result = await UserMetadata.updateUserMetadata(
    primaryUserId,
    { ...pointerFallback, ...updates, ...profileAuthority,
      ...(updatesEmailState ? { rownd_email_metadata_version: 1 } : {}),
    } as JSONObject,
    userContext,
  );
  if (user && mapping) {
    await mirrorCompatibilityPresentationWrite({
      sdkUserId: user.id,
      primaryUserId,
      primaryMetadata: result.metadata as RowndMetadata,
      writtenUserId: primaryUserId,
      profileFields: profileUpdate ? updates : undefined,
      updatesEmailState,
      originalRowndUser: updates.original_rownd_user,
      sdkMetadata: aliasMetadata,
      sdkMetadataPredatesWrite: true,
      userContext,
    });
  }

  return {
    primaryUserId,
    sdkUserId: user?.id ?? userId,
    metadata: result.metadata as RowndMetadata,
  };
}

export function isSuperTokensFakeEmail(email: unknown): email is string {
  return isSyntheticEmail(email);
}

function buildSuperTokensFakeEmail(
  thirdPartyUserId: string,
  thirdPartyId: string,
) {
  const hash = createHash("sha256")
    .update(`${thirdPartyId}:${thirdPartyUserId}`)
    .digest("hex")
    .slice(0, 32);

  return `st-${thirdPartyId}-${hash}@${SUPERTOKENS_FAKE_EMAIL_DOMAIN}`;
}

export function isIdentityField(field: string) {
  return IDENTITY_USER_DATA_FIELDS.has(field);
}

export function isInternalMetadataField(field: string, config = getPluginConfig()) {
  return INTERNAL_METADATA_FIELDS.has(field) || isReservedMetadataField(field, config) ||
    isSignInMethodOperationalMetadataKey(field) || isAppVariantKey(field);
}

export function getAuthoritativeProfileFields(metadata: JsonRecord, config = getPluginConfig()): string[] {
  let fields = getStringList(metadata.rownd_profile_authoritative_fields);
  if (config?.metadataMode === "canonical") {
    const markedFields = Object.entries(metadata).filter(([key, value]) =>
      key.startsWith(ROWND_PROFILE_AUTHORITY_PREFIX) && value === true)
      .map(([key]) => key.slice(ROWND_PROFILE_AUTHORITY_PREFIX.length));
    fields = [...new Set([...fields, ...markedFields])];
  }
  return fields.filter((key) => !isInternalMetadataField(key, config) && !isIdentityField(key));
}

export function mergeMissingProfileMetadata(primary: JsonRecord, secondary: JsonRecord): JsonRecord {
  const authoritativeFields = new Set(getAuthoritativeProfileFields(primary));
  return mergeMissingValues(primary, Object.fromEntries(Object.entries(secondary).filter(([key]) =>
    key !== "rownd_profile_authoritative_fields" && !isReservedMetadataField(key) &&
    !isSignInMethodOperationalMetadataKey(key) &&
    !authoritativeFields.has(key))));
}

export function getRowndProfileData(metadata: RowndMetadata, config = getPluginConfig()): JsonRecord {
  const data: JsonRecord = { ...metadata.original_rownd_user?.data };
  const canonical = config?.metadataMode === "canonical";
  // An absent authoritative value is a Core top-level deletion. Objects are
  // replaced whole, including nested nulls, rather than recursively merged.
  for (const key of getAuthoritativeProfileFields(metadata, config)) {
    if (!Object.prototype.hasOwnProperty.call(data, key)) continue;
    if ((canonical && !Object.prototype.hasOwnProperty.call(metadata, key)) || metadata[key] === undefined) delete data[key];
    else data[key] = metadata[key];
  }
  return data;
}

export function mapRowndUserToSuperTokens(
  rowndUser: RowndUser,
  tenantId?: string,
): SuperTokensUserImport {
  rowndUser = normalizeOptionalRowndIdentities(rowndUser);
  const loginMethods: SuperTokensUserImport["loginMethods"] = [];
  const rowndUserData = rowndUser.data || {};
  const rowndUserVerifiedData = rowndUser.verified_data || {};
  if (!rowndUserData.user_id) {
    throw new Error("Rownd user has no user_id");
  }

  const googleId = resolveRowndProviderSubject(rowndUser, "google");
  const appleId = resolveRowndProviderSubject(rowndUser, "apple");
  if (googleId) {
    loginMethods.push({
      recipeId: "thirdparty",
      thirdPartyId: "google",
      thirdPartyUserId: googleId,
      email: buildSuperTokensFakeEmail(googleId, "google"),
      isVerified: false,
      ...(tenantId ? { tenantIds: [tenantId] } : {}),
    });
  }

  if (appleId) {
    loginMethods.push({
      recipeId: "thirdparty",
      thirdPartyId: "apple",
      thirdPartyUserId: appleId,
      email: buildSuperTokensFakeEmail(appleId, "apple"),
      isVerified: false,
      ...(tenantId ? { tenantIds: [tenantId] } : {}),
    });
  }

  if (rowndUserData.phone_number) {
    loginMethods.push({
      recipeId: "passwordless",
      phoneNumber: rowndUserData.phone_number,
      isVerified: !!rowndUserVerifiedData.phone_number,
      ...(tenantId ? { tenantIds: [tenantId] } : {}),
    });
  }

  if (rowndUserData.email) {
    loginMethods.push({
      recipeId: "passwordless",
      email: rowndUserData.email,
      isVerified:
        rowndUserVerifiedData.email === true ||
        (typeof rowndUserVerifiedData.email === "string" &&
          rowndUserVerifiedData.email.toLowerCase() ===
            rowndUserData.email.toLowerCase()),
      ...(tenantId ? { tenantIds: [tenantId] } : {}),
    });
  }

  let authLevel = rowndUser.auth_level;
  if (loginMethods.length === 0) {
    const thirdPartyId =
      authLevel === GUEST_AUTH_METHOD_ID
        ? GUEST_AUTH_METHOD_ID
        : INSTANT_AUTH_METHOD_ID;
    if (!authLevel) authLevel = thirdPartyId;
    loginMethods.push({
      recipeId: "thirdparty",
      thirdPartyId,
      thirdPartyUserId: rowndUserData.user_id,
      email: `${rowndUserData.user_id}@anonymous.local`,
      isVerified: false,
      ...(tenantId ? { tenantIds: [tenantId] } : {}),
    });
  }

  if (loginMethods.length > 1) {
    loginMethods[0]!.isPrimary = true;
  }

  const userMetadata = buildRowndUserMetadata(rowndUser);

  return {
    externalUserId: rowndUserData.user_id,
    loginMethods,
    userMetadata,
  };
}

export function buildRowndUserMetadata(rowndUser: RowndUser): JSONObject {
  const withoutPolicy = (value: object | undefined) => Object.fromEntries(
    Object.entries(value ?? {}).filter(([key]) => !isSignInMethodOperationalMetadataKey(key)),
  );
  const metadata: JsonRecord = {
    ...Object.fromEntries(Object.entries((rowndUser.meta || {}) as JsonRecord)
      .filter(([key]) => !isInternalMetadataField(key))),
    original_rownd_user: {
      ...rowndUser,
      ...(isJsonRecord(rowndUser.data) ? { data: withoutPolicy(rowndUser.data) } : {}),
      ...(isJsonRecord(rowndUser.meta) ? { meta: withoutPolicy(rowndUser.meta) } : {}),
    } as unknown as JsonValue,
    rownd_migration_complete: true,
  };

  for (const [key, value] of Object.entries(rowndUser.data || {})) {
    if (!isIdentityField(key) && !isInternalMetadataField(key) && value !== undefined) {
      metadata[key] = value as JsonValue;
    }
  }

  return metadata;
}

export function buildRowndAudience(
  currentPayload: JsonRecord,
  appVariantId?: string,
  pluginConfig: RowndPluginNormalisedConfig | undefined = getPluginConfig(),
) {
  const audience = getStringList(currentPayload.aud);
  const appId = pluginConfig?.appConfig?.id;

  if (appId) {
    audience.push(`app:${appId}`);
  }

  if (appVariantId) {
    audience.push(`app_variant:${appVariantId}`);
  }

  return audience.length > 0 ? { aud: [...new Set(audience)] } : {};
}

export function buildConfiguredSessionClaims(
  metadata?: RowndMetadata,
  pluginConfig: RowndPluginNormalisedConfig | undefined = getPluginConfig(),
): JsonRecord {
  if (!metadata) {
    return {};
  }

  const schema = pluginConfig?.schema || DEFAULT_ROWND_SCHEMA;
  const claims: JsonRecord = {};

  for (const [key, field] of Object.entries(schema)) {
    if (field.include_in_session_claims !== true || isInternalMetadataField(key, pluginConfig)) {
      continue;
    }

    const claimName = field.session_claim_name || key;
    if (RESERVED_SESSION_CLAIMS.has(claimName)) {
      continue;
    }
    const value = getRowndProfileData(metadata, pluginConfig)[key] ?? metadata[key];
    if (value !== undefined) {
      claims[claimName] = value as JsonValue;
    }
  }

  return claims;
}

export function getRowndAppUserId(
  userId: string,
  user: Awaited<ReturnType<typeof SuperTokens.getUser>>,
  currentPayload: JsonRecord,
  metadata?: RowndMetadata,
) {
  const originalUserId = metadata?.original_rownd_user?.data?.user_id;
  if (typeof originalUserId === "string") {
    return originalUserId;
  }

  if (typeof currentPayload.app_user_id === "string") {
    return currentPayload.app_user_id;
  }

  return user?.id || userId;
}

export function getAnonymousId(
  userId: string,
  user: Awaited<ReturnType<typeof SuperTokens.getUser>>,
  metadata?: RowndMetadata,
  currentPayload?: JsonRecord,
) {
  const originalAnonymousId = metadata?.original_rownd_user?.data?.anonymous_id;
  if (typeof originalAnonymousId === "string") {
    return originalAnonymousId;
  }

  const guestMethod = user?.loginMethods.find((loginMethod) => {
    return (
      loginMethod.recipeId === "thirdparty" &&
      getThirdPartyId(loginMethod) === GUEST_AUTH_METHOD_ID
    );
  });

  if (!guestMethod) {
    return undefined;
  }

  return typeof currentPayload?.anonymous_id === "string"
    ? currentPayload.anonymous_id
    : `anon_${user?.id || userId}`;
}

export function buildRowndSessionClaimPayload(input: {
  userId: string;
  user: Awaited<ReturnType<typeof SuperTokens.getUser>>;
  metadata?: RowndMetadata;
  currentPayload?: JsonRecord;
  appVariantId?: string;
  pluginConfig?: RowndPluginNormalisedConfig;
  authenticationOrigin?: "instant" | "authenticated";
}) {
  const currentPayload = input.currentPayload ?? {};
  const originalRowndUser = input.metadata?.original_rownd_user;
  const verifiedData = originalRowndUser?.verified_data as
    JsonRecord | undefined;
  const recordedOrigin = currentPayload.rownd_session_authentication;
  const authenticationOrigin = input.authenticationOrigin ??
    (recordedOrigin === "instant" || recordedOrigin === "authenticated" ? recordedOrigin : undefined);
  const authLevel = authenticationOrigin === "instant" ||
    (authenticationOrigin === undefined && currentPayload.auth_level === "instant") ? "instant" : getEffectiveAuthLevel(
      input.user,
      typeof currentPayload.auth_level === "string"
        ? currentPayload.auth_level
        : originalRowndUser?.auth_level,
      verifiedData,
    );
  const appUserId = getRowndAppUserId(
    input.userId,
    input.user,
    currentPayload,
    input.metadata,
  );
  const isAnonymous = [GUEST_AUTH_METHOD_ID, INSTANT_AUTH_METHOD_ID].includes(
    authLevel,
  );
  const anonymousId = getAnonymousId(
    input.userId,
    input.user,
    input.metadata,
    currentPayload,
  );
  const isVerifiedUser = authLevel !== "instant" && authLevel !== "unverified";
  const audience = buildRowndAudience(
    currentPayload,
    input.appVariantId,
    input.pluginConfig,
  );
  const configuredClaims = buildConfiguredSessionClaims(
    input.metadata,
    input.pluginConfig,
  );
  return {
    ...audience,
    ...configuredClaims,
    app_user_id: appUserId,
    auth_level: authLevel,
    ...(input.authenticationOrigin ? { rownd_session_authentication: input.authenticationOrigin } : {}),
    is_verified_user: isVerifiedUser,
    [ROWND_JWT_CLAIMS.AppUserId]: appUserId,
    [ROWND_JWT_CLAIMS.AuthLevel]: authLevel,
    [ROWND_JWT_CLAIMS.IsVerifiedUser]: isVerifiedUser,
    ...(isAnonymous ? { [ROWND_JWT_CLAIMS.IsAnonymous]: true } : {}),
    ...(anonymousId ? { anonymous_id: anonymousId } : {}),
  };
}

type OAuthClientLike = {
  audience?: string[];
};

export function normalizeRowndOAuthScopes(scopes: string[]) {
  return [...new Set(scopes.filter((scope) => scope.length > 0))];
}

export function getRowndOAuthAudience(input: {
  requestedAudience?: string;
  requestedResource?: string;
}) {
  const requested = input.requestedResource ?? input.requestedAudience;
  if (requested?.startsWith("app:")) {
    return requested;
  }

  return undefined;
}

export function applyRowndOAuthResourceParams(input: {
  params: Record<string, any>;
  userContext: Record<string, any>;
}) {
  const resource = firstString(input.params.resource);
  const audience = firstString(input.params.audience);
  const rowndAudience = getRowndOAuthAudience({
    requestedResource: resource,
    requestedAudience: audience,
  });

  if (!rowndAudience) {
    return undefined;
  }

  input.params.audience = audience ?? rowndAudience;
  delete input.params.resource;
  return rowndAudience;
}

export async function buildRowndOAuthPayload(input: {
  user: SuperTokensUser | undefined;
  client?: OAuthClientLike;
  scopes: string[];
  currentPayload?: JsonRecord;
  userContext?: Record<string, any>;
}) {
  const currentPayload = input.currentPayload ?? {};
  const metadata = input.user
    ? await getRowndMetadata(input.user, input.userContext)
    : undefined;
  const standardClaims = input.user
    ? buildStandardOAuthClaims(input.user, input.scopes, metadata!)
    : {};
  const rowndClaims = input.user
    ? buildRowndOAuthSessionClaims(
      input.user,
      currentPayload,
        metadata!,
        getConfigForUserContext(input.userContext),
    )
    : {};
  const audience = getRowndOAuthAudience({
    requestedAudience:
      typeof input.userContext?.rowndOAuthAudience === "string"
        ? input.userContext.rowndOAuthAudience
        : undefined,
  });
  return {
    ...currentPayload,
    ...standardClaims,
    ...rowndClaims,
    ...(audience ? { aud: audience } : {}),
  };
}

export async function buildRowndOAuthUserInfo(input: {
  user: SuperTokensUser;
  accessTokenPayload: JsonRecord;
  scopes: string[];
  currentPayload?: JsonRecord;
  userContext?: Record<string, any>;
}) {
  const standardClaims = input.scopes.some(
    (scope) => scope === "email" || scope === "phone" || scope === "profile",
  )
    ? buildStandardOAuthClaims(
      input.user,
      input.scopes,
      await getRowndMetadata(input.user, input.userContext),
    )
    : {};
  const rowndClaims = pickOAuthUserInfoRowndClaims(input.accessTokenPayload);

  return {
    ...input.currentPayload,
    ...standardClaims,
    ...rowndClaims,
  };
}

export function buildStandardOAuthClaims(
  user: SuperTokensUser,
  scopes: string[],
  metadata: RowndMetadata,
  pluginConfig: RowndPluginNormalisedConfig | undefined = getPluginConfig(),
) {
  const claims: JsonRecord = {};
  const rowndData = getRowndProfileData(metadata, pluginConfig);
  const verifiedData = isJsonRecord(metadata.original_rownd_user?.verified_data)
    ? metadata.original_rownd_user.verified_data
    : ({} as JsonRecord);

  if (scopes.includes("email")) {
    const email = firstRealEmail(firstString(rowndData.email), ...user.emails);
    if (email) {
      claims.email = email;
      claims.email_verified = isOAuthClaimVerified(
        verifiedData.email,
        email,
        user.loginMethods.some(
          (method) => method.hasSameEmailAs(email) && method.verified,
        ),
      );
    }
  }

  if (scopes.includes("phone")) {
    const phoneNumber =
      firstString(rowndData.phone_number) ?? user.phoneNumbers[0];
    if (phoneNumber) {
      claims.phone_number = phoneNumber;
      claims.phone_number_verified = isOAuthClaimVerified(
        verifiedData.phone_number,
        phoneNumber,
        user.loginMethods.some(
          (method) =>
            method.hasSamePhoneNumberAs(phoneNumber) && method.verified,
        ),
      );
    }
  }

  if (scopes.includes("profile")) {
    const givenName = firstString(rowndData.first_name);
    const familyName = firstString(rowndData.last_name);
    const name = [givenName, familyName].filter(Boolean).join(" ");

    if (name) claims.name = name;
    if (givenName) claims.given_name = givenName;
    if (familyName) claims.family_name = familyName;
    if (typeof metadata.original_rownd_user?.data?.updated_at === "string") {
      claims.updated_at = metadata.original_rownd_user.data.updated_at;
    }
  }

  return claims;
}

async function getRowndMetadata(
  user: SuperTokensUser,
  userContext?: Record<string, any>,
): Promise<RowndMetadata> {
  return (await inspectUserPresentationMetadata(user.id, userContext, user))
    .combinedMetadata;
}

function pickOAuthUserInfoRowndClaims(payload: JsonRecord) {
  const claims: JsonRecord = {};
  for (const key of [
    "app_user_id",
    "auth_level",
    "is_verified_user",
    "is_anonymous",
    "anonymous_id",
    "https://auth.rownd.io/app_user_id",
    "https://auth.rownd.io/auth_level",
    "https://auth.rownd.io/is_verified_user",
    "https://auth.rownd.io/is_anonymous",
  ]) {
    if (payload[key] !== undefined) {
      claims[key] = payload[key];
    }
  }

  return claims;
}

function firstString(value: unknown) {
  if (Array.isArray(value)) {
    return value.find((entry): entry is string => typeof entry === "string");
  }

  return typeof value === "string" && value.length > 0 ? value : undefined;
}

function firstRealEmail(...values: unknown[]) {
  return values.find((entry): entry is string => {
    return (
      typeof entry === "string" &&
      entry.length > 0 &&
      !isSuperTokensFakeEmail(entry)
    );
  });
}

function isOAuthClaimVerified(
  value: unknown,
  expectedValue: string,
  fallback: boolean,
) {
  return value === true || value === expectedValue || fallback;
}

function buildRowndOAuthSessionClaims(
  user: SuperTokensUser,
  currentPayload: JsonRecord,
  metadata: RowndMetadata,
  pluginConfig?: RowndPluginNormalisedConfig,
) {
  return buildRowndSessionClaimPayload({
    userId: user.id,
    user,
    metadata,
    currentPayload,
    pluginConfig,
  });
}

// Consumption runs with automatic linking disabled until its exact recipe ID is known.
export const passwordlessHistoryOwner = Symbol("rownd.passwordlessHistoryOwner");

export type HistoricalPasswordlessScope = {
  userId: string;
  email: string;
  tenantId: string;
  ownerRecipeUserIds: string[];
  recipeUserId?: string;
  denied?: boolean;
};

export function getHistoricalPasswordlessScope(userContext?: Record<string, any>) {
  return (userContext as Record<PropertyKey, any> | undefined)?.[
    passwordlessHistoryOwner
  ] as HistoricalPasswordlessScope | undefined;
}

export async function validateHistoricalPasswordlessOwner(
  scope: HistoricalPasswordlessScope,
  userContext?: Record<string, any>,
  requireLinked = false,
) {
  return (await loadHistoricalPasswordlessOwner(scope, userContext, requireLinked))?.owner;
}

async function loadHistoricalPasswordlessOwner(
  scope: HistoricalPasswordlessScope,
  userContext?: Record<string, any>,
  requireLinked = false,
) {
  const reject = () => {
    scope.denied = true;
    return undefined;
  };
  if (scope.denied) return undefined;
  // App callbacks and remote Core writes do not invalidate either local cache.
  clearSuperTokensCoreCallCache(userContext ?? {});
  invalidateReconciliationReads();
  // The SDK returns complete owner graphs, including recipe IDs, from this query.
  // Resolve both identities from the same response instead of fetching them again.
  const users = await SuperTokens.listUsersByAccountInfo(
    scope.tenantId, { email: scope.email }, true, userContext,
  );
  const owner = users.find((user) => user.id === scope.userId);
  if (!owner) return reject();
  let method: SuperTokensLoginMethod | undefined;
  if (scope.recipeUserId) {
    const consumedOwner = users.find((user) => user.loginMethods.some((candidate) =>
      candidate.recipeUserId.getAsString() === scope.recipeUserId));
    method = consumedOwner?.loginMethods.find((candidate) =>
      candidate.recipeUserId.getAsString() === scope.recipeUserId);
    if (!consumedOwner || !method || method.recipeId !== "passwordless" ||
      !method.verified || method.email?.trim().toLowerCase() !== scope.email ||
      !method.tenantIds.includes(scope.tenantId) ||
      (consumedOwner.id !== scope.userId && (requireLinked ||
        consumedOwner.id !== scope.recipeUserId || consumedOwner.isPrimaryUser ||
        consumedOwner.loginMethods.length !== 1))) return reject();
  } else if (requireLinked) return reject();
  if (users.some((user) => user.id !== scope.userId &&
    !(scope.recipeUserId && user.id === scope.recipeUserId &&
      !user.isPrimaryUser && user.loginMethods.length === 1 &&
      user.loginMethods[0]?.recipeUserId.getAsString() === scope.recipeUserId))) return reject();
  const historicalOwner = {
    ...owner,
    loginMethods: owner.loginMethods.filter((method) =>
      method.recipeUserId.getAsString() !== scope.recipeUserId),
  };
  if (!(await hasHistoricalEmailEligibility(
    historicalOwner, scope.email, scope.tenantId, userContext,
  ))) return reject();
  return { owner, method };
}

export async function hasHistoricalEmailEligibility(
  user: SuperTokensUser,
  email: string,
  tenantId: string,
  userContext?: Record<string, any>,
) {
  if (!hasUnverifiedMatchingEmail(user, email, tenantId)) return false;
  return evaluateHistoricalEmailEligibility(user, email, tenantId,
    await inspectLinkedUserMetadata(user.id, userContext, user));
}

function hasUnverifiedMatchingEmail(user: SuperTokensUser, email: string, tenantId: string) {
  if (isSyntheticEmail(email)) return false;
  email = email.trim().toLowerCase();
  const matching = user.loginMethods.filter(
    (method) =>
      !isGuestLoginMethod(method) &&
      method.tenantIds.includes(tenantId) &&
      method.email?.trim().toLowerCase() === email,
  );
  return matching.length > 0 && !matching.some((method) => method.verified);
}

export function evaluateHistoricalEmailEligibility(
  user: SuperTokensUser,
  email: string,
  tenantId: string,
  inspection: LinkedUserMetadataInspection,
) {
  if (!hasUnverifiedMatchingEmail(user, email, tenantId)) return false;
  email = email.trim().toLowerCase();
  const metadata = inspection.combinedMetadata;
  const pending = metadata.rownd_pending_verification;
  if (
    pending !== undefined &&
    (!Array.isArray(pending) || pending.some((plan) =>
      isJsonRecord(plan) && (plan.tenantId ?? PUBLIC_TENANT_ID) === tenantId &&
      (plan.status === "COMMITTING" || "retiredMethods" in plan ||
        "targetCanonicalRecipeUserId" in plan)))
  ) return false;
  if (metadata.rownd_migration_email_retirements?.[tenantId] !== undefined) {
    return false;
  }
  const hasHistory = (record: RowndMetadata) => [
    record.first_sign_in,
    record.last_sign_in,
    record.original_rownd_user?.meta?.first_sign_in,
    record.original_rownd_user?.meta?.last_sign_in,
  ].some((value) => typeof value === "string" && value.trim().length > 0);
  if (!hasHistory(metadata) && !hasHistory(inspection.primaryMetadata)) {
    if (!inspection.linkedMetadata.some(({ metadata }) => hasHistory(metadata))) return false;
  }
  const canonical = resolveEmailForAuthentication({
    user, metadata, email, tenantId,
  });
  if (
    canonical.status !== "NO_EMAIL" &&
    !(canonical.status === "SELECTED" && canonical.email === email)
  ) return false;

  // A policy-only view: never persist verification or relax the shared resolver.
  const historical = resolveEmailForAuthentication({
    user: {
      ...user,
      loginMethods: user.loginMethods.map((method) => ({
        ...method,
        verified: method.verified || (
          !isGuestLoginMethod(method) && method.tenantIds.includes(tenantId)
        ),
      })),
    },
    metadata,
    email,
    tenantId,
  });
  return historical.status === "SELECTED" && historical.email === email;
}

export async function findHistoricalEmailOwner(input: {
  email: string;
  tenantId: string;
  session?: SessionContainerInterface;
  userContext?: Record<string, any>;
  snapshot?: PasswordlessAuthSnapshot;
  requireNewPasswordless?: boolean;
}) {
  if (input.session && !hasOnlyGuestLoginMethods(await SuperTokens.getUser(
    input.session.getUserId(input.userContext), input.userContext,
  ))) return undefined;
  const users = input.snapshot?.users ?? await SuperTokens.listUsersByAccountInfo(
    input.tenantId,
    { email: input.email },
    true,
    input.userContext,
  );
  if (users.length !== 1) return undefined;
  if (input.requireNewPasswordless && users[0]!.loginMethods.some((method) => method.recipeId === "passwordless" &&
    method.email?.trim().toLowerCase() === input.email.trim().toLowerCase() &&
    method.tenantIds.includes(input.tenantId))) return undefined;
  const inspection = input.snapshot?.inspections.get(users[0]!.id);
  if (inspection) return evaluateHistoricalEmailEligibility(users[0]!, input.email, input.tenantId, inspection)
    ? users[0] : undefined;
  return await hasHistoricalEmailEligibility(
    users[0]!, input.email, input.tenantId, input.userContext,
  )
    ? users[0] : undefined;
}

export async function linkHistoricalPasswordlessUser(
  scope: HistoricalPasswordlessScope,
  decide: NonNullable<NonNullable<Parameters<typeof AccountLinking.init>[0]>["shouldDoAutomaticAccountLinking"]>,
  userContext: UserContext,
) {
  const reject = () => {
    scope.denied = true;
    return undefined;
  };
  const initial = await loadHistoricalPasswordlessOwner(scope, userContext);
  if (!initial || !scope.recipeUserId || !initial.method) return reject();
  let owner = initial.owner;
  const method = initial.method;
  const recipeUserId = SuperTokens.convertToRecipeUserId(scope.recipeUserId);
  if (!owner.isPrimaryUser) {
    if (!(await decide(method, undefined, undefined, scope.tenantId, userContext)).shouldAutomaticallyLink) return reject();
    const currentOwner = await validateHistoricalPasswordlessOwner(scope, userContext);
    if (!currentOwner) return reject();
    owner = currentOwner;
    const promotionMethod = owner.loginMethods[0]!;
    if (!(await decide(promotionMethod, undefined, undefined, scope.tenantId, userContext)).shouldAutomaticallyLink ||
      !(await validateHistoricalPasswordlessOwner(scope, userContext))) return reject();
    const primary = await AccountLinking.createPrimaryUser(promotionMethod.recipeUserId, userContext);
    if (primary.status !== "OK" || primary.user.id !== scope.userId) return reject();
    const promotedOwner = await validateHistoricalPasswordlessOwner(scope, userContext);
    if (!promotedOwner) return reject();
    owner = promotedOwner;
  }
  if (!owner || !(await decide(method, owner, undefined, scope.tenantId, userContext)).shouldAutomaticallyLink ||
    !(await validateHistoricalPasswordlessOwner(scope, userContext))) return reject();
  const linked = await AccountLinking.linkAccounts(recipeUserId, scope.userId, userContext);
  if (linked.status !== "OK" || linked.user.id !== scope.userId) return reject();
  return validateHistoricalPasswordlessOwner(scope, userContext, true);
}

export async function shouldLinkRowndAccounts(
  input: Parameters<
    NonNullable<
      NonNullable<
        Parameters<typeof AccountLinking.init>[0]
      >["shouldDoAutomaticAccountLinking"]
    >
  >,
) {
  const [newAccountInfo, existingUser, session, tenantId, userContext] = input;

  const scope = getHistoricalPasswordlessScope(userContext);
  if (scope) {
    const deny = { shouldAutomaticallyLink: false, shouldRequireVerification: false };
    // The SDK must finish consuming before we can distinguish its recipe user
    // from another passwordless identity that appeared concurrently.
    if (!scope.recipeUserId) return deny;
    const recipeUserId = (newAccountInfo as SuperTokensLoginMethod)?.recipeUserId?.getAsString();
    if (session || tenantId !== scope.tenantId ||
      newAccountInfo?.email?.trim().toLowerCase() !== scope.email ||
      !recipeUserId || (newAccountInfo.recipeId === "passwordless"
      ? recipeUserId !== scope.recipeUserId
      : !scope.ownerRecipeUserIds.includes(recipeUserId)) ||
      (existingUser && existingUser.id !== scope.userId)) {
      scope.denied = true;
      return deny;
    }
    const owner = await validateHistoricalPasswordlessOwner(scope, userContext);
    if (!owner) return deny;
    const method = owner.loginMethods.find((candidate) =>
      candidate.recipeUserId.getAsString() === recipeUserId);
    if (recipeUserId !== scope.recipeUserId && (!method ||
      method.recipeId !== newAccountInfo.recipeId || isGuestLoginMethod(method) ||
      method.email?.trim().toLowerCase() !== scope.email ||
      !method.tenantIds.includes(tenantId))) {
      scope.denied = true;
      return deny;
    }
    return { shouldAutomaticallyLink: true, shouldRequireVerification: false, historicalEmail: true };
  }

  if (session) {
    const currentUser = await SuperTokens.getUser(
      session.getUserId(userContext),
      userContext,
    );

    if (hasOnlyGuestLoginMethods(currentUser)) {
      return {
        shouldAutomaticallyLink: true,
        shouldRequireVerification: false,
      };
    }

    if (
      currentUser &&
      !isGuestAccountInfo(newAccountInfo) &&
      doesAccountInfoMatchAuthMethod(currentUser, newAccountInfo, tenantId)
    ) {
      return {
        shouldAutomaticallyLink: true,
        shouldRequireVerification: true,
      };
    }

    return undefined;
  }

  const email = newAccountInfo?.email;
  if (!email || isGuestAccountInfo(newAccountInfo)) {
    return undefined;
  }
  const accountInfo = { ...newAccountInfo, email };

  const normalizedEmail = email.trim().toLowerCase();
  const reuseThirdPartyCache =
    getPluginConfig()?.metadataMode === "canonical" &&
    accountInfo.thirdParty !== undefined;
  const matchingUsers = existingUser
    ? [existingUser]
    : (await SuperTokens.listUsersByAccountInfo(
      tenantId,
      reuseThirdPartyCache
        ? { email, thirdParty: accountInfo.thirdParty }
        : { email },
      true,
      userContext,
    )).filter((user) =>
      !reuseThirdPartyCache ||
      user.loginMethods.some(
        (method) =>
          method.tenantIds.includes(tenantId) &&
          method.email?.trim().toLowerCase() === normalizedEmail,
      ),
    );

  if (newAccountInfo.recipeId === "passwordless" && matchingUsers.length === 1 &&
    hasUnverifiedMatchingEmail(matchingUsers[0]!, email, tenantId)) {
    const owner = await findHistoricalEmailOwner({ email, tenantId, userContext,
      snapshot: existingUser ? undefined : { users: matchingUsers, inspections: new Map() } });
    if (owner && (!existingUser || existingUser.id === owner.id)) {
      return { shouldAutomaticallyLink: true, shouldRequireVerification: false, historicalEmail: true };
    }
  }

  let verifiedMatches = matchingUsers.filter((user) =>
    hasVerifiedMatchingEmailLoginMethod(user, accountInfo, tenantId),
  );
  let canonicalMatches = await Promise.all(
    verifiedMatches.map((user) =>
      hasAuthenticationEmailForTenant(user, email, tenantId, userContext),
    ),
  );
  if (
    verifiedMatches.length > 0 &&
    canonicalMatches.every((match) => match === undefined)
  ) {
    const listedUsers = existingUser
      ? await SuperTokens.listUsersByAccountInfo(
        tenantId,
        { email },
        true,
        userContext,
      )
      : matchingUsers;
    verifiedMatches = listedUsers.filter((user) =>
      user.loginMethods.some(
        (method) =>
          !isGuestLoginMethod(method) &&
          method.tenantIds.includes(tenantId) &&
          method.verified &&
          method.email?.toLowerCase() === email.toLowerCase(),
      ),
    );
    canonicalMatches = await Promise.all(
      verifiedMatches.map((user) =>
        hasAuthenticationEmailForTenant(user, email, tenantId, userContext),
      ),
    );
  }
  const canonicalMatchCount = canonicalMatches.filter(
    (match) => match === true,
  ).length;
  const hasCanonicalConflict = canonicalMatches.some(
    (match) => match === false,
  );
  if (canonicalMatchCount === 1 && !hasCanonicalConflict) {
    return {
      shouldAutomaticallyLink: true,
      shouldRequireVerification: true,
    };
  }

  if (canonicalMatchCount > 0 || hasCanonicalConflict) {
    return {
      shouldAutomaticallyLink: false,
      shouldRequireVerification: false,
    };
  }

  return undefined;
}

// Passed explicitly between adjacent read-only phases; never retained in userContext.
export type PasswordlessAuthSnapshot = {
  users: SuperTokensUser[];
  inspections: Map<string, LinkedUserMetadataInspection>;
};

export async function doesRowndAccountInfoExist(input: {
  tenantId: string;
  email?: string;
  phoneNumber?: string;
  userContext?: Record<string, any>;
  snapshot?: PasswordlessAuthSnapshot;
}) {
  const users = input.snapshot?.users ?? await SuperTokens.listUsersByAccountInfo(
    input.tenantId,
    input.email ? { email: input.email } : { phoneNumber: input.phoneNumber! },
    true,
    input.userContext,
  );
  if (!input.email) {
    return users.length > 0;
  }
  if (isSyntheticEmail(input.email)) return false;

  const email = input.email.trim().toLowerCase();
  const matches = await Promise.all(
    users.map(async (user) => {
      const inspection = input.snapshot?.inspections.get(user.id) ??
        await inspectLinkedUserMetadata(user.id, input.userContext, user);
      const metadata = inspection.combinedMetadata;
      const resolutionInput = {
        user,
        metadata,
        tenantId: input.tenantId,
        email,
      };
      const canonical = resolveEmailForAuthentication(resolutionInput);
      if (canonical.status === "SELECTED" && canonical.email === email) {
        return true;
      }
      // Imported passwordless methods can receive a sign-in code before verification.
      const passwordless = resolveEmailForAuthentication({
        ...resolutionInput,
        passwordlessOnly: true,
      });
      return (passwordless.status === "SELECTED" && passwordless.email === email) ||
        (users.length === 1 && evaluateHistoricalEmailEligibility(user, email, input.tenantId, inspection));
    }),
  );
  return matches.some(Boolean);
}

async function hasAuthenticationEmailForTenant(
  user: NonNullable<Awaited<ReturnType<typeof SuperTokens.getUser>>>,
  email: string,
  tenantId: string,
  userContext?: Record<string, any>,
) {
  if (isSyntheticEmail(email)) return false;
  const metadata = (await inspectUserPresentationMetadata(user.id, userContext, user))
    .combinedMetadata;
  const canonical = resolveEmailForAuthentication({
    user,
    metadata,
    tenantId,
    email,
  });
  if (canonical.status === "NO_EMAIL") return undefined;
  return (
    canonical.status === "SELECTED" &&
    canonical.email === email.trim().toLowerCase()
  );
}

export function mapMethod(method: SuperTokensLoginMethod) {
  if (method.recipeId === "thirdparty") {
    if (getThirdPartyId(method) === "google") return "google";
    if (getThirdPartyId(method) === "apple") return "apple";
  } else if (method.recipeId === "passwordless") {
    if (method.email) return "email";
    if (method.phoneNumber) return "phone";
  } else if (method.recipeId === "emailpassword") {
    return "email";
  }

  return "email";
}

export function getThirdPartyId(method: SuperTokensLoginMethod) {
  return method.thirdParty?.id;
}

export function getThirdPartyUserId(method: SuperTokensLoginMethod) {
  return method.thirdParty?.userId;
}

function getGuestAuthLevel(
  user: Awaited<ReturnType<typeof SuperTokens.getUser>>,
) {
  const guestMethod = user?.loginMethods.find((method) => {
    return (
      method.recipeId === "thirdparty" &&
      getThirdPartyId(method) === GUEST_AUTH_METHOD_ID
    );
  });
  if (guestMethod) {
    return GUEST_AUTH_METHOD_ID;
  }

  const instantMethod = user?.loginMethods.find((method) => {
    return (
      method.recipeId === "thirdparty" &&
      getThirdPartyId(method) === INSTANT_AUTH_METHOD_ID
    );
  });

  return instantMethod ? INSTANT_AUTH_METHOD_ID : undefined;
}

export function hasOnlyGuestLoginMethods(
  user: Awaited<ReturnType<typeof SuperTokens.getUser>>,
) {
  return (
    !!user?.loginMethods.length && user.loginMethods.every(isGuestLoginMethod)
  );
}

export function isGuestLoginMethod(method: SuperTokensLoginMethod) {
  const thirdPartyId = getThirdPartyId(method);
  return (
    method.recipeId === "thirdparty" &&
    (thirdPartyId === GUEST_AUTH_METHOD_ID ||
      thirdPartyId === INSTANT_AUTH_METHOD_ID)
  );
}

function isGuestAccountInfo(input?: {
  recipeId: string;
  thirdParty?: { id: string };
}) {
  return (
    input?.recipeId === "thirdparty" &&
    (input.thirdParty?.id === GUEST_AUTH_METHOD_ID ||
      input.thirdParty?.id === INSTANT_AUTH_METHOD_ID)
  );
}

function doesAccountInfoMatchAuthMethod(
  user: Awaited<ReturnType<typeof SuperTokens.getUser>>,
  accountInfo: {
    recipeId: string;
    email?: string;
    phoneNumber?: string;
    thirdParty?: { id: string; userId: string };
  },
  tenantId: string,
) {
  if (!user) {
    return false;
  }

  const normalizedEmail = accountInfo.email?.toLowerCase();
  if (normalizedEmail) {
    return user.loginMethods.some((method) => {
      if (
        isGuestLoginMethod(method) ||
        !method.tenantIds.includes(tenantId) ||
        !method.email ||
        !method.verified
      ) {
        return false;
      }

      return method.email.toLowerCase() === normalizedEmail;
    });
  }

  if (accountInfo.phoneNumber) {
    return user.loginMethods.some((method) => {
      return (
        !isGuestLoginMethod(method) &&
        method.tenantIds.includes(tenantId) &&
        method.verified &&
        method.phoneNumber === accountInfo.phoneNumber
      );
    });
  }

  return false;
}

function hasVerifiedMatchingEmailLoginMethod(
  user: NonNullable<Awaited<ReturnType<typeof SuperTokens.getUser>>>,
  accountInfo: {
    recipeId: string;
    email: string;
    thirdParty?: { id: string; userId: string };
  },
  tenantId: string,
) {
  const normalizedEmail = accountInfo.email.toLowerCase();
  const thirdParty = accountInfo.thirdParty;

  const hasConflictingProviderIdentity =
    accountInfo.recipeId === "thirdparty" &&
    thirdParty !== undefined &&
    user.loginMethods.some((method) => {
      const existingThirdParty = method.thirdParty;
      return (
        method.recipeId === "thirdparty" &&
        method.tenantIds.includes(tenantId) &&
        existingThirdParty?.id === thirdParty.id &&
        existingThirdParty.userId !== thirdParty.userId
      );
    });

  return user.loginMethods.some((method) => {
    if (
      isGuestLoginMethod(method) ||
      !method.tenantIds.includes(tenantId) ||
      !method.verified ||
      method.email?.toLowerCase() !== normalizedEmail
    ) {
      return false;
    }

    // A verified passwordless email can anchor linking despite a historical provider identity.
    if (hasConflictingProviderIdentity) {
      return method.recipeId === "passwordless";
    }

    if (method.recipeId !== accountInfo.recipeId) {
      return true;
    }

    return (
      method.recipeId === "thirdparty" &&
      method.thirdParty?.id !== accountInfo.thirdParty?.id
    );
  });
}

function hasVerifiedRealLoginMethod(
  user: Awaited<ReturnType<typeof SuperTokens.getUser>>,
) {
  return !!user?.loginMethods.some((method) => {
    if (isGuestLoginMethod(method)) {
      return false;
    }

    if (method.recipeId === "passwordless") {
      return !!(method.email || method.phoneNumber);
    }

    if (method.recipeId === "thirdparty") {
      return !!getThirdPartyUserId(method) && method.verified === true;
    }

    if (method.recipeId === "emailpassword") {
      return !!method.email && method.verified === true;
    }

    return method.verified === true;
  });
}

export function getEffectiveAuthLevel(
  user: Awaited<ReturnType<typeof SuperTokens.getUser>>,
  originalAuthLevel?: string,
  verifiedData?: JsonRecord,
) {
  if (hasVerifiedRealLoginMethod(user)) {
    return "verified";
  }

  if (originalAuthLevel === INSTANT_AUTH_METHOD_ID) {
    return INSTANT_AUTH_METHOD_ID;
  }

  return (
    getGuestAuthLevel(user) ||
    originalAuthLevel ||
    (verifiedData && Object.keys(verifiedData).length > 0
      ? "verified"
      : "unverified")
  );
}

export function canUpdateUserDataField(
  field: string,
  pluginConfig: RowndPluginNormalisedConfig | undefined = getPluginConfig(),
) {
  if (isSignInMethodOperationalMetadataKey(field) || isAppVariantKey(field)) return false;
  // Dual-write rejects what canonical would, so no new owner becomes unpublishable.
  if ((pluginConfig?.metadataMode === "canonical" || isDualWriteMetadataMode(pluginConfig)) &&
      (INTERNAL_METADATA_FIELDS.has(field) || isCanonicalReservedMetadataKey(field))) {
    return false;
  }
  const schema = pluginConfig?.schema || DEFAULT_ROWND_SCHEMA;
  const schemaField = schema[field];

  if (!schemaField) {
    return false;
  }

  const ownedBy =
    field === "google_id" || field === "apple_id"
      ? "app"
      : schemaField.owned_by || "user";

  return ownedBy !== "app" && schemaField.read_only !== true;
}
