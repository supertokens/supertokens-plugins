# SuperTokens Rownd User Migration Plugin

This plugin facilitates the migration of users and sessions from Rownd to SuperTokens.

## Connected sign-in methods (opt-in)

### Rollout and rollback

1. Deploy the feature release to **every backend instance** with management disabled (the default).
2. Deploy the compatible Hub. It uses the capability below and does not call endpoints on older plugins.
3. Enable `connectedSignInMethods: { enabled: true }`, optionally per tenant through `resolveConfig`.

Reconnect has no separate flag. Upgrade every backend instance before deploying
clients that send the reconnect marker. A v2.4.0 instance ignores the marker
and still denies a disconnected subject. It also ignores the retired-anchor
marker after a completed reconnect: built-in sign-in does not use a retired
anchor, but custom session issuance must not use it during binary rollback.
For mapped owners, reconnect clears the internal policy first and the
SDK-visible policy last. Until that last write, v2.4.0 canonical readers still
have the record they need to deny ordinary sign-in and new session issuance.

After the first disconnect, **do not roll back to a binary that ignores owner
policy or the disconnected-identity index**. Old instances can recreate and
auto-link the removed recipe. To roll back the UI, set the flag to `false` on
the supporting fleet. This removes the capability and returns 404 on the
management routes; enforcement remains on. Binary rollback after a disconnect is
unsupported. There is no enforcement-only backport. If a binary rollback is
unavoidable, keep affected authentication traffic paused until a build that
enforces both records is deployed. Use `rownd_disconnect_completed`
and `rownd_disconnect_step_failed` (tenant, provider, hashed owner ID) to scope an
incident: Core UserMetadata cannot enumerate all affected owners. Do not clear
policy or index records during rollback.

### API and enforcement

When enabled and Session, UserMetadata, Passwordless, AccountLinking and
Multitenancy are initialized, `GET /plugin/rownd/app-config` adds:

```json
{"plugin_capabilities":{"connected_sign_in_methods":{"version":1,"reconnect":{"version":1}}}}
```

Authenticated, database-backed endpoints (relative to `apiBasePath`):

- `GET /plugin/rownd/user/sign-in-methods`: returns `status`, `user_id`, `tenant_id`,
  `methods` and `reauthentication` (`{ method: "email", identifier }` or `null`).
  Methods have opaque `id`, `kind` (`email`, `phone`, `sso`), optional
  `provider`/`identifier`, `verified`, `can_disconnect`, and optional
  `disconnect_block_reason`. An email+phone Passwordless recipe yields two
  rows with distinct IDs. Recovery rows have `pending_disconnect: true`.
  Send `?include_disconnected=1` to also list completed, still-blocked SSO
  methods. These rows have `disconnected: true`, `can_disconnect: false`,
  `can_reconnect`, no identifier, and, when applicable, `reconnect_block_reason`
  and `pending_reconnect: true`. A linked but still-blocked method is never
  shown as connected, even when the query parameter is omitted.
- `POST /plugin/rownd/user/sign-in-methods/disconnect`: accepts `method_id`,
  `expected_user_id` and `expected_tenant_id`. The IDs are preconditions, not
  account selectors. Success is `{"status":"OK","signed_out":true}` after
  recipe removal and revocation of **all account sessions across tenants**.

Only single-tenant SSO identities with an enabled, verified canonical Passwordless
email can be removed. Pending email changes and ambiguous canonical methods block
removal. The server requires a receipt from canonical-email code consumption less
than 10 minutes ago, bound to the initiating session. Otherwise, eligible rows
show `SIGN_IN_METHOD_REAUTHENTICATION_REQUIRED`; sign out and sign in with the
retained email. When fresh, the list returns `reauthentication_valid_until` (epoch
milliseconds) and `reauthentication_valid_for_ms` (remaining milliseconds at
response time). Use the latter for a client timer so device clock skew does not
block disconnect. The server still validates proof at POST time.
Refresh, SSO, migration and consumption that retains an SSO-bound session do not
create this receipt.

Management errors include `{ status: "ERROR", code, error_code, message, reauthentication? }`:
404 for unavailable management, 403 for missing proof, and 409 for ownership,
eligibility, policy or incomplete cleanup. Without a `reconnect` marker, a disconnected subject signing in
with SSO in its original tenant, including a signed-in user trying to add it,
gets HTTP 200 with exactly
`{ status: "SIGN_IN_UP_NOT_ALLOWED", reason: "SIGN_IN_METHOD_DISCONNECTED" }`.
Requests carrying `reconnect` may receive the reconnect-specific reasons below.
A sign-in racing the removal can leave a standalone recipe user, but the
denied attempt does not issue a session. See the cleanup procedure below.

The plugin stores intent and the per-tenant identity index before destructive work.
Neither is rolled back. If the disconnect fails once the intent may have been saved, the plugin
also tries to revoke every session of the account, including the one making the request, and
returns the original error. After interrupted cleanup, sign in with the retained email
and retry the pending row. This also rebuilds the index if Core committed intent
but the index write failed. Completion does not lift suppression.
The primary ID, Rownd mapping, canonical email, profile, tenant roles and backend
TOTP are preserved. **A disconnect is permanent unless the owner reconnects it.**
Support cannot undo it on a live account. Once the
whole account is deleted, the identity can sign up again as a new account.
Accounts with disconnect policy cannot be re-imported from Rownd or reconciled
in ways that restore disconnected SSO providers. Already-migrated accounts can
still migrate valid, non-expired Rownd JWT sessions via `/plugin/rownd/migrate`
or `/plugin/migrate-session` onto a surviving, non-disconnected login method
without restoring any disconnected provider; incomplete or corrupted policy
states return HTTP 400 with `status: "ERROR"` and a policy `error_code`.

Custom session issuance must use a **live recipe user ID**. When a disconnected
SSO recipe was the primary anchor, the account's internal primary ID and mapped
Rownd ID still identify the account but not a live credential. Passing that
anchor to session creation returns `UNAUTHORISED` with message
`SIGN_IN_METHOD_DISCONNECTED` (warn level). Use the retained Passwordless
recipe's ID; the plugin does not silently change which factor a session represents.
This remains true after the owner reconnects: the newly linked recipe has its own ID.

Enforcement stays on at sign-in, session issuance, linking and tenant association
regardless of the management flag. `getSession` and session refresh use the SDK as is: the plugin
doesn't check disconnect policy there and adds no Core calls.

Disconnect revokes Core sessions before and after removing the recipe. A
previously issued access token can still pass stateless verification until expiry.
For sensitive endpoints, use `checkDatabase: true` to check Core revocation.
The issuance/publication checks and session revocation aren't one transaction, so policy is
checked again after a session is created and before its tokens are returned:

- The buffered Passwordless and ThirdParty HTTP APIs recheck policy before returning credentials.
- Other `createNewSession` calls for a real SSO recipe (including app code and `/migrate`) read
  the identity index again, outside the Core call cache. If the method was disconnected
  meanwhile, the plugin logs `rownd_disconnect_auth_denied`, revokes the new session and returns
  `UNAUTHORISED` (`/migrate` returns HTTP 400). If Core can't be read, it revokes the new session and rethrows the error.
  Passwordless and guest sessions need no second check.

If the recheck runs too early to see a disconnect, that disconnect's own revocation finds the session.

#### Sessions that can outlive a disconnect

Refresh does not look for disconnected methods. A session that escapes revocation keeps working
**for as long as the client keeps refreshing it**, because each refresh extends its expiry:

- **Interrupted disconnects.** The process crashes after the intent is saved but before sessions are
  revoked, or a Core outage also blocks the extra revocation. New sign-ins with the method are
  blocked, but its existing sessions stay active until the disconnect is retried.
- **Changes made directly in Core.** They bypass the plugin's checks. Don't restore or move
  credentials there.
- **Backends without the plugin, or on an older version during a rollout.** They can create a
  session without the second check. Upgrade every instance.
- **Sessions that escaped before this version.** Earlier versions ended them on refresh.

Alert on these events:

- `rownd_disconnect_step_failed`: a disconnect failed. Check that the user has retried it, or revoke
  the account's sessions.
- `rownd_disconnect_revocation_failed`: sessions could not be revoked. With step `create_session`, the
  new session's tokens were never returned, so no action is needed. With any other step, revoke
  the account's sessions.

A crash logs nothing. To check an account, call `inspectSignInMethodPolicy({ userId })`: an intent
without `completed: true` is a disconnect that never finished. There is no way to list all such
accounts, because Core can't search metadata. To end every session of an account, call
`Session.revokeAllSessionsForUser(userId)` from `supertokens-node/recipe/session`.

Ordinary sign-in uses the existing owner metadata read. Real-provider SSO adds
one identity-index read on return and a second after a new recipe is created.
Automatic linking also checks the candidate's metadata for policy left behind
by a previous unlink.
When management is enabled, a fresh retained-email session stores proof in
its creation write. Reusing a session doesn't renew proof; sign out and sign in
with the retained email to obtain a fresh receipt.

New disconnects publish intent and completion on the SDK-visible `user.id` row
and, when mapped, the literal internal owner row for compatibility and migration.
Records remain bound to the immutable internal owner. Compatibility and
dual-write recognize either copy and reject conflicting copies. Canonical
sign-in reads only `user.id` on the no-policy path. Dual-write canonical
republishing carries policy separately from public presentation; the index
stays on its `rownd_dsi:<hash>` row.

### Reconnect API

After authenticating with the retained email, send an ordinary ThirdParty
`POST /signinup` with the current session, FDI 3.1 or later (or no FDI
header), `shouldTryLinkingWithSessionUser: true`, the provider credential,
and `reconnect: { method_id, expected_user_id }` from the list. The session
selects the tenant. Both the retained-email receipt and provider proof must
match; selecting a different provider account cannot create a new recipe.

Success returns the standard SDK `OK` result. Confirm the expected `user.id`
and provider method in the session tenant. The same session is kept; accept
an updated access token for changed claims. Do not treat reconnect as a new
sign-in. SDK MFA rules still apply if configured.

Marked policy denials use `SIGN_IN_UP_NOT_ALLOWED`. Reasons with the
`SIGN_IN_METHOD_` prefix are `RECONNECT_UNAVAILABLE`,
`RECONNECT_INVALID_REQUEST`, `ACCOUNT_CHANGED`, `RECONNECT_NOT_FOUND`,
`DISCONNECT_PENDING`, `REAUTHENTICATION_REQUIRED`, `EMAIL_CHANGE_PENDING`,
`RETAINED_EMAIL_REQUIRED`, `RECONNECT_IDENTITY_MISMATCH`,
`RECONNECT_CONFLICT`, and `OPERATION_INCOMPLETE`. Invalid policy and owner-graph
conflicts still use `DISCONNECT_POLICY_INVALID` and `DISCONNECT_OWNER_CHANGED`.
The SDK can also reject the request before the plugin runs (for example an expired
session or an unknown provider). Reload the list after reauthentication or if
the account changed.

