"""The "last action" sensor: what KOTA did, or would have done.

Driven through whole flushes, so these cover the collector, the runner and
the sensor together.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import CoreState, HomeAssistant, State
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
    mock_restore_cache,
)

from custom_components.kota_ha.const import (
    ACTION_INCREASE_VENTILATION,
    ACTION_TYPES,
    CONF_ACTION_LIMITS,
    CONF_ACTIONS,
    CONF_AREAS,
    CONF_BASE_URL,
    CONF_INSTALLATION_ID,
    CONF_TOKEN,
    DOMAIN,
)

API = "custom_components.kota_ha.api.KotaApiClient"
SENSOR = "sensor.kota_last_action"
FAN = "script.fan_on"
KIDS = {
    "id": "MPA01",
    "key": "MPA01@7",
    "parameter": "CO2",
    "automatable": True,
    "room_id": 7,
    "room_name": "Kids",
    "values": {"co2": 1430.4},
}
STUDY = {**KIDS, "key": "MPA01@9", "room_id": 9, "room_name": "Study"}


@pytest.fixture
def texts(hass: HomeAssistant):
    """Every text the sensor has shown, in order."""
    seen: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda event: (
            seen.append(event.data["new_state"].state)
            if event.data["entity_id"] == SENSOR and event.data["new_state"]
            else None
        ),
    )
    return seen


async def _setup(hass: HomeAssistant, *, target=None, limits=None, never=False):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_BASE_URL: "https://example.invalid",
            CONF_INSTALLATION_ID: "inst-1",
            CONF_TOKEN: "token",
            CONF_AREAS: {},
        },
        options={
            CONF_ACTIONS: {ACTION_INCREASE_VENTILATION: target} if target else {},
            CONF_ACTION_LIMITS: {ACTION_INCREASE_VENTILATION: limits or {}},
        },
    )
    entry.add_to_hass(hass)
    if never:
        hass.config_entries.async_add_subentry(
            entry,
            ConfigSubentry(
                data=MappingProxyType(
                    {"room_id": 7, "action": ACTION_INCREASE_VENTILATION}
                ),
                subentry_type="room_action",
                title="x",
                unique_id="x",
            ),
        )
    with (
        patch(f"{API}.readings", AsyncMock(return_value=[])),
        patch(f"{API}.ingest", AsyncMock(return_value={})),
        patch(f"{API}.put_rooms", AsyncMock(return_value=[])),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry.runtime_data


async def _flush(hass: HomeAssistant, collector, *recommendations) -> None:
    collector._fire_recommendations(list(recommendations))
    await hass.async_block_till_done()


def _wait_is_over(collector) -> None:
    for budget in collector.actions._last_run:
        collector.actions._last_run[budget] -= timedelta(days=1)


async def test_nothing_set_up_is_shown_once_per_appearance(
    hass: HomeAssistant, texts
):
    collector = await _setup(hass)
    texts.clear()

    await _flush(hass, collector, KIDS)
    await _flush(hass, collector, KIDS)
    assert texts == [
        "Kids · Increase ventilation · CO₂ 1430 ppm · not run, nothing set up"
    ]
    attributes = hass.states.get(SENSOR).attributes
    assert attributes["outcome"] == "not_set_up"
    assert attributes["room_id"] == 7
    assert attributes["values"] == {"co2": 1430.4}

    # "Not known" is not "cleared".
    collector._fire_recommendations(None)
    await _flush(hass, collector, KIDS)
    assert len(texts) == 1

    # Cleared and back again, with the same text: the time makes it a change.
    await _flush(hass, collector)
    await _flush(hass, collector, KIDS)
    assert len(texts) == 2
    assert texts[1].startswith(f"{texts[0]} · ")


async def test_two_rooms_in_one_flush_are_both_shown(hass: HomeAssistant, texts):
    collector = await _setup(hass)
    texts.clear()
    await _flush(hass, collector, KIDS, STUDY)
    assert [text.split(" · ")[0] for text in texts] == ["Kids", "Study"]


async def test_every_run_is_shown_then_the_daily_limit_once(
    hass: HomeAssistant, texts
):
    calls = async_mock_service(hass, "script", "turn_on")
    hass.states.async_set(FAN, "off", {"friendly_name": "Fan on"})
    collector = await _setup(hass, target=FAN, limits={"daily_cap": 2})
    texts.clear()

    for _ in range(4):
        await _flush(hass, collector, KIDS)
        # Waiting between runs adds nothing.
        await _flush(hass, collector, KIDS)
        _wait_is_over(collector)

    assert len(calls) == 2
    assert [text.rsplit(" · ", 1)[1] for text in texts] == [
        "ran Fan on (1 today)",
        "ran Fan on (2 today)",
        "not run, daily limit reached",
    ]


async def test_a_missing_script_is_shown_and_costs_no_run(
    hass: HomeAssistant, texts
):
    """Home Assistant silently ignores a call to a script that is gone."""
    calls = async_mock_service(hass, "script", "turn_on")
    collector = await _setup(hass, target=FAN, limits={"daily_cap": 1})
    texts.clear()

    hass.set_state(CoreState.starting)
    await _flush(hass, collector, KIDS)
    assert texts == [], "scripts may not be loaded yet"

    hass.set_state(CoreState.running)
    await _flush(hass, collector, KIDS)
    await _flush(hass, collector, KIDS)
    assert [text.rsplit(" · ", 1)[1] for text in texts] == [f"could not run {FAN}"]

    hass.states.async_set(FAN, "off")
    await _flush(hass, collector, KIDS)
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("never", "recommendation"),
    [(True, KIDS), (False, {**KIDS, "automatable": False})],
)
async def test_what_is_no_possible_action_is_not_shown(
    hass: HomeAssistant, texts, never, recommendation
):
    """A room set to "never", and advice that must stay advice."""
    collector = await _setup(hass, never=never)
    texts.clear()
    await _flush(hass, collector, recommendation)
    assert texts == []


async def test_it_survives_a_restart(hass: HomeAssistant):
    mock_restore_cache(hass, [State(SENSOR, "Kids · x", {"outcome": "ran"})])
    await _setup(hass)
    state = hass.states.get(SENSOR)
    assert state.state == "Kids · x"
    assert state.attributes["outcome"] == "ran"


async def test_it_speaks_polish(hass: HomeAssistant, texts):
    hass.config.language = "pl"
    collector = await _setup(hass)
    texts.clear()
    warm = {**KIDS, "room_name": None, "values": {"temperature": 23.46, "new": 1}}
    await _flush(hass, collector, warm)
    assert texts == [
        "Bez pomieszczenia · Zwiększ wentylację · Temperatura 23,5 °C"
        " · nie uruchomiono, nic nie ustawiono"
    ]


async def test_a_very_long_name_still_fits(hass: HomeAssistant, texts):
    """Home Assistant rejects a state over 255 characters."""
    collector = await _setup(hass)
    texts.clear()
    long = {**KIDS, "room_name": "x" * 300}
    await _flush(hass, collector, long)
    await _flush(hass, collector)
    await _flush(hass, collector, long)
    assert len(set(texts)) == 2
    assert all(len(text) <= 255 for text in texts)


def test_both_languages_have_every_text():
    root = Path(__file__).parent.parent / "custom_components" / "kota_ha"
    files = ["strings.json", "translations/en.json", "translations/pl.json"]
    english, *others = (
        json.loads((root / name).read_text(encoding="utf-8")) for name in files
    )
    for other in others:
        assert other["common"].keys() == english["common"].keys()
        assert other["entity"]["sensor"]["last_action"]["name"]
        assert set(other["selector"]["action"]["options"]) == set(ACTION_TYPES)
