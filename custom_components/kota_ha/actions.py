"""Executing a recommendation, when the user has opted in.

Layer two of D7. Layer one - firing `kota_recommendation` events - happens
unconditionally in the collector and needs none of this; everything here is
about *acting* on someone's home, so it is gated hard:

- **Opt-in per action type, default off.** An action type with no mapped
  target does nothing. Nothing acts on a user's home until they say so. A
  room can have its own target, or be told never to act.
- **The recommendation must be marked automatable** in KOTA's own catalog.
  That flag defaults to false, so a rule is advisory unless deliberately
  opted in upstream - MP17 (infant overheating) is specifically not marked,
  because adjusting a baby's room on a sensor reading is a different risk
  class from dimming a lamp.
- **Hysteresis**, so an action cannot re-fire while its own effect is still
  settling. The room is still warm because the cooling has not taken effect
  yet; that is not a reason to ask again.
- **A daily cap** per action type, as a backstop if a recommendation flaps.

While a problem persists its action is considered on every flush, so it runs
again each time the interval allows. Both limits can be set per action, and
are counted per room: airing the bedroom says nothing about the kitchen.

Those last two are **persisted**. They were instance state to begin with,
which meant a Home Assistant restart - or any options change, since that
reloads the entry - reset both. A limit that a user clears by opening the
options screen is not a limit, and section 10.3 does not call these
optional.

The target is a **script or scene the user wrote**, not an arbitrary service
call with parameters we invent. That is a deliberate narrowing: deciding
*what* 'lower the temperature' means - which thermostat, to what setpoint -
belongs to the person who owns the house and already expresses it in Home
Assistant. It also keeps the blast radius of a bug to "ran your script"
rather than "wrote a value to your heating".
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_DAILY_CAP,
    ACTION_MIN_INTERVAL_SECONDS,
    CONF_ACTION,
    CONF_ACTION_LIMITS,
    CONF_ACTIONS,
    CONF_ROOM_ID,
    CONF_TARGET,
    LIMIT_DAILY_CAP,
    LIMIT_INTERVAL,
    MAX_ACTION_DAILY_CAP,
    MAX_ACTION_INTERVAL_MINUTES,
    MIN_ACTION_DAILY_CAP,
    MIN_ACTION_INTERVAL_MINUTES,
    PARAMETER_TO_ACTION,
    STORE_KEY,
    STORE_SAVE_DELAY,
    STORE_VERSION,
    SUBENTRY_TYPE_ROOM_ACTION,
)

_LOGGER = logging.getLogger(__name__)

# What became of a possible action. Shown by the "last action" sensor.
Outcome = Literal["ran", "not_set_up", "daily_limit", "failed"]
Report = dict[str, Any]


def action_for(recommendation: dict[str, Any]) -> str | None:
    """The action type a recommendation drives, or None.

    Prefers an explicit `action` from the backend if one ever appears, and
    otherwise derives it from the parameter. An unrecognised parameter yields
    None and the recommendation stays advisory.
    """
    explicit = recommendation.get("action")
    if isinstance(explicit, str) and explicit:
        return explicit
    parameter = recommendation.get("parameter")
    if not isinstance(parameter, str):
        return None
    return PARAMETER_TO_ACTION.get(parameter)


# What KOTA knows about the target, passed to a script that wants it.
#
# Named with a `kota_` prefix so they cannot collide with a variable the
# user's own script already defines - a script is somebody else's code and
# this is injecting names into it.
TARGET_VARIABLES: Final = ("ideal_min", "ideal_max", "current")
# Which room needs it, so one script can serve the whole home.
ROOM_VARIABLES: Final = ("room_name", "room_type", "area_id")


def _target_variables(
    recommendation: dict[str, Any], domain: str, action: str
) -> dict[str, Any]:
    """The `variables:` payload for a script call, or nothing.

    KOTA says what good would be and leaves the decision to the script: a
    script that ignores these behaves exactly as it did before they existed,
    which is what keeps "KOTA never invents a setpoint" true.

    Only for scripts. `scene.turn_on` takes no variables, and passing them
    would be a service call with parameters the scene cannot use - Home
    Assistant would reject the whole call, so a scene user would lose the
    action entirely.

    Absent fields are skipped rather than sent as None. The engine omits them
    whenever no single band describes the recommendation (a correlation
    spanning several variables), and a script testing `is defined` should
    get a straight answer.

    The README and the Configure screens list these; keep them in step.
    """
    if domain != "script":
        return {}
    variables: dict[str, Any] = {"kota_action": action}
    values = recommendation.get("values")
    if isinstance(values, dict) and values:
        variables["kota_values"] = values
        if len(values) == 1:
            # The engine leaves `current` out for combined rules, which is
            # what every action is. One reading is still unambiguous.
            (only,) = values.values()
            if recommendation.get("current") is None:
                recommendation = {**recommendation, "current": only}
    variables |= {
        f"kota_{name}": recommendation[name]
        for name in TARGET_VARIABLES
        if isinstance(recommendation.get(name), (int, float))
    }
    variables |= {
        f"kota_{name}": recommendation[name]
        for name in ROOM_VARIABLES
        if isinstance(recommendation.get(name), str)
    }
    return {"variables": variables}


def action_limits(options: Any, action: str) -> tuple[int, int]:
    """(minimum minutes between runs, runs per day) for one action type.

    A missing or out-of-range value falls back to the default: a hand-edited
    entry must not be able to remove a limit.
    """
    limits = options.get(CONF_ACTION_LIMITS)
    chosen = limits.get(action) if isinstance(limits, dict) else None
    if not isinstance(chosen, dict):
        chosen = {}

    def _pick(key: str, low: int, high: int, default: int) -> int:
        value = chosen.get(key)
        return value if type(value) is int and low <= value <= high else default

    return (
        _pick(
            LIMIT_INTERVAL,
            MIN_ACTION_INTERVAL_MINUTES,
            MAX_ACTION_INTERVAL_MINUTES,
            ACTION_MIN_INTERVAL_SECONDS // 60,
        ),
        _pick(
            LIMIT_DAILY_CAP,
            MIN_ACTION_DAILY_CAP,
            MAX_ACTION_DAILY_CAP,
            ACTION_DAILY_CAP,
        ),
    )


def room_overrides(entry: Any) -> dict[tuple[int, str], str | None]:
    """(room id, action type) -> that room's own target, None for never."""
    return {
        (subentry.data[CONF_ROOM_ID], subentry.data[CONF_ACTION]): subentry.data.get(
            CONF_TARGET
        )
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_TYPE_ROOM_ACTION
    }