Retry interrupted reconnects with fresh provider proof. An attempt record does
not grant authorization or block sign-in by itself. A link left behind before
the policy lift is still blocked; the next attempt verifies the link and
finishes the lift. No expiry, cancellation, or background cleanup is needed.
Migration and reconciliation remain blocked for accounts with a retired primary
anchor. Support can correlate `rownd_reconnect_*` logs using `attemptId` and the
hashed owner ID without logging the provider subject.

**Required before enabling canonical mode if earlier internal-only disconnect
records exist.** This also applies when upgrading a test deployment already in
canonical mode. Pause auth/policy writers, and include policy backfill in the
offline publication pass for every owner. Use the offline publisher's owner
inventory or the internal IDs from the rollout (Core cannot enumerate metadata).
For each affected owner, call
`publishSignInMethodPolicy({ userId, dryRun: true })`, review the keys and SDK ID,
then apply with `dryRun: false`. Run the dry run again: no keys should remain.
This helper copies only policy, not profile metadata, and refuses conflicting
copies. Compatibility/dual-write can run without backfill; don't switch to
canonical until every legacy mapped record is accounted for.
An unindexed internal-only record is invisible to canonical sign-in until this
step completes.

SDK `linkAccounts` does extra policy reads because it receives IDs without the
SDK's sign-in snapshots. It refuses to move a policy-bearing recipe even if an
earlier `unlinkAccount` made it a standalone Passwordless user. Unlinking a
recipe is not a supported way to move or clear disconnect policy.

### Support procedure

