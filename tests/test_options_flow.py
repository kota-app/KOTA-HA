"""The Configure screens, driven step by step as Home Assistant drives them.

Nothing exercised this flow end to end before, and it crashed for every
account that had KOTA rooms - which also put the actions screen behind it
out of reach.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.data_entry_flow import FlowManagerResourceView
from homeassistant.helpers.json import json_dumps
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.kota_ha.const import (
    ACTION_INCREASE_VENTILATION,
    ACTION_RAISE_HUMIDITY,
    ACTION_TYPES,
    CONF_ACTION_LIMITS,
    CONF_ACTIONS,
    CONF_AREAS,
    CONF_BASE_URL,
    CONF_FLUSH_INTERVAL,
    CONF_INSTALLATION_ID,
    CONF_ROOM_LINKS,
    CONF_TOKEN,
    DOMAIN,
)

API = "custom_components.kota_ha.api.KotaApiClient"
FAN = "script.fan_on"
HUMIDIFIER = "script.humidifier_on"


@pytest.fixture
def rooms():
    """The account's KOTA rooms. Empty it to skip the linking screen."""
    return [{"id": 7, "name": "Main bedroom", "room_type": "bedroom"}]


@pytest.fixture(autouse=True)
def api(rooms):
    with (
        patch(f"{API}.available_rooms", AsyncMock(side_effect=lambda: list(rooms))),
        patch(f"{API}.readings", AsyncMock(return_value=[])),
        patch(f"{API}.ingest", AsyncMock(return_value={"accepted": 0, "rooms": []})),
        patch(f"{API}.put_rooms", AsyncMock(return_value=[])),
    ):
        yield


async def _entry(hass: HomeAssistant, **options) -> tuple[MockConfigEntry, str]:
    area = ar.async_get(hass).async_create("Bedroom")
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="inst-1",
        data={
            CONF_BASE_URL: "https://example.invalid",
            CONF_INSTALLATION_ID: "inst-1",
            CONF_TOKEN: "token",
            CONF_AREAS: {area.id: "bedroom"},
            CONF_ROOM_LINKS: {},
        },
        options={CONF_FLUSH_INTERVAL: 30, **options},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, area.id


def _render(hass: HomeAssistant, result) -> list[dict]:
    """The form as the browser receives it, through Home Assistant's own view.

    A schema can validate fine and still fail to turn into JSON, which the
    user sees as a screen that never opens.
    """
    view = FlowManagerResourceView(hass.config_entries.options)
    return json.loads(json_dumps(view._prepare_result_json(result)["data_schema"]))


async def _open(hass: HomeAssistant, entry: MockConfigEntry, area_id: str):
    """Open Configure and submit the first screen unchanged."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    return await _submit(
        hass, result, {"area_bedroom": [area_id], CONF_FLUSH_INTERVAL: 30}
    )


async def _submit(hass: HomeAssistant, result, user_input):
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input
    )
    await hass.async_block_till_done()
    return result


async def test_an_area_can_be_linked_to_an_existing_room(hass: HomeAssistant):
    entry, area_id = await _entry(hass)

    result = await _open(hass, entry, area_id)
    assert result["step_id"] == "link_rooms"
    result = await _submit(hass, result, {"Bedroom": "7"})

    assert result["step_id"] == "actions"
    assert entry.data[CONF_ROOM_LINKS] == {area_id: 7}


async def test_linking_is_skipped_when_the_account_has_no_rooms(
    hass: HomeAssistant, rooms
):
    rooms.clear()
    entry, area_id = await _entry(hass)

    result = await _open(hass, entry, area_id)

    assert result["step_id"] == "actions"


async def test_clearing_an_action_turns_it_off(hass: HomeAssistant, rooms):
    """A voluptuous `default` is put back when the field is left out, which
    made it impossible to withdraw consent once given."""
    rooms.clear()
    entry, area_id = await _entry(
        hass,
        **{
            CONF_ACTIONS: {
                ACTION_INCREASE_VENTILATION: FAN,
                ACTION_RAISE_HUMIDITY: HUMIDIFIER,
            }
        },
    )

    result = await _open(hass, entry, area_id)
    # The picker still shows what is currently mapped.
    suggested = {
        str(key): (key.description or {}).get("suggested_value")
        for key in result["data_schema"].schema
    }
    assert suggested["action_increase_ventilation"] == FAN
    result = await _submit(hass, result, {"action_raise_humidity": HUMIDIFIER})
    # Limits are only asked about for what is still switched on.
    assert {str(key) for key in result["data_schema"].schema} == {
        "interval_raise_humidity",
        "cap_raise_humidity",
    }
    result = await _submit(hass, result, {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_ACTIONS] == {ACTION_RAISE_HUMIDITY: HUMIDIFIER}


async def test_limits_are_saved_and_offered_again(hass: HomeAssistant, rooms):
    rooms.clear()
    entry, area_id = await _entry(hass)

    result = await _open(hass, entry, area_id)
    result = await _submit(hass, result, {"action_increase_ventilation": FAN})
    assert result["step_id"] == "action_limits"
    # The number box sends floats.
    await _submit(
        hass,
        result,
        {"interval_increase_ventilation": 45.0, "cap_increase_ventilation": 3.0},
    )
    saved = entry.options[CONF_ACTION_LIMITS][ACTION_INCREASE_VENTILATION]
    assert saved == {"interval_minutes": 45, "daily_cap": 3}
    assert all(type(value) is int for value in saved.values())

    result = await _open(hass, entry, area_id)
    result = await _submit(hass, result, {"action_increase_ventilation": FAN})
    assert {str(key): key.default() for key in result["data_schema"].schema} == {
        "interval_increase_ventilation": 45,
        "cap_increase_ventilation": 3,
    }


async def test_no_limits_screen_when_nothing_is_switched_on(
    hass: HomeAssistant, rooms
):
    rooms.clear()
    entry, area_id = await _entry(hass)

    result = await _submit(hass, await _open(hass, entry, area_id), {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_ACTIONS] == {}


@pytest.mark.parametrize("name", ["strings.json", "translations/en.json", "translations/pl.json"])
def test_every_limit_field_has_a_label(name: str):
    """Home Assistant shows the raw field key when a label is missing."""
    root = Path(__file__).parent.parent / "custom_components" / "kota_ha"
    data = json.loads((root / name).read_text(encoding="utf-8"))
    labels = data["options"]["step"]["action_limits"]["data"]
    assert set(labels) == {
        f"{kind}_{action}" for kind in ("interval", "cap") for action in ACTION_TYPES
    }


async def test_every_screen_can_be_sent_to_the_browser(hass: HomeAssistant):
    entry, area_id = await _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"area_bedroom": [area_id], CONF_FLUSH_INTERVAL: 30},
        {"Bedroom": "7"},
        {"action_increase_ventilation": FAN},
    ):
        assert _render(hass, result)
        result = await _submit(hass, result, user_input)

    assert result["step_id"] == "action_limits"
    interval, cap = _render(hass, result)
    assert interval["selector"]["number"]["min"] == 10
    assert interval["default"] == 30
    assert cap["default"] == 8
