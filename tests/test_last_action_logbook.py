"""The "last action" sensor in the logbook, read back from a real recorder."""

from __future__ import annotations

import pytest
from homeassistant.components.logbook.processor import EventProcessor
from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from test_last_action import KIDS, SENSOR, STUDY, _flush, _setup


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """The recorder has to start before anything else uses `hass`."""
    yield


async def test_the_logbook_lists_each_change(hass: HomeAssistant):
    """Through Home Assistant's own logbook code, which leaves out sensors it
    considers measurements."""
    # The web interface is not installed here, and the logbook only needs it
    # for its menu entry.
    hass.config.components.add("frontend")
    assert await async_setup_component(hass, "logbook", {})
    collector = await _setup(hass)
    start = dt_util.utcnow()
    await _flush(hass, collector, KIDS, STUDY)
    await get_instance(hass).async_block_till_done()

    processor = EventProcessor(hass, ())
    entries = await get_instance(hass).async_add_executor_job(
        processor.get_events, start, dt_util.utcnow()
    )
    assert [e["state"] for e in entries if e.get("entity_id") == SENSOR] == [
        "Kids · Increase ventilation · CO₂ 1430 ppm · not run, nothing set up",
        "Study · Increase ventilation · CO₂ 1430 ppm · not run, nothing set up",
    ]
