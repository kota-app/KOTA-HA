"""Async client for the KOTA backend.

Every call maps a transport or HTTP failure onto one of the exceptions below,
so callers decide what to do from the exception type rather than by reading
status codes. That matters most in the collector, where the four outcomes need
genuinely different handling: back off, honour Retry-After, drop the batch, or
stop and ask the user to re-pair.
"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

# Generous: a large batch over a slow uplink should not be cut off, and the
# flush loop is not blocking anything the user is waiting for.
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class KotaApiError(Exception):
    """Base class: the request did not succeed."""


class KotaAuthError(KotaApiError):
    """401/403 - the token is not accepted and retrying will not help.

    The installation was revoked from the app, or the box was re-paired
    elsewhere. The caller stops flushing and asks Home Assistant to re-auth;
    it must not keep hammering an endpoint that is refusing it.
    """


class KotaRateLimited(KotaApiError):
    """429 - back off for at least `retry_after` seconds."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"Rate limited, retry after {retry_after}s")
        self.retry_after = retry_after


class KotaBadRequest(KotaApiError):
    """400 - this payload will never be accepted.

    Keeping it would poison the buffer: every later flush would fail on the
    same record. The caller drops the batch and carries on.
    """


class KotaServerError(KotaApiError):
    """5xx or a network failure - the batch is still good, try again later."""


class KotaApiClient:
    """Thin wrapper over the backend's /ha/* endpoints."""

    def __init__(
        self, hass: HomeAssistant, base_url: str, token: str | None = None
    ) -> None:
        self._hass = hass
        self._base_url = base_url.rstrip("/")
        self._token = token

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_token(self, token: str) -> None:
        self._token = token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        json: Any | None = None,
    ) -> Any:
        session = async_get_clientsession(self._hass)
        headers: dict[str, str] = {}
        bearer = token or self._token
        if bearer:
            # Bearer specifically: the rate limiter in front of the backend
            # keys off this header, so anything else shares one bucket per IP
            # with every other installation behind the same router.
            headers["Authorization"] = f"Bearer {bearer}"

        url = f"{self._base_url}{path}"
        try:
            async with session.request(
                method, url, json=json, headers=headers, timeout=REQUEST_TIMEOUT
            ) as response:
                if response.status in (401, 403):
                    raise KotaAuthError(f"{method} {path} rejected the token")
                if response.status == 429:
                    raise KotaRateLimited(_retry_after(response))
                if response.status == 400:
                    raise KotaBadRequest(await _error_message(response))
                if response.status >= 500:
                    raise KotaServerError(
                        f"{method} {path} returned {response.status}"
                    )
                if response.status >= 400:
                    # 404 and 409 reach here: real answers about state (a
                    # pairing session that expired, a token already
                    # exchanged), not transport failures.
                    raise KotaApiError(await _error_message(response))
                if response.content_type == "application/json":
                    return await response.json()
                return await response.text()
        except aiohttp.ClientError as err:
            raise KotaServerError(f"{method} {path} failed: {err}") from err
        except TimeoutError as err:
            raise KotaServerError(f"{method} {path} timed out") from err

    # --- pairing -------------------------------------------------------------

    async def register(
        self, ha_version: str, plugin_version: str
    ) -> dict[str, Any]:
        """Start pairing. Unauthenticated - there is no credential yet."""
        return await self._request(
            "POST",
            "/ha/register",
            json={"ha_version": ha_version, "plugin_version": plugin_version},
        )

    async def pairing_status(self, temp_token: str) -> bool:
        """True once the user has entered the code in the KOTA app."""
        result = await self._request(
            "GET", "/ha/pairing-status", token=temp_token
        )
        return bool(result.get("linked"))

    async def exchange_token(self, temp_token: str) -> dict[str, Any]:
        """Swap the pairing token for the permanent one. One-shot."""
        return await self._request("POST", "/ha/token", token=temp_token)

    # --- data ----------------------------------------------------------------

    async def available_rooms(self) -> list[dict[str, Any]]:
        """The KOTA rooms this installation's owner already has.

        Used by the config flow to offer linking an area to an existing room
        instead of always creating a new one - which is how a Sensor Box and
        the sensors in the same physical room end up in one room.
        """
        return await self._request("GET", "/ha/available-rooms")

    async def put_rooms(self, rooms: list[dict[str, Any]]) -> list[dict]:
        """Declare the installation's complete set of rooms.

        A replace rather than a merge: a room left out of this call is removed
        on the backend, which is what lets a user delete a room by changing
        their Home Assistant areas.
        """
        return await self._request("POST", "/ha/rooms", json=rooms)

    async def readings(self) -> list[dict[str, Any]]:
        """Current Sensor Box readings per room.

        Only for the first fetch at startup and after a reconfigure - the
        ingest response carries these the rest of the time. Polling this on a
        timer would collide with the rate limit.
        """
        return await self._request("GET", "/ha/readings")

    async def ingest(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        """Send a batch of readings.

        The backend takes the batch whole or refuses it with a 400 naming the
        first bad record - there is no partial acceptance to reconcile.
        """
        return await self._request("POST", "/ha/ingest", json=records)


def _retry_after(response: aiohttp.ClientResponse) -> int:
    """Seconds to wait, from the header if the server sent a usable one."""
    raw = response.headers.get("Retry-After")
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            # Retry-After may also be an HTTP date. Not worth parsing for a
            # value we only use as a backoff floor.
            _LOGGER.debug("Unparseable Retry-After: %s", raw)
    return 60


async def _error_message(response: aiohttp.ClientResponse) -> str:
    """The backend's own explanation, which names the offending record."""
    try:
        body = await response.json()
    except (aiohttp.ClientError, ValueError):
        return f"HTTP {response.status}"
    if isinstance(body, dict) and "message" in body:
        return f"HTTP {response.status}: {body['message']}"
    return f"HTTP {response.status}"
