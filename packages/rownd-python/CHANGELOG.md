# @supertokens-plugins/rownd-python

## 2.1.2

### Patch Changes

- a513843: Dual-write now repairs the SDK-visible record when overlapping requests for the same user would leave older profile values, email selectors or app variants on it. After mirroring a write or republishing an owner, the plugin re-reads the primary record and writes back any mirrored key another request changed meanwhile. The README lists the cases that can still leave the record stale.

  In `observe` mode, a dual-write email change whose mirror fails after the primary record was written no longer deletes the new sign-in method that the record already selects.

- 222bd40: Add `app_variant_storage="keys"`, which records app variants in compatibility and dual-write modes as separate top-level keys instead of rewriting `original_rownd_user`, so variant recording and concurrent writers of the original (including the SDK-visible copy in dual-write) can no longer undo each other. Enable it only after every instance runs this version; see the README before rolling back to an earlier version. Saving the current verified email now writes only the email state that changed and that no other request changed meanwhile, and starting a different email change no longer writes back the rest of the record.

## 2.1.1

### Patch Changes

- 16a4ef4: Dual-write mirrors now copy every authoritative profile value to the SDK-visible record, not only the authority list, so owners whose authority covers keys a write did not carry (such as activity keys dropped by `PUT /user/meta`) keep identical presentation after switching to canonical mode.

## 2.1.0

### Minor Changes

- 947e01b: Reconnect a disconnected SSO identity using the retained email and the original provider account without replacing the current session. Python and Node share the same Core state. Existing disconnect enforcement stays on when management is disabled, including before refreshed session tokens are returned.

## 2.0.0

### Major Changes

- f229250: `GET /plugin/rownd/user` now returns `null` for `meta.last_sign_in`, `meta.last_active`, and `meta.last_sign_in_method` unless `include_activity=true` is requested. The `profile=lightweight-v1` selector is ignored. Metadata updates no longer write these derived fields.

  Deduplicate profile reads, bound concurrent session lookups, and reduce redundant Core calls in profile updates, OAuth userinfo, and sign-in.

### Minor Changes

- f229250: Support automatic account linking and Rownd migration in canonical metadata mode. Links preserve primary profile edits while adding missing donor metadata. Migration publishes the canonical profile before issuing a session and fails closed if publication fails.
- f229250: Add opt-in connected sign-in method management. Users can list their methods and permanently disconnect an eligible SSO identity after reauthenticating with their retained email. Disconnect policies remain enforced when management is disabled.
- f229250: Enforce shared-Core disconnected sign-in method policies in Python, and bind recent passwordless authentication to the session that proved it.
- f229250: Allow Rownd migration in dual-write mode and republish eligible owners' canonical metadata after migration or administrative reconciliation.
- f229250: Add opt-in canonical and dual-write metadata modes. Dual-write keeps the published SDK-visible presentation in sync with compatibility writes. Canonical reads and writes that record directly, with per-field authority markers and scoped app variants shared with the Node plugin.

### Patch Changes

- f229250: Match Rownd's email-change errors and read-only phone defaults, retry transient Apple JWKS failures, and return a terminal migration error when the legacy account no longer exists.

## 1.0.3

### Patch Changes

- a751ff6: Keep users signed in when an email change fails during verification. Completion revokes the initiating session before committing the change; if a later step fails and the change is rolled back, the verify-email response now carries a new session for the original sign-in method instead of leaving the client with a revoked session. Unexpected errors at that stage return `GENERAL_ERROR` instead of HTTP 500. The original method is restored only if passwordless sign-in would still accept it. When rollback fails, credential cleanup has already started, or the replacement session cannot be created after a committed change, the response returns `GENERAL_ERROR` and clears the client's session (even if the Core revoke call fails) so it signs in again right away. Restored and replacement sessions start with empty payloads, so MFA apps re-prompt for the second factor. Each completion failure logs a debug entry with a stable step ID.

  If the SDK's internal token cleanup helper is unavailable, the plugin attempts public session revocation and a best-effort `front-token: remove` response. Full cookie cleanup in that fallback depends on public revocation succeeding. CI currently exercises `supertokens-node` 24.0.2; the Node peer range remains `>=23.0.0` to avoid breaking existing installations on 23.x in a patch.

  Node preserves the replacement plan and verified credential when it cannot confirm that a failed write left Core unchanged. Python logs recovery, replacement authorization, and response cleanup failures by stage. If writing the recovered session's tokens fails, it revokes that session and clears the client's tokens while preserving the JSON `GENERAL_ERROR`. A verification request that loses the initiating-session revoke race returns the existing inactive-session error without clearing the client or revoking the account's other sessions.

