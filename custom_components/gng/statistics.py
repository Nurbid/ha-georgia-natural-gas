"""Historical statistics for Home Assistant's Energy dashboard."""

from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import date, datetime, time, tzinfo
from decimal import Decimal
from hashlib import sha256

from .const import DOMAIN, SHORT_NAME
from .models import BillingRecord


def _statistic_id(metric: str, entry_id: str, account_number: str) -> str:
    """Build a stable statistic ID without exposing the account number.

    Home Assistant requires external statistic_ids to be lowercase. Config
    entry IDs are ULIDs with uppercase letters, so normalize here.
    """
    account_hash = sha256(account_number.encode()).hexdigest()[:8]
    entry_slug = entry_id.replace("-", "_").lower()
    return f"{DOMAIN}:{metric}_{entry_slug}_{account_hash}"


def _billing_timestamp(value: date, timezone: tzinfo) -> datetime:
    """Place billing-period totals at the end of the reported service date."""
    return datetime.combine(value, time(hour=23), tzinfo=timezone)


def _day_start_timestamp(value: date, timezone: tzinfo) -> datetime:
    """Place daily Energy estimates at local midnight for the service day."""
    return datetime.combine(value, time(hour=0), tzinfo=timezone)


def build_external_statistics(
    records: Iterable[BillingRecord],
    *,
    entry_id: str,
    timezone: tzinfo,
) -> list[tuple[dict, list[dict]]]:
    """Build idempotent cumulative statistics from GNG billing records.

    GNG's export provides a cumulative meter reading and period therms, but
    not daily or hourly consumption. Meter readings are treated as CCF
    (hundreds of cubic feet), as described in GNG's bill explanation.
    """
    records_by_account: dict[str, list[BillingRecord]] = defaultdict(list)
    for record in records:
        records_by_account[record.account_number].append(record)

    result: list[tuple[dict, list[dict]]] = []

    for account_number, account_records in records_by_account.items():
        ordered = sorted(
            account_records,
            key=lambda record: (record.bill_to_date, record.bill_date),
        )

        # Prefer the latest bill if the portal returns duplicate end dates.
        records_by_end_date = {
            record.bill_to_date: record for record in ordered
        }
        ordered = [
            records_by_end_date[end_date]
            for end_date in sorted(records_by_end_date)
        ]

        address = ordered[-1].address
        suffix = (entry_id, account_number)
        result.extend(
            [
                (
                    _metadata(
                        "gas_consumption",
                        suffix,
                        f"{SHORT_NAME} • Monthly consumption • {address}",
                        "CCF",
                        "volume",
                    ),
                    _build_meter_statistics(ordered, timezone),
                ),
                (
                    _metadata(
                        "gas_usage_therms",
                        suffix,
                        f"{SHORT_NAME} • Therm usage • {address}",
                        "thm",
                        None,
                    ),
                    _build_increment_statistics(
                        ordered,
                        timezone,
                        lambda record: record.gas_used_therms,
                    ),
                ),
                (
                    _metadata(
                        "gas_charges_usd",
                        suffix,
                        f"{SHORT_NAME} • Gas charges • {address}",
                        "USD",
                        None,
                    ),
                    _build_increment_statistics(
                        ordered,
                        timezone,
                        lambda record: record.gas_charges_excl_taxes,
                    ),
                ),
            ]
        )

    return [
        (metadata, statistics)
        for metadata, statistics in result
        if statistics
    ]


def build_external_service_cost_statistics(
    records: Iterable[BillingRecord],
    cost_by_bill_date: dict[date, Decimal],
    *,
    entry_id: str,
    timezone: tzinfo,
) -> list[tuple[dict, list[dict]]]:
    """Build cumulative actual service-cost external statistics."""

    ordered = _ordered_account_records(records)
    if not ordered:
        return []

    address = ordered[-1].address
    account_number = ordered[-1].account_number
    statistics = _build_increment_statistics(
        ordered,
        timezone,
        lambda record: cost_by_bill_date.get(record.bill_date, Decimal(0)),
    )
    if not statistics:
        return []

    return [
        (
            _metadata(
                "gas_service_cost_usd",
                (entry_id, account_number),
                f"{SHORT_NAME} • Actual service cost • {address}",
                "USD",
                None,
            ),
            statistics,
        )
    ]


