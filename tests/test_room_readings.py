"""The readings the backend sends back, and the entities they become.

Covers the three things §10.1 is specific about: the flush is the transport
both ways (so an empty buffer still posts), entities exist only for rooms that
actually have a Sensor Box, and an entity this integration created can never
be uploaded back - the loop hazard.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar, entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.kota_ha.const import (
    CONF_AREAS,
    CONF_BASE_URL,
    CONF_FLUSH_INTERVAL,
    CONF_INSTALLATION_ID,
    CONF_ROOM_LINKS,
    CONF_TOKEN,
    DOMAIN,
    EVENT_RECOMMENDATION,
)

BEDROOM_READINGS = [
    {
        "room_key": "bedroom",
        # noise is reported; cct is not, so no colour-temperature entity
        # should be created for this room.
        "readings": {"temperature": 21.4, "humidity": 44.0, "noise": 31.0},
    }
]


def _entry_with_a_room(hass: HomeAssistant) -> MockConfigEntry:
    """An entry with one mapped area, so it has a room to receive readings for.

    The default for anything exercising the flush: an installation with no
    rooms has nothing to receive, and the collector deliberately does not
    heartbeat for one.
    """
    bedroom = ar.async_get(hass).async_create("Bedroom")
    return _entry(hass, areas={bedroom.id: "bedroom"})


def _entry(hass: HomeAssistant, areas: dict[str, str] | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="inst-1",
        data={
            CONF_BASE_URL: "https://example.invalid",
            CONF_INSTALLATION_ID: "inst-1",
            CONF_TOKEN: "token",
            CONF_AREAS: areas or {},
            CONF_ROOM_LINKS: {},
        },
        options={CONF_FLUSH_INTERVAL: 30},
    )
    entry.add_to_hass(hass)
    return entry


async def _setup(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    readings: list[dict] | None = None,
    ingest: dict | None = None,
):
    """Set the entry up with the network stubbed out."""
    readings_mock = AsyncMock(return_value=readings if readings is not None else [])
    ingest_mock = AsyncMock(return_value=ingest or {"accepted": 0, "rooms": []})
    with (
        patch(
            "custom_components.kota_ha.api.KotaApiClient.readings", readings_mock
        ),
        patch("custom_components.kota_ha.api.KotaApiClient.ingest", ingest_mock),
        patch(
            "custom_components.kota_ha.api.KotaApiClient.put_rooms",
            AsyncMock(return_value=[]),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return readings_mock, ingest_mock


def _our_sensor(hass: HomeAssistant, entry: MockConfigEntry, suffix: str) -> str:
    """The entity_id of one of our sensors, found via the registry.

    Not guessed: the generated id depends on the device and area names, so a
    room whose area exists reads as `sensor.bedroom_bedroom_temperature`
    while one without reads as `sensor.bedroom_temperature`. Looking it up
    keeps the test about behaviour rather than naming.
    """
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.entity_id.endswith(suffix):
            return item.entity_id
    raise AssertionError(f"no entity ending in {suffix!r} was created")


async def test_entities_are_created_from_the_startup_fetch(hass: HomeAssistant):
    """Entities exist from the first moment, not an interval later."""
    entry = _entry(hass)
    readings_mock, _ = await _setup(hass, entry, readings=BEDROOM_READINGS)

    assert readings_mock.called, "the startup fetch must happen before the platform loads"
    assert hass.states.get("sensor.bedroom_temperature") is not None
    assert hass.states.get("sensor.bedroom_temperature").state == "21.4"
    assert hass.states.get("sensor.bedroom_humidity").state == "44.0"
    assert hass.states.get("sensor.bedroom_noise").state == "31.0"


async def test_no_entity_for_a_parameter_the_room_does_not_report(
    hass: HomeAssistant,
):
    """A box that does not measure colour temperature should not leave a
    permanently unavailable sensor behind."""
    entry = _entry(hass)
    await _setup(hass, entry, readings=BEDROOM_READINGS)

    assert hass.states.get("sensor.bedroom_colour_temperature") is None
    assert hass.states.get("sensor.bedroom_co2") is None


async def test_no_entities_for_a_room_with_no_box(hass: HomeAssistant):
    """Only the Sensor Box side is surfaced, so a room the backend reports
    nothing for gets nothing - rather than entities mirroring Home
    Assistant's own sensors back."""
    entry = _entry(hass)
    await _setup(hass, entry, readings=[])

    # Only the one that reports KOTA's own actions.
    assert hass.states.async_entity_ids("sensor") == ["sensor.kota_last_action"]


