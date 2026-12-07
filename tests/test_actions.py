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

from custom_components.kota_ha.actions import ActionRunner, action_for, action_limits
from custom_components.kota_ha.const import (
    ACTION_BRIGHTEN_LIGHTS,
    ACTION_DAILY_CAP,
    ACTION_DIM_LIGHTS,
    ACTION_INCREASE_VENTILATION,
    ACTION_LOWER_HUMIDITY,
    ACTION_LOWER_TEMPERATURE,
    ACTION_MIN_INTERVAL_SECONDS,
    ACTION_RAISE_HUMIDITY,
    ACTION_RAISE_TEMPERATURE,
    CONF_ACTION_LIMITS,
    CONF_ACTIONS,
    PARAMETER_TO_ACTION,
)

SCRIPT = "script.open_the_window"


def _runner(
    hass: HomeAssistant,
    actions: dict[str, str] | None = None,
    entry_id: str = "entry-1",
):
    entry = SimpleNamespace(
        subentries={},
        entry_id=entry_id, options={CONF_ACTIONS: actions or {}}
    )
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
    for entity_id in (SCRIPT, "script.kids_fan", "scene.evening", "climate.living_room"):
        hass.states.async_set(entity_id, "off")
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
    assert [call["entity_id"] for call in calls] == [SCRIPT]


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


async def test_the_cap_survives_a_restart(hass: HomeAssistant, calls):
    """A limit a user clears by reopening the options screen is not a limit.

    The integration reloads on every options change, so holding these in
    memory made both the hysteresis and the daily cap best-effort.
    """
    first = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    await first.async_load()
    for _ in range(ACTION_DAILY_CAP):
        first._last_run.pop(ACTION_INCREASE_VENTILATION, None)
        await first.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert len(calls) == ACTION_DAILY_CAP

    # Flush the delayed save, then stand up a fresh runner as a restart would.
    await first._store.async_save(
        {
            "last_run": {
                a: w.isoformat() for a, w in first._last_run.items()
            },
            "today": {a: [d, c] for a, (d, c) in first._today.items()},
        }
    )

    second = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    await second.async_load()
    second._last_run.pop(ACTION_INCREASE_VENTILATION, None)
    await second.async_consider(_recommendation())
    await hass.async_block_till_done()

    assert len(calls) == ACTION_DAILY_CAP, "the cap was reset by the restart"


async def test_hysteresis_survives_a_restart(hass: HomeAssistant, calls):
    first = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    await first.async_load()
    await first.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert len(calls) == 1

    await first._store.async_save(
        {
            "last_run": {
                a: w.isoformat() for a, w in first._last_run.items()
            },
            "today": {a: [d, c] for a, (d, c) in first._today.items()},
        }
    )

    second = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    await second.async_load()
    await second.async_consider(_recommendation())
    await hass.async_block_till_done()

    assert len(calls) == 1, "hysteresis was reset by the restart"


async def test_two_installations_keep_separate_budgets(
    hass: HomeAssistant, calls
):
    """One paired installation must not starve another's budget."""
    a = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT}, entry_id="entry-a")
    b = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT}, entry_id="entry-b")
    await a.async_load()
    await b.async_load()

    await a.async_consider(_recommendation())
    await b.async_consider(_recommendation())
    await hass.async_block_till_done()

    assert len(calls) == 2


@pytest.mark.parametrize(
    "stored",
    [
        "not a dict",
        {"last_run": {"increase_ventilation": "not a date"}},
        {"last_run": "nope"},
        {"today": {"increase_ventilation": "nope"}},
        {"today": {"increase_ventilation": ["2026-12-01"]}},
        {"today": {"increase_ventilation": ["2026-12-01", "eight"]}},
        None,
    ],
)
async def test_unparsable_stored_limits_are_discarded(
    hass: HomeAssistant, calls, stored
):
    """Rather than guessed at.

    Discarding costs at most one action that could have been held back;
    trusting a malformed timestamp could hold one back for ever.
    """
    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    await runner._store.async_save(stored)
    await runner.async_load()

    await runner.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert len(calls) == 1


def _limited(hass: HomeAssistant, **limits):
    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    runner.entry.options[CONF_ACTION_LIMITS] = {ACTION_INCREASE_VENTILATION: limits}
    return runner


