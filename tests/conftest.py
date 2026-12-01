"""Shared fixtures.

Run with the venv that has pytest-homeassistant-custom-component installed:

    pytest tests
"""

import pytest

pytest_plugins = ["pytest_homeassistant_custom_component"]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components/kota_ha in every test."""
    yield
