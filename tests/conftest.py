"""Shared pytest fixtures ensuring HomeAssistant instances are always stopped."""

from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest_asyncio
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util


@pytest_asyncio.fixture
async def make_hass(tmp_path: Path) -> AsyncIterator[Callable[[], HomeAssistant]]:
    """Create HomeAssistant instances rooted at tmp_path and stop every one cleanly."""
    previous_zone = dt_util.get_default_time_zone()
    instances: list[HomeAssistant] = []

    def create() -> HomeAssistant:
        hass = HomeAssistant(str(tmp_path))
        instances.append(hass)
        return hass

    try:
        yield create
    finally:
        for hass in reversed(instances):
            if hass.state is not CoreState.stopped:
                await hass.async_stop(force=True)
        dt_util.set_default_time_zone(previous_zone)
