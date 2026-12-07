"""Working out which entities belong to which room.

Two sources, which can be combined: Home Assistant areas mapped to room types
in the config flow, and custom rooms defined as config subentries.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)

from .const import (
    CONF_AREAS,
    CONF_ROOM_LINKS,
    DEFAULT_ROOM_TYPE,
    ROOM_TYPES,
    SUBENTRY_TYPE_ROOM,
    SUPPORTED_DEVICE_CLASSES,
    UNIT_TO_DEVICE_CLASS,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class TrackedEntity:
    """One sensor we forward, and the room it reports for."""

    entity_id: str
    room_key: str
    room_type: str
    device_class: str
    unit: str


@dataclass
class Resolution:
    """The outcome of one pass over the registries."""

    entities: dict[str, TrackedEntity] = field(default_factory=dict)
    rooms: dict[str, str] = field(default_factory=dict)  # room_key -> name
    room_types: dict[str, str] = field(default_factory=dict)
    # Entities that matched a room but could not be classified, so the config
    # flow can show a count and the log can name them once.
    skipped: list[str] = field(default_factory=list)

    # room_key -> the KOTA room id this area was linked to in the config
    # flow. A key that is absent is left for the backend to create a room
    # for, which is what happens for every area by default.
    room_links: dict[str, int] = field(default_factory=dict)

    # room_key -> its Home Assistant area. Custom rooms have none.
    area_ids: dict[str, str] = field(default_factory=dict)

    def room_payload(self) -> list[dict[str, Any]]:
        """What POST /ha/rooms expects.

        `room_id` is sent as None for an unlinked area rather than omitted,
        so the field is always present and the backend never has to guess
        whether an older integration simply does not know about it.
        """
        return [
            {
                "room_key": key,
                "name": self.rooms[key],
                "room_type": self.room_types.get(key, DEFAULT_ROOM_TYPE),
                "room_id": self.room_links.get(key),
            }
            for key in sorted(self.rooms)
        ]


def classify(state_device_class: str | None, unit: str | None) -> str | None:
    """The device class to report, or None if the entity cannot be classified.

    A sensor with a supported device_class is taken at its word. One without
    is rescued only through the short unit table - see UNIT_TO_DEVICE_CLASS for
    why that table is deliberately incomplete.
    """
    if state_device_class and state_device_class in SUPPORTED_DEVICE_CLASSES:
        return state_device_class
    if state_device_class:
        # It told us what it is and it is not something we score.
        return None
    if unit and unit in UNIT_TO_DEVICE_CLASS:
        return UNIT_TO_DEVICE_CLASS[unit]
    return None


def slugify_room(value: str) -> str:
    """A stable room_key from a name.

    The key is what the backend tags readings with and what joins a room's
    history together, so it follows the name rather than an internal id: a
    user who renames "Bedroom" to "Main bedroom" is naming the same room.
    """
    out = []
    for char in value.strip().lower():
        if char.isalnum():
            out.append(char)
        elif out and out[-1] != "_":
            out.append("_")
    key = "".join(out).strip("_")
    return (key or "room")[:64]


def resolve(hass: HomeAssistant, entry: ConfigEntry) -> Resolution:
    """Build the entity-to-room map from the registries and the config entry."""
    resolution = Resolution()
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    area_registry = ar.async_get(hass)

    # Custom rooms first so they win on conflict: an entity named explicitly
    # in a subentry must not also be reported under its area's room, or the
    # same reading lands twice under two room keys.
    claimed: set[str] = set()
    for subentry in entry.subentries.values():
        if subentry.subentry_type != SUBENTRY_TYPE_ROOM:
            continue
        name = subentry.data.get("name") or subentry.title or "Room"
        room_key = slugify_room(name)
        room_type = subentry.data.get("room_type", DEFAULT_ROOM_TYPE)
        if room_type not in ROOM_TYPES:
            room_type = DEFAULT_ROOM_TYPE
        resolution.rooms[room_key] = name
        resolution.room_types[room_key] = room_type
        for entity_id in subentry.data.get("entities", []):
            # Same loop guard as _consider, because a custom room names its
            # entities explicitly and nothing stops a user picking one of
            # ours from the entity picker.
            named = entity_registry.async_get(entity_id)
            if named is not None and named.config_entry_id == entry.entry_id:
                _LOGGER.debug(
                    "Ignoring %s in a custom room: it is one of our own "
                    "entities, and uploading it would feed the room's data "
                    "back on itself",
                    entity_id,
                )
                continue
            tracked = _build(hass, entity_registry, entity_id, room_key, room_type)
            if tracked is None:
                resolution.skipped.append(entity_id)
                continue
            resolution.entities[entity_id] = tracked
            claimed.add(entity_id)

    # Areas: one room per area the user mapped to a room type.
    area_map: dict[str, str] = entry.data.get(CONF_AREAS, {})
    room_links: dict[str, int] = entry.data.get(CONF_ROOM_LINKS, {})
    for area_id, room_type in area_map.items():
        area = area_registry.async_get_area(area_id)
        if area is None:
            # The area was deleted since it was mapped. Nothing to report for
            # it, and saying so once is more useful than a silent gap.
            _LOGGER.debug("Mapped area %s no longer exists", area_id)
            continue
        room_key = slugify_room(area.name)
        resolution.rooms.setdefault(room_key, area.name)
        resolution.room_types.setdefault(room_key, room_type)
        resolution.area_ids.setdefault(room_key, area_id)
        # The KOTA room the user linked this area to, if any. Keyed by
        # room_key rather than area_id because that is what the payload
        # names, and two areas slugifying to one key legitimately share a
        # room - the first mapping wins, matching rooms/room_types above.
        linked_room_id = room_links.get(area_id)
        if linked_room_id is not None:
            resolution.room_links.setdefault(room_key, linked_room_id)

        for entity in er.async_entries_for_area(entity_registry, area_id):
            _consider(
                hass,
                resolution,
                claimed,
                entity,
                room_key,
                room_type,
                entity_registry,
                entry.entry_id,
            )
        # Entities that inherit the area from their device rather than
        # carrying it themselves.
        for device in dr.async_entries_for_area(device_registry, area_id):
            for entity in er.async_entries_for_device(entity_registry, device.id):
                if entity.area_id is not None:
                    # The entity overrides its device's area; handled above,
                    # and it may well belong to a different room.
                    continue
                _consider(
                    hass,
                    resolution,
                    claimed,
                    entity,
                    room_key,
                    room_type,
                    entity_registry,
                    entry.entry_id,
                )

    return resolution


def _consider(
    hass: HomeAssistant,
    resolution: Resolution,
    claimed: set[str],
    entity: er.RegistryEntry,
    room_key: str,
    room_type: str,
    entity_registry: er.EntityRegistry,
    entry_id: str,
) -> None:
    if entity.entity_id in claimed or entity.entity_id in resolution.entities:
        return
    if entity.domain != "sensor" or entity.disabled:
        return
    # Never report an entity this integration created itself. Those carry
    # Sensor Box readings surfaced back into Home Assistant, so uploading
    # them would feed a room's own data back in and double it.
    #
    # Filtered on config_entry_id rather than a name or unique_id convention:
    # a user can rename an entity or its entity_id, and a convention that can
    # be edited away is not a loop guard.
    if entity.config_entry_id == entry_id:
        return
    tracked = _build(hass, entity_registry, entity.entity_id, room_key, room_type)
    if tracked is None:
        # Only sensors are reported as skipped: a light or a switch in the
        # room is not a missing reading, it is simply not a sensor.
        resolution.skipped.append(entity.entity_id)
        return
    resolution.entities[entity.entity_id] = tracked


def _build(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    entity_id: str,
    room_key: str,
    room_type: str,
) -> TrackedEntity | None:
    """A TrackedEntity, or None if this entity cannot be classified."""
    state = hass.states.get(entity_id)
    registry_entry = entity_registry.async_get(entity_id)

    device_class = None
    unit = None
    if state is not None:
        device_class = state.attributes.get("device_class")
        unit = state.attributes.get("unit_of_measurement")
    if registry_entry is not None:
        # The registry carries the user's own overrides, which beat whatever
        # the integration reported.
        device_class = (
            registry_entry.device_class
            or registry_entry.original_device_class
            or device_class
        )
        unit = registry_entry.unit_of_measurement or unit

    resolved = classify(device_class, unit)
    if resolved is None:
        return None
    return TrackedEntity(
        entity_id=entity_id,
        room_key=room_key,
        room_type=room_type,
        device_class=resolved,
        unit=unit or "",
    )
