"""The room picker's form shape.

The first version of this step keyed its fields `link_<area_id>`. Home
Assistant labels a field from a translation keyed on the field name, those
keys are per-installation so no translation can exist, and Home Assistant
then shows the raw key - so every dropdown was labelled with a 32-character
hex id. It also set description.suggested_value, which prefills the *value*
and overrides the default, to an area name that is not a valid option.

Both were invisible to unit tests of the helpers and only show up by looking
at the schema the step actually builds.
"""

from __future__ import annotations

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar

from custom_components.kota_ha.config_flow import (
    _link_fields,
    _link_schema,
    _links_from_input,
)
from custom_components.kota_ha.const import ROOM_LINK_NEW

ROOMS = [
    {"id": 3, "name": "Bedroom", "room_type": "bedroom"},
    {"id": 7, "name": "Kitchen", "room_type": "kitchen"},
]


def _keys(schema: vol.Schema) -> list[str]:
    return [str(key) for key in schema.schema]


async def test_fields_are_labelled_with_the_area_name(hass: HomeAssistant):
    registry = ar.async_get(hass)
    bedroom = registry.async_create("Bedroom")
    landing = registry.async_create("Upstairs landing")

    fields = _link_fields(hass, {bedroom.id: "bedroom", landing.id: "hallway"})
    schema = _link_schema(fields, ROOMS, {})

    # The user sees the area's name, not its id.
    assert sorted(_keys(schema)) == ["Bedroom", "Upstairs landing"]
    for key in _keys(schema):
        assert bedroom.id not in key
        assert landing.id not in key


async def test_the_default_is_create_a_new_room(hass: HomeAssistant):
    registry = ar.async_get(hass)
    bedroom = registry.async_create("Bedroom")
    fields = _link_fields(hass, {bedroom.id: "bedroom"})
    schema = _link_schema(fields, ROOMS, {})

    marker = next(iter(schema.schema))
    assert marker.default() == ROOM_LINK_NEW
    # suggested_value prefills the value and overrides the default, so it
    # must not be set to something that is not a valid option.
    suggested = (marker.description or {}).get("suggested_value")
    assert suggested is None


async def test_an_existing_link_is_preselected(hass: HomeAssistant):
    registry = ar.async_get(hass)
    bedroom = registry.async_create("Bedroom")
    fields = _link_fields(hass, {bedroom.id: "bedroom"})
    schema = _link_schema(fields, ROOMS, {bedroom.id: 7})

    marker = next(iter(schema.schema))
    # Stringified, because a SelectSelector's values are strings.
    assert marker.default() == "7"


async def test_every_offered_default_is_a_valid_option(hass: HomeAssistant):
    """A default the selector does not offer renders as blank or invalid."""
    registry = ar.async_get(hass)
    bedroom = registry.async_create("Bedroom")
    fields = _link_fields(hass, {bedroom.id: "bedroom"})
    schema = _link_schema(fields, ROOMS, {bedroom.id: 3})

    marker, selector = next(iter(schema.schema.items()))
    valid = {opt["value"] for opt in selector.config["options"]}
    assert marker.default() in valid


async def test_the_chosen_room_round_trips_back_to_its_area(hass: HomeAssistant):
    registry = ar.async_get(hass)
    bedroom = registry.async_create("Bedroom")
    kitchen = registry.async_create("Kitchen")
    fields = _link_fields(
        hass, {bedroom.id: "bedroom", kitchen.id: "kitchen"}
    )

    links = _links_from_input({"Bedroom": "3", "Kitchen": ROOM_LINK_NEW}, fields)
    assert links == {bedroom.id: 3}


async def test_a_deleted_area_is_dropped_rather_than_asked_about(
    hass: HomeAssistant,
):
    registry = ar.async_get(hass)
    bedroom = registry.async_create("Bedroom")
    fields = _link_fields(
        hass, {bedroom.id: "bedroom", "area-that-went-away": "kitchen"}
    )
    assert list(fields.values()) == [bedroom.id]


async def test_colliding_names_still_produce_one_field_each(
    hass: HomeAssistant, monkeypatch
):
    """Home Assistant keeps area names unique, so this cannot happen today.

    Asserted anyway: a form that silently dropped a field if that rule ever
    changed would leave an area unconfigurable with no error, which is a bad
    trade for three lines of disambiguation.
    """
    import custom_components.kota_ha.config_flow as config_flow

    class _SameNameRegistry:
        @staticmethod
        def async_get_area(_area_id: str):
            return type("Area", (), {"name": "Bedroom"})()

    monkeypatch.setattr(
        config_flow.ar, "async_get", lambda _hass: _SameNameRegistry()
    )

    fields = _link_fields(hass, {"area-one": "bedroom", "area-two": "bedroom"})

    assert len(fields) == 2
    assert set(fields.values()) == {"area-one", "area-two"}
