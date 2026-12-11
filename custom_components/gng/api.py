"""GNG errors and billing-history checks."""


class GNGError(Exception):
    """Base exception for GNG API errors."""


class GNGAuthenticationError(GNGError):
    """Authentication failed or session expired."""


class GNGConnectionError(GNGError):
    """Communication failure with the GNG portal."""


def validate_billing_records(records):
    """Validate billing history for duplicates and period continuity."""

    issues = []
    seen_periods = set()
    ordered = sorted(
        records,
        key=lambda record: (
            record.account_number,
            record.bill_date,
        ),
    )

    previous_by_account = {}

    for record in ordered:
        account = record.account_number

        period_key = (
            account,
            record.bill_from_date,
            record.bill_to_date,
        )

        if period_key in seen_periods:
            issues.append(
                f"Duplicate billing period: "
                f"{record.bill_from_date} through {record.bill_to_date}"
            )
        else:
            seen_periods.add(period_key)

        expected_days = (
            record.bill_to_date - record.bill_from_date
        ).days

        if record.days_of_service != expected_days:
            issues.append(
                f"{record.bill_date}: reported {record.days_of_service} "
                f"service days, expected {expected_days}"
            )

        previous_end = previous_by_account.get(account)

        if previous_end is not None:
            if record.bill_from_date > previous_end:
                issues.append(
                    f"Gap in billing periods: "
                    f"{previous_end} to {record.bill_from_date}"
                )
            elif record.bill_from_date < previous_end:
                issues.append(
                    f"Overlapping billing periods: "
                    f"previous ends {previous_end}, "
                    f"next starts {record.bill_from_date}"
                )

        previous_by_account[account] = record.bill_to_date

    return issues
