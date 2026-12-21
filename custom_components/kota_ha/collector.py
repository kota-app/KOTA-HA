"""Watches the tracked sensors and ships their readings to KOTA.

Every state change of a tracked entity becomes one record. Records are
buffered and flushed on a timer rather than sent as they arrive, because the
backend allows 240 requests an hour per installation: a chatty house has to
produce *larger batches*, never more requests.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
)
from homeassistant.util import dt as dt_util

from .actions import ActionRunner
from .api import (
    KotaApiClient,
    KotaApiError,
    KotaAuthError,
    KotaBadRequest,
    KotaRateLimited,
    KotaServerError,
)
from .const import (
    EVENT_RECOMMENDATION,
    BACKOFF_JITTER,
    BACKOFF_MAX,
    BACKOFF_START,
    BUFFER_CAP,
    MAX_BATCH,
    REFUSAL_LIMIT,
    REGISTRY_DEBOUNCE,
    REPEAT_AFTER,
    REPEAT_MAX_AGE,
)
from .rooms import Resolution, TrackedEntity, resolve

_LOGGER = logging.getLogger(__name__)

# States that are not readings. Dropping them here rather than sending them
# keeps the batch free of records the backend would refuse outright.
NON_NUMERIC_STATES = frozenset({"unknown", "unavailable", "none", ""})


class Collector:
    """Owns the listener, the buffer and the flush loop for one installation."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: KotaApiClient,
        flush_interval: int,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.flush_interval = flush_interval

        self._buffer: deque[dict[str, Any]] = deque(maxlen=BUFFER_CAP)
        # entity_id -> when a reading of it was last buffered.
        self._recorded_at: dict[str, datetime] = {}
        # room_key -> parameter -> value, as last reported by the backend.
        # Only Sensor Box data: Home Assistant's own sensors are not sent
        # back, so these never feed on themselves.
        self.room_readings: dict[str, dict[str, float | None]] = {}
        self._readings_listeners: list[CALLBACK_TYPE] = []
        # Recommendation keys already fired as events, so the same one is not
        # re-fired on every flush. The backend re-sends them from cache.
        self._fired_recommendations: set[str] = set()
        # Layer two of D7. Does nothing until the user maps an action type to
        # a script, which is the default state.
        self.actions = ActionRunner(hass, entry)
        self._resolution = Resolution()
        self._unsub_states = None
        self._unsub_timer = None
        self._unsub_registry: list = []
        self._debounce_handle = None
        self._flush_lock = asyncio.Lock()
        self._backoff = 0
        self._stopped = False
        # Refusals in a row with no specific handling; see REFUSAL_LIMIT.
        self._refusals = 0
        # Whether the current streak of unexpected flush errors has been
        # logged, so it is logged once with its traceback rather than every
        # interval while it lasts.
        self._failure_logged = False

        # Diagnostics. Counters rather than log lines, so a sensor that is
        # unavailable half the time does not fill the log.
        self.dropped_overflow = 0
        self.dropped_non_numeric = 0
        self.sent = 0
        self.last_error: str | None = None
        self._logged_skips: set[str] = set()

    # --- lifecycle -----------------------------------------------------------

    async def async_start(self) -> None:
        await self.async_resolve(push_rooms=True)
        self._subscribe_registries()
        self._schedule_flush(self.flush_interval)

    async def async_stop(self) -> None:
        self._stopped = True
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        if self._debounce_handle:
            self._debounce_handle()
            self._debounce_handle = None
        for unsub in self._unsub_registry:
            unsub()
        self._unsub_registry = []
        # One last attempt, so stopping Home Assistant cleanly does not
        # discard what is already buffered.
        await self.async_flush()

    # --- resolution ----------------------------------------------------------

    async def async_resolve(self, *, push_rooms: bool) -> None:
        """Re-read the registries and re-point the state listener."""
        # Called on the event loop on purpose: the registries are not
        # thread-safe, and reading them is cheap.
        resolution = resolve(self.hass, self.entry)
        self._resolution = resolution

        for entity_id in resolution.skipped:
            if entity_id not in self._logged_skips:
                self._logged_skips.add(entity_id)
                _LOGGER.info(
                    "Skipping %s: no supported device_class, and its unit is not "
                    "one that can be mapped safely. Set a device class for it in "
                    "Home Assistant to include it",
                    entity_id,
                )

        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None
        if resolution.entities:
            # Track exactly the entities we care about rather than listening
            # to every state change in the house: an unrelated chatty
            # integration should cost us nothing.
            self._unsub_states = async_track_state_change_event(
                self.hass, list(resolution.entities), self._handle_state_change
            )

        _LOGGER.debug(
            "Tracking %d entities across %d rooms (%d skipped)",
            len(resolution.entities),
            len(resolution.rooms),
            len(resolution.skipped),
        )

        if push_rooms and resolution.rooms:
            try:
                await self.client.put_rooms(resolution.room_payload())
            except KotaAuthError as err:
                _LOGGER.warning("KOTA rejected the token while declaring rooms: %s", err)
                self.entry.async_start_reauth(self.hass)
            except Exception as err:  # noqa: BLE001 - logged and retried later
                _LOGGER.warning("Could not declare rooms: %s", err)

    def _subscribe_registries(self) -> None:
        """Re-resolve when areas, devices or entities change.

        Moving a sensor to another room should work without restarting Home
        Assistant. These events arrive in bursts - renaming an area emits one
        per affected entity - so the work is debounced.
        """
        for signal in (
            ar.EVENT_AREA_REGISTRY_UPDATED,
            dr.EVENT_DEVICE_REGISTRY_UPDATED,
            er.EVENT_ENTITY_REGISTRY_UPDATED,
        ):
            self._unsub_registry.append(
                self.hass.bus.async_listen(signal, self._handle_registry_event)
            )

    @callback
    def _handle_registry_event(self, _event: Event) -> None:
        if self._debounce_handle:
            self._debounce_handle()
        self._debounce_handle = async_call_later(
            self.hass, REGISTRY_DEBOUNCE, self._debounced_resolve
        )

    async def _debounced_resolve(self, _now: datetime) -> None:
        self._debounce_handle = None
        await self.async_resolve(push_rooms=True)

    # --- collection ----------------------------------------------------------

    @callback
    def _handle_state_change(self, event: Event[EventStateChangedData]) -> None:
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        tracked = self._resolution.entities.get(new_state.entity_id)
        if tracked is None:
            return

        raw = (new_state.state or "").strip()
        if raw.lower() in NON_NUMERIC_STATES:
            self.dropped_non_numeric += 1
            return
        try:
            value = float(raw)
        except ValueError:
            self.dropped_non_numeric += 1
            return
        self._record(
            tracked, new_state, value, new_state.last_updated or dt_util.utcnow()
        )

    def _repeat_steady_readings(self) -> None:
        """Buffer the current value of every sensor that has not changed lately."""
        now = dt_util.utcnow()
        for entity_id, tracked in self._resolution.entities.items():
            recorded_at = self._recorded_at.get(entity_id)
            if recorded_at and (now - recorded_at).total_seconds() < REPEAT_AFTER:
                continue
            state = self.hass.states.get(entity_id)
            if (
                state is None
                or state.state.strip().lower() in NON_NUMERIC_STATES
                or (now - state.last_reported).total_seconds() > REPEAT_MAX_AGE
            ):
                continue
            try:
                value = float(state.state)
            except ValueError:
                continue
            self._record(tracked, state, value, now)

    def _record(
        self, tracked: TrackedEntity, state: State, value: float, at: datetime
    ) -> None:
        self._recorded_at[tracked.entity_id] = dt_util.utcnow()
        if len(self._buffer) == BUFFER_CAP:
            # The deque drops the oldest for us; count it so the loss is
            # visible rather than silent. Recent readings are what the rules
            # need, so dropping the oldest is the right end to lose.
            self.dropped_overflow += 1

        self._buffer.append(
            {
                "entity_id": tracked.entity_id,
                "room_key": tracked.room_key,
                "device_class": tracked.device_class,
                "unit": tracked.unit or _unit_from(state),
                "value": value,
                "timestamp": at.isoformat(),
            }
        )

    # --- flushing ------------------------------------------------------------

    def _schedule_flush(self, delay: float) -> None:
        if self._stopped:
            return
        if self._unsub_timer:
            self._unsub_timer()
        self._unsub_timer = async_call_later(self.hass, delay, self._timer_flush)

    async def _timer_flush(self, _now: datetime) -> None:
        """Flush, and schedule the next flush whatever happens.

        The loop is the only thing that sends readings and receives the
        Sensor Box values and recommendations. An error escaping it used to
        stop all of that until the integration was reloaded.

        Not `finally`: a cancellation, which is how an unload stops this,
        must not schedule another flush.
        """
        self._unsub_timer = None
        try:
            await self.async_flush()
        except Exception as err:  # noqa: BLE001 - the loop must survive anything
            if not self._failure_logged:
                _LOGGER.exception("KOTA upload failed unexpectedly; will retry")
                self._failure_logged = True
            self._fail(f"unexpected error: {err!r}")
        self._schedule_flush(self._next_delay())

    def _next_delay(self) -> float:
        if not self._backoff:
            return self.flush_interval
        # Jitter spreads the herd: without it every installation that was
        # offline during a backend restart comes back in lockstep.
        jitter = self._backoff * BACKOFF_JITTER
        return self._backoff + random.uniform(-jitter, jitter)

    def _fail(self, reason: str, *, floor: int = 0) -> None:
        self.last_error = reason
        self._backoff = max(
            floor, min(BACKOFF_MAX, (self._backoff or BACKOFF_START // 2) * 2)
        )

    async def async_flush(self) -> None:
        """Send one batch, if there is anything to send."""
        if self._flush_lock.locked():
            # A previous flush is still in flight; its own completion
            # reschedules. Queueing another would multiply requests under
            # exactly the conditions the rate limit cares about.
            return
        async with self._flush_lock:
            self._repeat_steady_readings()
            if not self._buffer and not self._resolution.rooms:
                # Nothing to send *and* nothing to receive: with no rooms
                # declared there is no Sensor Box reading to come back, so
                # the heartbeat below would be 120 requests an hour of pure
                # noise for an installation nobody has finished configuring.
                self._backoff = 0
                return

            # An empty batch is otherwise still sent. POST /ha/ingest answers
            # with the Sensor Box readings for this installation's rooms, so
            # the flush is the transport both ways - skipping it when there
            # is nothing to upload would leave a quiet house never receiving
            # updates. One request per interval either way, so the rate
            # budget is unchanged.
            batch = [
                self._buffer.popleft()
                for _ in range(min(MAX_BATCH, len(self._buffer)))
            ]
            try:
                result = await self.client.ingest(batch)
            except KotaAuthError as err:
                # Put it back: the data is fine, the credential is not.
                self._requeue(batch)
                self._stopped = True
                # Ask Home Assistant to prompt for re-pairing. Raising
                # ConfigEntryAuthFailed here would only log a traceback:
                # Home Assistant turns that exception into a reauth flow when
                # it comes from setup or a coordinator, not from a timer
                # callback like this one.
                _LOGGER.warning(
                    "KOTA rejected the installation token, so uploading has "
                    "stopped and Home Assistant will ask you to pair again: %s",
                    err,
                )
                self.last_error = str(err)
                self.entry.async_start_reauth(self.hass)
                return
            except KotaRateLimited as err:
                self._requeue(batch)
                self._fail(f"rate limited, waiting {err.retry_after}s", floor=err.retry_after)
                return
            except KotaBadRequest as err:
                # Keeping this batch would poison the buffer: every later
                # flush would fail on the same record.
                _LOGGER.error(
                    "Backend refused a batch of %d readings and it will never "
                    "be accepted, so it has been dropped: %s",
                    len(batch),
                    err,
                )
                self.last_error = str(err)
                self._backoff = 0
                return
            except KotaServerError as err:
                self._requeue(batch)
                self._fail(str(err))
                _LOGGER.debug("Flush failed, will retry: %s", err)
                return
            except Exception as err:  # noqa: BLE001 - see _refused
                # KotaApiError for any answer without its own handling above
                # (404, 409, 413, 422...), or anything else the request
                # raised. Either may pass, as during a backend deploy, so the
                # batch is kept - up to a point.
                self._refused(batch, err)
                return

            self.sent += len(batch)
            self._backoff = 0
            self._refusals = 0
            self._failure_logged = False
            self.last_error = None
            if isinstance(result, dict):
                # Each on its own: the batch is already accepted, so neither
                # may stop the other or undo the upload.
                try:
                    self._store_room_readings(result.get("rooms"))
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Could not apply the Sensor Box readings")
                try:
                    self._fire_recommendations(result.get("recommendations"))
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Could not handle the recommendations")
            accepted = result.get("accepted") if isinstance(result, dict) else None
            if accepted is not None and accepted != len(batch):
                # The contract says all-or-nothing, so this cannot happen -
                # if it ever does, the contract changed under us.
                _LOGGER.warning(
                    "Sent %d readings but the backend accepted %d",
                    len(batch),
                    accepted,
                )

    def _refused(self, batch: list[dict[str, Any]], err: Exception) -> None:
        """Keep a refused batch for another try, or drop it after too many."""
        self._refusals += 1
        reason = str(err) or repr(err)
        if self._refusals >= REFUSAL_LIMIT:
            _LOGGER.error(
                "Backend refused a batch of %d readings %d times in a row, so "
                "it has been dropped: %s",
                len(batch),
                self._refusals,
                reason,
            )
            self._refusals = 0
            self.last_error = reason
            self._backoff = 0
            return
        self._requeue(batch)
        self._fail(reason)
        if isinstance(err, KotaApiError):
            _LOGGER.debug("Flush refused, will retry: %s", reason)
        elif not self._failure_logged:
            _LOGGER.exception("KOTA upload failed unexpectedly; will retry")
            self._failure_logged = True

    def _fire_recommendations(self, recommendations: Any) -> None:
        """Fire a `kota_recommendation` event per new room recommendation.

        Only ones not already seen: the backend serves these from a cache
        that outlives a flush, so the same recommendation comes back on every
        upload until it changes. Re-firing it each time would make any
        automation built on these run every interval.

        Tracked by key rather than id, because two rooms can have the same
        problem, and forgotten once the backend stops sending it, so a
        recommendation that clears and later returns fires again - which is
        the behaviour an automation wants.

        Anything but a list means the backend does not know right now. That
        is not "all clear", so nothing is forgotten, and nothing acts on it.
        """
        if not isinstance(recommendations, list):
            return

        current: dict[str, dict[str, Any]] = {}
        for item in recommendations:
            if not isinstance(item, dict):
                continue
            # An older backend sends no key.
            key = item.get("key") or item.get("id")
            if isinstance(key, str):
                area_id = self._resolution.area_ids.get(item.get("room_key"))
                current[key] = {**item, "area_id": area_id}

        for key, item in current.items():
            # Acting is considered every time, unlike the event: a problem
            # that lasts should get another run once the action's own limits
            # allow it, and those limits are what stops it running each flush.
            self.hass.async_create_task(self.actions.async_consider(item))
            if key in self._fired_recommendations:
                continue
            self.hass.bus.async_fire(
                EVENT_RECOMMENDATION,
                {
                    "id": item.get("id"),
                    "room": item.get("room"),
                    "room_id": item.get("room_id"),
                    "room_name": item.get("room_name"),
                    "room_type": item.get("room_type"),
                    "area_id": item.get("area_id"),
                    "parameter": item.get("parameter"),
                    "priority": item.get("priority"),
                    "status": item.get("status"),
                    "title": item.get("title"),
                    "message": item.get("message"),
                    # Present once the catalog carries action types; absent
                    # until then rather than invented here.
                    "action": item.get("action"),
                },
            )
        self._fired_recommendations = set(current)
        self.actions.async_keep_reports(set(current))

    def _store_room_readings(self, rooms: Any) -> None:
        """Keep the Sensor Box readings the backend just sent back.

        Replaces rather than merges: the backend sends the full current
        picture, and a room that has dropped out of it no longer has a box
        reporting, which the entities should reflect rather than keep showing
        a stale value for.
        """
        if not isinstance(rooms, list):
            return
        readings: dict[str, dict[str, float | None]] = {}
        for room in rooms:
            if not isinstance(room, dict):
                continue
            room_key = room.get("room_key")
            values = room.get("readings")
            if isinstance(room_key, str) and isinstance(values, dict):
                readings[room_key] = values
        self.room_readings = readings
        for listener in list(self._readings_listeners):
            listener()

    @callback
    def async_add_readings_listener(self, listener: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Call `listener` whenever fresh Sensor Box readings arrive.

        Used by the sensor platform instead of a DataUpdateCoordinator: a
        coordinator would poll, and a second polling loop would collide with
        the rate limit - the flush already spends half the hourly budget.
        """
        self._readings_listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._readings_listeners:
                self._readings_listeners.remove(listener)

        return _remove

    async def async_fetch_room_readings(self) -> None:
        """Fetch readings once, for startup and after a reconfigure.

        Entities populate before the first flush instead of showing as
        unavailable for an interval. Infrequent, so no threat to the budget -
        and deliberately not on a timer.
        """
        try:
            rooms = await self.client.readings()
        except Exception as err:  # noqa: BLE001 - the flush will fill this in
            _LOGGER.debug("Could not fetch initial room readings: %s", err)
            return
        self._store_room_readings(rooms)

    def _requeue(self, batch: list[dict[str, Any]]) -> None:
        """Put an unsent batch back at the front, oldest first."""
        for record in reversed(batch):
            if len(self._buffer) == BUFFER_CAP:
                self.dropped_overflow += 1
            self._buffer.appendleft(record)

    # --- diagnostics ---------------------------------------------------------

    @property
    def tracked(self) -> dict[str, TrackedEntity]:
        return self._resolution.entities

    @property
    def rooms(self) -> dict[str, str]:
        return self._resolution.rooms

    @property
    def skipped(self) -> list[str]:
        """Entities in a mapped room that could not be classified."""
        return list(self._resolution.skipped)

    @property
    def buffered(self) -> int:
        return len(self._buffer)


def _unit_from(state) -> str:
    return state.attributes.get("unit_of_measurement") or ""
