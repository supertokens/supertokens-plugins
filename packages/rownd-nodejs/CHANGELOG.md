# @supertokens-plugins/rownd-nodejs

## 2.5.4

### Patch Changes

- 83ed046: Session refresh no longer checks for disconnected sign-in methods, so the plugin adds no Core calls to it. Two other checks replace it. A Google, Apple or other SSO session created outside the sign-in APIs is checked again right after creation, and is revoked without returning its tokens if the method was disconnected meanwhile. A disconnect that fails after saving its intent now tries to revoke all of the account's sessions, including the one making the request. A crash, or a Core outage that also blocks that revocation, can still leave a session that works for as long as it is refreshed; see "Sessions that can outlive a disconnect" in the README. Sessions that escaped a disconnect before this release are no longer ended on refresh.

  Update alerts: `rownd_disconnect_refresh_inconsistent` is gone, and no event has the step `refresh_session` any more. `rownd_disconnect_revocation_failed` now reports the step `create_session` or the step at which the disconnect failed. Alert on `rownd_disconnect_step_failed` as well.

## 2.5.3

### Patch Changes

- d7eda87: Session refresh no longer signs users out when disconnect policy metadata is only inconsistent. It keeps the session and logs `rownd_disconnect_refresh_inconsistent`; a confirmed disconnected sign-in method is still revoked, even next to malformed or conflicting records. Failed Core reads during the check are retried briefly, and denials are logged before revocation, with `rownd_disconnect_revocation_failed` if revoking fails. Sign-in, session creation, linking and tenant association are unchanged.

## 2.5.2

### Patch Changes

- c32e782: Reduce redundant Core requests during sign-in, profile access and mapped token exchange. Canonical profile PUT responses reflect the write's snapshot and may omit a concurrent edit.
- d401a61: Dual-write now repairs the SDK-visible record when overlapping requests for the same user would leave older profile values, email selectors or app variants on it. After mirroring a write or republishing an owner, the plugin re-reads the primary record and writes back any mirrored key another request changed meanwhile. The README lists the cases that can still leave the record stale.
- cdb3a7a: Add `appVariantStorage: "keys"`, which records app variants in compatibility and dual-write modes as separate top-level keys instead of rewriting `original_rownd_user`, so variant recording and concurrent writers of the original (including the SDK-visible copy in dual-write) can no longer undo each other. Enable it only after every instance runs this version; see the README before rolling back to an earlier version. Saving the current verified email now writes only the email state that changed and that no other request changed meanwhile, never echoes the whole record, and keeps the presented original (and its Rownd user ID) when the internal record has none. Starting a different email change no longer writes back the rest of the record.

## 2.5.1

### Patch Changes

- b6a89d4: Dual-write mirrors now copy every authoritative profile value to the SDK-visible record, not only the authority list, so owners whose authority covers keys a write did not carry (such as activity keys dropped by `PUT /user/meta`) keep identical presentation after switching to canonical mode.

## 2.5.0

### Minor Changes

- b00548b: Support reconnecting a disconnected SSO sign-in method without replacing the owner's session. The client must explicitly request reconnect and supply fresh proof of the retained email and the original provider identity. Reconnect is available wherever connected sign-in method management is enabled; unmarked sign-ins remain unchanged.

## Unreleased

- Let an owner reconnect a disconnected SSO identity through ThirdParty `/signinup` with the original provider account and a fresh retained-email receipt. The existing session is kept. Unmarked sign-in still refuses disconnected identities.

## 2.4.0

### Minor Changes

- 67eec56: Shorten capability-gated compact magic links to `/l` on Rownd Hub client domains and custom app schemes. Compact links now omit the passwordless flow type, but still include any explicit sign-in or sign-up intent. Full-length links and email verification are unchanged.

## 2.3.0

### Minor Changes

- 5d3b5a3: With `compactMagicLinks` enabled, compact magic links with `mobile_app` display context or the `mobile` client domain key only when the native SDK advertises the `compact` link capability (`rownd_link_capabilities` query parameter on passwordless create-code and resend-code requests, or the new `linkCapabilities` option of `createMagicLinkWithConfirmationBypass`). Older app builds get full-length links.

### Patch Changes

- f3bc318: Add `error_code: "EMAIL_CHANGE_EMAIL_UNAVAILABLE"` to email ownership conflict responses from the profile PUT routes and email verification consume, without changing the existing message. Mark the `phone_number` field synthesized for phone sign-in as read-only so the Hub doesn't offer an edit the plugin rejects.

## 2.2.1

### Patch Changes

- dc1474b: Fix the ESM build (`dist/index.mjs`) crashing on import with `TypeError: Class extends value #<Object> is not a constructor or null`, and connected sign-in methods failing to read the passwordless recipe config under native ESM. Both came from default-importing supertokens-node's internal CommonJS files.

## 2.2.0

### Minor Changes

