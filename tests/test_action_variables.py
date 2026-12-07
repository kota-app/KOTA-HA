"""What a script is told about the target it is being asked to reach.

KOTA still never commands a setpoint - the script decides. These variables
say what *good* would be, taken from the profile's own ideal band, and a
script that ignores them behaves exactly as it did before they existed.
That is what keeps the stage-12 bargain intact: the blast radius of a bug
stays "ran your script".

The names carry a `kota_` prefix because a script is somebody else's code
and this is injecting names into its scope.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant

from custom_components.kota_ha.actions import ActionRunner
from custom_components.kota_ha.const import ACTION_RAISE_HUMIDITY, CONF_ACTIONS

SCRIPT = "script.run_the_humidifier"
SCENE = "scene.evening_comfort"


def _runner(hass: HomeAssistant, target: str) -> ActionRunner:
    entry = SimpleNamespace(
        subentries={},
        entry_id="entry-1", options={CONF_ACTIONS: {ACTION_RAISE_HUMIDITY: target}}
    )
    return ActionRunner(hass, entry)


def _recommendation(**overrides):
    return {
        "id": "MPA04",
        "parameter": "Humidity",
        "priority": "action",
        "automatable": True,
        **overrides,
    }


@pytest.fixture
def calls(hass: HomeAssistant):
    recorded: list[dict] = []

    async def _handler(call):
        recorded.append(dict(call.data))

    hass.services.async_register("script", "turn_on", _handler)
    hass.services.async_register("scene", "turn_on", _handler)
    hass.states.async_set(SCRIPT, "off")
    hass.states.async_set(SCENE, "unknown")
    return recorded


async def test_a_script_is_told_the_ideal_range(hass: HomeAssistant, calls):
    await _runner(hass, SCRIPT).async_consider(
        _recommendation(ideal_min=40.0, ideal_max=55.0, current=20.0)
    )
    await hass.async_block_till_done()

    assert calls == [
        {
            "entity_id": SCRIPT,
            "variables": {
                "kota_action": ACTION_RAISE_HUMIDITY,
                "kota_ideal_min": 40.0,
                "kota_ideal_max": 55.0,
                "kota_current": 20.0,
            },
        }
    ]


async def test_absent_fields_are_omitted_rather_than_sent_as_none(
    hass: HomeAssistant, calls
):
    """The engine omits these whenever no single band describes the
    recommendation - `ventilate` fires on CO2 *or* VOC, so neither range
    would be the honest one. A script testing `is defined` deserves a
    straight answer rather than a None it has to special-case.
    """
    await _runner(hass, SCRIPT).async_consider(
        _recommendation(ideal_min=40.0, ideal_max=None, current=None)
    )
    await hass.async_block_till_done()

    assert calls[0]["variables"] == {
        "kota_action": ACTION_RAISE_HUMIDITY,
        "kota_ideal_min": 40.0,
    }


async def test_a_recommendation_with_no_range_still_runs_the_script(
    hass: HomeAssistant, calls
):
    """The range is a bonus, never a precondition. An older backend that
    sends none of these must not silently stop actions from working.
    """
    await _runner(hass, SCRIPT).async_consider(_recommendation())
    await hass.async_block_till_done()

    assert calls == [
        {"entity_id": SCRIPT, "variables": {"kota_action": ACTION_RAISE_HUMIDITY}}
    ]


async def test_a_scene_is_never_sent_variables(hass: HomeAssistant, calls):
    """`scene.turn_on` takes no `variables`, and Home Assistant rejects a
    service call carrying parameters the service does not accept - so
    sending them would not merely be ignored, it would cost a scene user
    the action entirely.
    """
    await _runner(hass, SCENE).async_consider(
        _recommendation(ideal_min=40.0, ideal_max=55.0, current=20.0)
    )
    await hass.async_block_till_done()

    assert calls == [{"entity_id": SCENE}]


async def test_a_non_numeric_value_is_dropped(hass: HomeAssistant, calls):
    """These are injected into someone else's script. A string where a
    number belongs would surface as a template error inside their code,
    which is a confusing place to discover our bug.
    """
    await _runner(hass, SCRIPT).async_consider(
        _recommendation(ideal_min="forty", ideal_max=55.0)
    )
    await hass.async_block_till_done()

    assert calls[0]["variables"] == {
        "kota_action": ACTION_RAISE_HUMIDITY,
        "kota_ideal_max": 55.0,
    }


async def test_the_names_are_namespaced(hass: HomeAssistant, calls):
    """Un-prefixed names would collide with whatever the user's own script
    already calls `current`, silently changing its behaviour.
    """
    await _runner(hass, SCRIPT).async_consider(
        _recommendation(ideal_min=40.0, current=20.0)
    )
    await hass.async_block_till_done()

    assert all(name.startswith("kota_") for name in calls[0]["variables"])


async def test_a_script_is_told_which_room(hass: HomeAssistant, calls):
    """What lets one script serve every room. An unknown area is left out, so
    a script can test `kota_area_id is defined`."""
    await _runner(hass, SCRIPT).async_consider(
        _recommendation(
            room_id=7, room_name="Kids", room_type="childs_room", area_id=None
        )
    )
    await hass.async_block_till_done()

    assert calls[0]["variables"] == {
        "kota_action": ACTION_RAISE_HUMIDITY,
        "kota_room_name": "Kids",
        "kota_room_type": "childs_room",
    }


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        # What the engine really sends for an action: `current` is null.
        ({"humidity": 22.5}, {"kota_current": 22.5}),
        # With two readings there is no single current value.
        ({"co2": 1430, "voc_index": 90}, {}),
    ],
)
async def test_a_script_gets_the_readings(
    hass: HomeAssistant, calls, values, expected
):
    await _runner(hass, SCRIPT).async_consider(
        _recommendation(current=None, values=values)
    )
    await hass.async_block_till_done()

    assert calls[0]["variables"] == {
        "kota_action": ACTION_RAISE_HUMIDITY,
        "kota_values": values,
        **expected,
    }
