"""An upload that fails in an unexpected way must not stop the upload loop.

The loop is the only thing that sends readings and receives the Sensor Box
values and recommendations. An error escaping it used to stop all of that
until the integration was reloaded: the box sensors froze, and so did every
action.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.kota_ha.api import KotaApiError
from custom_components.kota_ha.collector import Collector
from custom_components.kota_ha.const import DOMAIN, REFUSAL_LIMIT
from custom_components.kota_ha.rooms import Resolution

OK = {"accepted": 1, "rooms": [{"room_key": "bedroom", "readings": {"temperature": 21.0}}]}


@pytest.fixture
def collector(hass: HomeAssistant):
    client = AsyncMock()
    client.ingest.return_value = OK
    collector = Collector(hass, MockConfigEntry(domain=DOMAIN), client, 30)
    # A declared room with no tracked entities: the flush still runs, as the
    # heartbeat that brings the box values back.
    collector._resolution = Resolution(rooms={"bedroom": "Bedroom"})
    yield collector
    if collector._unsub_timer:
        collector._unsub_timer()


def _reading(n: int) -> dict:
    return {
        "entity_id": "sensor.t",
        "room_key": "bedroom",
        "device_class": "temperature",
        "unit": "°C",
        "value": float(n),
        "timestamp": f"2026-12-21T10:00:{n:02d}+00:00",
    }


async def _tick(collector: Collector) -> None:
    """What the timer does when it fires: the pending timer has just run."""
    if collector._unsub_timer:
        collector._unsub_timer()
        collector._unsub_timer = None
    await collector._timer_flush(dt_util.utcnow())


def _sent_values(collector: Collector) -> list[list[float]]:
    return [
        [record["value"] for record in call.args[0]]
        for call in collector.client.ingest.call_args_list
    ]


async def test_a_404_keeps_the_loop_and_the_readings(
    hass: HomeAssistant, collector: Collector
):
    collector._buffer.append(_reading(1))
    collector.client.ingest.side_effect = [KotaApiError("HTTP 404"), OK]

    await _tick(collector)
    assert collector._unsub_timer is not None, "the next flush must be scheduled"
    assert collector.last_error == "HTTP 404"

    await _tick(collector)
    # The reading from the refused batch went out with the next one.
    assert _sent_values(collector) == [[1.0], [1.0]]
    assert collector.room_readings == {"bedroom": {"temperature": 21.0}}
    assert collector.last_error is None


async def test_an_unexpected_error_is_logged_once_and_the_loop_goes_on(
    hass: HomeAssistant, collector: Collector, caplog: pytest.LogCaptureFixture
):
    collector.client.ingest.side_effect = RuntimeError("boom")
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            await _tick(collector)
            assert collector._unsub_timer is not None

    logged = [r for r in caplog.records if "failed unexpectedly" in r.getMessage()]
    assert len(logged) == 1, "once per streak, not every interval"
    assert logged[0].exc_info is not None, "with the traceback"
    assert collector.client.ingest.call_count == 3


async def test_an_error_outside_the_request_still_reschedules(
    hass: HomeAssistant,
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    def broken() -> None:
        raise RuntimeError("steady readings broke")

    monkeypatch.setattr(collector, "_repeat_steady_readings", broken)
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            await _tick(collector)
            assert collector._unsub_timer is not None
    assert "steady readings broke" in (collector.last_error or "")
    logged = [r for r in caplog.records if "failed unexpectedly" in r.getMessage()]
    assert len(logged) == 1, "once per streak, not every interval"


async def test_a_failing_recommendation_handler_does_not_stop_the_box_values(
    hass: HomeAssistant, collector: Collector, monkeypatch: pytest.MonkeyPatch
):
    def broken(_recommendations) -> None:
        raise RuntimeError("event failed")

    monkeypatch.setattr(collector, "_fire_recommendations", broken)
    await _tick(collector)

    assert collector.room_readings == {"bedroom": {"temperature": 21.0}}
    assert collector._unsub_timer is not None
    # The batch was accepted; a failure after that is not an upload failure.
    assert collector.last_error is None


async def test_a_batch_refused_too_often_is_dropped(
    hass: HomeAssistant, collector: Collector, caplog: pytest.LogCaptureFixture
):
    collector._buffer.append(_reading(1))
    collector.client.ingest.side_effect = KotaApiError("HTTP 413")

    with caplog.at_level(logging.ERROR):
        for _ in range(REFUSAL_LIMIT):
            await collector.async_flush()
    assert len(collector._buffer) == 0, "dropped after the limit"
    assert any("has been dropped" in r.getMessage() for r in caplog.records)

    # Newer readings are not held up behind it.
    collector.client.ingest.side_effect = None
    collector.client.ingest.reset_mock()
    collector._buffer.append(_reading(2))
    await collector.async_flush()
    assert _sent_values(collector) == [[2.0]]


async def test_a_success_resets_the_refusal_count(
    hass: HomeAssistant, collector: Collector
):
    collector._buffer.append(_reading(1))
    refusals = [KotaApiError("HTTP 404")] * (REFUSAL_LIMIT - 1)
    collector.client.ingest.side_effect = [*refusals, OK, *refusals]

    for _ in range(REFUSAL_LIMIT - 1):
        await collector.async_flush()
    await collector.async_flush()  # accepted
    collector._buffer.append(_reading(2))
    for _ in range(REFUSAL_LIMIT - 1):
        await collector.async_flush()

    # Refused REFUSAL_LIMIT - 1 times since the success: still kept.
    assert [r["value"] for r in collector._buffer] == [2.0]


async def test_a_new_streak_of_failures_is_logged_again(
    hass: HomeAssistant, collector: Collector, caplog: pytest.LogCaptureFixture
):
    collector.client.ingest.side_effect = [
        RuntimeError("first"),
        OK,
        RuntimeError("second"),
    ]
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            await _tick(collector)
    logged = [r for r in caplog.records if "failed unexpectedly" in r.getMessage()]
    assert len(logged) == 2
