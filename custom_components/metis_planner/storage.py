"""Shared persistent storage helpers."""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util.signal_type import SignalType

from .const import DOMAIN

STORE_NAMES = (
    "load",
    "prices",
    "full_charge",
    "voltage",
    "savings",
    "battery_cost",
    "forecast_accuracy",
)
_VERSION = 1


def entry_store[DataT: Mapping[str, Any] | Sequence[Any]](
    hass: HomeAssistant, entry_id: str, name: str
) -> Store[DataT]:
    """Return an atomic version-1 store that serializes snapshots off the event loop."""
    return Store(
        hass,
        _VERSION,
        f"{DOMAIN}.{name}.{entry_id}",
        atomic_writes=True,
        serialize_in_event_loop=False,
    )


class DelayedStore[DataT: Mapping[str, Any] | Sequence[Any]]:
    """Coalesce state writes and flush pending changes when an entry unloads."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        name: str,
        data_func: Callable[[], DataT],
        *,
        delay: float = 60,
    ) -> None:
        """Bind a persistent store and register an unload flush callback."""
        self._hass = hass
        self._entry = entry
        self.store: Store[DataT] = entry_store(hass, entry.entry_id, name)
        self.signal: SignalType[()] = SignalType(self.store.key)
        self._data_func = data_func
        self._delay = delay
        self._dirty = False
        self._cancel_delay: CALLBACK_TYPE | None = None
        self._cancel_final_write: CALLBACK_TYPE | None = None
        entry.async_on_unload(self.async_flush)

    async def async_load(self) -> DataT | None:
        """Load persisted data from disk."""
        return await self.store.async_load()

    @callback
    def schedule(self) -> None:
        """Schedule a coalesced background write tracked by the config entry."""
        if self._dirty:
            return
        # Arm once per change set; rearming would keep postponing the write.
        self._dirty = True
        if self._hass.state in (CoreState.stopping, CoreState.final_write):
            self._entry.async_create_task(
                self._hass,
                self._async_save_once(),
                f"{self.store.key} save",
                eager_start=True,
            )
            return
        self._cancel_delay = async_call_later(
            self._hass, self._delay, self._async_timer_fired
        )
        self._cancel_final_write = self._hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_FINAL_WRITE, self._async_final_write
        )

    @callback
    def _cancel_pending(self) -> None:
        if self._cancel_delay is not None:
            self._cancel_delay()
            self._cancel_delay = None
        if self._cancel_final_write is not None:
            self._cancel_final_write()
            self._cancel_final_write = None

    @callback
    def _async_timer_fired(self, _now: datetime) -> None:
        self._cancel_delay = None
        self._entry.async_create_task(
            self._hass,
            self._async_save_once(),
            f"{self.store.key} save",
            eager_start=True,
        )

    async def _async_save_once(self) -> None:
        if self._dirty:
            await self.store.async_save(self._produce())

    async def _async_final_write(self, _event: Event) -> None:
        self._cancel_final_write = None
        await self.async_flush()

    def _produce(self) -> DataT:
        self._cancel_pending()
        self._dirty = False
        return self._data_func()

    async def async_flush(self) -> None:
        """Write any unsaved data when the entry unloads or Home Assistant stops."""
        while self._dirty:
            await self.store.async_save(self._produce())
