---
"@supertokens-plugins/rownd-nodejs": patch
---

Session refresh no longer checks for disconnected sign-in methods, so the plugin adds no Core calls to it. Two other checks replace it. A Google, Apple or other SSO session created outside the sign-in APIs is checked again right after creation, and is revoked without returning its tokens if the method was disconnected meanwhile. A disconnect that fails after saving its intent now tries to revoke all of the account's sessions, including the one making the request. A crash, or a Core outage that also blocks that revocation, can still leave a session that works for as long as it is refreshed; see "Sessions that can outlive a disconnect" in the README. Sessions that escaped a disconnect before this release are no longer ended on refresh.

Update alerts: `rownd_disconnect_refresh_inconsistent` is gone, and no event has the step `refresh_session` any more. `rownd_disconnect_revocation_failed` now reports the step `create_session` or the step at which the disconnect failed. Alert on `rownd_disconnect_step_failed` as well.
