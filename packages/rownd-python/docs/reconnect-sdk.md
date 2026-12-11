# Reconnect: SDK verification

Verified against the installed `supertokens-python==0.31.3` from `uv.lock`.

- `recipe/thirdparty/api/signinup.py` parses the request and resolves the provider in
  the request tenant first. `utils.py` treats an absent FDI as latest, defaults the
  link flag to `False` at FDI ≥ 3.1 and returns `None` below it. An explicit `True`
  requires a session before the plugin runs; the route then pins the tenant to the
  session. The marked override re-resolves the OAuth2 provider and client in that
  tenant before either code exchange or token verification. A failed second lookup
  (including `ClientTypeNotFoundError`) logs `rownd_reconnect_denied` and returns
  `SIGN_IN_METHOD_RECONNECT_INVALID_REQUEST`, like Node. Provider availability
  for list rows resolves a configured client when selection is ambiguous so
  multi-client SAML is still unavailable.
- `recipe/thirdparty/api/implementation.py` verifies the provider, locates the
  authenticating user, runs preflight and calls `sign_in_up`. Authorization runs in
  `get_user_info`, before lookup, tenant association or SDK linking checks.
  `recipe/thirdparty/recipe_implementation.py` writes `/recipe/signinup` before
  linking, including when reusing an existing subject. `auth_utils.py` passes the
  proposed primary and session to the linking decision; subsequent linking calls
  the function override with the real recipe ID. A previously linked owner can
  bypass the linking decision in the SDK, so the recipe result and the kept
  session handle are verified independently before lifting.
- As in Node, refusing the explicit linking flag can raise SDK `BadInputError`
  (HTTP 400); that exception is not rewritten. Python maps typed
  `LINKING_TO_SESSION_USER_FAILED` results to `ERR_CODE_020`–`023` by indexing a
  reason dictionary, but leaves out `INPUT_USER_IS_NOT_A_PRIMARY_USER` (a
  `KeyError`, unlike Node's unmapped-status exception). The marked function
  override handles the typed result before Python's map and the API normalizes
  marked SDK denials to `SIGN_IN_METHOD_RECONNECT_CONFLICT`.
- `auth_utils.post_auth_checks` keeps the supplied session if the linked user
  contains its login method. Otherwise it calls `create_new_session`; the plugin
  never allows new issuance under a reconnect grant. Python's middleware applies
  queued session mutations after the recipe returns, so on rejected issuance
  the plugin detaches the SDK session and revokes only newly issued handles.
  Successful responses still use the SDK serializer without extra fields.
- Programmatic issuance for real SSO recipes checks the identity index even if
  their current owner has no local policy. For a completed provider migration,
  this adds exactly one index read; the other reads stay within the prior budget.
  On native paths, publication and membership checks reuse mapping and metadata
  reads within each fresh pre- or post-issuance phase.
- The Python plugin already validated mapping publication and recipe membership
  during refresh. It retains those guards and checks disconnect policy before
  them. `recipe/session/session_request_functions.py` attaches tokens only after
  `refresh_session` returns. An unauthorized refresh sends the SDK's normal
  clearing headers/cookies, not new credentials. Ordinary session reads are
  unchanged.
- `/plugin/rownd/migrate` treats a retired anchor like disconnect policy for
  restoration purposes. An existing mapping can get a session for an eligible
  recipe; when only the anchor remains, the route does not replan or republish.
  New migration and administrative reconciliation stay blocked.

## Mixed-version regression test

Export the pre-reconnect Python source to a separate directory and run
`ROWND_RECONNECT_OLD_PYTHON_SRC=/path/to/old/packages/rownd-python/src uv run pytest
tests/test_reconnect_sign_in_method_integration.py`. The `sdk` interruption test
starts a separate process with that source and the pinned SDK against the same
real Core. It proves that the older canonical instance refuses sign-in and
session issuance even after the index and internal policy are gone, and permits
ordinary sign-in once the SDK-visible row is cleared.