1. For an incomplete disconnect, have the user sign in with the retained email and
   finish the pending row. Until then, revoke the account's sessions if they may have survived (see
   [Sessions that can outlive a disconnect](#sessions-that-can-outlive-a-disconnect)). If it fails again, correlate the logged failure step
   and code with the SHA-256 hash of the internal owner ID.
2. For `DISCONNECT_OWNER_CHANGED` or `DISCONNECT_POLICY_INVALID`, run
   `inspectSignInMethodPolicy({ userId, tenantId })` **server-side**. It reports
   intents, completions, reconnect attempts, retired anchors, invalid records, fences, unknown versions, dual ID
   mappings, and linked/pinned owners. Treat the output as sensitive.
3. Resolve ownership conflicts before clearing a fence. Pause concurrent policy
   writers (Core metadata does not support compare-and-swap), preview
   `repairSignInMethodPolicy({ userId, remove: ["fences", "invalid"], dryRun: true })`,
   review the exact keys, and repeat with `dryRun: false`. Re-inspect before
   resuming traffic. For a live account, repair does not change the graph, index,
   valid intents or completions, or records of unknown versions. It cannot undo a
   disconnect. Escalate ambiguous ownership, orphaned completions, unknown formats,
   and live completed identities.
4. If a racing SSO sign-in left a standalone recipe, pause affected writes and
   match the `recipeUserId` or identity hash from `inspectSignInMethodPolicy`
   against trusted Core records. In Core, verify the result is a single, unlinked recipe with no active
   sessions. Check the application for associated customer data. Delete only
   the verified orphan recipe, not the mapped
   owner or its policy/index. Escalate if ownership or provenance is unclear.
5. The plugin's `DELETE /plugin/rownd/user` and full-account SDK `deleteUser`
   erase the owner's index entries and leftover metadata. Recipe-only deletion
   used to disconnect a method does not erase policy. Core-direct deletions
   bypass cleanup; sign-in treats entries as lapsed only after a fresh owner
   absence check succeeds. Mapping conflicts and lookup errors fail closed.
   For erasure after Core-direct deletion or a failed cleanup, use the **original
   internal owner ID**: preview `repairSignInMethodPolicy({ userId, remove:
   ["deleted-owner"], dryRun: true })`, review the metadata keys and index IDs,
   then apply with `dryRun: false`. This removes leftover literal owner metadata
   and only the index entries belonging to that deleted owner. If the metadata
   was already removed, pass the `indexId` (`rownd_dsi:<hash>`) from prior
   inspection to both calls. Pause writers while running repair, and record the
   IDs before Core-direct deletion: Core has no metadata enumeration. New
   disconnect policy stores hashes, not raw provider subjects.

Policy denials from SDK linking and association calls are also SuperTokens
`BAD_INPUT_ERROR`s. Use the SuperTokens error handler for app-defined routes, or
catch the exported `DisconnectedSignInMethodError` and map its `code` to a 4xx.

Owner keys begin `rownd_disconnected_sign_in_identity_`; `completion_` and
`owner_transition_conflict_` mark completions and fences. The identity index is
stored separately on `rownd_dsi:<hash>` rows. For tests, see the real-Core
integration suites and `session-policy-cost.integration.test.ts`.
To include the mixed-version check, unpack the published v2.4.0 tarball and
set `ROWND_NODE_PRE_RECONNECT_PACKAGE` to the absolute path of its `package` directory.

## Installation

```bash
npm install @supertokens-plugins/rownd-nodejs
```

## Quick Start

### Backend Configuration

Initialize the plugin in your SuperTokens backend configuration.

> [!IMPORTANT]
> This plugin always requires the `Session` and `UserMetadata` recipes. Enable `Passwordless` for email/phone, `ThirdParty` for Google/Apple/guest/anonymous users, and `EmailVerification` for verified email profile updates. `AccountLinking` is required for email changes and whenever migrated Rownd users may have multiple supported login methods.

```typescript
import SuperTokens from "supertokens-node";
import Session from "supertokens-node/recipe/session";
import UserMetadata from "supertokens-node/recipe/usermetadata";
import RowndMigrationPlugin from "@supertokens-plugins/rownd-nodejs";

SuperTokens.init({
  appInfo: {
    // your app info
  },
  recipeList: [
    Session.init(),
    UserMetadata.init(),
    // your other recipes
  ],
  experimental: {
    plugins: [
      RowndMigrationPlugin.init({
        rowndAppKey: process.env.ROWND_APP_KEY,
        rowndAppSecret: process.env.ROWND_APP_SECRET,
        rowndJwtAudience: process.env.ROWND_JWT_AUDIENCE, // e.g. app:your-rownd-app-id
        enableDebugLogs: process.env.ENABLE_DEBUG_LOGS === "true",
      }),
    ],
  },
});
```

### Disabling Rownd User Migration

After migration is complete, disable Rownd user and session migration to run
the compatibility endpoints without Rownd credentials:

```typescript
RowndMigrationPlugin.init({
  disableRowndUserMigration: true,
});
```

This prevents the Rownd API client and the `/plugin/rownd/migrate` and
`/plugin/migrate-session` routes from being initialized. Other compatibility
endpoints remain enabled. Passwordless and email-verification links continue to
use the Rownd Hub with an internal dummy app key when `rowndAppKey` is omitted.
The plugin logs a warning during initialization while migration is disabled.

### Migrating existing users without Rownd app credentials

If the Rownd application credentials are unavailable, leave all three app
credential fields out and keep migration enabled:

```typescript
RowndMigrationPlugin.init({ rowndJwtAudience: "app:your-rownd-app-id" });
```

Both migration routes remain available. A valid Rownd token can create a
SuperTokens session only for an existing user with a published bidirectional
user-ID mapping and a login method in the requested tenant. The
`rownd_migration_complete` metadata flag is ignored in this mode. This
mode does not fetch Rownd profiles, import users, reconcile identities, or
associate users with new tenants. Missing mappings, pending migration operations,
and conflicting ownership fail. Token verification uses the hosted JWKS in both migration modes. A trusted
`app:<id>` audience is required: set `rowndJwtAudience` without Rownd credentials,
or derive it from `rowndAppId`/`appConfig.id`.
The token's signed user ID selects the existing mapping; authentication claims
are not required. The session uses an authenticated login method when the mapped
user has one in the tenant, or an instant/guest method otherwise.
The default JWKS URL is
`https://rownd-hub.supertokens.com/.well-known/rownd-jwks.json`; `jwksUrl`
can select another trusted endpoint.
Configure both `rowndAppKey` and
`rowndAppSecret` to retain full profile reconciliation.

Send an unexpired Rownd access or refresh token as `Authorization: Bearer <token>`
to `/plugin/rownd/migrate`. Verification requires `exp` and `iat`; the signed
`https://auth.rownd.io/jwt_type` may be absent (normal access tokens),
`access_token`, or `refresh_token`. Other explicit types are rejected.
With credentials, migration checks the verified issued-at time against the fetched
profile's `meta.tokens_valid_since` ISO timestamp. Keys-only mode cannot check that
cutoff, live disabled state, or other Rownd-side revocation. Rownd tokens are not
consumed or rotated by migration and can be reused while valid. After migration,
refresh the resulting session using the SuperTokens refresh token and session SDK.

### Tenant-Specific Configuration

Use `resolveConfig` when Rownd app configuration differs by SuperTokens tenant.
The resolver runs once per logical operation. `tenantId` and `request` are
optional because SDK function calls do not always originate from an HTTP route;
`userContext` is always provided. It may return `clientDomains`, `compactMagicLinks`,
`crossDeviceConfirmationBypass`, `schema`, `appConfig`, `subBrands`, or
`emailChange`.

```typescript
RowndMigrationPlugin.init({
  disableRowndUserMigration: true,
  resolveConfig: async ({ tenantId }) => {
    const config = await loadTenantConfiguration(tenantId);
    return {
      appConfig: config.appConfig,
      schema: config.schema,
      subBrands: config.subBrands,
    };
  },
});
```

`rowndAppKey`, `rowndAppSecret`, `rowndAppId`, `rowndJwtAudience`, `jwksUrl`,
`disableRowndUserMigration`, `metadataMode`, debug logging,
and telemetry remain startup-static. Resolver failures and malformed results
fail the operation instead of falling back to another tenant. The plugin keeps
the resolved snapshot tenant-bound and does not place static credentials in the
downstream user context. An authoritative non-public tenant supplied by a
recipe or session takes precedence over the request query; a conflicting
non-public `tenantId` query is rejected. Public or tenantless plugin operations
may use the query as their explicit tenant.

Each returned top-level field replaces its static counterpart for that
operation. Omitted fields fall back to the corresponding top-level static
value; objects are not deep-merged with that static value. Setting
`disableRowndUserMigration` in resolver output is unsupported: when it is true
at startup, migration routes and credentials remain disabled for every tenant.

### Canonical metadata mode

`metadataMode` is startup-static and defaults to `"compatibility"`, which keeps
the existing mapping discovery and alias merging. Opt in to `"canonical"` only
after the deployment's complete presentation metadata has been reconciled at the
**current SDK-visible `user.id`**, including mapped users.

Rownd user and session migration may remain enabled in canonical mode. After
`/plugin/rownd/migrate` or `/plugin/migrate-session` with Rownd credentials
modifies an owner, or after `reconcileUser` changes an owner, the plugin
republishes that owner's presentation to its SDK-visible `user.id` before
releasing session credentials. In canonical mode, republishing is fail-closed:
a refusal or write error revokes the newly created session and fails the
migration instead of leaving the canonical record stale. Already-published
completed owners skip republish on repeat migration and preserve any
post-migration canonical profile edits. Credential-free session exchange
(without `rowndAppSecret`) works without metadata writes.

Canonical presentation reads use that literal address without mapping discovery
or alias merging. Empty records/absent fields stay empty/absent; errors propagate
instead of triggering legacy discovery. The mode applies to the whole initialized
deployment, not to users selected from metadata or a `resolveConfig` result.

In canonical mode only, the plugin reserves two kinds of top-level metadata
keys:

- `rownd_profile_authority:<field>` markers, written with each profile
  edit/deletion so independent edits do not replace a shared authority list.
- `rownd_app_variants`, which stores app variant membership per scope (`public`
  or a tenant ID) separately from `original_rownd_user`. A scope entry, even an
  empty list, replaces the original variants for that scope.

Profile, field and metadata updates that use these keys or other internal
plugin fields (such as `original_rownd_user`) are rejected in canonical mode,
even if the schema marks them writable. In compatibility mode they remain ordinary public keys.

SuperTokens automatic account linking remains active in canonical mode through
the plugin's `shouldDoAutomaticAccountLinking` and `accountlinking.functions.linkAccounts`
overrides. When a newly linked donor recipe user carries presentation metadata,
the `linkAccounts` override consolidates missing presentation fields (and app
variants) onto the primary owner's SDK-visible `user.id` without overwriting
primary authoritative edits or reading user-ID mappings. Brand-new recipe users
with empty metadata add zero metadata writes, and returning sign-ins keep the
zero-mapping hot path.

Session verification, tenant/auth-origin checks and operational checkpoint
handling are unchanged. Before reverting to compatibility, resynchronize legacy
records if canonical writes have made them stale, including folding authority
markers into `rownd_profile_authoritative_fields` and `rownd_app_variants` into
`original_rownd_user` attributes.

### Recording app variants without rewriting the original

By default, compatibility and dual-write modes record a newly seen app variant by
rewriting the whole `original_rownd_user` object. Core has no conditional update,
so a sign-in that read the record before another writer replaced the original
(another sign-in, an email change, or an offline publication) can overwrite that
change, and the other writer can drop the variant.

With `appVariantStorage: "keys"`, each variant is stored as its own top-level
key, `rownd_app_variant:<scope>:<variant>` (URL-encoded, value `true`), and no
original is written, including the SDK-visible copy in dual-write. Core merges
top-level keys, so variant recording and other writers of the original cannot
undo each other. Every reader in this version merges these keys with the variants
in `original_rownd_user`. Public keys join the account-wide list. A tenant's first
recording also stores the list that tenant inherits (the account-wide list, or
nothing with `resolveConfig`), so later account-wide changes stay out of it, as with
the original storage. Merged variants are listed in key order rather than
recording order. The keys are internal: they are hidden from profile `meta`,
rejected in client writes (even for schema-writable fields), copied to the
SDK-visible record in dual-write, published with the canonical presentation and
consolidated by canonical account linking. Canonical mode keeps writing
`rownd_app_variants`.

Earlier versions do not read these keys. Upgrade every instance first, then set
`appVariantStorage: "keys"`. Switching back to `"original"` stops new keys but
keeps existing ones, which earlier versions show as public `meta` and do not count
as memberships. Before rolling back to an earlier version, fold the keys into the
originals and delete them, or accept that each affected user records the variant
again at their next sign-in to it.

### Moving to canonical mode with dual-write

`metadataMode: "dual-write"` is a transition mode. Reads are exactly the
compatibility reads. Every plugin write that can change the compatibility
presentation is also applied to the SDK-visible `user.id` record when that
record differs from the one written. That covers profile, field and metadata
PUTs, app-variant recording on sign-in and guest login, and email change,
verification and pending-email writes. When the compatibility write targets
the SDK record, no second PUT is needed for those keys. An unmapped owner can
still need a mirror PUT when its Rownd app variants are written to a linked
recipe record. Mapped owners can need a mirror PUT even when only the profile
authority list is stale.

The mirrored record uses the same shape as the offline publication: profile
values, `rownd_profile_authoritative_fields`, email selectors and the
presentation parts of `original_rownd_user` (`data`, `state`, `auth_level`,
`verified_data`, `groups`, `attributes`). App variants stay in
`original_rownd_user.attributes`, plus any `rownd_app_variant:*` keys. Pending verification, migration state and the
canonical-only `rownd_profile_authority:*` / `rownd_app_variants` keys are never
mirrored. Successful, non-concurrent plugin writes keep published presentations
in sync.

Rownd user and session migration can stay enabled in dual-write. Migration,
repair and consolidation write many records that are not mirrored one by one.
Instead, after each `/plugin/rownd/migrate` or `/plugin/migrate-session` request
that uses Rownd API credentials, and after each `reconcileUser` call that may
have changed the owner, the plugin republishes that owner. It re-reads the
owner's compatibility view and computes its canonical presentation. Then it
writes the smallest patch that makes the SDK-visible record present the same
profile, claims and email selection. This happens whether the request succeeded
or failed after writing. Stale presentation keys are deleted. Operational and
migration state, pending verification, and the canonical-only
`rownd_profile_authority:*` / `rownd_app_variants` keys are never written.
Credential-free session exchange (no `rowndAppSecret`) writes no metadata and
does not republish. For a converged mapped owner with one login method, the
republish costs five extra Core reads and no write.

The republish applies the same admission rules as the offline publication. It
skips any owner the offline copy would refuse, and logs a warning naming only
the reason. Refused states include retirement-dependent consolidation (retired
aliases, superseded or orphan-mapping markers), unfinished migration
checkpoints, pending verification, conflicting migration targets, ambiguous
originals or email selection, reserved-key collisions, and top-level nulls that
Core cannot store. A skipped or failed republish never fails the migration:
its Core changes are already committed, and dual-write reads stay on the
compatibility view. The next migration request for that owner retries the
republish. Sign-in and email-change writes that later clear a refused state,
such as pending verification, do not trigger a republish. Owners that were skipped, failed or migrated before dual-write must
be handled in the final verify and republish step. The runtime republish does
not prove the full ownership graph the offline copy checks, so that step stays
mandatory.

Dual-write also rejects profile, field and meta writes to internal or
canonical-reserved fields, and rejects null values for identity keys such as
`google_id`. Otherwise compatibility could fall back to a linked value after
deletion while canonical could not. Account linking consolidates donor metadata
on `linkAccounts` in both dual-write and canonical modes.

Recommended procedure:

1. Deploy with `metadataMode: "dual-write"`. Migration may stay enabled.
2. Publish every owner: write the canonical presentation of its compatibility
   view (`getCanonicalPresentationMetadata`) to its SDK-visible `user.id`. Remove
   presentation keys that are absent from that projection. Separately publish
   any legacy internal-only disconnect policy as described above; it is not a
   presentation key.
3. Pause and drain writers, including migration. Verify every owner's compatibility and canonical
   presentations match (profile per tenant, configured session claims, OAuth
   claims and email selection). Republish any owner that differs.
4. Switch to `metadataMode: "canonical"` (migration may remain enabled or be disabled via `disableRowndUserMigration: true`).

Core has no compare-and-set, so overlapping mirrors can reach the SDK record out
of order. After each mirror PUT the plugin re-reads the primary record and
repairs any mirrored key that differs, up to three PUTs in total. If the primary
changed while a republish was writing, the republish then runs the same mirror, so
it can send up to four PUTs. Overlapping plugin writes normally converge once they
finish. The SDK record can still stay stale when:

- the process stops, or a mirror or repair call fails, after the primary write;
- other writes keep changing the primary until the three-PUT limit (logged);
- app variants are stored on a linked recipe record, neither the primary nor the
  SDK record, and writes to it overlap;
- two first edits of different fields overlap, so one drops the other's entry from
  the primary's authority list, and the compatibility view then falls back to
  another linked record;
- an email-change request writes back an older identity value (such as
  `phone_number`) that it read before a newer edit;
- a republish is refused, or a linked record changes while it runs;
- something outside the plugin writes metadata.

A republish of an owner without a user ID mapping writes the same record as profile
edits, so it can overwrite an edit that lands between its reads and its write.

A later write that mirrors the same keys repairs the drift. Run the final verify
and republish step after draining writers, immediately before switching to canonical.

If a mirror or its repair fails after a compatibility write, the request fails, but
the compatibility write remains committed. Sign-in retries app-variant mirroring
only when an app-variant ID is configured for that sign-in, even if the variant
is already recorded. A replay-only failure is logged without failing sign-in.
Otherwise a failed mirror is repaired only by a later write to the same keys
or by step 3. Writes outside the plugin and account-linking changes are not mirrored;
republish affected owners before switching.

You can roll back from dual-write to compatibility at any time. Mirrored
records hold only values that the compatibility view already presents. After
switching to canonical, rolling back requires the resynchronization described
above.

### Email Changes

When email sign-in is configured, changing the Rownd profile email starts a
verified passwordless email change for the initiating tenant. After
verification, the plugin creates a new passwordless method or reuses one already
linked to the same primary user in that tenant, then makes it the canonical
Rownd profile email. It removes replaced Passwordless email methods from the
initiating tenant. Methods also associated with another tenant remain available
there. Phone, third-party, and email-password methods are not modified. For
updates, the canonical Passwordless method acts as the EmailVerification
subject. For third-party-only accounts, the initiating third-party method acts
as the subject because the new Passwordless recipe user does not exist until
proof succeeds.

In compatibility and dual-write modes, saving the current, already verified
email (for example a profile form that sends every field) completes nothing new.
It clears that tenant's pending email change and publishes only the email
selectors or `original_rownd_user` email fields that differ; when nothing differs
it writes nothing. Before writing it reads the internal record again and leaves
any of those keys another request changed meanwhile, such as a completed email
change. If the internal record holds no original yet, the original the profile
currently presents is the base, so the Rownd user ID stays the same. In dual-write
it also rewrites current values when the SDK-visible copy is behind, so a save
repeated after a failed mirror repairs it. Standard OAuth `email` claims keep
preferring the stored verified email. Starting a change to a different email
writes only the pending verification (with the email metadata version and, for
older mapped accounts, the selectors it adopts from the SDK-visible record).

Email changes for established accounts require a database-checked native
SuperTokens session created within the last ten minutes by default. Normal
session refresh does not reset this window. Guest and instant accounts must use
a supported sign-up flow instead. The target email is rejected when it belongs
to another account; the plugin never merges accounts as a side effect of a
profile edit. Profile metadata is account-wide. A new passwordless method is
associated only with the tenant that initiated the change; an existing method
retains its current tenant associations.

```typescript
RowndMigrationPlugin.init({
  rowndAppKey: process.env.ROWND_APP_KEY,
  rowndAppSecret: process.env.ROWND_APP_SECRET,
  appConfig: {
    signInMethods: [{ method: "email" }],
    customContent: {
      profileModal: {
        emailConflictMessage: "Please use a different email address or contact support.",
      },
    },
  },
  emailChange: {
    maxSessionAgeSeconds: 600,
  },
});
```

`appConfig.customContent.profileModal.emailConflictMessage` optionally replaces
the Hub's duplicate-email field error with plain text. Omit it or use an empty
string to retain the Hub's localized default: "This email address can't be used.
Please try a different one." Custom strings pass through unchanged; they are not
HTML or translation keys. Other profile errors are unaffected.

If the active app or sub-brand `signInMethods` does not enable email, profile
email updates are rejected rather than creating a hidden authentication method.
`Passwordless`, `EmailVerification`, and `AccountLinking` must be initialized
when email changes are enabled, and Passwordless must use `EMAIL` or
`EMAIL_OR_PHONE` as its contact method.

`emailChange.maxSessionAgeSeconds` has three supported states:

- Omitted: inherit the static setting, or 600 seconds by default.
- Positive finite number: enforce session creation age at initiation. Refresh does not reset it.
- `null`: disable only the initiation age limit. A live, database-checked initiating
  session and verification of the destination mailbox are still required. Dynamic
  null overrides a static number; an omitted dynamic value inherits static null.

An aged email PUT returns HTTP 403 with the existing message and additive
`error_code: "EMAIL_CHANGE_REAUTHENTICATION_REQUIRED"`, before creating pending
verification or applying accompanying profile fields. A client can retain the
confirmed form locally, sign out/sign in normally to the same account, and retry
the existing PUT. No separate email-change operation endpoint or authentication
receipt is required. This is session-creation age, not proof of a fresh interactive
credential challenge (including at an external identity provider).

In canonical mode, ordinary profile, field and metadata PUTs return the user
resolved for the write and the metadata at that write's commit. A response may
omit a concurrent edit. Independent fields are still merged in storage; use a
subsequent GET for the latest profile.

Both profile PUT routes accept optional `context.rowndExpectedUserId`. It is only
a refusal precondition: the supplied primary/mapped ID and current authenticated
owner resolve to the same internal primary, or the request returns HTTP 409 with
`EMAIL_CHANGE_ACCOUNT_MISMATCH` before writes. Authenticated tenant mismatch is
also refused. The authenticated session always selects the account being updated.

For an email ownership conflict, both profile PUT routes return HTTP 409 and
email verification consume returns `GENERAL_ERROR`. All three keep the message
`email cannot be used for this account` and include
`error_code: "EMAIL_CHANGE_EMAIL_UNAVAILABLE"`. Clients should match the code
rather than the message.

Protected continuation PUTs also send `context.rowndExpectedTenantId`, including
the literal `"public"`. Both routes compare it with the live session tenant before
writes, so a same-owner session switching tenants after a client-side check is
refused with the same 409. Legacy requests without this optional precondition
retain their existing tenant-default behavior.

For example, `emailChange: { maxSessionAgeSeconds: null }` permits an older live
session to start a change. This intentionally authorizes changes using session
possession plus destination-mailbox possession. It does not extend session expiry
or the Core verification-token TTL, or relax owner, tenant or session-handle binding.

Keep the initiating session until verification. Closing the waiting screen does
not cancel the server draft. Re-entering the destination sends a new challenge and
supersedes the old one; explicitly submitting the current canonical email cancels
an existing draft. Unrelated profile edits leave it intact. An add-email draft
without a canonical address can be abandoned or superseded, not cancelled by an
empty email. Pending UI is not restored automatically after reopening.

Open the link in the same app/session that started the change. If that session is
gone, sign in normally and start a new change. If completion succeeded but its
replacement-session response was lost, sign in using the verified new email;
replaying the one-time link is not recovery. Core controls challenge expiry;
`created_at` is not an additional draft TTL. Expired drafts can remain inert until
superseded or cancelled.

Released Rownd iOS 0.2.8 / Android 0.1.17 use native authenticated verification
and install the replacement session from its HTTP response. Their verification
request uses the default public-tenant route; non-public tenant native completion
is not supported by this configuration alone. Android's published upstream 0.5.4
does not fence stale concurrent token-writing responses; functional replacement
is not an atomic concurrency guarantee. Rownd Android 0.1.17 also does not reload
the cached profile after verification; replacement-session installation alone
does not guarantee that the app immediately displays the new canonical email.

Previous Passwordless emails stop being login aliases in the initiating tenant
after verification. The replacement session uses the surviving canonical
Passwordless method. A pending change remains usable only while its underlying
SuperTokens verification token, pending metadata, and initiating session remain
valid. Starting another change revokes the previous pending token. Email
ownership is checked across every SuperTokens tenant both when the change starts
and when verification completes. Accounts with multiple Passwordless methods
must have a valid tenant-scoped `rownd_email_recipe_user_ids` canonical marker.
The legacy `rownd_email_recipe_user_id` marker remains available for metadata
compatibility. Accounts with
only real third-party methods can add a Passwordless method; guest and instant
methods cannot. Phone-only Passwordless methods are supported, and adding an
email preserves the phone method. Verification must use the same active session
that started the change. Completion revokes every account session and returns a
replacement for that initiating session.

If completion fails after those sessions are revoked but before replaced-email
cleanup starts, the plugin rolls back the new credential and returns
`GENERAL_ERROR` together with a new session for the original sign-in method, so
the client stays signed in without the email change. It does this only when the
original method still belongs to the same user and tenant and passwordless
sign-in would still accept it. If rollback fails or cleanup has already started,
the response clears the client's session instead, and the user must sign in
again. If the change commits but the replacement session cannot be created, the
response is `GENERAL_ERROR` with the client's session cleared; sign in with the
verified new email.

Replacement and restored sessions are new sessions created with empty access
token payloads and session data, like any sign-in. Claims are rebuilt by your
session overrides and claim validators rather than copied from the revoked
session, so custom payload values set after sign-in are lost, and apps using
multi-factor authentication will prompt for the second factor again.

Completion creates and links the verified target method, then publishes it as
canonical together with a `COMMITTING` cleanup plan. Once replaced-email cleanup
starts, failures roll forward: the target method is retained, all sessions are
revoked, and `COMMITTING` metadata retains `retiredMethods` entries containing
`{ recipeUserId, email }` for reconciliation. A later authenticated profile-email
update retries that idempotent cleanup. Successful cleanup removes the
`COMMITTING` state; no permanent tombstone remains. Already removed or
disassociated methods are treated as complete. Invalid reconciliation state
fails closed without deleting methods. Replacement-session failure does not
restore removed login aliases.

When `auth.useExplicitSignUpFlow` is enabled, a valid `intent: "sign_in" |
"sign_up"` on Passwordless create-code, resend-code, and consume-code HTTP
requests opts into explicit behavior. The plugin carries validated intent through
`userContext` and adds it to generated magic links as `rowndAuthIntent`. Omitting
`intent` preserves legacy combined sign-in/up behavior; a supplied malformed
value returns `GENERAL_ERROR`. Explicit canonical email pointers restrict sign-in
to the selected method in that tenant. Without an explicit pointer or retirement
plan, a historical `original_rownd_user.data.email` preference does not prevent
sign-in through another verified Passwordless email already attached to the same
user in that tenant. Ambiguous contacts without a usable preference still fail
closed. A retired old email returns `SIGN_IN_UP_NOT_ALLOWED` with reason
`No existing account found` before a code is sent. Explicit `sign_up` may reuse
that email after cleanup succeeds. `rowndAuthIntent` is propagation metadata, not
cryptographic proof or authorization. This policy is implemented only by the
plugin's HTTP overrides; direct Passwordless SDK calls bypass it.
Canonical email metadata is considered during account lookup and automatic
linking, so a stale email retained by Apple or another provider cannot restore a
replaced Passwordless email.

Imported unverified accounts can also use email sign-in when linked-account
metadata contains a nonempty string `first_sign_in` or `last_sign_in`, at the
top level or under `original_rownd_user.meta`. This compatibility policy still
requires a unique matching owner, the same real email and tenant, and valid
canonical-email state. Code issuance does not mark the imported method verified.

An eligible historical email owner takes precedence over an attached guest or
instant session during Passwordless code creation, resend, and consumption.
Successful code consumption links the Passwordless method to that owner and
issues a new session for it, rather than upgrading the guest account. This also
works without explicit sign-in intent or Rownd credentials. Application linking
callbacks still apply, and authenticated non-guest sessions retain their normal
session-linking behavior. When there is no eligible historical owner, normal
guest upgrade behavior applies.

Adjacent read-only authorization steps reuse the same account and metadata
snapshot. Historical linking reloads state across application callbacks, account
promotion, linking, and session creation; snapshots are never cached globally or
carried across those boundaries. Existing passwordless and verified accounts skip
the historical-consume metadata lookup.

Historical-account linking rechecks ownership before and after linking and
before accepting the session. These checks and the Core link operation are not
atomic. A conflict detected after linking denies authentication or revokes the
session, but cannot reverse a completed link. The plugin does not attempt an
unsafe rollback; failure cleanup deletes only a newly created passwordless user
that is still the exact standalone email/tenant identity when re-fetched.

Successful update responses that start verification include
`email_verification_pending: true`. The returned profile continues to contain
the current canonical email until verification completes.

Native clients using `rowndDisplayContext: "mobile_app"` must also send
`rowndNativeEmailVerification: true` in the validated `context` object for
`PUT /plugin/rownd/user` and `PUT /plugin/rownd/user/field` email changes. Older
clients receive HTTP 426 before pending metadata is created or verification
email is sent. Browser requests do not require this flag. It is capability and
routing metadata only; session, recent-authentication, email ownership, and
verification checks remain authoritative.

Pending email-change links preserve the raw SuperTokens verification token.
Custom email-delivery overrides must preserve all existing query parameters, including
`token`, `rowndPendingVerificationId`, `apiDomain`, `apiBasePath`, `tenantId`
when present, and Hub bootstrap parameters. The pending marker selects the
email-change flow; without it, verification remains an ordinary SuperTokens
verification and does not change the Passwordless login method. Removing the
marker can consume the raw token without completing the credential change. This
denial-of-service case is accepted: the plugin intentionally does not classify
or wrap Core tokens, and each pending link carries exactly one raw `token` value.
Native clients require the API parameters to match their trusted SuperTokens
configuration before providing a session token.

SuperTokens atomically consumes its verification token, but user-metadata
updates are read/modify/write operations without compare-and-swap. Concurrent
profile writes can still overwrite pending-operation metadata. A process crash
between Core token consumption and terminal cleanup can leave stale pending
metadata until it is repaired. Terminal operations attempt to remove their
pending record. Durable `COMMITTING` cleanup failures are retried by the next
authenticated profile-email update; malformed state still requires operator
reconciliation.

### Session Claim Fields

Schema fields can be copied into the SuperTokens access-token payload by setting `include_in_session_claims: true`. Use `session_claim_name` when the claim name should differ from the Rownd data field name.

```typescript
RowndMigrationPlugin.init({
  rowndAppKey: process.env.ROWND_APP_KEY,
  rowndAppSecret: process.env.ROWND_APP_SECRET,
  schema: {
    employee_id: {
      display_name: "Employee ID",
      type: "string",
      user_visible: false,
      include_in_session_claims: true,
      session_claim_name: "employee_id_claim",
    },
  },
});
```

### Client Link Domains

Set `clientDomains` to rewrite account links to different frontend URL bases. Values must be absolute URL bases, including custom schemes for native deep links. The plugin selects `mobile` for `mobile_app` display context and `browser` otherwise. Consumers can pass `rownd_client_domain` to select any custom key.

```typescript
RowndMigrationPlugin.init({
  rowndAppKey: process.env.ROWND_APP_KEY,
  rowndAppSecret: process.env.ROWND_APP_SECRET,
  clientDomains: {
    browser: "https://app.example.com",
    mobile: "customDomain://",
    browser_local: "http://localhost:3000",
  },
});
```

### Compact Magic Links

Set `compactMagicLinks: true` to shorten passwordless email and SMS magic
links, including links from `createMagicLinkWithConfirmationBypass`. Compact
links omit `appKey`, `apiDomain`, and `apiBasePath` and use shorter names for
optional parameters. They keep the display context as `d` when it is not
`browser`, omit `tenantId=public`, and omit the flow type (`f`). When an intent
is present, they send `i=i` for sign-in or `i=u` for sign-up. If no intent
is set, the link retains the combined sign-in/sign-up behavior.
Email verification links are unchanged. The flag defaults to `false` and can
be overridden per tenant with `resolveConfig`.

Deploy a Hub version that supports compact links first, populate its host
registry, then enable the flag per customer.

- Web `clientDomains` targets must run the Rownd SDK (which supplies the app key
  and API configuration) or be registered Hub hosts. The SuperTokens website
  domain must also meet this requirement if it can receive links as a fallback.
- Links with `displayContext=mobile_app` or targeting the `mobile` client domain
  key (`rownd_client_domain=mobile`) are compacted only when the native SDK
  advertises the `compact` link capability. The Hub forwards it as the
  `rownd_link_capabilities=compact` query parameter on passwordless create-code
  and resend-code requests.
  iOS SDK 0.3.0 and Android SDK 0.2.0 are the first releases that advertise
  link capabilities and restore the bootstrap config when they open a compact
  link, so compact links work with any
  `Rownd.config.baseUrl`, including the shared default. Older app builds send
  no capability and automatically get full-length links. Unknown capability
  values are ignored.
- Links compacted because the app advertised `compact` use `/l` when their
  `clientDomains` target is `rownd-hub.supertokens.com`,
  `rownd-hub.supertokens.io`, a subdomain of either, or a custom scheme (for
  example, `myapp://l?…`). iOS SDK 0.3.0+ and Android SDK 0.2.0+ handle `/l`;
  links opened in a browser require Hub v0.0.13+. All other links keep
  `/account/login`, including customer websites, custom Hub domains,
  the SuperTokens website-domain fallback, and links compacted without a
  capability requirement.
- `createMagicLinkWithConfirmationBypass` follows the same rule: pass
  `linkCapabilities: ["compact"]` when using `displayContext: "mobile_app"` or
  `clientDomain: "mobile"` only if the app that opens the link supports it.
- Keep `clientDomains.mobile` on a host that serves the app's `.well-known`
  association files (for example `<customer>.rownd-hub.supertokens.com`), and
  register that host in the Hub's host registry. The registry entry is still
  needed when a compact link is opened outside the app, in a browser.

### Same-device Passwordless Hub Policy

```typescript
RowndMigrationPlugin.init({
  rowndAppKey: process.env.ROWND_APP_KEY,
  rowndAppSecret: process.env.ROWND_APP_SECRET,
  appConfig: {
    auth: {
      enforceSameDevicePasswordlessSignIn: true,
    },
  },
});
```

This is a supported Hub UI policy scoped by the Hub to passwordless flows originating from `mobile_app`. It is not server-side device binding.

### Passwordless Confirmation Bypass

Use `createMagicLinkWithConfirmationBypass` when your backend needs to create a passwordless magic link that can be opened on a different device without showing the SuperTokens cross-device confirmation prompt.
This is intended for trusted server-side flows only.

First, configure the exact post-login paths that may use the bypass:

```typescript
const rowndPluginConfig = {
  rowndAppKey: process.env.ROWND_APP_KEY,
  rowndAppSecret: process.env.ROWND_APP_SECRET,
  clientDomains: {
    browser: "https://app.example.com",
  },
  crossDeviceConfirmationBypass: {
    allowedRedirectPaths: ["/profile", "/settings/security"],
  },
};

const superTokensConfig = {
  // your app info and recipe list
  experimental: {
    plugins: [RowndMigrationPlugin.init(rowndPluginConfig)],
  },
};

SuperTokens.init(superTokensConfig);
```

Then call the helper from your backend:

```typescript
import { createMagicLinkWithConfirmationBypass } from "@supertokens-plugins/rownd-nodejs";

const magicLink = await createMagicLinkWithConfirmationBypass({
  email: "user@example.com",
  tenantId: "tenant-a",
  clientDomain: "browser",
  redirectToPath: "/profile",
  displayContext: "browser",
});
```

`redirectToPath` is required and must match `crossDeviceConfirmationBypass.allowedRedirectPaths` exactly after normalization. Absolute URLs are accepted only when their origin matches the resolved `clientDomain`; they are normalized back to a relative path before being added to the magic link.

`clientDomain` must be a configured `clientDomains` key, not a raw domain. Omit it to use the SuperTokens website domain.

Pass exactly one of `email` or `phoneNumber`. `tenantId` defaults to `public`. The helper returns the rewritten magic link with `bypassDeviceConfirmation=true`.

Before skipping the cross-device confirmation prompt, the frontend should validate the callback against the plugin. Routes are mounted under your SuperTokens `apiBasePath`, which defaults to `/auth`.

- **POST** `{apiBasePath}/plugin/passwordless-cross-device-confirmation/validate`
- **Default**: `POST /auth/plugin/passwordless-cross-device-confirmation/validate`
- **Body**: `{ "clientDomain": "browser", "redirectToPath": "/profile", "appVariantId": "optional_variant" }`
- **Success response**: `{ "status": "OK", "bypass": true }`

If validation fails, the frontend should show the normal cross-device confirmation prompt.

## API Endpoints

Routes are mounted under your SuperTokens `apiBasePath`, which defaults to `/auth`. The migration endpoint is the main Rownd-to-SuperTokens session handoff endpoint; the plugin also exposes Rownd-compatible app config, guest, user, metadata, field, and sign-out endpoints under `{apiBasePath}/plugin/rownd/...`.

Unauthenticated migration and guest routes accept an optional `tenantId` query parameter. It defaults to `public`. SuperTokens Core validates the tenant when the operation runs. Authenticated identity-field and sign-out operations use the tenant from the current session; custom Rownd metadata remains global to the SuperTokens user.

> [!IMPORTANT]
> Rownd users with multiple supported login methods are rejected unless SuperTokens account linking is enabled in the target environment.

### Migrate

- **POST** `{apiBasePath}/plugin/rownd/migrate`
- **Default**: `POST /auth/plugin/rownd/migrate`
- **Non-public tenant**: `POST /auth/plugin/rownd/migrate?tenantId=tenant-a`
- **Headers**: `Authorization: Bearer <Rownd_JWT>`. Header-token clients should also send `rid: session`, `fdi-version: 1.18`, and `st-auth-mode: header`.
- **Description**: Validates the Rownd JWT, imports new users with their Rownd profile data, ensures the selected login method is associated with the requested SuperTokens tenant, and then creates a new SuperTokens session in that tenant. Header-token clients must receive `st-access-token`, `st-refresh-token`, and `front-token` response headers.
- **Completed users**: Repeat migration repairs eligible missing credentials, token-authorized email verification, added or replaced Google/Apple identities, and incomplete tenant membership. Eligible current-email replacement requires matching migration history and provider proof. Native canonical emails and pending email changes remain authoritative; Rownd profile differences do not blindly overwrite native contacts or application fields. A completed user with matching forward/reverse ownership, no eligible repair, and no pending checkpoint uses ID-only discovery without account searches or identity mutations. Fresh ownership and source checks still precede session publication. Native session creation adds Rownd claims without enforcing migration snapshots.
- **Optional identities**: Omitted, null, and exactly empty `email`, `phone_number`, `google_id`, and `apple_id` fields mean absence in `data` and string-valued `verified_data`. Boolean verification markers are preserved. Empty user IDs, whitespace-only identities, malformed nonempty contacts, and invalid types are rejected before migration writes.
- **Identity reconciliation**: JWT-authenticated migration treats the validated token's current Rownd profile email as authenticated email proof; it does not require `verified_data.email` for that proof. When an exact third-party identity and an existing Passwordless email belong to separate users, linking still requires an eligible owner and consistent Rownd mappings. Existing JWT ownership and native canonical-email protections apply. Administrative reconciliation uses separate server-fetched contact authority and requires explicit current-email verification evidence before verifying an email; its primary-consolidation and canonical-override policies do not automatically apply to JWT migration.
- **Provider changes**: Google and Apple identities prefer a non-empty string in `verified_data.google_id` or `verified_data.apple_id`, falling back to the corresponding `data` field. Reconciliation links a changed identity to the same SuperTokens account before retiring obsolete methods proven by the migration snapshot. Retirement removes access only in the requested tenant, preserves the primary account and other tenants, and can resume after interruption. An identity owned by a conflicting primary account still fails migration.
- **Reconciliation recovery**: If the final account or login-method check fails, the plugin makes one fresh verification attempt against the same internal account, revalidating the Rownd source and external mapping. Unresolved ownership, tenant, method, or verification failures still fail migration. Reconciliation publishes its completion marker only after the required checks and email reconciliation succeed; that marker does not prove session creation succeeded.

### Guest

- **POST** `{apiBasePath}/plugin/rownd/guest`
- **Default**: `POST /auth/plugin/rownd/guest`
- **Non-public tenant**: `POST /auth/plugin/rownd/guest?tenantId=tenant-a`
- **Description**: Creates a guest or instant user and session in the requested tenant.

### User profile reads

`GET {apiBasePath}/plugin/rownd/user` returns a session-free profile by default:
`meta.last_sign_in`, `meta.last_active`, and `meta.last_sign_in_method` are `null`.
Only `?include_activity=true` opts into active-session enrichment, adding one
session-list call plus one detail call per session. Missing, false, or unknown
values (including the former `profile=lightweight-v1` selector) stay session-free.
Ordinary internal reads and mutation-returned profiles use this same default.
This changes activity values for existing clients and can change automation
equality/EXISTS conditions. The metadata update API ignores writes to these three
derived activity keys, protecting stored values from wholesale profile echo.
Database-backed authentication and revocation checks remain required.

See [Profile reads](./PROFILE_READS.md) for the current working-tree contract,
SDK-boundary counter scope, deferred prerequisites, and rollout requirements.

## Debug Logging

Set `enableDebugLogs: true` in the plugin config to enable debug logging.

## Telemetry

Telemetry is optional. If `telemetry` is omitted from the plugin config, no telemetry is emitted.

The plugin emits exactly one telemetry event per `/migrate` call result.

The in-progress profile-read implementation also emits assembly events through
the configured telemetry client. Their fields and measurement boundaries are
documented in [Profile read instrumentation](./PROFILE_READS.md#instrumentation-and-interpretation).
The event shape below describes migration events.

### Event shape

Each event includes endpoint outcome data only (not step-by-step events), including:

- `outcome`: `success` or `error`
- `durationMs`
- `tenantId` (when available)
- `rowndUserId` (when available)
- `superTokensUserId` (when available)
- for errors: `error.message` and `error.name`

> [!NOTE]
> Telemetry failures never fail migration endpoints. Errors in telemetry reporting are swallowed.

### Provider: OpenTelemetry

```typescript
RowndMigrationPlugin.init({
  rowndAppKey: process.env.ROWND_APP_KEY,
  rowndAppSecret: process.env.ROWND_APP_SECRET,
  telemetry: {
    provider: "opentelemetry",
  },
});
```

> [!IMPORTANT]
> This plugin uses `@opentelemetry/api` only. You still need to initialize OpenTelemetry SDK/exporters in your app for spans to be exported.

### Provider: Axiom

```typescript
RowndMigrationPlugin.init({
  rowndAppKey: process.env.ROWND_APP_KEY,
  rowndAppSecret: process.env.ROWND_APP_SECRET,
  telemetry: {
    provider: "axiom",
    token: process.env.AXIOM_TOKEN!,
    dataset: process.env.AXIOM_DATASET!,
    // optional, defaults to https://api.axiom.co/v1/datasets
    // url: "https://api.axiom.co/v1/datasets",
  },
});
```

### Provider: Custom

```typescript
RowndMigrationPlugin.init({
  rowndAppKey: process.env.ROWND_APP_KEY,
  rowndAppSecret: process.env.ROWND_APP_SECRET,
  telemetry: {
    provider: "custom",
    factory: () => ({
      recordEvent: async (event) => {
        // send to your telemetry backend
      },
    }),
  },
});
```

## Bulk Import Script

The package includes a bulk migration script for importing Rownd users into SuperTokens.

Set `supertokens.tenantId` in the generated configuration to associate every imported login method with a non-public tenant. It defaults to `public` when omitted. Resuming from a checkpoint with a different tenant is rejected.

The script runs from a YAML config file generated from the included template.

### Usage

1. Generate a local config file.
2. Edit the config with your Rownd and SuperTokens credentials.
3. Run the migration.

```bash
npx rownd-nodejs init-config --output ./rownd-bulk-migrate.yaml
npx rownd-nodejs bulk-migrate --config ./rownd-bulk-migrate.yaml
```

For repo-local development, use `npm run cli -- bulk-migrate --config ./rownd-bulk-migrate.yaml` from `packages/rownd-nodejs`.

The script:

- fetches users from Rownd page by page
- validates the Rownd payload shape with `zod`
- maps users with `mapRowndUserToSuperTokens`
- imports them into SuperTokens in bounded batches
- writes a checkpoint file so the run can resume later

### Config File

All runtime config is read from the YAML file passed with `--config`.
There is no environment variable parsing.

## Administrative user reconciliation

After initializing SuperTokens with the Rownd plugin, server code can reconcile a
single user without a Rownd JWT or a session:

```ts
import { reconcileUser } from "@supertokens-plugins/rownd-nodejs";

const result = await reconcileUser({
  rownd_user_id: "rownd-user-id",
  tenantId: "public",
  userContext: {},
});
// Alternatively: reconcileUser({ email: "user@example.com" })
// Or: reconcileUser({ supertokens_user_id: "internal-external-or-recipe-id" })
```

Exactly one selector is required, enforced by TypeScript and at runtime. Tenant
defaults to `public`; the operation resolves the initialized dynamic plugin
configuration for that tenant and user context. The API uses the initialized
Rownd client and Core connection; it never reads local CLI profiles.

For email-based discovery when the matching SuperTokens account has no Rownd
mapping or migration metadata, configure the optional startup-static `rowndAppId`
alongside `rowndAppKey` and `rowndAppSecret`. The default client uses it for Rownd's
filtered profile lookup and fresh administrative profile reads. CLI profiles
already supply their configured Rownd app ID.

This fallback requires an existing SuperTokens account matching the email. Rownd's
lookup is documented to match **verified values**, so an empty result does not
prove that no profile contains the email in unverified data. Unsupported lookup,
no matching verified lookup source, and incomplete pagination return explicit
diagnostics rather than selecting an unproven source. When necessary, supply a
known Rownd ID with the `rownd_user_id` selector instead. Search results identify
candidates only; each is fetched by ID and checked against its current enabled
profile and exact email before reconciliation proceeds.

`OK` includes `changed`, observed `actions`, `rownd_user_id`, the actual internal
`supertokens_user_id`, and `recipe_user_ids`. Other outcomes are `NOT_FOUND`,
`AMBIGUOUS` (with source/owner candidates), `BLOCKED`, or `ERROR`. Failures after
reconciliation starts include `partialProgress`: mutations may already have
completed, and retrying resumes the existing repair/retirement machinery.
`changed` and `actions` describe observed account, mapping and metadata changes;
they are not a transaction log of transient writes or session revocations.
`changed` is `null` when final observation fails, or when reconciliation selects
an existing owner without a before snapshot. The latter can occur with `OK` and
empty `actions`; it does not mean nothing changed. Observation failures include
`observationError`, preserving any original reconciliation error.

`rownd_user_id` identifies the canonical source selected for reconciliation.
`requested_rownd_user_id` retains an explicit original Rownd selector. When
activity-based election chooses among competing sources, `election` includes
the candidate IDs, normalized activity timestamps, and
`basis: "latest_valid_activity"`. An explicit SuperTokens selector is retained
as `requested_supertokens_user_id`; if election requires a different internal
owner, that request returns `BLOCKED` rather than switching its target.
When duplicate-owner consolidation cannot finish, `unresolved_owners` identifies
the owners requiring further reconciliation. A healthy canonical winner alone
does not satisfy consolidation postconditions.

### CLI profiles and reconciliation

```sh
rownd-nodejs profiles add --profile stardust
rownd-nodejs profiles list
rownd-nodejs profiles show --profile stardust
rownd-nodejs reconcile-user --profile stardust --rownd-user-id ROWND_USER_ID
rownd-nodejs reconcile-user --profile stardust --rownd-user-id ROWND_USER_ID --dry-run
rownd-nodejs reconcile-user --profile stardust --email user@example.com
rownd-nodejs reconcile-user --profile stardust --email user@example.com --dry-run
rownd-nodejs reconcile-user --profile stardust --supertokens-user-id SUPERTOKENS_ID
rownd-nodejs profiles remove --profile stardust
```

`profiles add` prompts for Rownd app ID, app key, app secret, SuperTokens connection
URI, optional Core API key, and tenant ID (default `public`). App keys, secrets,
API keys, and the connection URI are masked during entry, keeping credentials out
of command arguments and shell history. Ctrl-C cancels without saving a profile.
For noninteractive use, explicitly supply `--app-id`, `--app-key`, `--app-secret`,
and `--connection-uri`, with optional `--api-key` and `--tenant-id`. The singular
`profile` command and positional profile names remain supported aliases.
Connection URIs must use HTTP(S) without embedded username/password credentials;
use the separate Core API key field for authentication.

Profiles live at `~/.config/rownd-nodejs/profiles.json`, independently of any other
package. The directory is owner-only (`0700`), the file is owner-only (`0600`),
and updates use an atomic rename. Profile output masks app keys, app secrets,
Core API keys and URI credentials. Reconciliation prints a structured JSON result
with credential redaction and sanitized diagnostics; non-allowlisted messages
become generic explanations. Execution exits zero for `OK`; dry run exits zero
for `PREVIEW` with `canReconcile: true`. Other results exit nonzero.
Argument, profile, or initialization failures instead print an error to stderr
and exit nonzero. Commands are bundled in the package;
from the package directory use `npm run cli -- reconcile-user ...`.

### Dry run

Pass `--dry-run` to the CLI or `dryRun: true` to the API with any selector:

```ts
const preview = await reconcileUser({
  rownd_user_id: "rownd-user-id",
  tenantId: "public",
  dryRun: true,
});
```

Dry run inspects live Rownd and SuperTokens state without importing, linking,
changing mappings or metadata, verifying emails, or revoking sessions. It is
disabled by default.

Dry-run results include `dryRun: true`, `changed: false`, `actions: []` and
`snapshotOnly: true`. Proposed changes are returned separately:

- `proposedActions`: candidate repairs based on the inspected state, including
  primary demotion, method linking or creation, external-mapping moves, and
  checkpoint recovery work.
- `missingMethods`: expected identities absent from the selected owner.
- `matchesSource`: whether the inspected account satisfies the source checks and
  required consolidation postconditions.
- `canReconcile`: whether inspection can establish that reconciliation may
  proceed without unresolved blockers or execution-time proof requirements.
- `blockers` and `requiresExecutionProof`: conflicts or checks that inspection
  cannot resolve. Conditional retirement and checkpoint recovery can require
  execution-time proof, so `canReconcile: false` does not always mean execution
  will fail.

Administrative donor-session reservation metadata from older versions is inert.
Provider introduction, retirement, mapping-publication, and owner-operation
checkpoints still support recovery after interrupted writes.
Existing provider revocation debt is recovered independently before checking a
new replacement's eligibility. Retirement history for another tenant does not
force the completed-login repair path.

Reconciliation discovers immutable IDs first, then current email, phone, and
exact provider-subject owners. A normalized snapshot feeds the shared pure method
planner used by preview and execution. Its actions specify primary election,
provider/passwordless creation, linking, and email verification; created recipes
use symbolic references resolved by the executor. Administrative reconciliation
checks method blockers before owner consolidation writes. Fresh executor reads
may acknowledge already-completed actions, but cannot authorize additional work.
Substantive repair clears the existing completion flag before mutations and
restores it after postconditions, covering interruptions before detailed cleanup
checkpoints have been written.

Each reconciliation invocation shares in-flight Rownd profile, Core user,
mapping, literal metadata, exact account-search, and verification reads. Writes
invalidate affected read categories; checkpoint saves only refresh their literal
metadata owner. A retry starts with an independent snapshot. Single-owner mapping
repairs use a mapping-publication checkpoint rather than whole-owner consolidation.
Older owner-operation checkpoints remain resumable.

Source election and ownership discovery run once per invocation. Execution checks
affected transitions, then freshly verifies source, mapping, methods, tenants,
verification, and metadata before completing. This is not a transaction: concurrent
native logins are allowed, and a final conflict can report partial progress. No
donor-session reservations are created. Single-user CLI progress prints stage and
action kinds to stderr; the final JSON result remains on stdout. API callers can
observe the same events through `onProgress`.

Successful inspection returns `PREVIEW`; known failures retain `BLOCKED`,
`AMBIGUOUS`, `NOT_FOUND` or `ERROR`. A preview is a snapshot, not authorization or
a guarantee of later execution. Run again without `dryRun` to apply repairs;
execution revalidates live state.

### Publish metadata under the mapped user ID

Successful reconciliation also publishes missing application metadata under the
mapped Rownd ID, so `UserMetadata.getUserMetadata(user.id)` can read it through the
ordinary SDK and dashboard. Existing fields under that ID take precedence, including
false, zero, and opaque objects. Migration snapshots, checkpoints, and override audits
are retained on their internal owner rather than copied as application fields.
Already-reconciled users with missing public metadata can be repaired by running
reconciliation again; dry run reports `publish_public_metadata`, and execution
reports `public_metadata_published`. This is a missing-field backfill, not ongoing
synchronization between the two metadata records.

### Override an internal-ID placeholder snapshot

Some accounts have an `original_rownd_user` snapshot whose `data.user_id` is the
SuperTokens internal UUID and whose only derived login method is the fallback
`instant` identity. This can block mapping restoration even when an existing
Google, Apple, or passwordless login matches the live Rownd profile.

Opt in with `overridePlaceholderProvenance: true` in `reconcileUser`, or
`--override-placeholder-provenance` on either reconciliation CLI command:

```sh
rownd-nodejs reconcile-user --profile sandboxx --rownd-user-id ROWND_USER_ID \
  --override-placeholder-provenance --dry-run
```

The override accepts only that internal-UUID placeholder, and still requires a
matching live login method in the requested tenant. Genuine historical identities,
existing live historical users, contradictory snapshots, superseded accounts,
mapping conflicts, and ownership checks retain their normal restrictions.
Use a Rownd ID to identify the live source; the placeholder itself cannot discover it.

Dry run includes `override_placeholder_provenance` in `proposedActions` and writes
nothing. Remove `--dry-run` to execute. Before publishing the mapping, execution
preserves the original snapshot and source/target IDs in the internal metadata field
`rownd_migration_placeholder_provenance_override`, with `recordedAt`. After method
reconciliation passes its postconditions, it replaces `original_rownd_user` with
the validated live profile and records `completedAt` in the audit. Retry interrupted
repairs with the same override option; the original audit snapshot is retained.

### Reconcile a CSV

Use `reconcile-csv` to reconcile every unique Rownd ID in a CSV using one profile:

```sh
bun packages/rownd-nodejs/scripts/adminCli.ts reconcile-csv \
  --profile stardust --file ./users.csv \
  --concurrency 5 --failed-file ./failed.csv --dry-run
```

From a global installation, use `rownd-nodejs reconcile-csv` with the same flags.
Remove `--dry-run` to apply repairs. The default ID column is `rownd_user_id`:

```csv
rownd_user_id,email
user_123,first@example.com
user_456,second@example.com
```

For a different header, pass `--id-column "Rownd ID"`. Only that column selects
users; other CSV fields do not supply identity or verification evidence. The
file must have a header. Quoted fields, embedded commas/newlines, UTF-8 BOM and
CRLF are supported. Blank lines are ignored, surrounding ID whitespace is
trimmed, and repeated IDs are processed once in first-seen order.

The whole CSV is validated before clients are initialized or repairs begin.
Missing IDs, inconsistent columns and malformed quoting reject the file.
Reconciliation continues after individual failures. `--concurrency N` bounds
the number of users processed at once (default `1`).
Output is JSON Lines: a `type: "result"` record for each unique ID (with its
sanitized reconciliation `result`), followed by a `type: "summary"` record with
`total`, `duplicatesSkipped`, `succeeded`, `failed`, and `statuses` counts.
Results arrive in completion order; `index` retains the original one-based
position among unique IDs. Results preserve the canonical `rownd_user_id` even
when election redirects an older input ID. `requested_rownd_user_id` identifies
that original input, and the failure file always records the original input ID.

Progress is logged to stderr at startup, every second, and when processing
finishes. It shows completed/total unique IDs, percentage, active reconciliation
calls, successes/failures, average users per second since startup, elapsed time
and estimated time remaining. Throughput counts all completed results, including
failures. ETA is unknown until the first user finishes and is only an estimate. A
`complete` progress line means processing finished; the summary and exit code
still indicate whether any users failed. JSON Lines remain on stdout, so results
can be redirected while progress stays visible:

```sh
bun packages/rownd-nodejs/scripts/adminCli.ts reconcile-csv \
  --profile stardust --file ./users.csv --concurrency 5 > results.jsonl
```

With `--failed-file`, unsuccessful IDs are saved as they finish to a CSV with a
`rownd_user_id,status,error_code,error_message` header. This includes
blocked/ambiguous/not-found/error results and previews with `canReconcile: false`.
Codes include policy blockers and execution-proof requirements, separated by
semicolons when there are several; otherwise an authored message code or the
result status is used. Messages use the same sanitized diagnostics as JSON output.
The extra columns are ignored when retrying this CSV. The output must be a new file in an
existing directory; existing files are never overwritten. It is owner-only
(`0600`) and contains only the header if every user succeeds. Dry run still
writes this requested local report while leaving authentication state unchanged.
If saving fails, new work stops and in-flight users finish before the command
exits nonzero. Without `--failed-file`, results are only printed.

Retry saved IDs with the same command, using a new output file:

```sh
bun packages/rownd-nodejs/scripts/adminCli.ts reconcile-csv \
  --profile stardust --file ./failed.csv \
  --concurrency 5 --failed-file ./failed-retry.csv
```

The command exits zero only if every unique ID returns `OK`, or every dry-run
preview returns `PREVIEW` with `canReconcile: true`. Batch execution is not
atomic: completed repairs remain if another user fails or the command is
interrupted. Results are emitted as each user finishes.

### Reconcile from a DuckDB snapshot

To use a bulk-import DuckDB snapshot instead of the Rownd API:

```sh
npm run reconcile:duckdb --workspace @supertokens-plugins/rownd-nodejs -- \
  --profile musa --file ./users.csv \
  --duckdb /Users/bogdan/src/supertokens/infra_tooling/tmp/bulk-import/musa-complete.duckdb \
  --concurrency 5 --failed-file ./snapshot-failed.csv --dry-run
```

The packaged CLI also supports `rownd-nodejs reconcile-csv ... --duckdb FILE`.
All existing CSV options apply; remove `--dry-run` to execute repairs.
The profile supplies the SuperTokens connection and tenant. Rownd credentials
remain part of the profile format but are not used to contact Rownd in this mode.

The database is opened read-only. Disconnect DataGrip or other write connections
before running. A single migration run is selected automatically; if there are
multiple, pass `--run-id ID` from `SELECT id, run_name FROM migration_runs`.
The selected run is logged to stderr.

Every source lookup queries `migration_entries` by `(run_id, source_key)` and
parses the original Rownd JSON in `source_payload`, regardless of import status.
This requires a Rownd-source import database, not a database containing resubmitted
Core bulk-import CSV rows. Transformed `mapped_payload` is not used.

The snapshot is authoritative for this run: verification, activity elections,
and repeated source checks reflect the export, not subsequent changes in Rownd.
Other source IDs discovered through SuperTokens mappings must also be present.
Missing rows block with `SOURCE_NOT_IN_SNAPSHOT`; they do not imply deletion and
never trigger a Rownd fallback. SuperTokens reads and writes remain live.

### Reconciliation boundaries

- **Live Rownd is the default reference.** Explicit `--duckdb` CSV runs use the
  selected export instead. Otherwise, stored migration snapshots identify a source
  and support retirement evidence; they do not override its current profile.
  Provider IDs use `verified_data` first, then `data`.
- Email selection searches SuperTokens in the selected tenant, then resolves
  Rownd IDs from mappings and migration metadata. If an existing email owner has
  no discoverable Rownd provenance, the configured client can fall back to Rownd's
  verified-value lookup. All pages are collected before candidate selection;
  incomplete or inconsistent results block rather than electing from a partial
  set. Administrative candidate and revalidation reads bypass the default SDK's
  profile cache when using the fresh-read adapter; JWT fetching remains separate.
  Results are deduplicated by actual internal owner. Competing live Rownd sources
  sharing the relevant identity are compared using the most recent valid timestamp
  across `meta.last_sign_in` and `meta.last_active`. The latest source wins;
  an explicit Rownd selector does not make an older source win. When the latest
  valid activity is tied, retain the surviving owner's established canonical
  reference only if it is among those tied candidates; otherwise return
  `AMBIGUOUS`. Candidates
  without valid activity do not displace candidates with valid activity. If all
  lack valid activity, retain a uniquely established existing canonical reference;
  otherwise return `AMBIGUOUS`. Activity does not authorize merging unrelated
  identities or bypass ownership safeguards.
- **Reference selection and primary selection are separate.** The elected Rownd
  source supplies the current profile. Survivor selection favors the existing
  same-email SuperTokens account, particularly an established primary with more
  login methods. An unmigrated winning source can supply the reference for that
  existing account. An unmigrated losing source contributes election evidence,
  but has no SuperTokens account to consolidate.
  Election alone is not a completed repair: all required existing owners must be
  consolidated. Unsupported consolidation returns `BLOCKED` even if the reference
  profile's expected methods already exist. Dry run includes the required work.
  Whole-owner consolidation requires the `public` tenant, and every participating
  recipe must belong exclusively to `public`. Non-public or multi-tenant owner
  graphs are blocked rather than reparented.
  Supported consolidation preserves internal recipe IDs. To demote a multi-method
  donor primary, detach its secondary recipes before demoting its remaining
  primary recipe, then link the preserved recipes into the surviving account.
  The elected Rownd external ID belongs on the surviving primary recipe; moving
  that mapping can change which recipe carries the alias. Other alias retention
  or relocation requires explicit ownership proof. A losing method is not deleted
  simply because it is absent from the reference profile.
  This also applies to a single Rownd alias mapped to a secondary recipe of an
  existing primary: reconciliation checkpoints the mapping move to that primary,
  preserving the account and all internal recipe IDs. Discovery pins both the
  literal mapped recipe and its primary owner; an unchanged alias mapping cannot
  hide concurrent reparenting. Dry run previews the move without writes, and retries
  resume an interrupted mapping removal or publication using the owner checkpoint.
  If the survivor's previous Rownd alias has no vacant linked recipe, reconciliation
  retires that alias instead of blocking or creating an extra account. This includes
  an ownerless elected source replacing the mapping on a standalone Apple recipe:
  the same internal account and credential survive. Existing alias relocation
  remains available when a proven linked recipe has capacity.
  The losing alias receives `rownd_migration_superseded` with the elected Rownd ID
  and immutable target before its mapping is removed. The owner checkpoint records
  the retired mapping and original provenance, validates retirement on retry and
  completion, and keeps alias application metadata available to combined reads.
  Retired IDs cannot restore ownership through reconciliation or token migration.
  Verification tokens for the losing alias are revoked before mapping removal;
  verification transfer still requires the immutable credential's existing evidence.
  Canonical-email pointers that name the retiring alias are first changed to the
  same immutable recipe ID, preserving their meaning through the mapping gap.
  Reparenting, mapping publication, and standalone-donor linking accept concurrent
  native logins; active sessions are not migration preconditions. Administrative
  donor reservations are no longer created or consulted.
  Checkpoints allow interrupted consolidation to resume. Native session creation
  does not inspect consolidation or provider checkpoints. The migration endpoint
  buffers credentials until its final session ownership and tenant binding checks
  pass; a failed binding check revokes only that newly issued session.
  A required Rownd source
  disappearing during recovery leaves the operation blocked rather than dropping
  that owner from the repair. An optional historical donor's Rownd lookup returning
  404 does not alone block same-email linking independently authorized by the
  current live reference profile.
  No discoverable Rownd source for an email or
  SuperTokens selector returns `BLOCKED`; a resolved Rownd source absent from
  live lookup returns `NOT_FOUND`.
- An explicit Rownd ID can import an absent user, add missing methods, link
  eligible related accounts, repair external mappings, and retire
  supported replaced providers through the existing reconciliation engine.
  The surviving internal primary ID and existing internal recipe IDs remain
  stable. Former primaries may become linked recipes; “updating user IDs” means
  changing external Rownd mappings, not recreating the surviving account.
- Server-fetched authorization is separate from JWT authorization. Administrative
  contact ownership uses the live Rownd `data.email`, including when
  `verified_data.email` is absent. This can authorize eligible same-email
  consolidation, but does not make that email verified. Email
  verification still requires `verified_data.email === true` or a string matching
  the current email case-insensitively. Arbitrary mapped imports and caller flags
  cannot supply server-fetched proof. Evidence is revalidated before mutations.
  A verified current Rownd phone can also elect an exact matching standalone
  Passwordless phone account with one login method in the initiating tenant only.
  Dry run may still require execution proof for publishing a new external mapping.
  Independently anchored phone donors may also be eligible; a shared phone number
  alone is not authority to merge accounts.
- An absent, null, or exactly empty (`""`) optional email allows provider-only
  reconciliation using the existing deterministic Google/Apple dummy email.
  A dummy email is not a real
  contact identity, does not create a Passwordless email method, and does not
  supply contact-ownership or email-verification proof. Whitespace-only and other
  nonempty malformed emails remain invalid.
- Reconciliation backfills missing top-level application metadata fields from the
  normal Rownd profile mapper. Existing values, including `false`, `0`, `""`,
  `null`, and objects, are preserved; this is not a recursive merge. An absent
  optional key whose Rownd value is `null` needs no backfill because Core's patch
  API interprets null as deletion. Proven linked storage is checked before
  writing a minimal patch to the surviving owner.
  A missing `original_rownd_user` snapshot is supplied from the validated live
  profile, including when an existing completion marker is present. Application
  data cannot supply reserved migration, checkpoint, or session-reservation
  fields. Metadata-only repairs appear as `update_migration_metadata` in preview
  and keep `matchesSource: false` until complete; a completed retry is a no-op.
- Core's user-metadata API reads literal storage, not migration references. A
  Rownd alias can contain only `rownd_migration_target` while its profile lives
  under the referenced immutable owner ID. The plugin's combined metadata reader
  follows retired alias references, preserves missing custom fields from aliases,
  and prefers owner values without copying alias migration checkpoints. Missing
  targets and reference cycles leave the original literal record unchanged.
  Reads do not backfill or duplicate metadata into aliases.
- Administrative reconciliation can replace a completed native canonical-email
  choice with the live Rownd email. The change must be explicit in the repair;
  it does not authorize deleting the former email credential or transferring its
  verification to another credential. Native email changes in `PENDING` or
  `COMMITTING` remain blockers even without active sessions. JWT and unbound
  migration paths retain their existing canonical-email protections.
  A proven internal migration already in `COMMITTING` may resume through its
  existing retirement-recovery checks. This requires the independently validated
  retirement checkpoint, provider and snapshot evidence, canonical-target graph,
  and fresh privately bound source with matching verified email. A marker prefix
  alone does not authorize recovery or bypass a native pending change.
- External-mapping changes require explicit preservation of email verification:
  Core verification records do not automatically follow a moved alias. Evidence
  must prove the same immutable credential's pre-existing verification or the
  exact current Rownd email. Verification stored under an alias is not evidence
  for whichever credential later receives that alias.
  Fresh mapping publication checkpoints the immutable credentials' pre-mapping
  verification state and retains that baseline until reconciliation completes,
  including recovery after a lost mapping response.
- Recovery of newly created methods requires a receipt binding the actual SDK
  creation response to the reconciliation source and durable checkpoint. If Core
  commits creation but the response is lost before its generated ID is captured,
  automatic recovery blocks rather than assuming a newly discovered account
  belongs to this operation. Checkpoints do not make separate Core calls atomic.
- Provider replacement that would delete the surviving immutable primary recipe
  is unsupported and returns `BLOCKED` before writes. This includes restoring a
  missing mapping for an old provider primary when retiring that provider would
  delete the primary anchor. Provider replacements that preserve the anchor can
  still proceed through the supported retirement checks.
- Unrelated or unproven primaries, conflicting mappings, stale evidence, and
  unfinished native transitions are not force-merged or overwritten. Success
  checks **all** source methods and required consolidation, mapping, canonical
  email, and verification postconditions. Missing required methods or unresolved
  transitions cannot be reported as `OK`.

### Interpreting saved audit findings

Audit findings describe an extracted snapshot. Reconciliation fetches current
Rownd and SuperTokens state before deciding which changes are supported. An
owner is a primary SuperTokens account together with its linked login methods.

- **Missing methods and provider drift:** recipe-level, contact-level and
  provider-specific findings can describe the same missing identity. Match the
  recipe, exact contact or provider subject, and tenant. The saved audit discussed
  here used `data`-first provider precedence; reconciliation uses `verified_data`
  first. When both contain different subjects, they describe different expected
  identities.
- **Verification:** `CONTACT_VERIFICATION_PENDING`, `SOURCE_VERIFICATION_DRIFT`
  and `VERIFICATION_ALIAS_RESIDUE` can describe one existing method. Pending
  verification alone does not authorize verification. Alias residue concerns
  the verification record under the recipe's effective ID, not a missing method.
  Source verification drift means Rownd verifies the current email while a
  matching SuperTokens method is unverified, regardless of its recipe. Rownd
  evidence is `verified_data.email === true` or a string matching the current
  email case-insensitively.
- **Split ownership and linking candidates:** `CURRENT_CONTACT_ON_OTHER_OWNER`,
  email/phone owner splits, and `ACCOUNT_LINKING_CANDIDATE` can overlap. A shared
  contact is not sufficient proof to merge accounts. Multiple external aliases
  on one owner can be legitimate after linking.
- **Placeholders:** a Passwordless address ending in
  `@stfakeemail.supertokens.com` is an informational cleanup candidate. That suffix
  alone does not authorize deletion. Provider placeholder emails and real Apple
  relay addresses are not this Passwordless finding.
- **Coverage:** invalid activity timestamps, partial exports and incomplete
  extraction are evidence-quality findings. Absence from an export does not
  establish live absence or authorize account creation. Live tenant membership
  must be checked even when the selected tenant defaults to `public`.

Do not add overlapping rule counts to calculate distinct affected users.

The complete saved-audit code inventory, grouped for reference:

- **Source identity and quality:** `SOURCE_USER_NOT_RESOLVED`,
  `SOURCE_PAYLOAD_INVALID`, `SOURCE_ID_MISMATCH`, `SOURCE_ID_CONFLICT`.
- **Audit coverage:** `SOURCE_ACTIVITY_INVALID`, `SOURCE_EXPORT_PARTIAL`,
  `TARGET_EVIDENCE_INCOMPLETE`, `TARGET_MEMBERSHIP_EVIDENCE_INCOMPLETE`.
- **Mappings and account structure:** `MAPPING_TARGET_MISSING`,
  `EXTERNAL_ID_MAPPING_MISSING`, `EXTERNAL_ALIAS_AMBIGUOUS`,
  `OWNER_MEMBERSHIP_INCONSISTENT`, `MULTIPLE_EXTERNAL_IDENTITIES_ON_OWNER`.
- **Verification and placeholders:** `SYNTHETIC_PASSWORDLESS_METHOD`,
  `VERIFICATION_ALIAS_RESIDUE`, `SOURCE_VERIFICATION_DRIFT`,
  `CONTACT_VERIFICATION_PENDING`.
- **Missing methods:** `PASSWORDLESS_AUTH_METHOD_MISSING`,
  `THIRDPARTY_AUTH_METHOD_MISSING`, `PASSWORDLESS_EMAIL_MISSING`,
  `PASSWORDLESS_PHONE_MISSING`, `PROVIDER_METHOD_MISSING`,
  `APPLE_METHOD_MISSING`, `GOOGLE_METHOD_MISSING`.
- **Provider subject drift:** `APPLE_ID_MISMATCH`, `GOOGLE_ID_MISMATCH`.
- **Split ownership and linking:** `CURRENT_CONTACT_ON_OTHER_OWNER`,
  `EMAIL_OWNER_SPLIT`, `PHONE_OWNER_SPLIT`, `PROVIDER_IDENTITY_SPLIT`,
  `ACCOUNT_LINKING_CANDIDATE`.
