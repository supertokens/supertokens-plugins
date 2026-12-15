---
"@supertokens-plugins/rownd-python": patch
---

Dual-write now repairs the SDK-visible record when overlapping requests for the same user would leave older profile values, email selectors or app variants on it. After mirroring a write or republishing an owner, the plugin re-reads the primary record and writes back any mirrored key another request changed meanwhile. The README lists the cases that can still leave the record stale.

In `observe` mode, a dual-write email change whose mirror fails after the primary record was written no longer deletes the new sign-in method that the record already selects.
