# KOTA for Home Assistant

Sends readings from the rooms you choose to KOTA, which stores them and turns
them into advice about your home's air, light and comfort.

## What it sends

Only sensors in the rooms you map, and only the kinds KOTA scores:
temperature, humidity, CO2, PM1/PM2.5/PM10, VOC index, illuminance and
pressure. Everything else in your Home Assistant is left alone.

A sensor with no device class is included only when its unit is unambiguous
(`ppm`, `lx`, `hPa`). Units that could mean several things - `°C`, `%`,
`µg/m³` - are **not** guessed: those entities are skipped and named in the
log, because guessing wrong would quietly corrupt the thresholds KOTA judges
your home by. Give the entity a device class in Home Assistant to include it.

Entity ids are stored by KOTA so support can tell one sensor from another, but
they are not what identifies a reading in the time-series database - a random
per-entity id is. Entity names are user-chosen and sometimes contain a person's
name, which is why they are kept out of there.

## Requirements

Home Assistant 2025.4 or newer. Custom rooms use config subentries, which
arrived in that release.

## Installing

Through [HACS](https://hacs.xyz):

1. HACS → ⋮ → Custom repositories.
2. Repository `https://github.com/kota-app/kota-ha`, type **Integration**, Add.
3. Find KOTA in HACS, Download, and restart Home Assistant.

HACS then shows new versions as updates.

By hand: copy `custom_components/kota_ha` into your Home Assistant's
`config/custom_components/` and restart.

## Setting it up

1. Settings → Devices & Services → Add Integration → KOTA.
2. A pairing code appears. Enter it in the KOTA app under Home Assistant.
3. Choose which Home Assistant areas are which kind of room.
4. Say which KOTA room each area is, or leave it to create a new one.

Each area appears under its own name, with "Create a new room" as the default.

Step 4 is skipped when the account has no KOTA rooms yet, which is the normal
case the first time you set this up - there would be nothing to choose from.
It is offered again in the integration's options, which is usually where it
matters: once you have made rooms in the KOTA app, this is how you tell KOTA
that a Sensor Box and the Home Assistant sensors in the same physical room are
*one* room rather than two.

KOTA keeps its own rooms, and a KOTA room is the source of truth: renaming one
in the app renames it everywhere, while renaming a Home Assistant area only
changes the label on this side. Deleting a KOTA room unlinks the area from it
and nothing in Home Assistant is touched. If an area is not linked to
anything, KOTA creates a room for it from the area's own name and type.

Rooms that are not areas - a desk corner, one end of an open-plan room - can be
added afterwards from the integration page as custom rooms, built from
individual sensors. A sensor named in a custom room is left out of its area's
room, so no reading is counted twice.

## What it shows

If a Sensor Box is assigned to the same KOTA room as one of your areas, its
readings come back as Home Assistant sensors - one per room and parameter,
grouped as a device named after the room. That is the point of linking an area
to a KOTA room in step 4.

**Only the Sensor Box side comes back.** Home Assistant's own sensors are not
handed back to it under a second name, so a room with no box in it gets no
entities, and nothing you already have is duplicated. An entity goes
unavailable when the backend stops reporting its room - the box went offline
or was moved - because showing the last value indefinitely would mean acting
on a reading that is no longer true.

These entities are never uploaded back. They are excluded from the areas this
integration reads by their config entry, not by a naming convention, so
renaming one cannot cause a room's data to feed back on itself and double.

There is no extra polling. The readings arrive in the reply to each upload, so
one request carries data both ways and the request budget is unchanged. One
consequence worth knowing: the integration now uploads on every interval even
when it has nothing to send, because that reply is how it receives.

## Recommendations

Every room recommendation KOTA produces is fired as a `kota_recommendation`
event, always, with no configuration. Automate on it with standard Home
Assistant tooling - the event carries `id`, `room_id`, `room_name`,
`room_type`, `area_id`, `parameter`, `priority`, `status`, `title` and
`message`. `area_id` is empty for a custom room or one with only a Sensor Box.
`room` is the rule set the room was judged by, which two rooms can share. A recommendation fires once when
it appears, not on every upload, and fires again if it clears and later
returns.

Only **room** recommendations are sent. Anything derived from your biometrics
stays out of Home Assistant: those belong in the app, not in your logbook and
automations.

Some recommendations are `priority: action` - they drive automation and never
appear on your phone, so KOTA can ask for ventilation without nagging you.
They arrive here like any other event.

### Letting KOTA act

Optional, off by default, and configured in the integration's options. You map
an action - more ventilation, or raising or lowering the temperature, light or
humidity - onto **a script or scene you wrote**. KOTA runs it; what the action
actually means stays your decision, and KOTA never writes a value to your
heating.

Four things gate it, and none are optional:

- **Nothing acts until you map it.** Every action is off until you choose a
  script for it.
- **Only rules marked safe to automate.** That flag lives in KOTA's own
  recommendation catalog and defaults to off. The infant overheating alert is
  deliberately not marked and always stays advisory - adjusting a baby's room
  on a sensor reading is a different risk class from dimming a lamp, and KOTA
  is not a safety device.
- **A wait between runs**, 30 minutes unless you change it. An action must not
  re-fire while its own effect is still settling, or a thermostat oscillates.
- **A daily limit**, 8 runs unless you change it, as a backstop if a
  recommendation flaps.

You set both for each action in the options, and each room has its own count. While a problem lasts, the script
runs again every time the wait is over, so write it to be safe to repeat: "fan
on for 15 minutes" rather than "toggle the fan". The event still fires once.

Raising the temperature, brightening the lights and lowering humidity are there
to be complete. No recommendation asks for them yet.

KOTA calls `script.turn_on` with these variables and does not wait for the
script to finish. Anything unknown is left out, so check with `is defined`.
Scenes receive nothing.

| variable | example | |
|---|---|---|
| `kota_action` | `lower_temperature` | always there |
| `kota_room_name` | `Kids' room` | |
| `kota_room_type` | `childs_room` | |
| `kota_area_id` | `kids_room` | not for custom rooms, or rooms with only a Sensor Box |
| `kota_ideal_min`, `kota_ideal_max` | `18`, `21` | not for ventilation |
| `kota_current` | `23.4` | only when there is exactly one reading |
| `kota_values` | `{temperature: 23.4}` | all readings behind the action |

One script for the whole home can look like this:

```yaml
ventilate:
  mode: queued # "single" would ignore a second room while this runs
  sequence:
    - if: "{{ kota_area_id is defined }}"
      then:
        - action: fan.turn_on
          target: { area_id: "{{ kota_area_id }}" }
        - delay: "00:15:00"
        - action: fan.turn_off
          target: { area_id: "{{ kota_area_id }}" }
```

**See what KOTA did, or would have done.** `sensor.kota_last_action` changes on
every run, and also when an action was possible but nothing is set up for it:

    Kids' room · Increase ventilation · CO₂ 1430 ppm · not run, nothing set up

The logbook lists each change. A lasting problem is listed once while nothing
runs, and waiting between runs is not listed. The attributes are `outcome`
(`ran`, `not_set_up`, `daily_limit` or `failed`), `action`, `room_id`,
`room_name`, `area_id`, `values`, `target`, `runs_today` and
`recommendation_id`. To be told when there is something to set up:

```yaml
triggers:
  - trigger: state
    entity_id: sensor.kota_last_action
    not_from: [unavailable] # or every restart would repeat the last one
    not_to: [unavailable, unknown]
conditions: "{{ trigger.to_state.attributes.outcome == 'not_set_up' }}"
actions:
  - action: notify.notify
    data: { message: "{{ trigger.to_state.state }}" }
```

**One room can do it differently.** On the integration page, "Add an action for
one room" gives a room its own script or scene for one action, even when that
action is off everywhere else. Leave the script empty and the action never runs
in that room.

Both limits are remembered across restarts and across changes to these
options, so neither can be cleared by reloading the integration.

Heating, cooling and humidifying spend your money; the options screen says so
before you opt in. Every run is logged by Home Assistant, so you can see what
KOTA did and when.

## How often it sends

Every 30 seconds by default, as one batch rather than one request per reading.
The limit is 240 requests an hour per installation, so a busy house produces
*larger batches*, never more requests. The interval can be changed in the
integration's options; 15 seconds is the floor, which is exactly the limit.

Readings are buffered in memory while the backend is unreachable and sent when
it returns, oldest first, with the buffer capped so a long outage cannot grow
without bound. They are not written to disk: on a Raspberry Pi, writing tens of
thousands of records to the SD card every half minute costs more than a
restart's readings are worth.

If KOTA stops accepting the installation - usually because it was removed in
the app - uploading stops and Home Assistant asks you to pair again. Your rooms
are kept.

## Releasing

Work happens on KOTA's Gitea; `github.com/kota-app/kota-ha` is a push mirror
of it, because HACS installs only from GitHub.

1. Bump `version` in `custom_components/kota_ha/manifest.json` and commit.
2. Tag that commit `v<version>` (for example `v0.1.1`) and push the commit and
   the tag to Gitea.
3. The mirror carries both to GitHub, where the Release workflow checks the
   tag matches the manifest and publishes the release HACS offers as an
   update.
