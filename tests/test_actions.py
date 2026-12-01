"""The gates on acting on someone's home.

Every one of these is a safety rule from §10.3 rather than a nicety, so each
is asserted on its own: opt-in per action type, the catalog's own automatable
flag, hysteresis, and a daily cap.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.kota_ha.actions import ActionRunner, action_for
from custom_components.kota_ha.const import (
    ACTION_DAILY_CAP,
    ACTION_DIM_LIGHTS,
    ACTION_INCREASE_VENTILATION,
    ACTION_LOWER_TEMPERATURE,
    ACTION_MIN_INTERVAL_SECONDS,
    ACTION_RAISE_HUMIDITY,
    CONF_ACTIONS,
)

SCRIPT = "script.open_the_window"


def _runner(hass: HomeAssistant, actions: dict[str, str] | None = None):
    entry = SimpleNamespace(options={CONF_ACTIONS: actions or {}})
    return ActionRunner(hass, entry)


def _recommendation(**overrides):
    return {
        "id": "MPA01",
        "parameter": "CO2",
        "priority": "action",
        "automatable": True,
        **overrides,
    }


@pytest.fixture
def calls(hass: HomeAssistant):
    """Records script.turn_on calls instead of running anything."""
    recorded: list[dict] = []

    async def _handler(call):
        recorded.append(dict(call.data))

    hass.services.async_register("script", "turn_on", _handler)
    hass.services.async_register("scene", "turn_on", _handler)
    return recorded


def test_action_for_derives_from_the_parameter():
    assert action_for({"parameter": "CO2"}) == ACTION_INCREASE_VENTILATION
    assert action_for({"parameter": "VOC"}) == ACTION_INCREASE_VENTILATION
    assert action_for({"parameter": "Temperature"}) == ACTION_LOWER_TEMPERATURE
    assert action_for({"parameter": "Light + colour"}) == ACTION_DIM_LIGHTS
    assert action_for({"parameter": "Humidity"}) == ACTION_RAISE_HUMIDITY


def test_action_for_prefers_an_explicit_action_if_one_ever_appears():
    assert action_for({"parameter": "CO2", "action": "dim_lights"}) == "dim_lights"


def test_an_unknown_parameter_drives_no_action():
    # The safe direction for a catalog that gains a parameter we have not
    # seen: the recommendation stays advisory.
    assert action_for({"parameter": "Flicker"}) is None
    assert action_for({}) is None


async def test_nothing_runs_until_the_user_maps_something(
    hass: HomeAssistant, calls
):
    """Opt-in per action type, default off."""
    runner = _runner(hass)  # no mapping at all
    await runner.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert calls == []


async def test_a_mapped_action_runs(hass: HomeAssistant, calls):
    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    await runner.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert calls == [{"entity_id": SCRIPT}]


async def test_a_non_automatable_recommendation_never_runs(
    hass: HomeAssistant, calls
):
    """The catalog's judgement wins over any local configuration.

    This is the MP17 case: adjusting a baby's room on a sensor reading is a
    different risk class from dimming a lamp, so that rule is not marked
    automatable upstream and no amount of mapping here may act on it.
    """
    runner = _runner(hass, {ACTION_LOWER_TEMPERATURE: SCRIPT})
    await runner.async_consider(
        _recommendation(
            id="MP17",
            parameter="Temperature",
            priority="critical",
            automatable=False,
        )
    )
    await hass.async_block_till_done()
    assert calls == []


@pytest.mark.parametrize("flag", [None, "true", 1, 0, False])
async def test_automatable_must_be_exactly_true(
    hass: HomeAssistant, calls, flag
):
    """A missing or truthy-but-not-true flag is not consent.

    `1` and `"true"` are both truthy; treating them as permission would mean
    a shape change upstream could silently start automating rules.
    """
    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    rec = _recommendation()
    if flag is None:
        rec.pop("automatable")
    else:
        rec["automatable"] = flag
    await runner.async_consider(rec)
    await hass.async_block_till_done()
    assert calls == []


async def test_hysteresis_blocks_an_immediate_repeat(
    hass: HomeAssistant, calls
):
    """An action must not re-fire while its own effect is still settling, or
    the thermostat oscillates."""
    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    await runner.async_consider(_recommendation())
    await runner.async_consider(_recommendation())
    await runner.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert len(calls) == 1


async def test_hysteresis_expires(hass: HomeAssistant, calls):
    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    await runner.async_consider(_recommendation())
    await hass.async_block_till_done()

    # Wind the clock back past the interval rather than waiting for it.
    runner._last_run[ACTION_INCREASE_VENTILATION] = dt_util.utcnow() - timedelta(
        seconds=ACTION_MIN_INTERVAL_SECONDS + 1
    )
    await runner.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert len(calls) == 2


async def test_the_daily_cap_is_a_backstop(hass: HomeAssistant, calls):
    """In case a recommendation flaps in and out across a long period."""
    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    for _ in range(ACTION_DAILY_CAP + 3):
        # Clear hysteresis each time so the cap is what is being tested.
        runner._last_run.pop(ACTION_INCREASE_VENTILATION, None)
        await runner.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert len(calls) == ACTION_DAILY_CAP


async def test_one_action_type_does_not_block_another(
    hass: HomeAssistant, calls
):
    # Hysteresis and the cap are per action type: ventilating should not stop
    # the lights dimming.
    runner = _runner(
        hass,
        {
            ACTION_INCREASE_VENTILATION: SCRIPT,
            ACTION_DIM_LIGHTS: "scene.evening",
        },
    )
    await runner.async_consider(_recommendation())
    await runner.async_consider(
        _recommendation(id="MPA03", parameter="Light + colour")
    )
    await hass.async_block_till_done()
    assert len(calls) == 2


async def test_only_a_script_or_scene_may_be_a_target(
    hass: HomeAssistant, calls
):
    """A hand-edited entry pointing at a device is refused.

    The whole narrowing is that KOTA never calls a service with parameters it
    invented - "ran your script" is a very different blast radius from "wrote
    a value to your heating".
    """
    hass.services.async_register("climate", "turn_on", lambda call: None)
    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: "climate.hallway"})
    await runner.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert calls == []


async def test_a_failing_script_does_not_raise(hass: HomeAssistant):
    """A failed action must not take the flush down with it."""

    async def _boom(call):
        raise RuntimeError("script exploded")

    hass.services.async_register("script", "turn_on", _boom)
    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    # blocking=False means the failure surfaces in the task, not here; the
    # point is that async_consider itself completes.
    await runner.async_consider(_recommendation())
    await hass.async_block_till_done()
