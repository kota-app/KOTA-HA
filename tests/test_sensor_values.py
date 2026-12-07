"""Readings are published exactly as the backend sends them.

A V2 Sensor Box stores pressure in Pascals - InfluxDB keeps the BME688's raw
reading, so the series has no unit discontinuity partway through its history
- but the backend's SensorboxV2Service converts on read. Every consumer gets
hPa, which is what `CurrentEnvironmentalData.pressure` has always documented
and what this entity declares.

So this file pins the *absence* of a second conversion. An earlier version
scaled here instead, and leaving both in would have reported ~10 hPa. The
one transformation that does belong here is rejecting a bool, since a bool
is an int in Python and would otherwise publish as a reading.
"""

from __future__ import annotations

import pytest

from custom_components.kota_ha.sensor import PARAMETERS, ParameterSpec


def _spec(key: str) -> ParameterSpec:
    return next(spec for spec in PARAMETERS if spec.key == key)


class _FakeCollector:
    """Just enough of Collector for a sensor to read one room."""

    def __init__(self, readings: dict[str, object]) -> None:
        self.room_readings = {"bedroom": readings}
        self.rooms = {"bedroom": "Bedroom"}

    def async_add_readings_listener(self, _listener):  # pragma: no cover
        return lambda: None


def _value(key: str, raw: object) -> float | None:
    from types import SimpleNamespace

    from custom_components.kota_ha.sensor import KotaRoomSensor

    sensor = KotaRoomSensor(
        _FakeCollector({key: raw}),
        SimpleNamespace(entry_id="entry-1"),
        "bedroom",
        _spec(key),
    )
    return sensor.native_value


def test_pressure_is_published_exactly_as_received() -> None:
    """The backend already converted. 1020.82 hPa must arrive as 1020.82,
    not be divided a second time into ~10.
    """
    assert _value("pressure", 1020.8211) == pytest.approx(1020.8211)


@pytest.mark.parametrize("key", ["temperature", "co2", "humidity", "light_lux"])
def test_other_parameters_pass_through_unchanged(key: str) -> None:
    assert _value(key, 21.5) == 21.5


def test_a_missing_reading_is_none_rather_than_zero() -> None:
    """"No reading" must not become 0.0, which reads as a real measurement
    of zero.
    """
    assert _value("pressure", None) is None


def test_a_boolean_is_not_a_reading() -> None:
    """A bool is an int in Python, so `isinstance(value, (int, float))` lets
    one through and `True * 0.01` would publish 0.01 as a pressure.
    """
    assert _value("pressure", True) is None
    assert _value("co2", False) is None


def test_the_declared_unit_is_the_one_the_backend_sends() -> None:
    """If the backend ever stops converting, this is the declaration that
    becomes a lie - so it is worth stating where someone changing the
    backend will find it.
    """
    from homeassistant.const import UnitOfPressure

    assert _spec("pressure").unit == UnitOfPressure.HPA