@pytest.mark.parametrize(("minutes_ago", "runs"), [(44, 0), (46, 1)])
async def test_the_wait_between_runs_is_configurable(
    hass: HomeAssistant, calls, minutes_ago, runs
):
    runner = _limited(hass, interval_minutes=45)
    runner._last_run[ACTION_INCREASE_VENTILATION] = dt_util.utcnow() - timedelta(
        minutes=minutes_ago
    )
    await runner.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert len(calls) == runs


async def test_the_daily_cap_is_configurable_and_reported_once(
    hass: HomeAssistant, calls, caplog
):
    """A lasting problem asks again every 30 seconds, so a warning each time
    would fill the log."""
    runner = _limited(hass, daily_cap=2)
    for _ in range(6):
        runner._last_run.pop(ACTION_INCREASE_VENTILATION, None)
        await runner.async_consider(_recommendation())
    await hass.async_block_till_done()
    assert len(calls) == 2
    assert caplog.text.count("which is the daily cap") == 1


@pytest.mark.parametrize("bad", [0, -5, 10**6, "30", None, True])
async def test_an_invalid_limit_falls_back_to_the_default(
    hass: HomeAssistant, bad
):
    """A hand-edited entry must not be able to remove a limit."""
    runner = _limited(hass, interval_minutes=bad, daily_cap=bad)
    assert action_limits(runner.entry.options, ACTION_INCREASE_VENTILATION) == (
        ACTION_MIN_INTERVAL_SECONDS // 60,
        ACTION_DAILY_CAP,
    )


async def test_each_room_has_its_own_wait_and_cap(hass: HomeAssistant, calls):
    """Airing the bedroom says nothing about the kitchen."""
    runner = _limited(hass, daily_cap=1)
    for room_id in (7, 9, 7, 9):
        runner._last_run.pop(f"{ACTION_INCREASE_VENTILATION}@{room_id}", None)
        await runner.async_consider(_recommendation(room_id=room_id))
    await hass.async_block_till_done()
    assert len(calls) == 2

    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: SCRIPT})
    for room_id in (7, 7, 9, 9):
        await runner.async_consider(_recommendation(room_id=room_id))
    await hass.async_block_till_done()
    assert len(calls) == 4


@pytest.mark.parametrize(
    ("general", "own", "room_id", "expected"),
    [
        (SCRIPT, "script.kids_fan", 7, ["script.kids_fan"]),
        # Off everywhere else, but asked for here.
        (None, "script.kids_fan", 7, ["script.kids_fan"]),
        # Left empty: never in this room.
        (SCRIPT, None, 7, []),
        # Another room is unaffected.
        (SCRIPT, None, 9, [SCRIPT]),
    ],
)
async def test_a_room_can_have_its_own_target(
    hass: HomeAssistant, calls, general, own, room_id, expected
):
    runner = _runner(hass, {ACTION_INCREASE_VENTILATION: general} if general else {})
    runner.entry.subentries["x"] = SimpleNamespace(
        subentry_type="room_action",
        data={"room_id": 7, "action": ACTION_INCREASE_VENTILATION, "target": own},
    )
    await runner.async_consider(_recommendation(room_id=room_id))
    await hass.async_block_till_done()
    assert [call["entity_id"] for call in calls] == expected


async def test_a_room_target_cannot_automate_an_advisory_rule(
    hass: HomeAssistant, calls
):
    runner = _runner(hass)
    runner.entry.subentries["x"] = SimpleNamespace(
        subentry_type="room_action",
        data={"room_id": 7, "action": ACTION_INCREASE_VENTILATION, "target": SCRIPT},
    )
    await runner.async_consider(_recommendation(room_id=7, automatable=False))
    await hass.async_block_till_done()
    assert calls == []


@pytest.mark.parametrize(
    "action",
    [ACTION_RAISE_TEMPERATURE, ACTION_BRIGHTEN_LIGHTS, ACTION_LOWER_HUMIDITY],
)
async def test_an_opposite_action_only_runs_when_named(
    hass: HomeAssistant, calls, action
):
    """Nothing asks for these yet. Guessing one from the parameter could heat a
    room that is too warm."""
    runner = _runner(hass, {action: SCRIPT})
    for parameter in PARAMETER_TO_ACTION:
        await runner.async_consider(_recommendation(parameter=parameter))
    await hass.async_block_till_done()
    assert calls == []

    await runner.async_consider(_recommendation(action=action))
    await hass.async_block_till_done()
    assert calls[0]["variables"]["kota_action"] == action
