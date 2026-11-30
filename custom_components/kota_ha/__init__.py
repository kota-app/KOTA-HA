"""The KOTA integration: send room sensor readings to the KOTA backend."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .api import KotaApiClient
from .collector import Collector
from .const import (
    CONF_BASE_URL,
    CONF_FLUSH_INTERVAL,
    CONF_TOKEN,
    DEFAULT_BASE_URL,
    DEFAULT_FLUSH_INTERVAL,
    DOMAIN,
    MIN_FLUSH_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

type KotaConfigEntry = ConfigEntry[Collector]


async def async_setup_entry(hass: HomeAssistant, entry: KotaConfigEntry) -> bool:
    """Start collecting for one paired installation."""
    client = KotaApiClient(
        hass,
        entry.data.get(CONF_BASE_URL, DEFAULT_BASE_URL),
        entry.data[CONF_TOKEN],
    )

    # Clamped rather than trusted: an entry edited by hand must not be able to
    # set a flush interval that breaches the backend's rate limit.
    flush_interval = max(
        MIN_FLUSH_INTERVAL,
        int(entry.options.get(CONF_FLUSH_INTERVAL, DEFAULT_FLUSH_INTERVAL)),
    )

    collector = Collector(hass, entry, client, flush_interval)
    entry.runtime_data = collector
    await collector.async_start()

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KotaConfigEntry) -> bool:
    """Stop collecting, flushing whatever is buffered first."""
    collector: Collector | None = getattr(entry, "runtime_data", None)
    if collector is not None:
        await collector.async_stop()
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: KotaConfigEntry) -> None:
    """Re-read the configuration after the options or a subentry changed."""
    await hass.config_entries.async_reload(entry.entry_id)
