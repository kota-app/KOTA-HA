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
from homeassistant.helpers.selector import (
    AreaSelector,
    AreaSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .api import KotaApiClient, KotaApiError
from .qr import async_create_qr, async_release_qr
from .const import (
    CONF_AREAS,
    CONF_BASE_URL,
    CONF_FLUSH_INTERVAL,
    CONF_INSTALLATION_ID,
    CONF_TOKEN,
    DEFAULT_BASE_URL,
    DEFAULT_FLUSH_INTERVAL,
    DEFAULT_ROOM_TYPE,
    DOMAIN,
    MAX_FLUSH_INTERVAL,
    MIN_FLUSH_INTERVAL,
    PAIRING_FAST_UNTIL,
    PAIRING_MEDIUM_UNTIL,
    PAIRING_POLL_FAST,
    PAIRING_POLL_MEDIUM,
    PAIRING_POLL_SLOW,
    ROOM_TYPES,
    SUBENTRY_TYPE_ROOM,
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
            await self.async_set_unique_id(self._installation_id)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title="KOTA",
                data={
                    CONF_BASE_URL: self._base_url,
                    CONF_INSTALLATION_ID: self._installation_id,
                    CONF_TOKEN: self._token,
                    CONF_AREAS: areas,
                },
                options={CONF_FLUSH_INTERVAL: DEFAULT_FLUSH_INTERVAL},
            )

        return self.async_show_form(
            step_id="rooms", data_schema=_area_schema({})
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
        return {SUBENTRY_TYPE_ROOM: RoomSubentryFlow}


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


class KotaHaOptionsFlow(OptionsFlow):
    """Re-map areas and change how often readings are sent."""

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
            return self.async_create_entry(
                data={
                    CONF_FLUSH_INTERVAL: user_input.get(
                        CONF_FLUSH_INTERVAL, DEFAULT_FLUSH_INTERVAL
                    )
                }
            )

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
