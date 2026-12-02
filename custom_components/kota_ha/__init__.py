"""The KOTA integration: send room sensor readings to the KOTA backend."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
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

# Sensor Box readings surfaced back into Home Assistant. Entities created by
# this platform are excluded from room resolution by config_entry_id, so a
# room's own data can never be uploaded back to the backend - see rooms.py.
PLATFORMS: list[Platform] = [Platform.SENSOR]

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
    # Before anything can act: the hysteresis and daily-cap state is
    # persisted, and restoring it after the first flush could let an action
    # run that the previous run had already held back.
    await collector.actions.async_load()
    await collector.async_start()

    # Fetch the Sensor Box readings once before the platform loads, so its
    # entities exist from the first moment rather than appearing an interval
    # later. After this the ingest response keeps them fresh - there is no
    # polling loop, which would collide with the rate limit.
    await collector.async_fetch_room_readings()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KotaConfigEntry) -> bool:
    """Stop collecting, flushing whatever is buffered first."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    collector: Collector | None = getattr(entry, "runtime_data", None)
    if collector is not None:
        await collector.async_stop()
    return unloaded


async def _async_reload_entry(hass: HomeAssistant, entry: KotaConfigEntry) -> None:
    """Re-read the configuration after the options or a subentry changed."""
    await hass.config_entries.async_reload(entry.entry_id)
