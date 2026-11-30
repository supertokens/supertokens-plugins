---
"@supertokens-plugins/rownd-nodejs": minor
---

Allow automatic account linking and Rownd migration in `canonical` metadata mode by consolidating newly linked donor metadata on `linkAccounts`, reusing the SDK account-info cache during canonical linking checks, and fail-closed republishing owners after migration/reconciliation writes while preserving all canonical Core-call budgets.
