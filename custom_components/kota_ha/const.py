"""Constants for the KOTA Home Assistant integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "kota_ha"

# Where readings go. The backend holds the only InfluxDB credential, so this
# is an ordinary API host rather than anything sensitive.
DEFAULT_BASE_URL: Final = "https://app.kota-app.com"

CONF_BASE_URL: Final = "base_url"
CONF_INSTALLATION_ID: Final = "installation_id"
CONF_TOKEN: Final = "token"
CONF_ROOM_SOURCE: Final = "room_source"
CONF_AREAS: Final = "areas"
# area_id -> the KOTA room id the user picked for it in the config flow. An
# area missing from this map gets a room of its own, created server-side.
CONF_ROOM_LINKS: Final = "room_links"

# What the room picker offers when the user wants a new room rather than an
# existing one. Not a room id, so it can never collide with one.
ROOM_LINK_NEW: Final = "__new__"
CONF_FLUSH_INTERVAL: Final = "flush_interval"

ROOM_SOURCE_AREAS: Final = "areas"
ROOM_SOURCE_CUSTOM: Final = "custom"
ROOM_SOURCE_BOTH: Final = "both"

SUBENTRY_TYPE_ROOM: Final = "room"
# One room doing one action differently from the rest of the home.
SUBENTRY_TYPE_ROOM_ACTION: Final = "room_action"
CONF_ROOM_ID: Final = "room_id"
CONF_ROOM_NAME: Final = "room_name"
CONF_ACTION: Final = "action"
# The script or scene to run instead. Absent means never act in that room.
CONF_TARGET: Final = "target"

# The event every room recommendation is fired as. Users automate on this
# with standard Home Assistant tooling, which is the whole first layer of
# D7: HA-native, costs nothing, and imposes no action model on anyone.
EVENT_RECOMMENDATION: Final = "kota_recommendation"

# --- actions ----------------------------------------------------------------

# The action types a recommendation can drive. Deliberately a short, closed
# list: each one has to mean something a user can map to a script, and a long
# list of near-synonyms would make the mapping screen unanswerable.
ACTION_LOWER_TEMPERATURE: Final = "lower_temperature"
ACTION_INCREASE_VENTILATION: Final = "increase_ventilation"
ACTION_DIM_LIGHTS: Final = "dim_lights"
ACTION_RAISE_HUMIDITY: Final = "raise_humidity"
# The opposites. No recommendation asks for these yet, and none can by
# accident: they are not in PARAMETER_TO_ACTION, so only a recommendation that
# names its `action` can reach them.
ACTION_RAISE_TEMPERATURE: Final = "raise_temperature"
ACTION_BRIGHTEN_LIGHTS: Final = "brighten_lights"
ACTION_LOWER_HUMIDITY: Final = "lower_humidity"

ACTION_TYPES: Final[tuple[str, ...]] = (
    ACTION_INCREASE_VENTILATION,
    ACTION_LOWER_TEMPERATURE,
    ACTION_RAISE_TEMPERATURE,
    ACTION_DIM_LIGHTS,
    ACTION_BRIGHTEN_LIGHTS,
    ACTION_RAISE_HUMIDITY,
    ACTION_LOWER_HUMIDITY,
)

# Which action a recommendation drives, derived from its `parameter`.
#
# The catalog has no per-message action field, so this is the mapping instead.
# Keyed on the exact parameter strings the backend sends; an unrecognised one
# maps to nothing and the recommendation stays advisory, which is the safe
# direction for a catalog that gains a parameter we have not seen.
PARAMETER_TO_ACTION: Final[dict[str, str]] = {
    "CO2": ACTION_INCREASE_VENTILATION,
    "CO₂": ACTION_INCREASE_VENTILATION,
    "VOC": ACTION_INCREASE_VENTILATION,
    "Temperature": ACTION_LOWER_TEMPERATURE,
    "Light + colour": ACTION_DIM_LIGHTS,
    "Light": ACTION_DIM_LIGHTS,
    "Humidity": ACTION_RAISE_HUMIDITY,
}

# action type -> the script or scene entity to run. An action type absent
# from this map is off, which is the default for every one of them: nothing
# acts on a user's home until they say so.
CONF_ACTIONS: Final = "actions"

# Hysteresis. An action must not re-fire while its own effect is still
# settling, or a thermostat oscillates: the room is still warm because the
# cooling has not taken effect yet, which is not a reason to ask again.
#
# The default; the user can change it per action.
ACTION_MIN_INTERVAL_SECONDS: Final = 30 * 60

# And a backstop on top of the interval, in case a recommendation flaps in
# and out across a long period. Per action type, per day. Also a default.
ACTION_DAILY_CAP: Final = 8

# action type -> {interval_minutes, daily_cap}, as set by the user.
CONF_ACTION_LIMITS: Final = "action_limits"
LIMIT_INTERVAL: Final = "interval_minutes"
LIMIT_DAILY_CAP: Final = "daily_cap"
# Ten minutes is how often KOTA recomputes, so anything shorter would act
# again on the same verdict.
MIN_ACTION_INTERVAL_MINUTES: Final = 10
MAX_ACTION_INTERVAL_MINUTES: Final = 24 * 60
MIN_ACTION_DAILY_CAP: Final = 1
MAX_ACTION_DAILY_CAP: Final = 100

# Where the action limits are persisted. They have to survive a restart and
# an options change - the latter reloads the entry - or a user clears the
# cap just by opening the options screen.
STORE_KEY: Final = f"{DOMAIN}.actions"
STORE_VERSION: Final = 1
# Coalesces bursts; this is written from inside a flush.
STORE_SAVE_DELAY: Final = 10

# Room types, from the HOME library's SPATIAL sheet (rules HS01-HS30). The
# backend validates against this same list and stores anything it does not
# recognise as "other", so adding a type here does not break against an older
# backend.
#
# Deliberately absent: whole_flat (HS28-HS30), which the backend derives by
# aggregating a user's rooms rather than anything a user assigns.
ROOM_TYPES: Final[tuple[str, ...]] = (
    "hallway",
    "living_room",
    "kitchen",
    "bathroom",
    "wc",
    "bedroom",
    # Separate from childs_room: HS17 is a critical alert above 22C in the
    # sleep window, with thresholds an older child's room does not share.
    "childs_room_infant",
    "childs_room",
    "teens_room",
    "home_office",
    "other",
)

DEFAULT_ROOM_TYPE: Final = "other"

# Home Assistant device classes we forward. Anything else is skipped at the
# collector rather than sent and rejected.
SUPPORTED_DEVICE_CLASSES: Final[frozenset[str]] = frozenset(
    {
        "temperature",
        "humidity",
        "carbon_dioxide",
        "pm1",
        "pm25",
        "pm10",
        "volatile_organic_compounds_parts",
        "illuminance",
        "pressure",
        "atmospheric_pressure",
    }
)

# Sensors with no device_class, rescued by unit. Deliberately short and
# conservative: guessing wrong silently corrupts the thresholds downstream,
# which is worse than skipping the entity and saying so.
#
# Not here, on purpose:
#   °C / °F  - could be air, water, a CPU or a fridge
#   %        - humidity, battery, or anything else
#   µg/m³    - covers pm1/pm2.5/pm4/pm10 *and* the absolute VOC form, so there
#              is no single safe mapping
UNIT_TO_DEVICE_CLASS: Final[dict[str, str]] = {
    "ppm": "carbon_dioxide",
    "lx": "illuminance",
    "lux": "illuminance",
    "hPa": "pressure",
    "mbar": "pressure",
}

# Ingest tuning. The backend sits behind a 240 requests/hour per-token rate
# limit, which is what makes these load-bearing rather than cosmetic.
#
# 30 s = 120 requests/hour, half the budget, leaving room for retries. The
# floor matches the ceiling exactly and must not be lowered: a chatty
# installation is meant to produce larger batches, not more requests.
DEFAULT_FLUSH_INTERVAL: Final = 30
MIN_FLUSH_INTERVAL: Final = 15
MAX_FLUSH_INTERVAL: Final = 300

# Home Assistant only announces changes, so a steady sensor would look silent,
# and KOTA's "for 30 minutes" rules need a reading in every five minutes. A
# value that has not changed is therefore repeated this often (seconds)...
REPEAT_AFTER: Final = 240
# ...unless the sensor itself has not reported for this long. It may be dead.
REPEAT_MAX_AGE: Final = 2 * 60 * 60

# Well inside the backend's 5000-record limit and its 10 MB body limit
# (~200 B/record).
MAX_BATCH: Final = 5000

# Bounded ring buffer. On overflow the oldest records are dropped and counted:
# the rules care about what is happening now, not an hour ago.
BUFFER_CAP: Final = 50000

# Backoff for a failing flush, with jitter. Without jitter every installation
# that was offline during a backend restart comes back in lockstep.
BACKOFF_START: Final = 30
BACKOFF_MAX: Final = 900
BACKOFF_JITTER: Final = 0.25

# How many times in a row a batch may be refused with an answer the flush
# has no specific handling for (404, 409, 413, 422...) before it is dropped.
# Kept and retried until then, because during a deploy such answers pass;
# dropped after, so a batch the backend will never take cannot block every
# reading queued behind it.
REFUSAL_LIMIT: Final = 5

# Pairing. The code is valid for ten minutes; polling starts fast and eases
# off so a slow user does not spend the installation's whole rate budget.
PAIRING_POLL_FAST: Final = 3
PAIRING_POLL_MEDIUM: Final = 5
PAIRING_POLL_SLOW: Final = 10
PAIRING_FAST_UNTIL: Final = 30
PAIRING_MEDIUM_UNTIL: Final = 120

# Registry changes arrive in bursts - renaming an area emits one event per
# affected entity - so re-resolution is debounced.
REGISTRY_DEBOUNCE: Final = 5.0
