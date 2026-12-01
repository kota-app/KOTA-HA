"""Serves the pairing QR code as a PNG.

The QR is a convenience wrapper around the pairing code, never a replacement
for it. The code is always shown as text in the same step, so if the image
cannot be rendered, the camera is broken, or the user is reading the screen
over SSH, the flow still completes by typing eight characters.

That ordering is why this is served from an HTTP view rather than embedded as
a `data:` URI. Config-flow descriptions support markdown images with a
server-relative path - core does this itself for the Hue setup image - whereas
a data URI is undocumented and at the mercy of the frontend's markdown
sanitizer. If a future sanitizer change breaks the image, this degrades to
"type the code", not "integration broken".
"""

from __future__ import annotations

import logging
import secrets
import time
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

QR_DATA_KEY = "qr_codes"
VIEW_REGISTERED_KEY = "qr_view_registered"

# The pairing code is valid for ten minutes; the image outlives it slightly so
# a user who is mid-scan when it expires sees the backend's answer rather than
# a broken image.
QR_TTL = 15 * 60


def pairing_uri(code: str) -> str:
    """What the QR encodes: the same code the user could type.

    Uses the KOTA app's own deep-link scheme, which is registered natively on
    both platforms. That means a scan taken with the phone's ordinary camera
    app opens KOTA at the pairing step, rather than finding no handler - and
    the in-app scanner reads exactly the same string.
    """
    return f"com.kota.app://pair?code={code}"


def async_register_view(hass: HomeAssistant) -> None:
    """Register the view once, the first time a flow needs it.

    Config flows run before there is a config entry, so this cannot live in
    async_setup_entry.
    """
    store = hass.data.setdefault(DOMAIN, {})
    if store.get(VIEW_REGISTERED_KEY):
        return
    hass.http.register_view(KotaQrView())
    store[VIEW_REGISTERED_KEY] = True


def async_create_qr(hass: HomeAssistant, code: str) -> str | None:
    """Make a QR for `code` available, returning its path.

    Returns None when segno is unavailable, which callers treat as "show the
    code without a picture" rather than as a failure.
    """
    try:
        import segno  # noqa: F401  (imported for the availability check)
    except ImportError:
        _LOGGER.warning(
            "segno is not installed, so the pairing QR code cannot be drawn. "
            "The pairing code itself is shown as text and works the same way"
        )
        return None

    async_register_view(hass)
    store = hass.data.setdefault(DOMAIN, {}).setdefault(QR_DATA_KEY, {})
    _purge(store)

    token = secrets.token_urlsafe(16)
    store[token] = {"payload": pairing_uri(code), "expires": time.time() + QR_TTL}
    return f"/api/{DOMAIN}/qr/{token}"


def async_release_qr(hass: HomeAssistant, path: str | None) -> None:
    """Drop a QR once its flow has finished, so the image stops resolving."""
    if not path:
        return
    store = hass.data.get(DOMAIN, {}).get(QR_DATA_KEY)
    if not store:
        return
    store.pop(path.rsplit("/", 1)[-1], None)


def _purge(store: dict[str, dict[str, Any]]) -> None:
    now = time.time()
    for token in [t for t, item in store.items() if item["expires"] < now]:
        store.pop(token, None)


class KotaQrView(HomeAssistantView):
    """Serves one in-progress flow's pairing QR."""

    url = f"/api/{DOMAIN}/qr/{{token}}"
    name = f"api:{DOMAIN}:qr"
    # The config flow page is rendered before anyone is authenticated against
    # this integration, so the view cannot require auth. What it exposes is
    # bounded: a random token, valid for minutes, that returns a picture of a
    # code the same user is already being shown as text.
    requires_auth = False

    async def get(self, request: web.Request, token: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        store = hass.data.get(DOMAIN, {}).get(QR_DATA_KEY, {})
        item = store.get(token)
        if item is None or item["expires"] < time.time():
            store.pop(token, None)
            raise web.HTTPNotFound

        png = await hass.async_add_executor_job(_render, item["payload"])
        if png is None:
            raise web.HTTPNotFound
        return web.Response(
            body=png,
            content_type="image/png",
            # Short-lived and flow-specific: never worth caching.
            headers={"Cache-Control": "no-store"},
        )


def _render(payload: str) -> bytes | None:
    """Draw the QR. Runs in the executor - segno is CPU work, not I/O."""
    import io

    try:
        import segno
    except ImportError:
        return None

    buffer = io.BytesIO()
    # Scale 6 is readable by a phone from a laptop screen without making the
    # config-flow dialog scroll.
    segno.make(payload, error="m").save(buffer, kind="png", scale=6, border=2)
    return buffer.getvalue()