def _metadata(
    metric: str,
    suffix: tuple[str, str],
    name: str,
    unit: str,
    unit_class: str | None,
) -> dict:
    """Return Home Assistant external-statistics metadata."""
    entry_id, account_number = suffix
    return {
        "statistic_id": _statistic_id(metric, entry_id, account_number),
        "source": DOMAIN,
        "name": name,
        "unit_of_measurement": unit,
        "unit_class": unit_class,
        "has_sum": True,
        "mean_type": 0,
    }


def _build_meter_statistics(
    records: list[BillingRecord],
    timezone: tzinfo,
) -> list[dict]:
    """Build cumulative CCF statistics from the meter's actual readings."""
    statistics: list[dict] = []
    previous_reading: Decimal | None = None
    cumulative_usage = Decimal(0)

    for record in records:
        if record.meter_reading is None:
            break
        reading = Decimal(record.meter_reading)

        if previous_reading is not None:
            difference = reading - previous_reading
            # A substantial decrease indicates a meter replacement/reset.
            if difference < 0 and reading < previous_reading * Decimal("0.9"):
                difference = reading
            cumulative_usage = max(Decimal(0), cumulative_usage + difference)

        statistics.append(
            {
                "start": _billing_timestamp(record.bill_to_date, timezone),
                "state": float(reading),
                "sum": float(cumulative_usage),
            }
        )
        previous_reading = reading

    return statistics


def _build_increment_statistics(
    records: list[BillingRecord],
    timezone: tzinfo,
    value_fn: Callable[[BillingRecord], Decimal],
) -> list[dict]:
    """Build cumulative statistics from billing-period amounts."""
    statistics: list[dict] = []
    cumulative = Decimal(0)

    for record in records:
        cumulative += value_fn(record)
        statistics.append(
            {
                "start": _billing_timestamp(record.bill_to_date, timezone),
                "state": float(cumulative),
                "sum": float(cumulative),
            }
        )

    return statistics


def _ordered_account_records(
    records: Iterable[BillingRecord],
) -> list[BillingRecord]:
    """Return one account's billing periods ordered by service end date."""

    records_by_account: dict[str, list[BillingRecord]] = defaultdict(list)
    for record in records:
        records_by_account[record.account_number].append(record)

    if not records_by_account:
        return []

    # A config entry represents one selected service account. Never combine
    # records from multiple accounts if the portal export changes behavior.
    account_records = max(
        records_by_account.values(),
        key=lambda items: max(record.bill_date for record in items),
    )
    ordered = sorted(
        account_records,
        key=lambda record: (record.bill_to_date, record.bill_date),
    )
    records_by_end_date = {record.bill_to_date: record for record in ordered}
    return [
        records_by_end_date[end_date]
        for end_date in sorted(records_by_end_date)
    ]