def _budget_key(action: str, recommendation: dict[str, Any]) -> str:
    """What the wait and the daily cap are counted against.

    Per room where the room is known. A source outside any KOTA room shares
    one budget per action.
    """
    room_id = recommendation.get("room_id")
    return action if room_id is None else f"{action}@{room_id}"


class ActionRunner:
    """Decides whether a recommendation may act, and runs it if so."""

    def __init__(self, hass: HomeAssistant, entry: Any) -> None:
        self.hass = hass
        self.entry = entry
        # The next three are keyed by _budget_key.
        # When it last ran, for hysteresis.
        self._last_run: dict[str, datetime] = {}
        # (iso date, count), for the daily cap.
        self._today: dict[str, tuple[str, int]] = {}
        # The day its cap was last reported in the log.
        self._cap_reported: dict[str, str] = {}
        # Recommendation key -> the outcome last reported for it, so a lasting
        # problem is not reported again on every flush.
        self._reported: dict[str, Outcome] = {}
        self._report_listeners: list[Callable[[Report], None]] = []
        # Keyed per config entry, so two paired installations keep their own
        # budgets rather than one starving the other.
        self._store: Store = Store(
            hass, STORE_VERSION, f"{STORE_KEY}.{entry.entry_id}"
        )
        self._loaded = False

    async def async_load(self) -> None:
        """Restore the limits written by a previous run.

        Anything unparsable is discarded rather than guessed at: the
        consequence is one action that could have been held back, where
        trusting a malformed timestamp could hold an action back for ever.
        """
        if self._loaded:
            return
        self._loaded = True
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return

        # isinstance rather than `or {}`: a wrong-typed value is truthy, so
        # `or` would let a string through and .items() would explode on it.
        last_run = stored.get("last_run")
        if isinstance(last_run, dict):
            for action, raw in last_run.items():
                parsed = (
                    dt_util.parse_datetime(raw) if isinstance(raw, str) else None
                )
                if parsed is not None:
                    self._last_run[action] = parsed

        today = stored.get("today")
        if not isinstance(today, dict):
            return
        for action, raw in today.items():
            if (
                isinstance(raw, list)
                and len(raw) == 2
                and isinstance(raw[0], str)
                and isinstance(raw[1], int)
            ):
                self._today[action] = (raw[0], raw[1])

    def _persist(self) -> None:
        """Write the limits back, without blocking the caller.

        `async_delay_save` coalesces bursts, which matters because this is
        called from inside a flush.
        """
        self._store.async_delay_save(
            lambda: {
                "last_run": {
                    action: when.isoformat()
                    for action, when in self._last_run.items()
                },
                "today": {
                    action: [day, count]
                    for action, (day, count) in self._today.items()
                },
            },
            STORE_SAVE_DELAY,
        )

    @property
    def _targets(self) -> dict[str, str]:
        """The user's mapping. Empty until they configure one."""
        mapping = self.entry.options.get(CONF_ACTIONS)
        return mapping if isinstance(mapping, dict) else {}

    @callback
    def async_add_report_listener(
        self, listener: Callable[[Report], None]
    ) -> Callable[[], None]:
        """Be told what KOTA did, or would have done."""
        self._report_listeners.append(listener)
        return lambda: self._report_listeners.remove(listener)

    @callback
    def async_keep_reports(self, keys: set[str]) -> None:
        """Forget recommendations that have cleared, so that one which comes
        back is reported again.
        """
        self._reported = {k: v for k, v in self._reported.items() if k in keys}

    def _report(
        self,
        outcome: Outcome,
        action: str,
        recommendation: dict[str, Any],
        target: str | None,
        runs_today: int | None = None,
    ) -> None:
        """Tell the listeners. Every run counts; anything else only when it is
        news for this recommendation.
        """
        key = recommendation.get("key") or recommendation.get("id", "?")
        if outcome != "ran" and self._reported.get(key) == outcome:
            return
        self._reported[key] = outcome
        report: Report = {
            "outcome": outcome,
            "action": action,
            "room_id": recommendation.get("room_id"),
            "room_name": recommendation.get("room_name"),
            "area_id": recommendation.get("area_id"),
            "values": recommendation.get("values") or {},
            "target": target,
            "runs_today": runs_today,
            "recommendation_id": recommendation.get("id"),
        }
        for listener in list(self._report_listeners):
            listener(report)

    async def async_consider(self, recommendation: dict[str, Any]) -> None:
        """Run the mapped script for this recommendation, if everything
        allows it. Every rejection is debug-logged with its reason, because
        "why did nothing happen" is otherwise unanswerable.
        """
        rec_id = recommendation.get("id", "?")

        # The upstream catalog's own judgement comes first. Checked before
        # the user's mapping so that a rule which must stay advisory cannot
        # be automated by any amount of local configuration.
        if recommendation.get("automatable") is not True:
            _LOGGER.debug("%s is not automatable, so it stays advisory", rec_id)
            return

        action = action_for(recommendation)
        if action is None:
            _LOGGER.debug("%s drives no known action type", rec_id)
            return

        # The room's own choice if it has one, else the general mapping.
        overrides = room_overrides(self.entry)
        own = (recommendation.get("room_id"), action)
        target = overrides[own] if own in overrides else self._targets.get(action)
        if not target:
            _LOGGER.debug(
                "%s wants %s but nothing is set to run for it here",
                rec_id,
                action,
            )
            if own not in overrides:
                # Not for a room the user set to "never": that is an answer.
                self._report("not_set_up", action, recommendation, None)
            return
        if self.hass.states.get(target) is None:
            # Home Assistant ignores a call to something that does not exist,
            # so it must not use up the wait or the daily count. While it is
            # starting, scripts may simply not be loaded yet. `is_running` is
            # already true then.
            if self.hass.state is CoreState.running:
                _LOGGER.debug("%s is missing, so %s cannot run", target, action)
                self._report("failed", action, recommendation, target)
            return

        now = dt_util.utcnow()
        budget = _budget_key(action, recommendation)
        if not self._hysteresis_allows(action, budget, now):
            return
        if not self._cap_allows(action, budget, now):
            self._report("daily_limit", action, recommendation, target)
            return

        domain = target.split(".", 1)[0]
        if domain not in ("script", "scene"):
            # The options flow only offers scripts and scenes, so this means
            # a hand-edited entry. Refused rather than called: the point of
            # the narrowing is that KOTA never calls a service with
            # parameters it invented.
            _LOGGER.warning(
                "Refusing to run %s for %s: only a script or scene can be an "
                "action target",
                target,
                action,
            )
            return

        self._last_run[budget] = now
        self._record_run(budget, now)
        _LOGGER.info(
            "Running %s for KOTA recommendation %s (%s)", target, rec_id, action
        )
        try:
            await self.hass.services.async_call(
                domain,
                "turn_on",
                {"entity_id": target, **_target_variables(recommendation, domain, action)},
                blocking=False,
            )
        except Exception as err:  # noqa: BLE001 - logged; a failed action is
            # not worth taking the flush down for, and the next recommendation
            # will try again once hysteresis has passed.
            _LOGGER.error("Could not run %s for %s: %s", target, action, err)
            self._report("failed", action, recommendation, target)
            return
        runs_today = self._today[budget][1]
        self._report("ran", action, recommendation, target, runs_today)

    def _hysteresis_allows(self, action: str, budget: str, now: datetime) -> bool:
        last = self._last_run.get(budget)
        if last is None:
            return True
        interval, _ = action_limits(self.entry.options, action)
        if now - last >= timedelta(minutes=interval):
            return True
        _LOGGER.debug(
            "Skipping %s: it ran %ds ago and its effect may still be settling",
            budget,
            int((now - last).total_seconds()),
        )
        return False

    def _cap_allows(self, action: str, budget: str, now: datetime) -> bool:
        today = now.date().isoformat()
        day, count = self._today.get(budget, (today, 0))
        if day != today:
            return True
        _, cap = action_limits(self.entry.options, action)
        if count < cap:
            return True
        # Once a day: a lasting problem asks again on every flush.
        if self._cap_reported.get(budget) == today:
            return False
        self._cap_reported[budget] = today
        _LOGGER.warning(
            "Not running %s again today: it has already run %d times, which is "
            "the daily cap",
            budget,
            count,
        )
        return False

    def _record_run(self, budget: str, now: datetime) -> None:
        today = now.date().isoformat()
        day, count = self._today.get(budget, (today, 0))
        self._today[budget] = (today, count + 1 if day == today else 1)
        self._persist()