- 833b66c: Allow automatic account linking and Rownd migration in `canonical` metadata mode by consolidating newly linked donor metadata on `linkAccounts`, reusing the SDK account-info cache during canonical linking checks, and fail-closed republishing owners after migration/reconciliation writes while preserving all canonical Core-call budgets.
- f955e39: Add opt-in `compactMagicLinks` configuration to shorten passwordless magic link URLs for targets that can resolve their own bootstrap configuration.
- 32d3ab7: Add opt-in connected sign-in method management, account-wide session revocation, and tools to inspect and repair disconnect policy. Disconnected SSO identities cannot sign back in or be re-added while the owning account exists, even after management is disabled. Full-account deletion erases disconnect policy. Deploy to every backend before enabling; after the first disconnect, do not downgrade to a version without policy and identity-index enforcement. Previously issued access tokens can still pass stateless verification until expiry.

### Patch Changes

- a751ff6: Keep users signed in when an email change fails during verification. Completion revokes the initiating session before committing the change; if a later step fails and the change is rolled back, the verify-email response now carries a new session for the original sign-in method instead of leaving the client with a revoked session. Unexpected errors at that stage return `GENERAL_ERROR` instead of HTTP 500. The original method is restored only if passwordless sign-in would still accept it. When rollback fails, credential cleanup has already started, or the replacement session cannot be created after a committed change, the response returns `GENERAL_ERROR` and clears the client's session (even if the Core revoke call fails) so it signs in again right away. Restored and replacement sessions start with empty payloads, so MFA apps re-prompt for the second factor. Each completion failure logs a debug entry with a stable step ID.

  If the SDK's internal token cleanup helper is unavailable, the plugin attempts public session revocation and a best-effort `front-token: remove` response. Full cookie cleanup in that fallback depends on public revocation succeeding. CI currently exercises `supertokens-node` 24.0.2; the Node peer range remains `>=23.0.0` to avoid breaking existing installations on 23.x in a patch.

  Node preserves the replacement plan and verified credential when it cannot confirm that a failed write left Core unchanged. Python logs recovery, replacement authorization, and response cleanup failures by stage. If writing the recovered session's tokens fails, it revokes that session and clears the client's tokens while preserving the JSON `GENERAL_ERROR`. A verification request that loses the initiating-session revoke race returns the existing inactive-session error without clearing the client or revoking the account's other sessions.

## 2.1.0

### Minor Changes

- ad0e5ed: Allow Rownd user and session migration in `metadataMode: "dual-write"`. After each credentialed migration request or `reconcileUser` call that may change an owner, the plugin republishes the owner's compatibility presentation to its SDK-visible user ID. It skips owners the offline canonical copy would refuse and logs the reason. A skipped or failed republish never fails the migration. Canonical mode still requires migration to be disabled. Compatibility mode is unchanged.

## 2.0.0

### Major Changes

- f84dc18: Rownd profile responses now default `meta.last_sign_in`, `meta.last_active`, and `meta.last_sign_in_method` to `null`. Clients that rely on these fields must pass `include_activity=true` on `GET {apiBasePath}/plugin/rownd/user` to enrich them from active sessions. The former `profile=lightweight-v1` selector is ignored.

### Minor Changes

- f84dc18: Add an opt-in `metadataMode: "canonical"` for deployments whose metadata has been consolidated at the SDK-visible user ID. Presentation reads use that single address instead of discovering mappings and merging aliases; compatibility remains the default and is unchanged.

  Canonical mode requires Rownd user migration to be disabled, reserves `rownd_profile_authority:*` and `rownd_app_variants` metadata keys, and disables automatic account linking. Reverting to compatibility requires resynchronizing legacy metadata.

- 172ad3a: Add opt-in `metadataMode: "dual-write"` to prepare for canonical metadata. Reads stay in compatibility mode, and presentation writes are mirrored to the SDK-visible user ID. Drain writers and verify parity before switching to canonical. Dual-write requires Rownd user migration to be disabled and rejects writes to internal or canonical-reserved fields and null identity values. Compatibility remains the default and is unchanged.
- 2d60e6e: Add `appConfig.customContent.profileModal.emailConflictMessage` to customize the Hub's duplicate-email field error, including import support in generated plugin configurations. Omitted or empty overrides retain the Hub's localized default copy.

### Patch Changes

- 172ad3a: Reduce redundant Core calls during sign-in and email-change owner checks.

  In compatibility mode, recording an app variant reads the metadata it updates fresh from Core without discarding the request's cached reads, so the session-claim refresh after an unchanged variant no longer re-reads the user, mappings and linked metadata. Canonical mode reuses the user returned by sign-in. Session-authentication origin skips user ID mapping lookups when the session's recipe user matches a login method directly and no earlier method could decide a different origin. Email-change owner checks skip mapping lookups when both IDs resolve to the same user.

- f84dc18: Avoid metadata writes for empty or activity-only public metadata patches, duplicate profile reads after non-email updates, and unused compatibility metadata reads for OAuth userinfo scopes.

  Empty/activity-only metadata patches no longer invoke metadata-write overrides. OAuth userinfo without exact `email`, `phone`, or `profile` scopes no longer invokes unused metadata-read overrides.