async def test_no_heartbeat_for_an_installation_with_no_rooms(
    hass: HomeAssistant,
):
    """Nothing to send *and* nothing to receive.

    With no areas mapped there is no Sensor Box reading to come back, so the
    heartbeat would be 120 requests an hour of pure noise for an installation
    nobody has finished configuring.
    """
    entry = _entry(hass)  # no areas at all
    await _setup(hass, entry)
    collector = entry.runtime_data

    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(return_value={"accepted": 0, "rooms": [], "recommendations": []}),
    ) as ingest:
        await collector.async_flush()

    ingest.assert_not_awaited()


async def test_flush_posts_even_with_an_empty_buffer(hass: HomeAssistant):
    """The empty batch is the heartbeat.

    POST /ha/ingest is how readings come back, so skipping the flush when
    there is nothing to upload would leave a quiet house never updating.
    """
    entry = _entry_with_a_room(hass)
    _, ingest_mock = await _setup(hass, entry)
    collector = entry.runtime_data

    assert collector.buffered == 0
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(return_value={"accepted": 0, "rooms": BEDROOM_READINGS}),
    ) as flush_ingest:
        await collector.async_flush()

    flush_ingest.assert_awaited_once_with([])
    # And the response's readings were taken up.
    assert collector.room_readings["bedroom"]["temperature"] == 21.4


async def test_readings_from_a_flush_create_entities_later(hass: HomeAssistant):
    """A box assigned to a room after setup still shows up.

    Rooms arrive over time, so the platform keeps listening rather than
    creating everything once.
    """
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry, readings=[])
    assert [
        item.entity_id
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    ] == ["sensor.kota_last_action"]

    collector = entry.runtime_data
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(
            return_value={
                "accepted": 0,
                "rooms": BEDROOM_READINGS,
                "recommendations": [],
            }
        ),
    ):
        await collector.async_flush()
        await hass.async_block_till_done()

    temperature = _our_sensor(hass, entry, "_temperature")
    assert hass.states.get(temperature).state == "21.4"


async def test_a_room_dropping_out_makes_its_entities_unavailable(
    hass: HomeAssistant,
):
    """Showing the last value indefinitely would be worse than saying
    nothing: the user would act on a reading that is no longer true."""
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry, readings=BEDROOM_READINGS)
    collector = entry.runtime_data
    temperature = _our_sensor(hass, entry, "_temperature")

    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(
            return_value={"accepted": 0, "rooms": [], "recommendations": []}
        ),
    ):
        await collector.async_flush()
        await hass.async_block_till_done()

    assert hass.states.get(temperature).state == "unavailable"


@pytest.mark.parametrize(
    "rooms",
    [
        "not a list",
        [{"room_key": "bedroom"}],
        [{"readings": {"temperature": 1}}],
        [{"room_key": 5, "readings": {}}],
        ["nonsense"],
        None,
    ],
)
async def test_malformed_readings_are_ignored(hass: HomeAssistant, rooms):
    """A shape change must not take the integration down mid-flush."""
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry)
    collector = entry.runtime_data

    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(return_value={"accepted": 0, "rooms": rooms}),
    ):
        await collector.async_flush()

    assert collector.room_readings == {} or "bedroom" not in collector.room_readings


async def test_our_own_entities_are_never_uploaded(hass: HomeAssistant):
    """The loop hazard.

    A Sensor Box reading surfaced into Home Assistant must never be
    re-ingested as if it were an HA sensor, or the room's data feeds back on
    itself and doubles. Excluded by config_entry_id, so renaming the entity
    cannot defeat it.
    """
    area_registry = ar.async_get(hass)
    bedroom = area_registry.async_create("Bedroom")

    entry = _entry(hass, areas={bedroom.id: "bedroom"})
    await _setup(hass, entry, readings=BEDROOM_READINGS)

    # Found through the registry rather than by guessing an entity_id: the
    # generated id depends on the device and area names, and the guard works
    # on config_entry_id anyway, so that is what the test should follow.
    entity_registry = er.async_get(hass)
    ours = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert ours, "the platform should have created entities for the room"
    target = ours[0].entity_id

    # Put our own entity in the mapped area, which is the situation that
    # would otherwise loop.
    entity_registry.async_update_entity(target, area_id=bedroom.id)
    await hass.async_block_till_done()

    collector = entry.runtime_data
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.put_rooms",
        AsyncMock(return_value=[]),
    ):
        await collector.async_resolve(push_rooms=False)
    assert target not in collector.tracked

    # Renaming it does not change that: the guard is not a name convention.
    renamed = "sensor.totally_innocent"
    entity_registry.async_update_entity(target, new_entity_id=renamed)
    await hass.async_block_till_done()
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.put_rooms",
        AsyncMock(return_value=[]),
    ):
        await collector.async_resolve(push_rooms=False)
    assert renamed not in collector.tracked


