"""The Configure screens, driven step by step as Home Assistant drives them.

Nothing exercised this flow end to end before, and it crashed for every
account that had KOTA rooms - which also put the actions screen behind it
out of reach.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.kota_ha.const import (
    ACTION_INCREASE_VENTILATION,
    ACTION_RAISE_HUMIDITY,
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

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_ACTIONS] == {ACTION_RAISE_HUMIDITY: HUMIDIFIER}
