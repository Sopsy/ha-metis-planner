"""Plan a home battery around Nord Pool prices."""

import asyncio
from hashlib import sha256
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import PlannerConfigEntry, PlannerCoordinator
from .storage import STORE_NAMES, entry_store

PLATFORMS = (Platform.SENSOR, Platform.BINARY_SENSOR)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
CARD_URL = f"/{DOMAIN}/metis-price-card.js"
_CARD_PATH = Path(__file__).parent / "frontend" / "metis-price-card.js"


def _card_hash() -> str:
    """Fingerprint the card so browsers reload it whenever it changes."""
    return sha256(_CARD_PATH.read_bytes()).hexdigest()[:12]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the price card and load it on every dashboard."""
    if hass.http is None or "frontend" not in hass.config.components:
        return True
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(_CARD_PATH), True)]
    )
    version = await hass.async_add_executor_job(_card_hash)
    add_extra_js_url(hass, f"{CARD_URL}?v={version}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PlannerConfigEntry) -> None:
    """Set up the planner and expose its sensors."""
    coordinator = PlannerCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start_listeners()


async def async_unload_entry(hass: HomeAssistant, entry: PlannerConfigEntry) -> None:
    """Unload planner sensors and listeners."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: PlannerConfigEntry) -> None:
    """Remove saved integration data when the entry is deleted."""
    await asyncio.gather(
        *(
            entry_store(hass, entry.entry_id, name).async_remove()
            for name in STORE_NAMES
        )
    )
