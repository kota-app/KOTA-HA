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
from typing import Any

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
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfPressure,
    UnitOfSoundPressure,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from . import KotaConfigEntry
from .actions import Report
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
    async_add_entities([KotaLastActionSensor(collector, entry)])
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


REPORT_ATTRIBUTES = (
    "outcome",
    "action",
    "room_id",
    "room_name",
    "area_id",
    "values",
    "target",
    "runs_today",
    "recommendation_id",
)
# Home Assistant refuses longer states.
MAX_STATE_LENGTH = 255


class KotaLastActionSensor(SensorEntity, RestoreEntity):
    """What KOTA last did, or would have done if something were set up.

    A text sensor, so the logbook lists every change by itself. The details
    are attributes, for automations.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "last_action"
    _attr_icon = "mdi:home-automation"

    def __init__(self, collector: Collector, entry: KotaConfigEntry) -> None:
        self._actions = collector.actions
        self._texts: dict[str, str] = {}
        self._attr_unique_id = f"{entry.entry_id}_last_action"
        # Otherwise the id follows the server's language, and the automation
        # in the README would only work in English.
        self.entity_id = "sensor.kota_last_action"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="KOTA",
            manufacturer="KOTA",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        for category in ("common", "selector"):
            self._texts |= await async_get_translations(
                self.hass, self.hass.config.language, category, {DOMAIN}
            )
        if (last := await self.async_get_last_state()) is not None:
            if last.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                self._attr_native_value = last.state
                self._attr_extra_state_attributes = {
                    key: last.attributes[key]
                    for key in REPORT_ATTRIBUTES
                    if key in last.attributes
                }
        self.async_on_remove(self._actions.async_add_report_listener(self._on_report))

    @callback
    def _on_report(self, report: Report) -> None:
        text = self._describe(report)[:MAX_STATE_LENGTH]
        if text == self._attr_native_value:
            # An unchanged state would not reach the logbook.
            time = dt_util.now().strftime("%H:%M:%S")
            text = f"{text[: MAX_STATE_LENGTH - 11]} · {time}"
        self._attr_native_value = text
        self._attr_extra_state_attributes = {
            key: report[key] for key in REPORT_ATTRIBUTES
        }
        self.async_write_ha_state()

    def _describe(self, report: Report) -> str:
        """Kids' room · Increase ventilation · CO₂ 1430 ppm · ran Fan on (2 today)"""
        action = report["action"]
        target = report["target"]
        state = self.hass.states.get(target) if target else None
        outcome = self._text(f"outcome_{report['outcome']}").format(
            target=state.name if state else target, count=report["runs_today"]
        )
        return " · ".join(
            [
                report["room_name"] or self._text("no_room"),
                self._text(action, "selector.action.options"),
                *self._readings(report["values"]),
                outcome,
            ]
        )

    def _readings(self, values: dict[str, Any]) -> list[str]:
        """The readings behind it that have a name here."""
        readings = []
        for variable, value in values.items():
            template = self._texts.get(f"component.{DOMAIN}.common.reading_{variable}")
            if template is None or not isinstance(value, (int, float)):
                continue
            number = f"{value:.{1 if variable == 'temperature' else 0}f}"
            if self.hass.config.language == "pl":
                number = number.replace(".", ",")
            readings.append(template.format(value=number))
        return readings

    def _text(self, key: str, section: str = "common") -> str:
        return self._texts.get(f"component.{DOMAIN}.{section}.{key}", key)
