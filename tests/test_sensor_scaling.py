"""Converting a stored unit into the unit Home Assistant is told to expect.

A V2 Sensor Box stores pressure in Pascals, the BME688's native unit, and
that is deliberate: InfluxDB keeps the raw reading so the stored series has
no unit discontinuity partway through its history. The entity still declares
`UnitOfPressure.HPA`, so the conversion has to happen somewhere - and it
happens here, at the point of display.

Without it a box reported ~102000 hPa instead of ~1020.

Pressure is the only scaled parameter; everything else must pass through
untouched, which is what most of these assert.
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


def test_pressure_is_published_in_hectopascals() -> None:
    # 102082.11 Pa is a real reading taken from the deployed box
    # A4CB8FC94738; it must surface as ~1020.8 hPa, not ~102000.
    assert _value("pressure", 102082.11) == pytest.approx(1020.8211)


def test_pressure_is_the_only_scaled_parameter() -> None:
    """A scale quietly added to another parameter would change what every
    existing entity reports, with no error anywhere.
    """
    scaled = {spec.key for spec in PARAMETERS if spec.scale != 1.0}

    assert scaled == {"pressure"}


@pytest.mark.parametrize("key", ["temperature", "co2", "humidity", "light_lux"])
def test_other_parameters_pass_through_unchanged(key: str) -> None:
    assert _value(key, 21.5) == 21.5


def test_a_missing_reading_is_still_none() -> None:
    """Scaling must not turn "no reading" into 0.0, which would read as a
    real measurement of zero.
    """
    assert _value("pressure", None) is None


def test_a_boolean_is_not_a_reading() -> None:
    """A bool is an int in Python, so `isinstance(value, (int, float))` lets
    one through and `True * 0.01` would publish 0.01 as a pressure.
    """
    assert _value("pressure", True) is None
    assert _value("co2", False) is None


def test_the_declared_unit_still_matches_what_is_published() -> None:
    """The scale and the unit have to move together - this is the assertion
    that fails if someone removes one and forgets the other.
    """
    from homeassistant.const import UnitOfPressure

    assert _spec("pressure").unit == UnitOfPressure.HPA
    assert _spec("pressure").scale == 0.01