def _build_daily_amount_statistics(
    records: Iterable[BillingRecord],
    amount_fn: Callable[[BillingRecord], Decimal],
    *,
    timezone: tzinfo,
    as_of_date: date,
) -> list[dict]:
    """Distribute period amounts evenly across service days, then project.

    Each period total is split across its service days. After the latest bill
    period, the latest daily average is projected through yesterday. The
    current day is intentionally left incomplete.
    """

    ordered = _ordered_account_records(records)
    if not ordered:
        return []

    yesterday = date.fromordinal(as_of_date.toordinal() - 1)
    daily_amounts: dict[date, Decimal] = {}

    for record in ordered:
        period_days = (record.bill_to_date - record.bill_from_date).days
        if period_days <= 0 or period_days != record.days_of_service:
            raise ValueError(
                "GNG billing period dates do not match service days."
            )

        period_amount = amount_fn(record)
        daily_value = period_amount / Decimal(period_days)
        for day_number in range(1, period_days + 1):
            amount_date = date.fromordinal(
                record.bill_from_date.toordinal() + day_number
            )
            if amount_date > yesterday:
                continue
            if amount_date in daily_amounts:
                raise ValueError(
                    "GNG billing periods contain overlapping dates."
                )
            daily_amounts[amount_date] = (
                period_amount - daily_value * (period_days - 1)
                if day_number == period_days
                else daily_value
            )

    latest = ordered[-1]
    period_days = (latest.bill_to_date - latest.bill_from_date).days
    if period_days > 0:
        estimated_daily = amount_fn(latest) / Decimal(period_days)
        first_estimated_day = date.fromordinal(
            latest.bill_to_date.toordinal() + 1
        )
        for day_number in range(
            max(0, (yesterday - first_estimated_day).days + 1)
        ):
            amount_date = date.fromordinal(
                first_estimated_day.toordinal() + day_number
            )
            daily_amounts.setdefault(amount_date, estimated_daily)

    statistics: list[dict] = []
    cumulative = Decimal(0)

    for amount_date, daily_amount in sorted(daily_amounts.items()):
        cumulative += daily_amount
        statistics.append(
            {
                "start": _day_start_timestamp(amount_date, timezone),
                "state": float(cumulative),
                "sum": float(cumulative),
            }
        )

    return statistics


def build_daily_consumption_statistics(
    records: Iterable[BillingRecord],
    *,
    timezone: tzinfo,
    as_of_date: date,
) -> list[dict]:
    """Build estimated daily cumulative therm statistics from billing totals."""

    return _build_daily_amount_statistics(
        records,
        lambda record: record.gas_used_therms,
        timezone=timezone,
        as_of_date=as_of_date,
    )


def build_daily_cost_statistics(
    records: Iterable[BillingRecord],
    cost_by_bill_date: dict[date, Decimal],
    *,
    timezone: tzinfo,
    as_of_date: date,
) -> list[dict]:
    """Build estimated daily cumulative USD statistics from actual service costs."""

    def amount_fn(record: BillingRecord) -> Decimal:
        return cost_by_bill_date.get(record.bill_date, Decimal(0))

    return _build_daily_amount_statistics(
        records,
        amount_fn,
        timezone=timezone,
        as_of_date=as_of_date,
    )


def build_external_daily_consumption_statistics(
    records: Iterable[BillingRecord],
    *,
    entry_id: str,
    timezone: tzinfo,
    as_of_date: date,
) -> list[tuple[dict, list[dict]]]:
    """Build external daily therm statistics for the Energy dashboard.

    These use ``source=gng`` so Home Assistant's recorder is not a second
    writer on the same statistic ID (which resets ``sum`` and creates large
    negative Energy spikes).
    """

    ordered = _ordered_account_records(records)
    if not ordered:
        return []

    statistics = build_daily_consumption_statistics(
        ordered,
        timezone=timezone,
        as_of_date=as_of_date,
    )
    if not statistics:
        return []

    address = ordered[-1].address
    account_number = ordered[-1].account_number
    return [
        (
            _metadata(
                "estimated_daily_consumption",
                (entry_id, account_number),
                f"{SHORT_NAME} • Estimated daily consumption • {address}",
                "thm",
                "energy",
            ),
            statistics,
        )
    ]


def build_external_daily_cost_statistics(
    records: Iterable[BillingRecord],
    cost_by_bill_date: dict[date, Decimal],
    *,
    entry_id: str,
    timezone: tzinfo,
    as_of_date: date,
) -> list[tuple[dict, list[dict]]]:
    """Build external daily service-cost statistics for the Energy dashboard."""

    ordered = _ordered_account_records(records)
    if not ordered:
        return []

    statistics = build_daily_cost_statistics(
        ordered,
        cost_by_bill_date,
        timezone=timezone,
        as_of_date=as_of_date,
    )
    if not statistics:
        return []

    address = ordered[-1].address
    account_number = ordered[-1].account_number
    return [
        (
            _metadata(
                "estimated_daily_service_cost",
                (entry_id, account_number),
                f"{SHORT_NAME} • Estimated daily service cost • {address}",
                "USD",
                None,
            ),
            statistics,
        )
    ]
