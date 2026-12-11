# Future GNG data sources (stubs)

Historical. These export paths belonged to `https://myaccount.gng.com` and are gone. v0.3 downloads billing, usage, and payment history from My Bill on `https://gng.com`. See [2026-12-10-portal-v3-protocol.md](2026-12-10-portal-v3-protocol.md).

The table below records what v0.2 deferred. It is not a list of endpoints to add.

| Source | Export | Intended use | Why deferred |
| --- | --- | --- | --- |
| Usage History | `/UsageHistorySpreadsheet` | Therms / HDD / temp cross-check | Overlaps Detailed |
| Bill History | `/BillingHistorySpreadsheet` | Installment / total validation | Overlaps Detailed + Price Plan |
| Payment History | `/PaymentHistorySpreadsheet` | Cash-flow sensors | Not Energy cost |
| DownloadData Summary | Summary CSV | Reconciliation totals | Derivable from Detailed |
| Other price plans | Unknown URLs | Non-budget plan types | Need live account samples |

## Plan capability

`plan_capability` on the coordinator, as of v0.3:

- `budget_billing` — the billing download includes a non-zero Budget Billing Amount
- `none` — the download succeeded and every budget amount is zero
- `unknown` — the download failed or could not be parsed

Budget variance sensors stay unavailable unless capability is `budget_billing` and price-plan rows were stored. v0.3 does not call `/BudgetBillingPlan` or `/EppHistorySpreadsheet`.

## Multi-account stub

Account selection remains `"1"`. Coordinator storage keys already namespace by selection for a future discovery UI. Device / entity identity already includes `account{N}` — see [multi-account.md](multi-account.md).
