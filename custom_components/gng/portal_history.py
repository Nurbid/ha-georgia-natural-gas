"""Build billing and budget history from the gng.com My Bill downloads."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from .const import PLAN_CAPABILITY_BUDGET_BILLING, PLAN_CAPABILITY_NONE
from .models import BillingRecord
from .price_plan import PricePlanPeriod, detailed_component_cost

_DATE_IN_TEXT = re.compile(r"\d{1,2}/\d{1,2}/\d{2}")


@dataclass(frozen=True)
class _BillRow:
    bill_date: date
    days: int
    therms: Decimal
    gas_charges: Decimal
    other_charges: Decimal
    discounts: Decimal
    taxes: Decimal
    balance_forward: Decimal
    budget_amount: Decimal
    amount_due: Decimal


def parse_portal_date(raw: str) -> date:
    """Parse a portal date, including Excel `=\"MM/DD/YY\"` text."""

    match = _DATE_IN_TEXT.search(raw or "")
    if match is None:
        raise ValueError(f"GNG date is invalid: {raw!r}.")
    return datetime.strptime(match.group(0), "%m/%d/%y").date()


def parse_period_range(raw: str) -> tuple[date, date]:
    """Parse the My Bill 'Billing Period' value `MM/DD/YY – MM/DD/YY`."""

    found = _DATE_IN_TEXT.findall(raw or "")
    if len(found) != 2:
        raise ValueError("GNG billing period range is missing.")
    start = datetime.strptime(found[0], "%m/%d/%y").date()
    end = datetime.strptime(found[1], "%m/%d/%y").date()
    if end <= start:
        raise ValueError("GNG billing period range is out of order.")
    return start, end


def parse_portal_money(raw: str) -> Decimal:
    """Parse a portal currency cell, including `$` and parentheses."""

    text = (raw or "").strip().replace("$", "").replace(",", "")
    if not text:
        raise ValueError("GNG currency value is empty.")
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1].strip()
    if text.startswith("-"):
        negative = True
        text = text[1:].strip()
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"GNG currency value is invalid: {raw!r}.") from None
    if not value.is_finite():
        raise ValueError(f"GNG currency value is invalid: {raw!r}.")
    return -value if negative else value


def canonical_account_number(
    portal_account: str,
    existing: list[BillingRecord],
) -> str:
    """Keep a stored account number when the portal shows only part of it."""

    matches: list[str] = []
    for record in existing:
        number = record.account_number
        if number == portal_account or portal_account in number:
            if number not in matches:
                matches.append(number)
    if len(matches) == 1:
        return matches[0]
    return portal_account


def _rows(csv_text: str) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    if reader.fieldnames is None:
        raise ValueError("GNG export is missing its header row.")
    return list(reader)


def _require(row: dict[str, str], field: str, row_number: int) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"GNG export row {row_number} has an empty {field} value."
        )
    return value.strip()


def _parse_billing_rows(csv_text: str) -> list[_BillRow]:
    rows: list[_BillRow] = []
    for row_number, row in enumerate(_rows(csv_text), start=2):
        rows.append(
            _BillRow(
                bill_date=parse_portal_date(_require(row, "Bill Date", row_number)),
                days=int(_require(row, "Days in Service Period", row_number)),
                therms=parse_portal_money(
                    _require(row, "Gas Used (Therms)", row_number)
                ),
                gas_charges=parse_portal_money(
                    _require(row, "Gas Service Charges", row_number)
                ),
                other_charges=parse_portal_money(
                    _require(row, "Other Charges", row_number)
                ),
                discounts=parse_portal_money(
                    _require(row, "Discounts + Rewards", row_number)
                ),
                taxes=parse_portal_money(_require(row, "Taxes", row_number)),
                balance_forward=parse_portal_money(
                    _require(row, "Balance Brought Forward", row_number)
                ),
                budget_amount=parse_portal_money(
                    _require(row, "Budget Billing Amount", row_number)
                ),
                amount_due=parse_portal_money(_require(row, "Total", row_number)),
            )
        )
    if not rows:
        raise ValueError("GNG returned no billing records.")
    return rows


def _parse_temperatures(csv_text: str) -> dict[date, Decimal]:
    temperatures: dict[date, Decimal] = {}
    for row_number, row in enumerate(_rows(csv_text), start=2):
        bill_date = parse_portal_date(_require(row, "Bill Date", row_number))
        field = next(
            (
                name
                for name in row
                if isinstance(name, str) and name.startswith("Average Temperature")
            ),
            None,
        )
        if field is None:
            raise ValueError("GNG usage export is missing average temperature.")
        temperatures[bill_date] = parse_portal_money(_require(row, field, row_number))
    return temperatures


def _parse_payments(csv_text: str) -> list[tuple[date, Decimal]]:
    payments: list[tuple[date, Decimal]] = []
    for row_number, row in enumerate(_rows(csv_text), start=2):
        payments.append(
            (
                parse_portal_date(_require(row, "Payment Date", row_number)),
                parse_portal_money(_require(row, "Amount", row_number)),
            )
        )
    return payments


def _payment_sums(
    bills: list[_BillRow],
    payments: list[tuple[date, Decimal]],
) -> dict[date, Decimal]:
    """Assign each payment to the latest bill dated on or before that payment."""

    sums = {bill.bill_date: Decimal(0) for bill in bills}
    for paid_on, amount in payments:
        target = bills[0]
        for bill in bills:
            if bill.bill_date <= paid_on:
                target = bill
        sums[target.bill_date] += amount
    return sums


def _service_periods(
    bills: list[_BillRow],
    period_start: date,
    period_end: date,
) -> dict[date, tuple[date, date]]:
    latest = bills[-1]
    if (period_end - period_start).days != latest.days:
        raise ValueError(
            "GNG billing period dates do not match service days."
        )
    periods: dict[date, tuple[date, date]] = {}
    cursor_end = period_end
    for bill in reversed(bills):
        start = cursor_end - timedelta(days=bill.days)
        periods[bill.bill_date] = (start, cursor_end)
        cursor_end = start
    return periods


def _price_plan(
    records: list[BillingRecord],
    *,
    opening_variance: Decimal,
) -> tuple[list[PricePlanPeriod], str]:
    if not any(record.budget_billing_amount != 0 for record in records):
        return [], PLAN_CAPABILITY_NONE

    running = opening_variance
    periods: list[PricePlanPeriod] = []
    for record in records:
        actual = detailed_component_cost(record)
        monthly = actual - record.budget_billing_amount
        running += monthly
        periods.append(
            PricePlanPeriod(
                bill_date=record.bill_date,
                installment_amount=record.budget_billing_amount,
                actual_bill_charges=actual,
                monthly_variance=monthly,
                accumulated_variance=running,
            )
        )
    return periods, PLAN_CAPABILITY_BUDGET_BILLING


def assemble_portal_history(
    *,
    billing_csv: str,
    usage_csv: str,
    payment_csv: str,
    customer_name: str,
    address: str,
    account_number: str,
    period_start: date,
    period_end: date,
    opening_variance: Decimal = Decimal(0),
) -> tuple[list[BillingRecord], list[PricePlanPeriod], str]:
    """Turn the three My Bill downloads into billing and budget records.

    The portal gives each bill a statement date and a day count. The current
    bill's service range is the Billing Period on My Bill. Older ranges walk
    backward by each row's day count, which matches the old portal's
    from/to dates when those dates were contiguous.
    """

    bills = sorted(_parse_billing_rows(billing_csv), key=lambda row: row.bill_date)
    temperatures = _parse_temperatures(usage_csv)
    payments = _payment_sums(bills, _parse_payments(payment_csv))
    periods = _service_periods(bills, period_start, period_end)

    records: list[BillingRecord] = []
    for bill in bills:
        start, end = periods[bill.bill_date]
        records.append(
            BillingRecord(
                customer_name=customer_name,
                address=address,
                account_number=account_number,
                bill_date=bill.bill_date,
                bill_from_date=start,
                bill_to_date=end,
                days_of_service=bill.days,
                meter_reading=None,
                gas_used_therms=bill.therms,
                heating_degree_days=None,
                average_temperature=temperatures.get(bill.bill_date),
                sum_of_payments=payments[bill.bill_date],
                balance_forward=bill.balance_forward,
                gas_charges_excl_taxes=bill.gas_charges,
                other_charges=bill.other_charges,
                promotional_discounts=bill.discounts,
                taxes=bill.taxes,
                budget_billing_amount=bill.budget_amount,
                guaranteed_billing_amount=Decimal(0),
                amount_due=bill.amount_due,
            )
        )

    price_plan, capability = _price_plan(
        records,
        opening_variance=opening_variance,
    )
    return records, price_plan, capability
