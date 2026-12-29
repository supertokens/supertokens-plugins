---
"@supertokens-plugins/rownd-nodejs": patch
---

Session refresh no longer signs users out when disconnect policy metadata is only inconsistent. It keeps the session and logs `rownd_disconnect_refresh_inconsistent`; a confirmed disconnected sign-in method is still revoked, even next to malformed or conflicting records. Failed Core reads during the check are retried briefly, and denials are logged before revocation, with `rownd_disconnect_revocation_failed` if revoking fails. Sign-in, session creation, linking and tenant association are unchanged.
