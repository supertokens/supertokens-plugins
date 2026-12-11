---
"@supertokens-plugins/rownd-python": patch
---

Dual-write mirrors now copy every authoritative profile value to the SDK-visible record, not only the authority list, so owners whose authority covers keys a write did not carry (such as activity keys dropped by `PUT /user/meta`) keep identical presentation after switching to canonical mode.
