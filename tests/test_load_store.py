"""Test restoring and forecasting the household load history in the coordinator."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.metis_planner.const import QUARTER
from custom_components.metis_planner.coordinator import PlannerCoordinator
from custom_components.metis_planner.storage import entry_store
from tests.common import ENTRY_ID, config_entry

LOAD = "sensor.house_load"
HEATING = "sensor.boreas_forecast_heating_power"
SEEN = datetime(2026, 12, 7, 6, tzinfo=UTC).timestamp()


async def _restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored: dict[str, object],
    settings: dict[str, object],
) -> PlannerCoordinator:
    monkeypatch.setattr(
        dt_util, "utcnow", lambda: datetime.fromtimestamp(SEEN, UTC) + timedelta(days=1)
    )
    hass = HomeAssistant(str(tmp_path))
    await entry_store(hass, ENTRY_ID, "load").async_save(stored)
    entry = config_entry(
        {
            "area": "FI",
            "soc": "sensor.battery",
            "load": LOAD,
            "capacity": 10,
            "low_cell_voltage": 2.95,
            **settings,
        },
        entry_id=ENTRY_ID,
    )
    coordinator = PlannerCoordinator(hass, entry)
    await coordinator._async_restore_load()
    return coordinator


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "samples"),
    [
        pytest.param(
            {"heating_forecast": HEATING}, [(SEEN, 2.5, True, 1.5)], id="same"
        ),
        pytest.param(
            {"heating_forecast": "sensor.other_heating"},
            [(SEEN, 2.5, True, None)],
            id="heating-changed",
        ),
        pytest.param({}, [(SEEN, 2.5, True, None)], id="heating-removed"),
        pytest.param(
            {"heating_forecast": HEATING, "load": "sensor.other_load"},
            [],
            id="load-changed",
        ),
        pytest.param(
            {"heating_forecast": HEATING, "invert_load": True}, [], id="load-inverted"
        ),
    ],
)
async def test_source_changes_reset_only_the_history_they_affect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings: dict[str, object],
    samples: list[tuple[float, float, bool, float | None]],
) -> None:
    stored = {
        "source": LOAD,
        "zone": str(dt_util.get_default_time_zone()),
        "inverted": False,
        "heating_source": HEATING,
        "samples": [[SEEN, 2.5, True, 1.5]],
    }
    coordinator = await _restore(tmp_path, monkeypatch, stored, settings)
    assert coordinator._load.samples == samples
    # Only a changed history is saved again.
    assert coordinator._load_store._dirty is (settings != {"heating_forecast": HEATING})
    await coordinator._load_store.async_flush()


@pytest.mark.asyncio
@pytest.mark.parametrize("heating", [None, HEATING])
async def test_routine_is_scaled_to_the_last_day_without_a_heating_forecast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, heating: str | None
) -> None:
    now = datetime.fromtimestamp(SEEN, UTC) + timedelta(days=1)
    # A week at 1 kW, then a day at 2 kW.
    stored = {
        "source": LOAD,
        "zone": str(dt_util.get_default_time_zone()),
        "inverted": False,
        "heating_source": heating,
        "samples": [
            [
                (now - timedelta(days=day) + i * QUARTER).timestamp(),
                2.0 if day == 1 else 1.0,
                True,
                None,
            ]
            for day in range(7, 0, -1)
            for i in range(96)
        ],
    }
    settings = {"heating_forecast": heating} if heating else {}
    coordinator = await _restore(tmp_path, monkeypatch, stored, settings)
    forecasts = await coordinator._async_forecast(
        coordinator._load.snapshot(),
        now,
        now + timedelta(hours=6),
        UTC,
        None,
        None,
        None if heating is None else [],
        load_forecast_ready=True,
    )
    weights = [2 ** (-day / 21) for day in range(1, 8)]
    # A configured heating forecast, even if unavailable, keeps the routine as learned.
    expected = 2.0 if heating is None else 1 + weights[0] / sum(weights)
    assert forecasts.load == pytest.approx(
        {now + i * QUARTER: expected for i in range(24)}
    )
    await coordinator._load_store.async_flush()
