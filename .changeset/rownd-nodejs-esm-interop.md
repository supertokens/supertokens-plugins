---
"@supertokens-plugins/rownd-nodejs": patch
---

Fix the ESM build (`dist/index.mjs`) crashing on import with `TypeError: Class extends value #<Object> is not a constructor or null`, and connected sign-in methods failing to read the passwordless recipe config under native ESM. Both came from default-importing supertokens-node's internal CommonJS files.
