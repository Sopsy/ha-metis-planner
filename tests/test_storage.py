"""Test delayed store writes."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from homeassistant.core import CoreState, HomeAssistant

from custom_components.metis_planner import storage
from custom_components.metis_planner.storage import DelayedStore, entry_store
from tests.common import ENTRY_ID, async_write_stores, config_entry


@pytest.mark.asyncio
async def test_changes_share_one_delayed_write_that_unload_flushes(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    entry = config_entry({}, entry_id=ENTRY_ID)
    data = {"value": 1}
    store = DelayedStore(hass, entry, "load", data.copy, delay=60)
    assert store.store._serialize_in_event_loop is False

    async def saved() -> object:
        reader = entry_store(make_hass(), ENTRY_ID, "load")
        return await reader.async_load()

    with patch.object(
        storage, "async_call_later", wraps=storage.async_call_later
    ) as arm:
        store.schedule()
        data["value"] = 2
        store.schedule()
        # Arming the delay again on every change would keep postponing the write.
        arm.assert_called_once()
        await async_write_stores(hass)
        assert await saved() == {"value": 2}
        assert await store.async_load() == {"value": 2}

        data["value"] = 3
        store.schedule()
        assert arm.call_count == 2
    # Unloading the config entry flushes pending writes through entry.async_on_unload.
    await entry._async_process_on_unload(hass)
    assert await saved() == {"value": 3}

    # Flushing when clean does not write again.
    with patch.object(store.store, "async_save") as save:
        await store.async_flush()
        save.assert_not_called()


@pytest.mark.asyncio
async def test_timer_write_coalesces_concurrent_edits_and_stopping_uses_store_delay(
    make_hass: Callable[[], HomeAssistant],
) -> None:
    hass = make_hass()
    entry = config_entry({}, entry_id=ENTRY_ID)
    data = {"value": 10}
    store = DelayedStore(hass, entry, "load", data.copy, delay=60)

    started = asyncio.Event()
    release = asyncio.Event()
    real_save = store.store.async_save
    saves = 0

    async def slow_save(payload: dict[str, int]) -> None:
        nonlocal saves
        saves += 1
        started.set()
        await release.wait()
        await real_save(payload)

    with (
        patch.object(storage, "async_call_later") as arm,
        patch.object(store.store, "async_save", side_effect=slow_save),
    ):
        store.schedule()
        timer_cb = arm.call_args.args[2]
        timer_cb(datetime(2026, 12, 7, tzinfo=UTC))
        await started.wait()
        # Timer-driven writes are tracked on the entry so unload/reload awaits them.
        assert entry._tasks
        # An edit during background disk I/O arms a new timer instead of forcing an immediate rewrite.
        data["value"] = 12
        store.schedule()
        assert arm.call_count == 2
        release.set()
        await asyncio.gather(*list(entry._tasks))
        assert saves == 1
        assert store._dirty

    assert await entry_store(make_hass(), ENTRY_ID, "load").async_load() == {
        "value": 10
    }
    # Entry unload flushes the edit that arrived during disk I/O.
    await entry._async_process_on_unload(hass)
    assert await entry_store(make_hass(), ENTRY_ID, "load").async_load() == {
        "value": 12
    }

    # Scheduling while Home Assistant is stopping captures the snapshot on the event
    # loop and delegates off-loop serialization to Store's final-write handler.
    hass.set_state(CoreState.stopping)
    data["value"] = 11
    with patch.object(store.store, "async_save", wraps=store.store.async_save) as save:
        store.schedule()
        await hass.async_block_till_done()
        save.assert_called_once_with({"value": 11})
    hass.set_state(CoreState.final_write)
    await async_write_stores(hass)
    assert await entry_store(make_hass(), ENTRY_ID, "load").async_load() == {
        "value": 11
    }

    # Scheduling during final_write writes immediately via async_save.
    data["value"] = 13
    store.schedule()
    await hass.async_block_till_done()
    assert await entry_store(make_hass(), ENTRY_ID, "load").async_load() == {
        "value": 13
    }