async def test_a_foreign_sensor_in_the_same_area_is_still_uploaded(
    hass: HomeAssistant,
):
    """The guard must exclude only our own entities.

    If it over-matched, a user's real sensor in a mapped area would stop
    being reported and the integration would quietly do nothing.
    """
    area_registry = ar.async_get(hass)
    bedroom = area_registry.async_create("Bedroom")
    entry = _entry(hass, areas={bedroom.id: "bedroom"})
    await _setup(hass, entry, readings=BEDROOM_READINGS)

    entity_registry = er.async_get(hass)
    foreign = entity_registry.async_get_or_create(
        "sensor",
        "demo",
        "their_thermometer",
        suggested_object_id="their_thermometer",
        original_device_class="temperature",
        unit_of_measurement="°C",
    )
    entity_registry.async_update_entity(foreign.entity_id, area_id=bedroom.id)
    hass.states.async_set(
        foreign.entity_id,
        "20.5",
        {"device_class": "temperature", "unit_of_measurement": "°C"},
    )
    await hass.async_block_till_done()

    collector = entry.runtime_data
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.put_rooms",
        AsyncMock(return_value=[]),
    ):
        await collector.async_resolve(push_rooms=False)

    assert foreign.entity_id in collector.tracked


async def test_a_recommendation_is_fired_as_an_event(hass: HomeAssistant):
    """Layer one of D7: every room recommendation becomes an event users can
    automate on with standard Home Assistant tooling."""
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry)
    collector = entry.runtime_data

    events = async_capture_events(hass, EVENT_RECOMMENDATION)
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(
            return_value={
                "accepted": 0,
                "rooms": [],
                "recommendations": [
                    {
                        "id": "MP02",
                        "room": "home_living_room",
                        "parameter": "CO2",
                        "priority": "high",
                        "status": "bad",
                        "title": "Heavy air",
                        "message": "Open a window.",
                    }
                ],
            }
        ),
    ):
        await collector.async_flush()
        await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["id"] == "MP02"
    assert events[0].data["priority"] == "high"
    assert events[0].data["room"] == "home_living_room"


async def test_the_same_recommendation_is_not_re_fired_every_flush(
    hass: HomeAssistant,
):
    """The backend serves these from a cache that outlives a flush, so the
    same one comes back on every upload. Re-firing would make any automation
    built on it run every interval."""
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry)
    collector = entry.runtime_data
    payload = {
        "accepted": 0,
        "rooms": [],
        "recommendations": [{"id": "MP02", "priority": "high"}],
    }

    events = async_capture_events(hass, EVENT_RECOMMENDATION)
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(return_value=payload),
    ):
        await collector.async_flush()
        await collector.async_flush()
        await collector.async_flush()
        await hass.async_block_till_done()

    assert len(events) == 1


async def test_a_recommendation_that_clears_and_returns_fires_again(
    hass: HomeAssistant,
):
    """Which is what an automation wants: the condition genuinely recurred."""
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry)
    collector = entry.runtime_data
    with_rec = {
        "accepted": 0,
        "rooms": [],
        "recommendations": [{"id": "MP02", "priority": "high"}],
    }
    without = {"accepted": 0, "rooms": [], "recommendations": []}

    events = async_capture_events(hass, EVENT_RECOMMENDATION)
    for payload in (with_rec, without, with_rec):
        with patch(
            "custom_components.kota_ha.api.KotaApiClient.ingest",
            AsyncMock(return_value=payload),
        ):
            await collector.async_flush()
    await hass.async_block_till_done()

    assert len(events) == 2


async def test_an_action_class_recommendation_is_fired_like_any_other(
    hass: HomeAssistant,
):
    """D8: the action class drives automation and never reaches the phone,
    so this channel is the only place it appears."""
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry)
    collector = entry.runtime_data

    events = async_capture_events(hass, EVENT_RECOMMENDATION)
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(
            return_value={
                "accepted": 0,
                "rooms": [],
                "recommendations": [
                    {"id": "MPA01", "priority": "action", "parameter": "CO2"}
                ],
            }
        ),
    ):
        await collector.async_flush()
        await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["priority"] == "action"


