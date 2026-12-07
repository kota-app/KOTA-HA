"""A sensor whose value does not change must not look silent to KOTA."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.kota_ha.collector import Collector
from custom_components.kota_ha.const import DOMAIN
from custom_components.kota_ha.rooms import Resolution, TrackedEntity

SENSOR = "sensor.bedroom_temperature"


@pytest.fixture
def collector(hass: HomeAssistant) -> Collector:
    client = AsyncMock()
    client.ingest.return_value = {}
    collector = Collector(hass, MockConfigEntry(domain=DOMAIN), client, 30)
    collector._resolution = Resolution(
        entities={
            SENSOR: TrackedEntity(SENSOR, "bedroom", "bedroom", "temperature", "°C")
        },
        rooms={"bedroom": "Bedroom"},
    )
    return collector


async def _run(collector: Collector, freezer, minutes: float) -> list[dict]:
    """Flush every 30 seconds, and return what was sent."""
    collector.client.ingest.reset_mock()
    for _ in range(int(minutes * 2)):
        freezer.tick(timedelta(seconds=30))
        await collector.async_flush()
    return [r for call in collector.client.ingest.call_args_list for r in call.args[0]]


async def test_a_steady_sensor_is_in_every_five_minutes(
    hass: HomeAssistant, collector, freezer
):
    freezer.move_to("2026-12-07T18:00:00+00:00")
    hass.states.async_set(SENSOR, "23.3")
    sent = await _run(collector, freezer, 60)

    assert {r["value"] for r in sent} == {23.3}
    slots = {int(r["timestamp"][14:16]) // 5 for r in sent if r["timestamp"][11:13] == "18"}
    assert slots == set(range(12))
    # Repeated, not sent on every flush.
    assert len(sent) <= 15


async def test_a_changing_sensor_is_not_repeated(
    hass: HomeAssistant, collector, freezer
):
    hass.states.async_set(SENSOR, "23.3")
    await _run(collector, freezer, 1)
    hass.states.async_set(SENSOR, "23.4")
    collector._handle_state_change(
        type("Event", (), {"data": {"new_state": hass.states.get(SENSOR)}})
    )
    assert [r["value"] for r in await _run(collector, freezer, 3)] == [23.4]


@pytest.mark.parametrize("state", ["unavailable", "unknown", "open"])
async def test_a_sensor_without_a_value_is_not_repeated(
    hass: HomeAssistant, collector, freezer, state
):
    hass.states.async_set(SENSOR, state)
    assert await _run(collector, freezer, 10) == []


async def test_a_dead_sensor_is_dropped_after_two_hours(
    hass: HomeAssistant, collector, freezer
):
    hass.states.async_set(SENSOR, "23.3")
    assert await _run(collector, freezer, 119)
    await _run(collector, freezer, 2)
    assert await _run(collector, freezer, 30) == []
    # The same value reported again proves it is alive.
    hass.states.async_set(SENSOR, "23.3")
    assert await _run(collector, freezer, 5)
