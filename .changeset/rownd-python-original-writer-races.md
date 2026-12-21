---
"@supertokens-plugins/rownd-python": patch
---

Add `app_variant_storage="keys"`, which records app variants in compatibility and dual-write modes as separate top-level keys instead of rewriting `original_rownd_user`, so variant recording and concurrent writers of the original (including the SDK-visible copy in dual-write) can no longer undo each other. Enable it only after every instance runs this version; see the README before rolling back to an earlier version. Saving the current verified email now writes only the email state that changed and that no other request changed meanwhile, and starting a different email change no longer writes back the rest of the record.