@pytest.mark.parametrize(
    "recommendations",
    ["nope", None, [{"no_id": 1}], ["string"], [None]],
)
async def test_malformed_recommendations_fire_nothing(
    hass: HomeAssistant, recommendations
):
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry)
    collector = entry.runtime_data

    events = async_capture_events(hass, EVENT_RECOMMENDATION)
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(
            return_value={
                "accepted": 0,
                "rooms": [],
                "recommendations": recommendations,
            }
        ),
    ):
        await collector.async_flush()
        await hass.async_block_till_done()

    assert events == []


async def test_a_newly_reported_parameter_gets_an_entity_without_a_reload(
    hass: HomeAssistant,
):
    """A box swapped for one that also measures sound should show up.

    Tracking seen rooms rather than seen (room, parameter) pairs meant the
    room was already known, so no further entity was ever created for it.
    """
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry, readings=BEDROOM_READINGS)
    before = {
        item.entity_id
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }
    assert not any(e.endswith("_co2") for e in before)

    collector = entry.runtime_data
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(
            return_value={
                "accepted": 0,
                "recommendations": [],
                "rooms": [
                    {
                        "room_key": "bedroom",
                        "readings": {
                            "temperature": 21.4,
                            "humidity": 44.0,
                            "noise": 31.0,
                            "co2": 620.0,
                        },
                    }
                ],
            }
        ),
    ):
        await collector.async_flush()
        await hass.async_block_till_done()

    after = {
        item.entity_id
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }
    assert any(e.endswith("_co2") for e in after)
    # And nothing was duplicated.
    assert before < after


async def _flush_with(hass: HomeAssistant, collector, recommendations) -> None:
    payload = {"accepted": 0, "rooms": [], "recommendations": recommendations}
    with patch(
        "custom_components.kota_ha.api.KotaApiClient.ingest",
        AsyncMock(return_value=payload),
    ):
        await collector.async_flush()
        await hass.async_block_till_done()


async def test_a_lasting_problem_keeps_being_considered_for_action(
    hass: HomeAssistant,
):
    """One event, but the action gets another chance on every flush. Its own
    limits decide whether it runs."""
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry)
    collector = entry.runtime_data
    collector.actions.async_consider = AsyncMock()
    events = async_capture_events(hass, EVENT_RECOMMENDATION)

    for _ in range(3):
        await _flush_with(hass, collector, [{"id": "MPA01"}])

    assert len(events) == 1
    assert collector.actions.async_consider.await_count == 3


async def test_not_known_is_not_the_same_as_all_clear(hass: HomeAssistant):
    """The backend answers null when it cannot tell. Treating that as clear
    would announce every problem again once it recovers."""
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry)
    collector = entry.runtime_data
    collector.actions.async_consider = AsyncMock()
    events = async_capture_events(hass, EVENT_RECOMMENDATION)

    for recommendations in ([{"id": "MPA01"}], None, [{"id": "MPA01"}]):
        await _flush_with(hass, collector, recommendations)

    assert len(events) == 1
    assert collector.actions.async_consider.await_count == 2


async def test_the_same_problem_in_two_rooms_is_two_events(hass: HomeAssistant):
    entry = _entry_with_a_room(hass)
    await _setup(hass, entry)
    collector = entry.runtime_data
    collector.actions.async_consider = AsyncMock()
    events = async_capture_events(hass, EVENT_RECOMMENDATION)
    here = {
        "id": "MPA01",
        "key": "MPA01@7",
        "room_id": 7,
        "room_name": "Master",
        "room_type": "bedroom",
        "room_key": "bedroom",
    }
    box_only = {**here, "key": "MPA01@9", "room_id": 9, "room_key": None}

    await _flush_with(hass, collector, [here])
    await _flush_with(hass, collector, [here, box_only])

    area = ar.async_get(hass).async_get_area_by_name("Bedroom")
    assert [(e.data["room_id"], e.data["area_id"]) for e in events] == [
        (7, area.id),
        (9, None),
    ]
    assert events[0].data["id"] == "MPA01"
    assert events[0].data["room_name"] == "Master"
    # The action is told the area too.
    considered = collector.actions.async_consider.await_args_list[0].args[0]
    assert considered["area_id"] == area.id
