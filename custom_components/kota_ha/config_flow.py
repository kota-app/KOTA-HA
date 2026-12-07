"""Config flow: pair with KOTA, then say which rooms to report."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.selector import (
    AreaSelector,
    AreaSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.helpers.translation import async_get_translations

from .actions import action_limits, room_overrides
from .api import KotaApiClient, KotaApiError
from .qr import async_create_qr, async_release_qr
from .const import (
    ACTION_TYPES,
    CONF_ACTION,
    CONF_ACTION_LIMITS,
    CONF_ACTIONS,
    CONF_AREAS,
    CONF_BASE_URL,
    CONF_FLUSH_INTERVAL,
    CONF_INSTALLATION_ID,
    CONF_ROOM_ID,
    CONF_ROOM_LINKS,
    CONF_ROOM_NAME,
    CONF_TARGET,
    CONF_TOKEN,
    DEFAULT_BASE_URL,
    DEFAULT_FLUSH_INTERVAL,
    DEFAULT_ROOM_TYPE,
    DOMAIN,
    LIMIT_DAILY_CAP,
    LIMIT_INTERVAL,
    MAX_ACTION_DAILY_CAP,
    MAX_ACTION_INTERVAL_MINUTES,
    MAX_FLUSH_INTERVAL,
    MIN_ACTION_DAILY_CAP,
    MIN_ACTION_INTERVAL_MINUTES,
    MIN_FLUSH_INTERVAL,
    PAIRING_FAST_UNTIL,
    PAIRING_MEDIUM_UNTIL,
    PAIRING_POLL_FAST,
    PAIRING_POLL_MEDIUM,
    PAIRING_POLL_SLOW,
    ROOM_LINK_NEW,
    ROOM_TYPES,
    SUBENTRY_TYPE_ROOM,
    SUBENTRY_TYPE_ROOM_ACTION,
    SUPPORTED_DEVICE_CLASSES,
)

_LOGGER = logging.getLogger(__name__)

VERSION = 1

# Integration version reported to the backend, which stores it so a support
# question can start from what the installation is actually running.
PLUGIN_VERSION = "0.1.0"


def _room_type_selector() -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=room_type, label=room_type)
                for room_type in ROOM_TYPES
            ],
            mode=SelectSelectorMode.DROPDOWN,
            translation_key="room_type",
        )
    )


class KotaHaConfigFlow(ConfigFlow, domain=DOMAIN):
    """Pair an installation, then map rooms."""

    VERSION = VERSION

    def __init__(self) -> None:
        self._client: KotaApiClient | None = None
        self._base_url = DEFAULT_BASE_URL
        self._installation_id: str | None = None
        self._pairing_code: str | None = None
        self._temp_token: str | None = None
        self._token: str | None = None
        self._pair_task: asyncio.Task | None = None
        self._pair_error: str | None = None
        self._qr_path: str | None = None
        self._areas: dict[str, str] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask where the backend is, then start pairing."""
        if user_input is not None:
            self._base_url = user_input.get(CONF_BASE_URL, DEFAULT_BASE_URL)
            self._client = KotaApiClient(self.hass, self._base_url)
            try:
                registration = await self._client.register(HA_VERSION, PLUGIN_VERSION)
            except KotaApiError as err:
                _LOGGER.error("Could not start pairing: %s", err)
                return self.async_show_form(
                    step_id="user",
                    data_schema=self._user_schema(),
                    errors={"base": "cannot_connect"},
                )
            self._installation_id = registration["installation_id"]
            self._pairing_code = registration["pairing_code"]
            self._temp_token = registration["temp_token"]
            self._qr_path = async_create_qr(self.hass, self._pairing_code)
            return await self.async_step_pair()

        return self.async_show_form(step_id="user", data_schema=self._user_schema())

    def _user_schema(self) -> vol.Schema:
        return vol.Schema(
            {vol.Optional(CONF_BASE_URL, default=DEFAULT_BASE_URL): str}
        )

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the code and wait for the user to enter it in the KOTA app."""
        if self._pair_task is None:
            self._pair_task = self.hass.async_create_task(self._wait_for_link())

        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="pair",
                progress_action="wait_for_link",
                progress_task=self._pair_task,
                description_placeholders={
                    "code": self._pairing_code or "",
                    # Empty when segno is missing, so the step renders as the
                    # code alone rather than a broken image.
                    "qr": f"![]({self._qr_path})" if self._qr_path else "",
                },
            )

        self._pair_task = None
        async_release_qr(self.hass, self._qr_path)
        self._qr_path = None
        if self._pair_error:
            return self.async_show_progress_done(next_step_id="pair_failed")
        if self.source == SOURCE_REAUTH:
            # Re-pairing mints a new installation, so the entry's id and token
            # both move. The room configuration is left alone: the user
            # re-authorised the same house, not a different one.
            return self.async_show_progress_done(next_step_id="reauth_done")
        return self.async_show_progress_done(next_step_id="rooms")

    async def async_step_reauth_done(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assert self._installation_id and self._token
        return self.async_update_reload_and_abort(
            self._get_reauth_entry(),
            unique_id=self._installation_id,
            data_updates={
                CONF_INSTALLATION_ID: self._installation_id,
                CONF_TOKEN: self._token,
                CONF_BASE_URL: self._base_url,
            },
            reason="reauth_successful",
        )

    async def _wait_for_link(self) -> None:
        """Poll until the app links this installation, then take the token.

        Polling eases off deliberately. A ten-minute window polled every three
        seconds is 200 requests, which would spend most of an installation's
        hourly budget before it has sent a single reading.
        """
        assert self._client and self._temp_token
        waited = 0.0
        while waited < 600:
            try:
                if await self._client.pairing_status(self._temp_token):
                    result = await self._client.exchange_token(self._temp_token)
                    self._token = result["token"]
                    return
            except KotaApiError as err:
                # Includes the 404 the backend returns once the pairing
                # session has expired, which ends the wait rather than
                # spinning for the rest of the window.
                self._pair_error = str(err)
                return

            if waited < PAIRING_FAST_UNTIL:
                delay = PAIRING_POLL_FAST
            elif waited < PAIRING_MEDIUM_UNTIL:
                delay = PAIRING_POLL_MEDIUM
            else:
                delay = PAIRING_POLL_SLOW
            await asyncio.sleep(delay)
            waited += delay

        self._pair_error = "timeout"

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """KOTA stopped accepting our token - usually revoked from the app."""
        self._base_url = entry_data.get(CONF_BASE_URL, DEFAULT_BASE_URL)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pair again, keeping the rooms already configured."""
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm", data_schema=vol.Schema({})
            )
        self._client = KotaApiClient(self.hass, self._base_url)
        try:
            registration = await self._client.register(HA_VERSION, PLUGIN_VERSION)
        except KotaApiError as err:
            _LOGGER.error("Could not start re-pairing: %s", err)
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=vol.Schema({}),
                errors={"base": "cannot_connect"},
            )
        self._installation_id = registration["installation_id"]
        self._pairing_code = registration["pairing_code"]
        self._temp_token = registration["temp_token"]
        self._qr_path = async_create_qr(self.hass, self._pairing_code)
        return await self.async_step_pair()

    async def async_step_pair_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The code expired or the backend refused. Offer another go."""
        if user_input is not None:
            self._pair_error = None
            return await self.async_step_user({CONF_BASE_URL: self._base_url})
        return self.async_show_form(
            step_id="pair_failed",
            data_schema=vol.Schema({}),
            description_placeholders={"error": self._pair_error or "unknown"},
        )

    async def async_step_rooms(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Map Home Assistant areas to room types.

        One selector per room type rather than one per area: a house has more
        areas than room types, and this way the fields are a fixed set whose
        labels can be translated without changing the schema.
        """
        if user_input is not None:
            areas: dict[str, str] = {}
            for room_type in ROOM_TYPES:
                for area_id in user_input.get(f"area_{room_type}", []) or []:
                    # First mapping wins if someone lists an area twice.
                    areas.setdefault(area_id, room_type)

            assert self._installation_id and self._token
            # Claimed here rather than at entry creation, because the room
            # picker below is an async step in between and a second flow for
            # the same installation must be stopped before it gets that far.
            await self.async_set_unique_id(self._installation_id)
            self._abort_if_unique_id_configured()
            self._areas = areas
            return await self.async_step_link_rooms()

        return self.async_show_form(
            step_id="rooms", data_schema=_area_schema({})
        )

    async def async_step_link_rooms(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Point each mapped area at a KOTA room, or let one be made for it.

        This is what puts a Sensor Box and the Home Assistant sensors in the
        same physical room into one KOTA room. The default is always "create
        a new room", so a user who does not care is never made to choose.

        The step is skipped entirely when the account has no rooms yet, which
        is the normal case at first setup - there is nothing to link to, and
        an empty picker would be a worse experience than silence. The options
        flow offers the same choice later, which is where it usually matters.
        """
        link_fields = _link_fields(self.hass, self._areas)
        if user_input is not None:
            return self._finish(_links_from_input(user_input, link_fields))

        if not link_fields:
            return self._finish({})

        rooms = await self._fetch_available_rooms()
        if not rooms:
            return self._finish({})

        return self.async_show_form(
            step_id="link_rooms",
            data_schema=_link_schema(link_fields, rooms, {}),
        )

    async def _fetch_available_rooms(self) -> list[dict[str, Any]]:
        """The account's existing rooms, or an empty list if they cannot be
        fetched.

        A failure here must not block setup: the areas are already mapped and
        the backend will create a room for each, which is exactly what the
        default choice does anyway.
        """
        assert self._client is not None and self._token is not None
        self._client.set_token(self._token)
        try:
            return await self._client.available_rooms()
        except KotaApiError as error:
            _LOGGER.debug("Could not list existing KOTA rooms: %s", error)
            return []

    def _finish(self, room_links: dict[str, int]) -> ConfigFlowResult:
        assert self._installation_id and self._token
        return self.async_create_entry(
            title="KOTA",
            data={
                CONF_BASE_URL: self._base_url,
                CONF_INSTALLATION_ID: self._installation_id,
                CONF_TOKEN: self._token,
                CONF_AREAS: self._areas,
                CONF_ROOM_LINKS: room_links,
            },
            options={CONF_FLUSH_INTERVAL: DEFAULT_FLUSH_INTERVAL},
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> KotaHaOptionsFlow:
        return KotaHaOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {
            SUBENTRY_TYPE_ROOM: RoomSubentryFlow,
            SUBENTRY_TYPE_ROOM_ACTION: RoomActionSubentryFlow,
        }


def _area_schema(existing: dict[str, str]) -> vol.Schema:
    """One multi-area selector per room type, pre-filled from `existing`."""
    fields: dict[Any, Any] = {}
    for room_type in ROOM_TYPES:
        selected = [
            area_id
            for area_id, mapped in existing.items()
            if mapped == room_type
        ]
        fields[
            vol.Optional(f"area_{room_type}", default=selected)
        ] = AreaSelector(AreaSelectorConfig(multiple=True))
    return vol.Schema(fields)


def _link_fields(hass: Any, areas: dict[str, str]) -> dict[str, str]:
    """Form field key -> area id, for each mapped area that still exists.

    The key is the area's own *name*, not its id. Home Assistant labels a
    field from `translations.<flow>.step.<step>.data.<key>`, and these keys
    are per-installation, so no translation can exist for them - Home
    Assistant then falls back to showing the raw key. A name therefore reads
    as a label; an area id reads as a 32-character hex string, which is what
    the first version of this step did and why it was unusable.

    Area names are unique in Home Assistant's registry, but a collision is
    disambiguated anyway rather than silently dropping a field: relying on
    somebody else's uniqueness rule to keep a form complete is a bad trade
    for three lines.
    """
    area_registry = ar.async_get(hass)
    fields: dict[str, str] = {}
    for area_id in areas:
        area = area_registry.async_get_area(area_id)
        if area is None:
            # Mapped area since deleted; nothing to ask about.
            continue
        key = area.name
        if key in fields:
            key = f"{area.name} ({area_id[:6]})"
        fields[key] = area_id
    return fields


def _link_schema(
    link_fields: dict[str, str],
    rooms: list[dict[str, Any]],
    existing: dict[str, int],
) -> vol.Schema:
    """One room selector per mapped area, labelled with the area's name.

    Room ids are rendered as strings: a SelectSelector's values are strings,
    and mixing an int option with the ROOM_LINK_NEW sentinel would not
    round-trip. `_links_from_input` converts back.
    """
    options = [
        SelectOptionDict(value=ROOM_LINK_NEW, label="Create a new room"),
        *(
            SelectOptionDict(value=str(room["id"]), label=str(room["name"]))
            for room in rooms
        ),
    ]

    fields: dict[Any, Any] = {}
    for key, area_id in link_fields.items():
        current = existing.get(area_id)
        # `default`, not description/suggested_value. suggested_value
        # *prefills the value* and overrides default, so the first version of
        # this step prefilled an area name into a selector whose only valid
        # values are a room id or the sentinel - showing neither the default
        # nor an existing link.
        fields[
            vol.Optional(
                key,
                default=str(current) if current is not None else ROOM_LINK_NEW,
            )
        ] = SelectSelector(
            SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
        )
    return vol.Schema(fields)


def _links_from_input(
    user_input: dict[str, Any], link_fields: dict[str, str]
) -> dict[str, int]:
    """area_id -> chosen room id, dropping every area left on "new".

    An unparsable value is dropped rather than guessed at: the consequence is
    a new room, which is the default anyway, where sending a bad id would
    make the backend reject the whole declaration.
    """
    links: dict[str, int] = {}
    for key, area_id in link_fields.items():
        raw = user_input.get(key)
        if raw is None or raw == ROOM_LINK_NEW:
            continue
        try:
            links[area_id] = int(raw)
        except (TypeError, ValueError):
            _LOGGER.debug("Ignoring unparsable room link %r for %s", raw, area_id)
    return links


def _target_selector() -> EntitySelector:
    return EntitySelector(EntitySelectorConfig(domain=["script", "scene"]))


def _whole_number(low: int, high: int, unit: str | None = None) -> vol.All:
    """A number box that yields an int; the selector itself returns floats."""
    config = NumberSelectorConfig(
        min=low, max=high, step=1, mode=NumberSelectorMode.BOX
    )
    if unit:
        config["unit_of_measurement"] = unit
    return vol.All(NumberSelector(config), vol.Coerce(int))


class KotaHaOptionsFlow(OptionsFlow):
    """Re-map areas, link them to KOTA rooms, and change the flush interval."""

    def __init__(self) -> None:
        self._areas: dict[str, str] = {}
        self._flush_interval = DEFAULT_FLUSH_INTERVAL
        self._actions: dict[str, str] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        if user_input is not None:
            areas: dict[str, str] = {}
            for room_type in ROOM_TYPES:
                for area_id in user_input.get(f"area_{room_type}", []) or []:
                    areas.setdefault(area_id, room_type)
            # Area mapping lives in data rather than options because it is
            # what the integration *is*, not a preference; the reload below
            # is what makes a change take effect.
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_AREAS: areas}
            )
            self._areas = areas
            self._flush_interval = user_input.get(
                CONF_FLUSH_INTERVAL, DEFAULT_FLUSH_INTERVAL
            )
            return await self.async_step_link_rooms()

        schema = _area_schema(entry.data.get(CONF_AREAS, {})).extend(
            {
                vol.Optional(
                    CONF_FLUSH_INTERVAL,
                    default=entry.options.get(
                        CONF_FLUSH_INTERVAL, DEFAULT_FLUSH_INTERVAL
                    ),
                ): vol.All(
                    vol.Coerce(int),
                    # The floor is the rate limit, not a preference: 15 s is
                    # exactly 240 requests an hour.
                    vol.Range(min=MIN_FLUSH_INTERVAL, max=MAX_FLUSH_INTERVAL),
                )
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

    async def async_step_link_rooms(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Point each mapped area at a KOTA room, or let one be made for it.

        This is the step that usually matters: rooms exist once the user has
        made them in the app, which is typically after the integration was
        first set up. It is how an area and a Sensor Box in the same physical
        room end up in one KOTA room.
        """
        entry = self.config_entry
        link_fields = _link_fields(self.hass, self._areas)
        if user_input is not None:
            self.hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    CONF_ROOM_LINKS: _links_from_input(user_input, link_fields),
                },
            )
            return await self.async_step_actions()

        rooms = await self._fetch_available_rooms()
        if not link_fields or not rooms:
            # Nothing to link to, so do not show an empty picker. Existing
            # links are left exactly as they were.
            return await self.async_step_actions()

        return self.async_show_form(
            step_id="link_rooms",
            data_schema=_link_schema(
                link_fields,
                rooms,
                entry.data.get(CONF_ROOM_LINKS, {}),
            ),
        )

    async def async_step_actions(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Opt in to letting KOTA act, by mapping an action to a script.

        Every action type is off until something is mapped to it, and the
        description says plainly that acting costs money - heating and
        cooling spend the user's, and a consent screen that does not mention
        that is not consent.

        The target is a script or scene rather than an entity-plus-service,
        so deciding *what* "lower the temperature" means stays with the
        person who owns the house. See actions.py.
        """
        entry = self.config_entry
        if user_input is not None:
            self._actions = {
                action: target
                for action in ACTION_TYPES
                if (target := user_input.get(f"action_{action}"))
            }
            return await self.async_step_action_limits()

        existing = entry.options.get(CONF_ACTIONS, {})
        fields: dict[Any, Any] = {}
        for action in ACTION_TYPES:
            current = existing.get(action) if isinstance(existing, dict) else None
            # suggested_value, not default: a default is put back when the
            # field is cleared, so an action could never be turned off again.
            key = vol.Optional(
                f"action_{action}", description={"suggested_value": current}
            )
            fields[key] = _target_selector()
        return self.async_show_form(
            step_id="actions", data_schema=vol.Schema(fields)
        )

    async def async_step_action_limits(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """How often each mapped action may run.

        Only asks about actions that can run, here or in a single room, and is
        skipped when none can.
        """
        in_one_room = {
            action
            for (_, action), target in room_overrides(self.config_entry).items()
            if target
        }
        active = [
            action
            for action in ACTION_TYPES
            if action in self._actions or action in in_one_room
        ]
        if user_input is None and active:
            fields: dict[Any, Any] = {}
            for action in active:
                interval, cap = action_limits(self.config_entry.options, action)
                fields[vol.Required(f"interval_{action}", default=interval)] = (
                    _whole_number(
                        MIN_ACTION_INTERVAL_MINUTES,
                        MAX_ACTION_INTERVAL_MINUTES,
                        "min",
                    )
                )
                fields[vol.Required(f"cap_{action}", default=cap)] = _whole_number(
                    MIN_ACTION_DAILY_CAP, MAX_ACTION_DAILY_CAP
                )
            return self.async_show_form(
                step_id="action_limits", data_schema=vol.Schema(fields)
            )

        answers = user_input or {}
        return self.async_create_entry(
            data={
                CONF_FLUSH_INTERVAL: self._flush_interval,
                CONF_ACTIONS: self._actions,
                CONF_ACTION_LIMITS: {
                    action: {
                        LIMIT_INTERVAL: answers[f"interval_{action}"],
                        LIMIT_DAILY_CAP: answers[f"cap_{action}"],
                    }
                    for action in active
                },
            }
        )

    async def _fetch_available_rooms(self) -> list[dict[str, Any]]:
        """The account's existing rooms, or empty if they cannot be fetched.

        A failure must not block saving the options the user already changed,
        so it degrades to "no picker" rather than an error.
        """
        entry = self.config_entry
        client = KotaApiClient(
            self.hass,
            entry.data[CONF_BASE_URL],
            token=entry.data[CONF_TOKEN],
        )
        try:
            return await client.available_rooms()
        except KotaApiError as error:
            _LOGGER.debug("Could not list existing KOTA rooms: %s", error)
            return []


class RoomSubentryFlow(ConfigSubentryFlow):
    """A custom room: a name, a room type and the sensors that report for it.

    This is what needs Home Assistant 2025.4 - config subentries are how a
    single integration entry can own a variable number of user-defined things.
    """

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self.async_step_room()

    async def async_step_room(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title=user_input["name"], data=user_input
            )
        return self.async_show_form(step_id="room", data_schema=_room_schema())

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(), subentry, data=user_input, title=user_input["name"]
            )
        return self.async_show_form(
            step_id="reconfigure", data_schema=_room_schema(subentry.data)
        )


class RoomActionSubentryFlow(ConfigSubentryFlow):
    """One room doing one action differently from the rest of the home.

    A subentry rather than another Configure screen, so Home Assistant lists
    these on the integration page with its own add, edit and delete.
    """

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        client = KotaApiClient(
            self.hass, entry.data[CONF_BASE_URL], token=entry.data[CONF_TOKEN]
        )
        try:
            rooms = await client.available_rooms()
        except KotaApiError as error:
            _LOGGER.debug("Could not list KOTA rooms: %s", error)
            return self.async_abort(reason="cannot_connect")
        if not rooms:
            return self.async_abort(reason="no_rooms")
        names = {str(room["id"]): str(room["name"]) for room in rooms}

        if user_input is not None:
            room, action = user_input[CONF_ROOM_ID], user_input[CONF_ACTION]
            unique_id = f"{room}_{action}"
            if any(
                subentry.unique_id == unique_id
                for subentry in entry.subentries.values()
            ):
                return self.async_abort(reason="already_configured")
            name = names.get(room, room)
            return self.async_create_entry(
                title=f"{name} · {await self._action_name(action)}",
                data={
                    CONF_ROOM_ID: int(room),
                    CONF_ROOM_NAME: name,
                    CONF_ACTION: action,
                    CONF_TARGET: user_input.get(CONF_TARGET),
                },
                unique_id=unique_id,
            )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ROOM_ID): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=value, label=label)
                                for value, label in names.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(CONF_ACTION): SelectSelector(
                        SelectSelectorConfig(
                            options=list(ACTION_TYPES),
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key="action",
                        )
                    ),
                    vol.Optional(CONF_TARGET): _target_selector(),
                }
            ),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change what runs. A different room or action is a different entry."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                data={**subentry.data, CONF_TARGET: user_input.get(CONF_TARGET)},
            )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_TARGET,
                        description={
                            "suggested_value": subentry.data.get(CONF_TARGET)
                        },
                    ): _target_selector()
                }
            ),
            description_placeholders={"name": subentry.title},
        )

    async def _action_name(self, action: str) -> str:
        """The action's name in the server's language, for the entry title."""
        translations = await async_get_translations(
            self.hass, self.hass.config.language, "selector", {DOMAIN}
        )
        return translations.get(
            f"component.{DOMAIN}.selector.action.options.{action}",
            action.replace("_", " "),
        )


def _room_schema(existing: dict[str, Any] | None = None) -> vol.Schema:
    existing = existing or {}
    return vol.Schema(
        {
            vol.Required("name", default=existing.get("name", "")): str,
            vol.Required(
                "room_type", default=existing.get("room_type", DEFAULT_ROOM_TYPE)
            ): _room_type_selector(),
            vol.Required(
                "entities", default=existing.get("entities", [])
            ): EntitySelector(
                EntitySelectorConfig(
                    domain="sensor",
                    device_class=sorted(SUPPORTED_DEVICE_CLASSES),
                    multiple=True,
                )
            ),
        }
    )
