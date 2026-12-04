---
"@supertokens-plugins/rownd-nodejs": minor
---

With `compactMagicLinks` enabled, compact `mobile_app` magic links only when the native SDK advertises the `compact` link capability (`rownd_link_capabilities` query parameter on passwordless create-code and resend-code requests, or the new `linkCapabilities` option of `createMagicLinkWithConfirmationBypass`). Older app builds get full-length links.
