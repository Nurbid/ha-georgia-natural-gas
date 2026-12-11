"""Data coordinator for GNG."""

import logging
from datetime import date, timedelta
from decimal import Decimal

import aiohttp
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api import (
    GNGAuthenticationError,
    GNGError,
    validate_billing_records,
)
from .const import (
    CONF_ACCOUNT_NUMBER,
    CONF_ACCOUNT_SELECTION,
    CONF_SERVICE_ADDRESS,
    CONF_UPDATE_INTERVAL_DAYS,
    DEFAULT_ACCOUNT_SELECTION,
    DEFAULT_UPDATE_INTERVAL_DAYS,
    DOMAIN,
    MAX_UPDATE_INTERVAL_DAYS,
    MIN_UPDATE_INTERVAL_DAYS,
    PLAN_CAPABILITY_BUDGET_BILLING,
    PLAN_CAPABILITY_NONE,
    PLAN_CAPABILITY_UNKNOWN,
    SHORT_NAME,
    STORAGE_VERSION,
)
from .identity import account_display_name
from .models import (
    deserialize_billing_record,
    merge_billing_records,
    serialize_billing_record,
)
from .portal import PortalClient
from .portal_history import (
    assemble_portal_history,
    canonical_account_number,
)
from .price_plan import (
    build_cost_by_bill_date,
    deserialize_price_plan_period,
    merge_price_plan_periods,
    serialize_price_plan_period,
)
from .statistics import (
    build_external_daily_consumption_statistics,
    build_external_daily_cost_statistics,
    build_external_service_cost_statistics,
    build_external_statistics,
)
from .storage import migrate_storage_data

_LOGGER = logging.getLogger(__name__)


def update_interval_from_options(options) -> timedelta:
    """Resolve the configured update interval with sane bounds."""

    raw = options.get(
        CONF_UPDATE_INTERVAL_DAYS,
        DEFAULT_UPDATE_INTERVAL_DAYS,
    )
    try:
        days = int(raw)
    except (TypeError, ValueError):
        days = DEFAULT_UPDATE_INTERVAL_DAYS

    days = max(
        MIN_UPDATE_INTERVAL_DAYS,
        min(MAX_UPDATE_INTERVAL_DAYS, days),
    )
    return timedelta(days=days)


class GNGStore(Store):
    """Home Assistant store with GNG schema migrations."""

    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,
        old_data: dict | None,
    ) -> dict:
        """Migrate stored data when STORAGE_VERSION increases."""

        return migrate_storage_data(old_major_version, old_data)


