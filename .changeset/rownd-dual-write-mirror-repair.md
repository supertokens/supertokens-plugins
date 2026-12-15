---
"@supertokens-plugins/rownd-nodejs": patch
---

Dual-write now repairs the SDK-visible record when overlapping requests for the same user would leave older profile values, email selectors or app variants on it. After mirroring a write or republishing an owner, the plugin re-reads the primary record and writes back any mirrored key another request changed meanwhile. The README lists the cases that can still leave the record stale.