## 1.0.2

### Patch Changes

- Secure email updates and recover credential retirement

## Unreleased

- Add typed email-change reauthentication errors, optional owner/tenant retry preconditions, and nullable request-local freshness policy on existing profile PUT routes.
- Enforce email field permissions and application claims during verification; preserve mapped public identity and explicit profile edits/deletions.
- Default to `retirement_mode="enforce"`: physically retire replaced Passwordless credentials, revoke outstanding codes, preserve provider identities, and recover interrupted cleanup from a durable plan on verified-target sign-in. Replacement-session failure does not restore retired access. Explicit `observe` retains legacy alias access; `guard` still freezes email changes.
- Keep the declared Python SDK minimum at 0.31.3. No published version is implied by this unreleased entry.

## 1.0.1

### Patch Changes

- Migration endpoint fixes

## 1.0.0

### Major Changes

- Validate Rownd tokens against a SuperTokens hosted keyset

## 0.2.5

### Patch Changes

- Compatiblity update and perf improvements

## 0.2.4

### Patch Changes

- Fix id mapping

## 0.2.3

### Patch Changes

- Fix primary users and migration identities

## 0.2.2

### Patch Changes

- Improve errors

## 0.2.1

### Patch Changes

- Fix rownd token validation and additional migration bugs

## 0.2.0

### Minor Changes

- Fix migrate race conditions and port rownd-nodejs changes
- a9af441: Add an opt-in email credential retirement mode so operators can prevent authentication through previously replaced Passwordless email aliases while durable email-change completion remains unavailable without Core metadata compare-and-swap. Guard mode disables email-change start and completion, so pending changes must be drained and all workers upgraded before rollout. Direct SuperTokens SDK calls outside plugin-owned APIs remain out of scope.

### Patch Changes

- a5150ef: Report the current package version in plugin metadata

## Unreleased

### Rownd reconciliation parity

- Port authentication and reconciliation behavior from `rownd-plugin` at `d34639e`.
  Guest and instant login require the matching anonymous sign-in configuration;
  optional `resolve_config` overrides currently apply to anonymous login and its
  session creation, and to administrative `reconcile_user` calls (with `request: None`).
  Instant-origin sessions retain their authentication level after
  account linking until credential authentication and report `is_verified_user: false`.
- Distinguish explicit canonical email restrictions from historical profile preferences
  when authorizing linked Passwordless email credentials.
- Add administrative user reconciliation and dry-run inspection, with source election,
  checkpointed ownership repairs, and structured partial-progress results.
- Support tenant-local single-owner repairs while restricting whole-owner consolidation
  to public-only graphs. Preserve occupied metadata and original Rownd provenance.
- Validate version 2 Node owner plans and supported lifecycle receipts from `d34639e`;
  use separate version 1 Python repair journals for interrupted operations. Preserve
  lineage and revocation debt through cleanup without promising exactly-once execution.
- Keep native credential authentication independent of malformed old completed owner
  checkpoints; retain strict completed-plan validation for unmarked legacy session
  inference and block unsafe in-flight mapping publication.
- Add Python CLI profiles, single-user reconciliation, and bounded CSV reconciliation
  with failure reports for targeted retries.

### Patch Changes

- Stop email-change completion from synthesizing a Rownd `data.user_id` from the SuperTokens
  user ID. Preserve native attributes-only wrappers and genuine linked provenance; reject
  malformed or conflicting metadata before credential additions or session revocation.
- Mark the first login method `isPrimary: true` in mapper and online new-user imports,
  including single-method users. Core's primary-user/account-linking feature must be enabled
  even for singleton imports. Standalone missing-identity additions still omit `isPrimary`
  for later linking; existing-target `MAKE_PRIMARY` recovery is unchanged.
- Preserve app-variant membership in its existing metadata location without fabricating
  Rownd identity or verification fields; accept attributes-only wrappers as non-provenance.