## 1.0.4

### Patch Changes

- Guard email change retries

## 1.0.3

### Patch Changes

- Fix email update

## 1.0.2

### Patch Changes

- Skip checking migration status in the migrte call

## 1.0.1

### Patch Changes

- 12a30a2: Recover eligible historical accounts during passwordless sign-in even when the client sends a guest or instant session, preventing the passwordless method from attaching to the guest account instead.

## 1.0.0

### Major Changes

- Validate Rownd sessions against a SuperTokens hosted keyset

## 0.7.13

### Patch Changes

- Allow explicit sign in from unverified accounts

## 0.7.12

### Patch Changes

- Reduce the number of requests during the migration call

## 0.7.11

### Patch Changes

- Allow explicit sign in for unverified accounts

## 0.7.10

### Patch Changes

- Refactor the reconciliation process

## Unreleased

- Retry transient Apple signing-key fetch failures during `/auth/signinup` with bounded backoff, without repeating the OAuth code exchange.
- Repair eligible missing credentials, token-authorized email verification, and added or replaced provider identities on repeat `/migrate` calls. Native canonical emails and pending contact changes remain authoritative.
- Accept exactly empty optional email, phone, Google, and Apple fields as absent; validate authenticated profiles before migration writes.
- Reuse ID discovery snapshots for provider checkpoints, deduplicate reads, and parallelize independent historical checks while preserving revocation recovery.

## 0.7.9

### Patch Changes

- Fix how the passwordless email is resolved

## 0.7.8

### Patch Changes

- Fix import reconciliation

## 0.7.7

### Patch Changes

- Fix reconciliation for phone login

## 0.7.6

### Patch Changes

- Reconcile users during migration

## 0.7.5

### Patch Changes

- Extend migration telemetry

## 0.7.4

### Patch Changes

- Add option to bypass email verification

## 0.7.3

### Patch Changes

- 0f866c9: Recover when simultaneous lazy migrations race to import the same new Rownd user.
- Allow more permissive account linking

## 0.7.2

### Patch Changes

- Take into account intent in the login flow and fix email updates

## 0.7.1

### Patch Changes

- Recover from incomplete email update flows

## 0.7.0

### Minor Changes

- 7806fb9: Support tenant-scoped dynamic Rownd configuration.

### Patch Changes

- Support tenant specific config

## 0.6.14

### Patch Changes

- Fix Passwordless email replacement and explicit sign-in
- fea92a7: Replace confirmed Passwordless email methods tenant-safely and enforce explicit Passwordless sign-in intent.

## 0.6.13

### Patch Changes

- Pass context to prevent extra core requests

## 0.6.12

### Patch Changes

- Handle concurrent Rownd migrations

## 0.6.11

### Patch Changes

- Fix account linking during migration
- Link verified Rownd email methods to existing third-party users during migration
- Prevent concurrent migrations from misidentifying externalized user IDs or rolling back shared reconciliation state

## 0.6.10

### Patch Changes

- Safely resolve linked user metadata

## 0.6.9

### Patch Changes

- Use primary user id in metadata updates

## 0.6.8

### Patch Changes

- Fix email update flows

## 0.6.7

### Patch Changes

- Support email changes for thirdparty users and fix the import flow

## 0.6.6

### Patch Changes

- Preserve previous Passwordless emails as linked login methods and report pending email verification

## 0.6.5

### Patch Changes

- Add option to enforce passwordless sign in on the same device

## 0.6.4

### Patch Changes

- Fix default account linking

## 0.6.3

### Patch Changes

- Add appVariantId in the session payload

## 0.6.2

### Patch Changes

- Add overrides for the otp flow

## 0.6.1

### Patch Changes

- Add the ability to disable the migration endpoint

## 0.6.0

### Minor Changes

- Support migrating, importing, and creating Rownd users in non-public SuperTokens tenants.

## 0.5.1

### Patch Changes

- Handle apple/google users that do not have an email address

## 0.5.0

### Minor Changes

- 5c39e4b: Adds compatibility endpoints to match the functionality of the Rownd api
- Add a client domains config option to account for mobile deep linking and local dev

## 0.3.0

### Patch Changes

- Add functionality to bypass magic link cross device confirmation
- Fix instant user conversion so that it does not depend on the in-built email verification process
- Fix instant user compat
- Fix the user migration endpoint
- Fix anonymous login
- Skip running migration if the Rownd user does not exist

## 0.3.0

### Minor Changes

- 5c39e4b: Adds compatibility endpoints to match the functionality of the Rownd api

## 0.3.0-beta.0

### Minor Changes

- 5c39e4b: Adds compatibility endpoints to match the functionality of the Rownd api

## 0.2.1

### Patch Changes

- Re-build

## 0.2.0

### Minor Changes

- 3e9754a: feat: add rownd user migration plugin