class GeorgiaNaturalGasCoordinator(DataUpdateCoordinator):
    """Manage GNG billing data and historical storage."""

    def __init__(self, hass, entry, session):
        """Initialize the coordinator."""

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=update_interval_from_options(entry.options),
            # The daily estimate advances even when GNG's billing records do not change.
            always_update=True,
        )

        self.hass = hass
        self.config_entry = entry
        self.entry_id = entry.entry_id
        self.client = PortalClient(
            session,
            entry.data["username"],
            entry.data["password"],
        )
        self.account_selection = entry.options.get(
            CONF_ACCOUNT_SELECTION,
            DEFAULT_ACCOUNT_SELECTION,
        )
        self.account_number = entry.data.get(CONF_ACCOUNT_NUMBER, "")
        self.service_address = entry.data.get(CONF_SERVICE_ADDRESS, "")
        self.account_display_name = (
            account_display_name(self.account_number, self.service_address)
            if self.account_number
            else SHORT_NAME
        )

        # Keep the original storage key for the verified default selection so
        # existing users retain their billing history without a schema migration.
        storage_key = f"{DOMAIN}_{entry.entry_id}"
        if self.account_selection != DEFAULT_ACCOUNT_SELECTION:
            storage_key = f"{storage_key}_{self.account_selection}"

        self.store = GNGStore(
            hass,
            STORAGE_VERSION,
            storage_key,
        )

        self.records = []
        self.price_plan_records = []
        self.plan_capability = PLAN_CAPABILITY_UNKNOWN
        self._unsub_daily_estimate_tick = None

    def cost_amounts_by_bill_date(self) -> dict[date, Decimal]:
        """Return reconciled actual service costs keyed by bill date."""

        return {
            bill_date: amount
            for bill_date, (amount, _source) in build_cost_by_bill_date(
                self.records,
                self.price_plan_records,
            ).items()
        }

    def cost_sources_by_bill_date(self) -> dict[date, str]:
        """Return cost-source labels keyed by bill date."""

        return {
            bill_date: source
            for bill_date, (_amount, source) in build_cost_by_bill_date(
                self.records,
                self.price_plan_records,
            ).items()
        }

    def publish_daily_energy_statistics(self) -> None:
        """Publish estimated daily Energy series as external statistics only.

        Entity ``sensor.*`` statistic IDs must not be written here. Sensors with
        ``state_class`` would also be compiled by the recorder, and that
        dual-writer pattern resets ``sum`` (large negative Energy spikes).
        """

        if not self.records:
            return

        timezone = dt_util.get_default_time_zone()
        as_of_date = dt_util.now().date()
        try:
            for metadata, statistics in build_external_daily_consumption_statistics(
                self.records,
                entry_id=self.entry_id,
                timezone=timezone,
                as_of_date=as_of_date,
            ):
                async_add_external_statistics(self.hass, metadata, statistics)
            for metadata, statistics in build_external_daily_cost_statistics(
                self.records,
                self.cost_amounts_by_bill_date(),
                entry_id=self.entry_id,
                timezone=timezone,
                as_of_date=as_of_date,
            ):
                async_add_external_statistics(self.hass, metadata, statistics)
        except (HomeAssistantError, ValueError):
            _LOGGER.exception(
                "Unable to publish estimated daily GNG Energy statistics."
            )

    def async_start_daily_estimate_tick(self) -> None:
        """Advance daily Energy estimates at local midnight without polling GNG."""

        if self._unsub_daily_estimate_tick is not None:
            return

        self._unsub_daily_estimate_tick = async_track_time_change(
            self.hass,
            self._async_daily_estimate_tick,
            hour=0,
            minute=5,
            second=0,
        )

    def async_stop_daily_estimate_tick(self) -> None:
        """Cancel the local midnight estimate tick."""

        if self._unsub_daily_estimate_tick is None:
            return
        self._unsub_daily_estimate_tick()
        self._unsub_daily_estimate_tick = None

    async def _async_daily_estimate_tick(self, _now=None) -> None:
        """Re-publish estimates through yesterday and refresh sensor states."""

        if not self.records:
            return

        self.publish_daily_energy_statistics()
        # Notify sensors without hitting the GNG portal.
        self.async_set_updated_data(self.records)

    def _update_account_identity(self, records) -> None:
        """Persist the customer-facing account identity and update the entry title."""

        if not records:
            return

        latest = max(records, key=lambda record: record.bill_date)
        self.account_number = latest.account_number
        self.service_address = latest.address
        self.account_display_name = account_display_name(
            self.account_number,
            self.service_address,
        )

        updated_data = {
            **self.config_entry.data,
            CONF_ACCOUNT_NUMBER: self.account_number,
            CONF_SERVICE_ADDRESS: self.service_address,
        }

        if (
            self.config_entry.title != self.account_display_name
            or self.config_entry.data != updated_data
        ):
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                title=self.account_display_name,
                data=updated_data,
            )

    async def _async_setup(self) -> None:
        """Load previously stored billing and Price Plan history."""

        try:
            stored = await self.store.async_load()
        except (HomeAssistantError, OSError) as err:
            raise ConfigEntryNotReady(
                "Unable to read stored GNG billing history."
            ) from err

        if stored is None:
            self.records = []
            self.price_plan_records = []
            self.plan_capability = PLAN_CAPABILITY_UNKNOWN
            return

        try:
            if not isinstance(stored, dict):
                raise TypeError("Stored data is not a dictionary.")

            records = stored.get("records")

            if not isinstance(records, list):
                raise TypeError("Stored records are not a list.")

            self.records = [
                deserialize_billing_record(record)
                for record in records
            ]

            price_plan = stored.get("price_plan_records", [])
            if price_plan is None:
                price_plan = []
            if not isinstance(price_plan, list):
                raise TypeError("Stored Price Plan records are not a list.")

            self.price_plan_records = [
                deserialize_price_plan_period(record)
                for record in price_plan
            ]

            capability = stored.get("plan_capability", PLAN_CAPABILITY_UNKNOWN)
            if capability not in (
                PLAN_CAPABILITY_BUDGET_BILLING,
                PLAN_CAPABILITY_NONE,
                PLAN_CAPABILITY_UNKNOWN,
            ):
                capability = PLAN_CAPABILITY_UNKNOWN
            self.plan_capability = capability

        except (KeyError, TypeError, ValueError, ArithmeticError) as err:
            _LOGGER.warning(
                "Stored GNG billing history is invalid; it will be rebuilt "
                "from the customer portal: %s",
                err,
            )
            self.records = []
            self.price_plan_records = []
            self.plan_capability = PLAN_CAPABILITY_UNKNOWN
            return

        self._update_account_identity(self.records)

        _LOGGER.info(
            "Restored %s billing and %s Price Plan GNG records "
            "for the selected account.",
            len(self.records),
            len(self.price_plan_records),
        )

    async def _fetch_portal_history(self):
        """Download My Bill history and build billing plus budget records."""

        await self.client.login()
        context = self.client.bill_context()
        billing_csv = await self.client.download_billing_history()
        usage_csv = await self.client.download_usage_history()
        payment_csv = await self.client.download_payment_history()
        account_number = canonical_account_number(
            context.account_number,
            self.records,
        )
        incoming, price_plan, capability = assemble_portal_history(
            billing_csv=billing_csv,
            usage_csv=usage_csv,
            payment_csv=payment_csv,
            customer_name=context.customer_name,
            address=context.address,
            account_number=account_number,
            period_start=context.period_start,
            period_end=context.period_end,
        )
        if incoming and self.price_plan_records:
            first_bill_date = incoming[0].bill_date
            prior = [
                record
                for record in self.price_plan_records
                if record.bill_date < first_bill_date
            ]
            if prior:
                opening = max(
                    prior,
                    key=lambda record: record.bill_date,
                ).accumulated_variance
                price_plan = [
                    record.__class__(
                        bill_date=record.bill_date,
                        installment_amount=record.installment_amount,
                        actual_bill_charges=record.actual_bill_charges,
                        monthly_variance=record.monthly_variance,
                        accumulated_variance=(
                            record.accumulated_variance + opening
                        ),
                    )
                    for record in price_plan
                ]
        return incoming, price_plan, capability

    async def _async_update_data(self):
        """Fetch and persist the selected GNG account's billing history."""

        # Keep interval in sync with options without requiring a full reload path.
        self.update_interval = update_interval_from_options(
            self.config_entry.options
        )

        try:
            incoming, price_plan_incoming, plan_capability = (
                await self._fetch_portal_history()
            )
        except GNGAuthenticationError as err:
            raise ConfigEntryAuthFailed(
                "GNG authentication failed. Reauthentication is required."
            ) from err

        except GNGError as err:
            raise UpdateFailed(
                f"Unable to retrieve GNG billing data: {err}"
            ) from err

        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(
                f"Unable to communicate with GNG: {type(err).__name__}."
            ) from err

        except (KeyError, TypeError, ValueError, ArithmeticError) as err:
            raise UpdateFailed(
                f"Unable to parse GNG billing data: {err}"
            ) from err

        issues = validate_billing_records(incoming)
        if issues:
            raise UpdateFailed(
                "GNG billing data failed validation: "
                + "; ".join(issues[:5])
            )

        merged = merge_billing_records(
            self.records,
            incoming,
        )
        merged_price_plan = merge_price_plan_periods(
            self.price_plan_records,
            price_plan_incoming,
        )

        try:
            await self.store.async_save(
                {
                    "records": [
                        serialize_billing_record(record)
                        for record in merged
                    ],
                    "price_plan_records": [
                        serialize_price_plan_period(record)
                        for record in merged_price_plan
                    ],
                    "plan_capability": plan_capability,
                }
            )
        except (HomeAssistantError, OSError, TypeError, ValueError) as err:
            raise UpdateFailed(
                f"Unable to save GNG billing history: {type(err).__name__}."
            ) from err

        self.records = merged
        self.price_plan_records = merged_price_plan
        self.plan_capability = plan_capability
        self._update_account_identity(merged)

        self.publish_daily_energy_statistics()

        # Re-importing the complete series is intentional: Home Assistant
        # upserts statistics by timestamp, so this backfills new records and
        # corrects previously imported values without creating duplicates.
        try:
            for metadata, statistics in build_external_statistics(
                merged,
                entry_id=self.entry_id,
                timezone=dt_util.get_default_time_zone(),
            ):
                async_add_external_statistics(
                    self.hass,
                    metadata,
                    statistics,
                )
            for metadata, statistics in build_external_service_cost_statistics(
                merged,
                self.cost_amounts_by_bill_date(),
                entry_id=self.entry_id,
                timezone=dt_util.get_default_time_zone(),
            ):
                async_add_external_statistics(
                    self.hass,
                    metadata,
                    statistics,
                )
        except HomeAssistantError:
            _LOGGER.exception(
                "Unable to import GNG historical statistics into Home Assistant."
            )

        _LOGGER.info(
            "Updated GNG history for the selected account: "
            "%s billing records (%s received), %s Price Plan records, "
            "plan_capability=%s.",
            len(merged),
            len(incoming),
            len(merged_price_plan),
            plan_capability,
        )

        return merged