- Migrate eligible emails and Google/Apple identifiers without historical `verified_data`.
  Validated JWT migration privately attests the current real source email; fetched
  administrative profiles still require matching `verified_data` for source email
  verification. Generated placeholder emails remain unverified, and eligibility alone
  does not authorize unrelated credential owners. Interrupted unverified-email repairs
  require trusted same-Rownd provenance; otherwise Passwordless linking requires source
  and owner verification.
  Retain namespace, tenant, collision, mapping, and primary-account guards. Completed migration
  can publish an unverified canonical email for Passwordless challenges, not bypass EV.
- In JWT migration, classify verified Session/UserMetadata user-ID mapping rejections as `CORE_CAPABILITY_REQUIRED`
  (HTTP 503, `retryable: false`, `stage: "mapping"`), compatibility-tested with Python SDK
  0.31.3 and Core 12.0.10. No automatic reference repair, forced mapping, or session revocation
  is attempted to unblock mapping. Other errors retain existing handling; exact bidirectional
  mapping races still recover. Recognition is limited to the verified rejection formats.
  Administrative reconciliation separately uses checkpointed, guarded mapping deletion
  and publication with Core force semantics; this authority is unavailable to JWT migration.
- Add source-authority checks rejecting a present Rownd `state` other than `"enabled"`,
  snapshot-proven current-email retirement, and provider credential replacement. Retirement
  can revoke old email codes and tenant sessions; provider replacement can remove an
  obsolete anchor recipe while preserving the primary ID and mapping when a replacement
  remains linked. Durable lifecycle records track interrupted work and revocation debt;
  they are recovery mechanisms, not an atomicity or complete recovery-validation guarantee.
- Limit completed-migration ID-only discovery to provider-only identities. Email and phone
  identities still require full cross-recipe ownership discovery on every migration.
- Preserve historical profiles with valid Rownd IDs as opaque provenance when old identity
  cells cannot be parsed; use fresh-source repair rather than treating them as current proof
  or blocking benign profile writes.
- Allow `ROWND_TEST_DOCKER_SUBNET` to select a test network when Docker's default address
  pools are exhausted; retain Docker's default allocation when the variable is omitted.
- Return HTTP 400 with `reason: "UNKNOWN_APP_VARIANT"` for unknown app-config variants,
  preserving the existing message. Valid and omitted variants are unchanged.
- Document existing unreleased behavior: missing Rownd users return `ROWND_USER_NOT_FOUND`
  (HTTP 401, `retryable: false`) on both migration routes, replacing the old successful no-op.
- Recognize the verified Python SDK 0.31.3 HTTP 5xx exception envelope as retryable
  `CORE_UNAVAILABLE` (503) when reconciliation cannot establish completion; do not infer
  outages from arbitrary exception text or broaden Session/UserMetadata rejection matching.
- Bound Core bulk-import transport with 5-second operation/inactivity timeouts, a practical
  15-second total deadline, and a streamed 1 MiB response limit. Refuse non-identity
  compression before decoding and redact import error bodies. Clear request-local Core
  call caches on all exits; uncertain writes require fresh reconciliation, not blind
  transport retries. Duplicate recovery remains restricted to the verified E006 contract.
- Add optional validated `rownd_app_id` for audience and profile lookup, bypassing authenticated
  app-ID discovery only when configured. Omission retains cached discovery; configured-ID
  failures do not fall back. Token validation and namespaced app-user identity remain required.
- Route opt-in debug diagnostics through standard Python logging at INFO. Emit sanitized
  local migration terminal summaries independently of debug/telemetry settings (errors at
  WARNING, success/cancellation at INFO); omit exception details from guest/bypass failure
  logs and request values from unknown-variant warnings. Email-change rollback failures emit
  fixed reconciliation-required warnings without user IDs or exception text. Legacy guest
  telemetry is unchanged.
- Bind guard-mode Passwordless consume markers and returned sessions to the request tenant.
  Independently validate the result owner and session user ID against the checked owner
  through mapping-aware comparison. Deny invalid evidence; track the SDK's boolean targeted
  revocation and explicit response-clear queueing separately, never inferring clearing from
  mutator-list growth. A fresh read confirming an already-absent session avoids collateral
  logout. Fallback revocation remains scoped to linked accounts in the request
  tenant; uncleared queued mutators fail closed and cancellation propagates.
