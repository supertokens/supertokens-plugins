---
"@supertokens-plugins/rownd-nodejs": minor
---

Support reconnecting a disconnected SSO sign-in method without replacing the owner's session. The client must explicitly request reconnect and supply fresh proof of the retained email and the original provider identity. Reconnect is available wherever connected sign-in method management is enabled; unmarked sign-ins remain unchanged.
