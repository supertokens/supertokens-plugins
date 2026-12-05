---
"@supertokens-plugins/rownd-python": major
---

`GET /plugin/rownd/user` now returns `null` for `meta.last_sign_in`, `meta.last_active`, and `meta.last_sign_in_method` unless `include_activity=true` is requested. The `profile=lightweight-v1` selector is ignored. Metadata updates no longer write these derived fields.

Deduplicate profile reads, bound concurrent session lookups, and reduce redundant Core calls in profile updates, OAuth userinfo, and sign-in.
