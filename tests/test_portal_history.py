"""Tests for building billing history from the new My Bill downloads."""

from datetime import date
from decimal import Decimal

import pytest

from custom_components.gng.api import validate_billing_records
from custom_components.gng.const import (
    PLAN_CAPABILITY_BUDGET_BILLING,
    PLAN_CAPABILITY_NONE,
)
from custom_components.gng.models import BillingRecord
from custom_components.gng.portal_history import (
    assemble_portal_history,
    canonical_account_number,
)


BILLING_CSV = "\n".join(
    (
        '"Bill Date","Days in Service Period","Gas Used (Therms)",'
        '"Gas Service Charges","Other Charges","Discounts + Rewards",Taxes,'
        '"Balance Brought Forward","Budget Billing Amount",Total',
        '"=""11/03/26""",32,15.54,$78.25,($1.00),$0.00,$6.96,$0.00,$155.58,$155.58',
        '"=""12/04/26""",29,43.39,$149.29,$0.00,$0.00,$13.29,$0.00,$155.58,$155.58',
    )
)

USAGE_CSV = "\n".join(
    (
        '"Bill Date","Days in Service Period","Average Temperature (°F)",'
        '"Gas Used (Therms)"',
        '"=""12/04/26""",29,59,43.39',
        '"=""11/03/26""",32,67,15.54',
    )
)

PAYMENT_CSV = "\n".join(
    (
        '"Payment Date","Payment Method",Amount',
        '"=""11/24/26""","Bank Draft",$40.00',
        '"=""10/26/26""","Bank Draft",$10.00',
    )
)


def _records() -> list[BillingRecord]:
    records, _price_plan, _capability = assemble_portal_history(
        billing_csv=BILLING_CSV,
        usage_csv=USAGE_CSV,
        payment_csv=PAYMENT_CSV,
        customer_name="Sample Customer",
        address="1 Example Road",
        account_number="1234567-8901234",
        period_start=date(2026, 10, 26),
        period_end=date(2026, 11, 24),
    )
    return records


def test_chains_service_periods_from_the_current_bill() -> None:
    """Day counts walk backward from the My Bill period range."""

    earlier, latest = _records()

    assert latest.bill_date == date(2026, 12, 4)
    assert latest.bill_from_date == date(2026, 10, 26)
    assert latest.bill_to_date == date(2026, 11, 24)
    assert latest.days_of_service == 29
    assert earlier.bill_date == date(2026, 11, 3)
    assert earlier.bill_to_date == date(2026, 10, 26)
    assert earlier.bill_from_date == date(2026, 9, 24)
    assert earlier.days_of_service == 32
    assert validate_billing_records([earlier, latest]) == []


def test_maps_download_columns_and_joins_temperature() -> None:
    """Charges, total due, and usage temperature land on the billing record."""

    earlier, latest = _records()

    assert latest.gas_used_therms == Decimal("43.39")
    assert latest.gas_charges_excl_taxes == Decimal("149.29")
    assert latest.other_charges == Decimal("0.00")
    assert latest.promotional_discounts == Decimal("0.00")
    assert latest.taxes == Decimal("13.29")
    assert latest.balance_forward == Decimal("0.00")
    assert latest.budget_billing_amount == Decimal("155.58")
    assert latest.amount_due == Decimal("155.58")
    assert latest.guaranteed_billing_amount == Decimal("0")
    assert latest.average_temperature == Decimal("59")
    assert earlier.other_charges == Decimal("-1.00")
    assert earlier.average_temperature == Decimal("67")
    assert latest.meter_reading is None
    assert latest.heating_degree_days is None
    assert latest.customer_name == "Sample Customer"
    assert latest.address == "1 Example Road"
    assert latest.account_number == "1234567-8901234"


def test_attributes_payments_to_the_bill_already_issued() -> None:
    """A payment belongs to the latest bill dated on or before that payment."""

    earlier, latest = _records()

    assert earlier.sum_of_payments == Decimal("50.00")
    assert latest.sum_of_payments == Decimal("0")


def test_builds_budget_variance_from_charge_columns() -> None:
    """Installment, actual charges, and a running variance replace EppHistory."""

    records, price_plan, capability = assemble_portal_history(
        billing_csv=BILLING_CSV,
        usage_csv=USAGE_CSV,
        payment_csv=PAYMENT_CSV,
        customer_name="Sample Customer",
        address="1 Example Road",
        account_number="1234567-8901234",
        period_start=date(2026, 10, 26),
        period_end=date(2026, 11, 24),
    )

    assert capability == PLAN_CAPABILITY_BUDGET_BILLING
    assert [record.bill_date for record in price_plan] == [
        record.bill_date for record in records
    ]
    first, second = price_plan
    assert first.installment_amount == Decimal("155.58")
    assert first.actual_bill_charges == Decimal("84.21")
    assert first.monthly_variance == Decimal("84.21") - Decimal("155.58")
    assert second.actual_bill_charges == Decimal("162.58")
    assert second.accumulated_variance == (
        first.monthly_variance + second.monthly_variance
    )


def test_skips_price_plan_when_budget_amount_is_zero() -> None:
    """A zero budget column is not a budget-billing plan."""

    billing = BILLING_CSV.replace("$155.58", "$0.00")
    _records, price_plan, capability = assemble_portal_history(
        billing_csv=billing,
        usage_csv=USAGE_CSV,
        payment_csv=PAYMENT_CSV,
        customer_name="Sample Customer",
        address="1 Example Road",
        account_number="1234567-8901234",
        period_start=date(2026, 10, 26),
        period_end=date(2026, 11, 24),
    )

    assert price_plan == []
    assert capability == PLAN_CAPABILITY_NONE


def test_rejects_a_period_that_does_not_match_the_latest_bill() -> None:
    """The displayed range has to match the newest row day count."""

    with pytest.raises(ValueError, match="service days"):
        assemble_portal_history(
            billing_csv=BILLING_CSV,
            usage_csv=USAGE_CSV,
            payment_csv=PAYMENT_CSV,
            customer_name="Sample Customer",
            address="1 Example Road",
            account_number="1234567-8901234",
            period_start=date(2026, 10, 1),
            period_end=date(2026, 11, 24),
        )


def test_keeps_a_stored_account_number_that_contains_the_portal_number() -> None:
    """Upgrades keep the longer account number already used for statistics."""

    stored = _records()[0]
    stored = BillingRecord(
        **{
            **stored.__dict__,
            "account_number": "0001234567-8901234",
        }
    )

    assert (
        canonical_account_number("1234567-8901234", [stored])
        == "0001234567-8901234"
    )
    assert (
        canonical_account_number("1234567-8901234", [])
        == "1234567-8901234"
    )
