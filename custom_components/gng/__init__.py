
"""GNG integration."""

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .coordinator import GeorgiaNaturalGasCoordinator

PLATFORMS = [Platform.SENSOR]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    """Set up GNG from a config entry."""

    coordinator = GeorgiaNaturalGasCoordinator(
        hass,
        entry,
        async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar()),
    )

    await coordinator.async_config_entry_first_refresh()
    coordinator.async_start_daily_estimate_tick()

    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(
        entry,
        PLATFORMS,
    )
    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    """Unload GNG."""

    coordinator = entry.runtime_data
    coordinator.async_stop_daily_estimate_tick()

    await hass.config_entries.async_unload_platforms_or_raise(
        entry,
        PLATFORMS,
    )
    return True
