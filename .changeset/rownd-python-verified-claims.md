---
"@supertokens-plugins/rownd-python": patch
---

OAuth `phone_number_verified` claims, and `email_verified` claims for stored profiles without a Rownd user ID, are now `true` only when one of the user's current login methods in the active tenant with that same phone number or email is verified. Previously a stored `verified_data` marker was enough, so a stale or never-verified contact could be reported as verified. Stored phone numbers are now compared with login methods in normalized form. The returned email and phone number are unchanged.
