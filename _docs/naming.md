# Naming conventions

| Layer | Value |
| --- | --- |
| Integration title (HACS / Add Integration / `manifest.name`) | `Georgia Natural Gas (GNG) - Unofficial` |
| Domain / package | `gng` (`custom_components/gng/`) |
| Device name | `GNG Account{N}` → `sensor.gng_account{N}_*` |
| Entity object_id | `gng_account{N}_{key}` → `sensor.gng_account{N}_*` |
| Device / short display prefix | `GNG` (`SHORT_NAME`) |
| Full utility name (docs / consts) | `Georgia Natural Gas` (`LONG_NAME`) |
| Device manufacturer | `Community` (not the utility’s legal name) |

Names identify the compatible customer portal. This project is unofficial and unaffiliated.

See [multi-account.md](multi-account.md) for per-account device / unique_id rules.

## Budget variance sensors and “Unavailable”

These entities are calculated from the billing download on a budget-billing account. They are not loaded from a separate Price Plan export:

- Actual Bill Charges
- Budget Billing Installment
- Monthly Budget Variance
- Accumulated Budget Variance

They stay **Unavailable** when `plan_capability` is not `budget_billing` or no price-plan rows were stored (non-budget account, or the download has not completed). They are not leftovers from an older version.