- Release integration reminder: both migration aliases use non-2xx errors, not successful
  no-ops. Clients must honor HTTP status, `reason`, and `retryable`; cancellation's 499 is
  telemetry-only, never a fabricated HTTP response. Test coverage is not production recovery
  approval. No browser/mobile client changes or end-to-end rotation proof are included;
  further investigation and release qualification are still required.
- Reject decoded token key IDs containing lone Unicode surrogates as `TOKEN_MALFORMED`
  (401) before network/cache work or sampled JWKS diagnostics, preventing encoding errors
  from becoming internal failures. Valid Unicode key IDs and cache policy are unchanged.
- Await terminal migration telemetry for up to 250 ms so cooperative delivery can finish before
  request-scoped loops close (including Django WSGI). Isolate client failures, preserve request
  cancellation, and retain timed-out deliveries in the admission cap until they exit without
  awaiting cancellation acknowledgement. Custom clients must not block the event loop or
  suppress cancellation during framework loop teardown. JWKS diagnostics are unchanged.
- Normalize verified provider IDs and phone numbers before online migration mapping so padded
  identities converge during new imports and missing-method repairs. Retain the original Rownd
  profile in metadata; offline mapping is unchanged.
- Accept legacy non-expiring Rownd tokens without `exp` on both migration routes. Continue
  verifying expiration when present and preserve signature, algorithm, issued-at, not-before,
  audience, discovery issuer, and Rownd user ID validation.
- Return retryable `ROWND_UNAVAILABLE` (503) on both migration routes when JWKS cooldown
  prevents checking a new signing key, rather than permanently rejecting a potentially valid
  rotated token. Preserve confirmed-unknown 401s, refresh limits, and negative caching.

- Recover standalone Passwordless email/phone identities left by interrupted
  create-before-link repairs when an exact mapping or non-raw pinned target resolves
  cross-identity ambiguity. Require source and owner verification or trusted same-Rownd
  provenance, with existing ownership, tenant, and nonprimary-owner checks retained.
- Return HTTP 422 instead of 409 for the six migration identity/state conflicts so native
  clients do not mistake blocked migrations for existing sessions. Reasons and
  `retryable: false` are unchanged; email-change conflicts remain HTTP 409.
- Rate-limit Rownd signing-key refreshes and diagnostics, verify signatures before authenticated
  lookups, and preserve cached keys during outages
- Recover simultaneous E006 passwordless email import races
- Ignore custom claims that conflict with JWT, SuperTokens, Rownd, or authoritative OAuth claims
- Reject malformed custom session claim names with their schema field path
- Allow verified canonical Passwordless emails in guard mode when retained noncanonical methods
  are unverified, while continuing to block those retired methods

## 0.1.13

### Patch Changes

- Pass context to prevent extra core calls

## 0.1.12

### Patch Changes

- Handle concurrent Rownd migrations

## 0.1.11

### Patch Changes

- Match email verification check against the node plugin
- Prevent concurrent migrations from misidentifying externalized user IDs or rolling back shared reconciliation state

## 0.1.10

### Patch Changes

- Fix account linking during migrate

## 0.1.9

### Patch Changes

- Fix fetch rownd user
- Preserve previous Passwordless emails as tenant-scoped login aliases and report pending email verification
- Refresh Rownd session claims after automatic linking during Passwordless and third-party sign-in
- Resolve compatibility metadata across linked identities and apply profile writes to the primary user

## 0.1.8

### Patch Changes

- Fix rownd token validation

## 0.1.7

### Patch Changes

- Fix migration and email verification

## 0.1.7

### Patch Changes

- Secure email changes, support third-party and phone-only accounts, and fix Rownd identity reconciliation
- Require `context.rowndNativeEmailVerification: true` for mobile email changes; unsupported clients receive HTTP 426
- Require custom verification delivery to preserve `token` and `rowndPendingVerificationId`

## 0.1.6

### Patch Changes

- Enforce limitations on cross device sign in

## 0.1.5

### Patch Changes

- Fix default account linking setup

## 0.1.4

### Patch Changes

- Include appVariantId in the session payload

## 0.1.3

### Patch Changes

- Handle tenant id and add OTP overrides

## 0.1.2

### Patch Changes

- Fix the OAuth flow for passwordless and handle users without email address

## 0.1.1

### Patch Changes

- Fix readme instructions
