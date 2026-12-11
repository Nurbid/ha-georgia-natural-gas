# GNG portal v3 protocol (2026-12-10)

The customer portal moved from `https://myaccount.gng.com` to `https://gng.com`.
v0.2 talks to the old RequestBroker (`/Login`, `/api/WebApi/RequestBroker`,
`/DownloadDataFile`, `/EppHistorySpreadsheet`). Those routes are gone.
v0.3 has to speak Livewire on `gng.com`.

`custom_components/gng/portal.py` speaks this protocol. The coordinator
and config flow use it. A headless login from this machine downloaded all
three CSVs (`scripts/probe_portal.py`).

## Session

- Logged-out `GET /my-account/my-bill` returns 302 to `/my-gng`.
- Login page: `GET /my-gng`. Optional `?redirect=my-bill` returns to My Bill after login.
- First response sets `XSRF-TOKEN`, httponly `GNG_SHARED`, and Imperva cookies
  (`visid_incap_*`, `nlbi_*`, `incap_ses_*`). A client must keep the cookie jar.
- CSRF value for Livewire is the `csrf-token` meta tag. Livewire posts it as `_token`.
- Update endpoint, from `window.livewireScriptConfig.uri`: `POST /livewire/update`.
- Request headers: `Content-Type: application/json` and `X-Livewire` (empty value).
- Body shape:

```json
{
  "_token": "<csrf>",
  "components": [
    {
      "snapshot": "<server wire:snapshot JSON string, unchanged>",
      "updates": {},
      "calls": [{ "path": "", "method": "<method>", "params": [] }]
    }
  ]
}
```

The snapshot includes a checksum. Start from the HTML the server rendered.
Do not invent one.

## Password login

Page component: `csi::auth.login-container`.

Default tab is name and SSN (`tab` = `address`). Do not use it.
The Password tab is Alpine `$wire.tab = 'username'`, which shows child
`csi::auth.csi-login-form` (slot `csi-password-login`).

That child form:

- `wire:submit.prevent="login"`
- `wire:model.blur="username"` on `#username`
- `wire:model.blur="password"` on `#password`
- method `login` with no parameters

The header also mounts a second `csi::auth.csi-login-form` (`#mygng_login_desktop`).
Same method. The page form is the one to drive.

Name-and-SSN and business EIN forms are separate components
(`csi::auth.home-login-form`, `csi::auth.business-login-form`). Out of scope.

## My Bill

Authenticated page: `GET /my-account/my-bill`.
Component: `csi::livewire.pages.my-bill.index`.

Tabs are `setActiveTab` with one string argument: `billing`, `payments`, `usage`.
Livewire writes the query as `?activeTab=`. Menu links also use `?tab=`.
The value this component sets is `activeTab`.

The first response already contains every history row (12 on the account used
to capture this). `perPage` only paginates the table. It does not limit the
download. The old portal's ~24 month Detailed export is not what this page returns.

Download calls take no arguments and do not depend on `perPage`:

| Button | Method | File | Content-Type |
|---|---|---|---|
| Download billing history | `downloadBillingHistory` | `billing-history.csv` | `text/csv` |
| Download payment history | `downloadPaymentHistory` | `payment-history.csv` | `text/csv` |
| Download usage history | `downloadUsageHistory` | `usage-history.csv` | `text/csv` |

The JSON response carries the file on `components[].effects.download`:

- `name`
- `content` (base64)
- `contentType` (`text/csv`)

The usage header's degree sign is UTF-8. Decode the base64 as UTF-8, not Latin-1.

Bill images are `GET /my-account/my-bill/view/{YYYYMMDD}` and return
`application/pdf`. They are not the structured source.

## CSV columns

Billing:

`Bill Date`, `Days in Service Period`, `Gas Used (Therms)`,
`Gas Service Charges`, `Other Charges`, `Discounts + Rewards`, `Taxes`,
`Balance Brought Forward`, `Budget Billing Amount`, `Total`

Usage:

`Bill Date`, `Days in Service Period`, `Average Temperature (°F)`,
`Gas Used (Therms)`

Payments:

`Payment Date`, `Payment Method`, `Amount`

Dates in the files look like `="12/04/26"` (Excel text), not ISO dates.

## Fields on the Livewire rows that the CSVs omit

Billing row: `bill_date`, `bill_image_date`, `days_in_service`, `gas_used`,
`gas_service_charges`, `other_charges`, `discounts_rewards`, `taxes`,
`balance_brought_forward`, `budget_billing_amount`, `total`,
`guaranteed_bill_amount`, `is_guaranteed_bill_plan`, `plan_code`.

Payment row: `payment_date`, `payment_method`, `payment_method_key`, `amount`.

Usage row: `bill_date`, `days_in_service`, `average_temperature`, `gas_used`,
`usage_value`.

The page component also has the signed-in account display strings
(`accountNumberLine`, `addressLine`). Those are not columns in the CSVs.

## v0.3 mapping

The coordinator uses `portal.py` and `portal_history.py`.

- Account name, address, and the displayed account number come from the My
  Bill snapshot. If stored history already uses a longer account number that
  contains that display number, the stored number is kept so Energy statistic
  IDs do not change.
- The current service range is the summary row labeled Billing Period. Older
  bills step backward by `Days in Service Period`. On the account used to
  check this, those dates matched the old portal's from/to dates for every
  overlapping bill.
- Average temperature is joined from `usage-history.csv` by bill date.
- A payment is added to the latest bill whose statement date is on or before
  the payment date.
- Actual service cost is gas + other + discounts + taxes. Budget installment
  is `Budget Billing Amount`. Variance is actual minus installment. A stored
  variance total from before the downloaded window is carried forward.
- Meter reading and heating degree days are left empty. The CCF meter
  statistic stops at the last stored reading.

## What v0.2 required and this portal does not provide

The Detailed export columns are gone: customer name, address, and account
number on each row; bill from date; bill to date; meter reading; heating
degree days; guaranteed billing as its own export column.

Price Plan / `EppHistorySpreadsheet` is gone. Budget installment is
`Budget Billing Amount`. Charge parts are the gas, other, discounts, and tax
columns. Variance columns are not in the download.

Each history row has a statement date and a day count. The My Bill page shows
a single current billing-period range, and that range is not a field on the
history rows. Statement date plus day count does not identify the period
start and end. Daily Energy estimates cannot be placed until that is solved.

## Confirmed from a headless session

- `GET /my-gng` through Imperva, then `login` on the password form, then
  `GET /my-account/my-bill`.
- `downloadBillingHistory`, `downloadPaymentHistory`, and
  `downloadUsageHistory` each returned 12 data rows. The payment and usage
  calls were made after login without a separate `setActiveTab`.

## Not verified yet

- Whether `?tab=` and `?activeTab=` both select a tab on a fresh GET.
