"""Diagnostics: what to send when something is not being reported.

Aimed at the question people actually ask, which is almost never "is the
upload working" but "why is my sensor missing". So this leads with the
resolved rooms, the tracked entities, and the entities that were skipped and
why - rather than a dump of the config entry.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .collector import Collector
from .const import CONF_TOKEN, SUBENTRY_TYPE_ROOM

# The installation token is the only credential here, and it is enough on its
# own to write into this user's data. Everything else in the entry is either
# an opaque id or a room name.
TO_REDACT = {CONF_TOKEN}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    collector: Collector | None = getattr(entry, "runtime_data", None)

    # Entity ids are kept, not redacted. They are what makes this file useful
    # - "sensor.bedroom_co2 was skipped" is the answer someone is looking for -
    # and they are already visible throughout Home Assistant's own UI and
    # logs. The privacy rule this project does follow is narrower and lives on
    # the server: entity ids never reach the time-series database, which holds
    # a random per-entity id instead.
    data: dict[str, Any] = {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
            "subentries": [
                {
                    "type": subentry.subentry_type,
                    "title": subentry.title,
                    "data": dict(subentry.data),
                }
                for subentry in entry.subentries.values()
                if subentry.subentry_type == SUBENTRY_TYPE_ROOM
            ],
        }
    }

    if collector is None:
        data["collector"] = "not running"
        return data

    rooms: dict[str, list[dict[str, str]]] = {
        room_key: [] for room_key in collector.rooms
    }
    for tracked in collector.tracked.values():
        rooms.setdefault(tracked.room_key, []).append(
            {
                "entity_id": tracked.entity_id,
                "device_class": tracked.device_class,
                "unit": tracked.unit,
            }
        )

    data["collector"] = {
        "flush_interval": collector.flush_interval,
        "rooms": {
            room_key: {"name": name, "entities": rooms.get(room_key, [])}
            for room_key, name in collector.rooms.items()
        },
        # Named, because "three were skipped" is not actionable and
        # "sensor.bedroom_mystery was skipped" is.
        "skipped_entities": sorted(collector.skipped),
        "buffered": collector.buffered,
        "sent": collector.sent,
        # A reading that was never numeric: the sensor was unavailable, or it
        # reports something that is not a number.
        "dropped_non_numeric": collector.dropped_non_numeric,
        # Readings lost because the buffer filled while the backend was
        # unreachable. Non-zero means a long outage, not a bug.
        "dropped_overflow": collector.dropped_overflow,
        "last_error": collector.last_error,
    }
    return data
