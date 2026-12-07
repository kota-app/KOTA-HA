"""Sensor Box readings, surfaced as Home Assistant entities.

One entity per (room, parameter) the backend reports. Deliberately only the
Sensor Box side: handing Home Assistant its own temperature back under a
second name would be noise, so a room with no box in it gets no entities at
all.

No DataUpdateCoordinator and no polling. The readings arrive in the response
to `POST /ha/ingest`, so the flush is the transport both ways - a coordinator
polling `GET /ha/readings` on a timer would collide with the backend's rate
limit, which the 30-second flush already spends half of. Entities subscribe
to the collector instead and are told when fresh values land.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
    CONCENTRATION_PARTS_PER_MILLION,
    LIGHT_LUX,
    PERCENTAGE,
    UnitOfPressure,
    UnitOfSoundPressure,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import KotaConfigEntry
from .collector import Collector
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ParameterSpec:
    """How one backend parameter becomes a Home Assistant sensor."""

    key: str
    name: str
    device_class: SensorDeviceClass | None = None
    unit: str | None = None
    # Colour temperature in kelvin and the two flicker figures have no
    # SensorDeviceClass, so they are published with a name and unit only.
    precision: int = 1


# Only the parameters a Sensor Box actually reports. Anything the backend adds
# later is ignored rather than guessed at, which keeps an older integration
# forward-compatible.
PARAMETERS: tuple[ParameterSpec, ...] = (
    ParameterSpec(
        "temperature",
        "Temperature",
        SensorDeviceClass.TEMPERATURE,
        UnitOfTemperature.CELSIUS,
    ),
    ParameterSpec("humidity", "Humidity", SensorDeviceClass.HUMIDITY, PERCENTAGE),
    # Published as hPa, and it arrives as hPa. A V2 Sensor Box stores
    # pressure in Pascals - InfluxDB keeps the BME688's raw reading so the
    # series has no unit discontinuity - but the backend's SensorboxV2Service
    # converts on read, so every consumer gets the unit
    # CurrentEnvironmentalData has always documented. Converting again here
    # would divide a second time and report ~10 hPa.
    ParameterSpec(
        "pressure", "Pressure", SensorDeviceClass.PRESSURE, UnitOfPressure.HPA
    ),
    ParameterSpec(
        "co2",
        "CO2",
        SensorDeviceClass.CO2,
        CONCENTRATION_PARTS_PER_MILLION,
    ),
    # The Sensirion relative VOC index, where 100 is the room's own recent
    # baseline. Not a concentration, so deliberately unitless and with no
    # device class - presenting it as ppb would invite comparison against
    # absolute thresholds that do not apply.
    ParameterSpec("voc_index", "VOC index", None, None, precision=0),
    ParameterSpec(
        "pm1",
        "PM1",
        SensorDeviceClass.PM1,
        CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
    ),
    ParameterSpec(
        "pm2_5",
        "PM2.5",
        SensorDeviceClass.PM25,
        CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
    ),
    ParameterSpec(
        "pm4",
        "PM4",
        None,
        CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
    ),
    ParameterSpec(
        "pm10",
        "PM10",
        SensorDeviceClass.PM10,
        CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
    ),
    ParameterSpec(
        "noise",
        "Noise",
        SensorDeviceClass.SOUND_PRESSURE,
        UnitOfSoundPressure.WEIGHTED_DECIBEL_A,
    ),
    ParameterSpec("cct", "Colour temperature", None, "K", precision=0),
    ParameterSpec(
        "light_lux", "Illuminance", SensorDeviceClass.ILLUMINANCE, LIGHT_LUX
    ),
    ParameterSpec("flicker_frequency", "Flicker frequency", None, "Hz", precision=0),
    ParameterSpec("flicker_magnitude", "Flicker magnitude", None, PERCENTAGE),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KotaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create entities for the rooms that have a Sensor Box in them.

    Rooms arrive over time - the first fetch happens at startup, and a box
    assigned to a room later shows up in a later flush - so this keeps
    listening and adds entities for rooms it has not seen before rather than
    creating everything once.
    """
    collector: Collector = entry.runtime_data
    # Keyed by (room, parameter), not by room. Keying by room alone meant a
    # room that later began reporting something new - a box swapped for one
    # that also measures sound - never got that entity until a reload.
    known: set[tuple[str, str]] = set()

    @callback
    def _sync_entities() -> None:
        new: list[KotaRoomSensor] = []
        for room_key, readings in collector.room_readings.items():
            for spec in PARAMETERS:
                if (room_key, spec.key) in known:
                    continue
                # Only create an entity for a parameter this room actually
                # reports. A box that does not measure sound should not leave
                # a permanently unavailable noise sensor behind.
                if readings.get(spec.key) is None:
                    continue
                known.add((room_key, spec.key))
                new.append(KotaRoomSensor(collector, entry, room_key, spec))
        if new:
            _LOGGER.debug("Adding %d KOTA room sensors", len(new))
            async_add_entities(new)

    _sync_entities()
    entry.async_on_unload(collector.async_add_readings_listener(_sync_entities))


class KotaRoomSensor(SensorEntity):
    """One parameter of one room, as measured by the Sensor Box in it."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        collector: Collector,
        entry: KotaConfigEntry,
        room_key: str,
        spec: ParameterSpec,
    ) -> None:
        self._collector = collector
        self._room_key = room_key
        self._spec = spec
        self._attr_name = spec.name
        self._attr_device_class = spec.device_class
        self._attr_native_unit_of_measurement = spec.unit
        self._attr_suggested_display_precision = spec.precision
        # Installation-scoped, so two Home Assistant instances paired to the
        # same account do not collide, and stable across renames because it
        # uses the room key rather than the display name.
        self._attr_unique_id = f"{entry.entry_id}_{room_key}_{spec.key}"
        # One device per room, so the entities group the way a user expects.
        # suggested_area is set at *creation* only. Section 4.4 forbids
        # relying on suggested_area when reading an entity's area - this is
        # the other direction, placing a new entity, which is what it is for.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{room_key}")},
            name=collector.rooms.get(room_key, room_key),
            manufacturer="KOTA",
            model="Sensor Box",
            suggested_area=collector.rooms.get(room_key),
        )

    @property
    def available(self) -> bool:
        """Unavailable once the backend stops reporting this room.

        That happens when the box is taken out of the room or goes offline,
        and showing the last value indefinitely would be worse than saying
        nothing - the user would act on a reading that is no longer true.
        """
        readings = self._collector.room_readings.get(self._room_key)
        return readings is not None and readings.get(self._spec.key) is not None

    @property
    def native_value(self) -> float | None:
        readings = self._collector.room_readings.get(self._room_key)
        if readings is None:
            return None
        value = readings.get(self._spec.key)
        if not isinstance(value, (int, float)):
            return None
        # `is True`-style guard rather than a plain multiply: a bool is an
        # int in Python, so a backend sending `true` would otherwise publish
        # 1 as a reading rather than nothing.
        if isinstance(value, bool):
            return None
        return value

    async def async_added_to_hass(self) -> None:
        """Refresh when the collector receives new readings.

        Pushed rather than polled: see the module docstring on why there is
        no coordinator here.
        """
        self.async_on_remove(
            self._collector.async_add_readings_listener(
                self.async_write_ha_state
            )
        )
