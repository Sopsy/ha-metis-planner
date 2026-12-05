"""Shared persistent storage helpers."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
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


class _EntryStore[DataT: Mapping[str, Any] | Sequence[Any]](Store[DataT]):
    """Serialize saved data off the event loop."""

    async def _async_write_data(self, data: dict[str, Any]) -> None:
        if "data_func" in data:
            # Read live state on the event loop; only serialize the snapshot in a thread.
            data["data"] = data.pop("data_func")()
        await super()._async_write_data(data)


def entry_store[DataT: Mapping[str, Any] | Sequence[Any]](
    hass: HomeAssistant, entry_id: str, name: str
) -> Store[DataT]:
    """Return an atomic version-1 store for one config entry."""
    return _EntryStore(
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
        self.store: Store[DataT] = entry_store(hass, entry.entry_id, name)
        self.signal: SignalType[()] = SignalType(self.store.key)
        self._data_func = data_func
        self._delay = delay
        self._dirty = False
        entry.async_on_unload(self.async_flush)

    async def async_load(self) -> DataT | None:
        """Load persisted data from disk."""
        return await self.store.async_load()

    @callback
    def schedule(self) -> None:
        """Schedule a coalesced background write."""
        if not self._dirty:
            # Arm once per change set; rearming would keep postponing the write.
            self._dirty = True
            self.store.async_delay_save(self._produce, self._delay)

    def _produce(self) -> DataT:
        self._dirty = False
        return self._data_func()

    async def async_flush(self) -> None:
        """Write any unsaved data when the config entry unloads."""
        while self._dirty:
            await self.store.async_save(self._produce())
