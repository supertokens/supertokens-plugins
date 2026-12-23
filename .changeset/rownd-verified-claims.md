---
"@supertokens-plugins/rownd-nodejs": patch
---

OAuth `email_verified` and `phone_number_verified` claims are now `true` only when one of the user's current login methods with that same email or phone number is verified. Previously a stored `verified_data` marker was enough, so a stale or never-verified contact could be reported as verified. The returned email and phone number are unchanged.
