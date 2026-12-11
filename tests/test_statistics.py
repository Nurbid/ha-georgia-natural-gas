"""Tests for GNG historical Home Assistant statistics."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from zoneinfo import ZoneInfo

from custom_components.gng.models import parse_billing_csv
from custom_components.gng.statistics import (
    build_daily_consumption_statistics,
    build_external_daily_consumption_statistics,
    build_external_daily_cost_statistics,
    build_external_statistics,
)


HEADER = (
    "Customer Name,Address,Account Number,Bill Date,Bill From Date,"
    "Bill To Date,Days Of Service,Meter Reading,Gas Used (Therms),"
    "Heating Degree Days,Average Temperature,Sum Of Payments,"
    "Balance Forward,Gas Charges (Excl. Taxes),Other Charges,"
    "Promotional Discounts,Taxes,Budget Billing Amount,"
    "Guaranteed Billing Amount,Amount Due"
)

ROW = (
    "Sample Customer,1 Example Road,0000000000000000,2026/11/03,"
    "2026/09/24,2026/10/26,32,8561,15.540,48.0,68.0,155.58,"
    "0.00,78.25,0.00,0.00,6.96,155.58,0.00,155.58"
)

TZ = ZoneInfo("America/New_York")


def _record():
    """Return a parsed sample billing record."""
    return parse_billing_csv("\n".join((HEADER, ROW)))[0]


def _series(records):
    return build_external_statistics(
        records,
        entry_id="test-entry-id",
        timezone=TZ,
    )


def test_meter_statistics_stop_when_the_reading_is_missing() -> None:
    """The new portal has no meter reading, so the CCF series stops there."""

    current = replace(_record(), meter_reading=None)
    series = [
        item
        for item in _series([current])
        if item[0]["statistic_id"].startswith("gng:gas_consumption_")
    ]

    assert series == []


def test_builds_energy_dashboard_gas_statistics() -> None:
    """Cumulative meter readings become CCF statistics with correct dates."""
    current = _record()
    previous = replace(
        current,
        bill_date=date(2026, 10, 3),
        bill_from_date=date(2026, 8, 25),
        bill_to_date=date(2026, 9, 24),
        meter_reading=8546,
    )

    metadata, stats = _series([previous, current])[0]

    assert metadata["statistic_id"].startswith(
        "gng:gas_consumption_"
    )
    assert metadata["name"] == (
        "GNG • Monthly consumption • 1 Example Road"
    )
    assert metadata["unit_of_measurement"] == "CCF"
    assert metadata["unit_class"] == "volume"
    assert metadata["has_sum"] is True
    assert len(stats) == 2
    assert stats[0]["state"] == 8546.0
    assert stats[0]["sum"] == 0.0
    assert stats[1]["state"] == 8561.0
    assert stats[1]["sum"] == 15.0
    # The supplied bill data reports 15.540 therms for this 15 CCF interval.
    assert current.gas_used_therms / Decimal(str(stats[1]["sum"])) == Decimal("1.036")
    assert stats[1]["start"].hour == 23
    assert stats[1]["start"].tzinfo is not None


def test_imports_therms_and_gas_charges_as_separate_series() -> None:
    """Therms and charges remain independently graphable billing metrics."""
    first = _record()
    second = replace(
        first,
        bill_date=date(2026, 12, 3),
        bill_from_date=date(2026, 10, 26),
        bill_to_date=date(2026, 11, 26),
        meter_reading=8577,
        gas_used_therms=Decimal("20.000"),
        gas_charges_excl_taxes=Decimal("80.00"),
    )

    series = _series([first, second])
    therms_metadata, therms = series[1]
    charges_metadata, charges = series[2]

    assert therms_metadata["name"] == (
        "GNG • Therm usage • 1 Example Road"
    )
    assert therms_metadata["unit_of_measurement"] == "thm"
    assert therms_metadata["unit_class"] is None
    assert therms[1]["sum"] == 35.54
    assert charges_metadata["name"] == (
        "GNG • Gas charges • 1 Example Road"
    )
    assert charges_metadata["unit_of_measurement"] == "USD"
    assert charges_metadata["unit_class"] is None
    assert charges[1]["sum"] == 158.25


def test_meter_reset_does_not_decrease_cumulative_usage() -> None:
    """A large meter-read drop is treated as a meter replacement/reset."""
    first = _record()
    second = replace(
        first,
        bill_date=date(2026, 12, 3),
        bill_from_date=date(2026, 10, 26),
        bill_to_date=date(2026, 11, 26),
        meter_reading=12,
    )

    _, stats = _series([first, second])[0]

    assert stats[0]["sum"] == 0
    assert stats[1]["sum"] == 12


def test_account_numbers_are_not_exposed_in_statistic_ids() -> None:
    """Statistic IDs are stable without embedding customer account numbers."""
    record = _record()

    metadata, _ = _series([record])[0]

    assert record.account_number not in metadata["statistic_id"]
    assert metadata["source"] == "gng"


def test_statistic_ids_are_lowercase_for_ulid_entry_ids() -> None:
    """HA rejects external statistic_ids with uppercase (ULID entry ids)."""
    record = _record()

    metadata, _ = build_external_daily_consumption_statistics(
        [record],
        entry_id="01M7HPS6D3JJDVADQATFQJ4VEY",
        timezone=TZ,
        as_of_date=date(2026, 10, 27),
    )[0]

    statistic_id = metadata["statistic_id"]
    assert statistic_id == statistic_id.lower()
    assert statistic_id.startswith("gng:estimated_daily_consumption_")
    assert "01M7" not in statistic_id
    assert "01m7" in statistic_id


def test_daily_statistics_preserve_billed_therms() -> None:
    """Daily estimates sum exactly to the reported billing-period therms."""
    record = _record()

    statistics = build_daily_consumption_statistics(
        [record],
        timezone=TZ,
        as_of_date=date(2026, 10, 27),
    )

    assert len(statistics) == record.days_of_service == 32
    assert statistics[0]["start"].date() == date(2026, 9, 25)
    assert statistics[-1]["start"].date() == date(2026, 10, 26)
    assert statistics[-1]["sum"] == 15.54
    assert statistics[-1]["state"] == 15.54


def test_daily_statistics_project_after_latest_bill_through_yesterday() -> None:
    """The latest billing-period average estimates completed days after the bill."""
    first = _record()
    second = replace(
        first,
        bill_date=date(2026, 12, 3),
        bill_from_date=date(2026, 10, 26),
        bill_to_date=date(2026, 11, 26),
        days_of_service=31,
        meter_reading=8577,
        gas_used_therms=Decimal("20.000"),
    )

    statistics = build_daily_consumption_statistics(
        [first, second],
        timezone=TZ,
        as_of_date=date(2026, 11, 29),
    )

    assert len(statistics) == 32 + 31 + 2
    assert statistics[-1]["start"].date() == date(2026, 11, 28)
    assert statistics[-1]["sum"] == float(
        Decimal("15.540") + Decimal("20.000") + (Decimal("20.000") / 31 * 2)
    )


def test_daily_statistics_do_not_include_current_day() -> None:
    """The in-progress day is not prematurely counted as a full day."""
    record = _record()

    statistics = build_daily_consumption_statistics(
        [record],
        timezone=TZ,
        as_of_date=date(2026, 10, 27),
    )

    assert statistics[-1]["start"].date() == date(2026, 10, 26)


def test_daily_allocation_preserves_decimal_total_exactly() -> None:
    """The final day absorbs rounding residue instead of losing billed therms."""
    record = replace(
        _record(),
        bill_from_date=date(2026, 1, 1),
        bill_to_date=date(2026, 1, 4),
        days_of_service=3,
        gas_used_therms=Decimal("10.000"),
    )

    statistics = build_daily_consumption_statistics(
        [record],
        timezone=TZ,
        as_of_date=date(2026, 1, 5),
    )

    assert statistics[-1]["sum"] == 10.0


def test_daily_statistics_start_at_local_midnight() -> None:
    """Daily Energy rows use hour 0 so they align with recorder day buckets."""
    statistics = build_daily_consumption_statistics(
        [_record()],
        timezone=TZ,
        as_of_date=date(2026, 10, 27),
    )

    assert statistics[0]["start"].hour == 0
    assert statistics[0]["start"].minute == 0
    assert statistics[-1]["start"].hour == 0


def test_external_daily_consumption_uses_gng_source_not_recorder() -> None:
    """Energy daily therms are external stats so the recorder cannot dual-write."""
    record = _record()

    series = build_external_daily_consumption_statistics(
        [record],
        entry_id="test-entry-id",
        timezone=TZ,
        as_of_date=date(2026, 10, 27),
    )

    assert len(series) == 1
    metadata, stats = series[0]
    assert metadata["source"] == "gng"
    assert metadata["statistic_id"].startswith(
        "gng:estimated_daily_consumption_"
    )
    assert metadata["unit_of_measurement"] == "thm"
    assert metadata["unit_class"] == "energy"
    assert metadata["has_sum"] is True
    assert "Estimated daily consumption" in metadata["name"]
    assert stats[-1]["sum"] == 15.54
    assert stats[-1]["start"].hour == 0


def test_external_daily_cost_uses_gng_source_not_recorder() -> None:
    """Energy daily cost is external so entity state_class cannot reset sum."""
    record = _record()
    costs = {record.bill_date: Decimal("85.21")}

    series = build_external_daily_cost_statistics(
        [record],
        costs,
        entry_id="test-entry-id",
        timezone=TZ,
        as_of_date=date(2026, 10, 27),
    )

    assert len(series) == 1
    metadata, stats = series[0]
    assert metadata["source"] == "gng"
    assert metadata["statistic_id"].startswith(
        "gng:estimated_daily_service_cost_"
    )
    assert metadata["unit_of_measurement"] == "USD"
    assert metadata["unit_class"] is None
    assert round(stats[-1]["sum"], 2) == 85.21
