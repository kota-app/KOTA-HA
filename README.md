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

## Setting it up

1. Settings → Devices & Services → Add Integration → KOTA.
2. A pairing code appears. Enter it in the KOTA app under Home Assistant.
3. Choose which Home Assistant areas are which kind of room.

Rooms that are not areas - a desk corner, one end of an open-plan room - can be
added afterwards from the integration page as custom rooms, built from
individual sensors. A sensor named in a custom room is left out of its area's
room, so no reading is counted twice.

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
