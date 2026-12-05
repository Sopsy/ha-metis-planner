"""Learn LFP voltage knees near a full charge to refine SOC drift estimates."""

import logging
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from itertools import pairwise
from math import inf
from statistics import median
from typing import NamedTuple, TypedDict

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util.signal_type import SignalType

from .const import DEFAULT_LOW_CELL_VOLTAGE, entry_settings, number
from .meter import async_track_meter, voltage_volts
from .optimizer import SocScale
from .storage import DelayedStore

_LOGGER = logging.getLogger(__name__)
MAX_READING_AGE = timedelta(minutes=5)
_LEARN_WINDOW = timedelta(days=2)
_SAVE_DELAY = timedelta(minutes=15).total_seconds()
SETTLE_WINDOW = timedelta(seconds=5)
_SAG_PRE_SKEW = timedelta(seconds=1)
_STEP_WINDOW = timedelta(minutes=2)
_SURFACE_CHARGE = timedelta(minutes=30)
# Longer than a stale reading can pair a voltage with the wrong battery power.
_STEADY_WINDOW = 2 * MAX_READING_AGE
_PLATEAU_LOW, _PLATEAU_HIGH = 20, 88  # Reported SOC where LFP rest voltage is flat.
_HYSTERESIS_FRACTION = 0.008
_KNEE_CONFIRM_FRACTION = 0.004
_MAX_SAG_FRACTION = 0.05
_MAX_CELL_IMBALANCE_V = 0.15
_SOURCES = ("battery_voltage", "min_cell_voltage", "max_cell_voltage")


class BatteryState(NamedTuple):
    """Battery readings that put a voltage observation in context."""

    soc: float | None
    power_kw: float | None
    last_full: datetime | None
    low_cell_floor: float
    power_at: datetime | None = None


class _Knees(NamedTuple):
    """Stored SOC that a rest voltage implies outside the flat plateau."""

    lower: float | None = None
    upper: float | None = None
    plateau_cap: float | None = None  # Most a plateau voltage allows near full.


_NO_KNEES = _Knees()


class _Fit(NamedTuple):
    """Voltage gates around a learned plateau and the knee curves beyond them."""

    lower_gate: float = -inf  # At or below it, the lower knee locates a voltage.
    lower_knee: Sequence[tuple[float, float]] = ()
    upper_gate: float = inf  # At or above it, the upper knee locates a voltage.
    upper_knee: Sequence[tuple[float, float]] = ()
    plateau_top: float = -inf  # At or below it, a voltage is still on the plateau.
    plateau_cap: float = 0.0  # Most stored SOC that a plateau voltage allows.


class _CurveStorage(TypedDict):
    bins: list[tuple[int, float]]
    sag: float | None


class VoltageStorage(TypedDict):
    """Learned voltage curves, drift anchors, and the sources that produced them."""

    scope: Sequence[object]
    pack: _CurveStorage
    min_cell: _CurveStorage
    empty_floor: float
    upper_anchor: tuple[float, float] | None


def _notable_kw(capacity: float) -> float:
    """Return the battery power that visibly moves the voltage."""
    return max(0.5, 0.02 * capacity)


def _isotonic(points: list[tuple[int, float]]) -> list[tuple[float, float]]:
    """Fit a non-decreasing voltage curve with pool-adjacent-violators."""
    blocks: list[tuple[float, int]] = []  # Voltage sum and bin count.
    for _, volts in points:
        total, count = volts, 1
        while blocks and blocks[-1][0] / blocks[-1][1] > total / count:
            pooled_total, pooled_count = blocks.pop()
            total, count = total + pooled_total, count + pooled_count
        blocks.append((total, count))
    fitted = (total / count for total, count in blocks for _ in range(count))
    return [(float(soc), volts) for (soc, _), volts in zip(points, fitted, strict=True)]


def _interpolate(curve: Sequence[tuple[float, float]], volts: float) -> float:
    """Map a voltage onto a non-decreasing (SOC, volts) curve, clamped to its ends."""
    if volts <= curve[0][1]:
        return curve[0][0]
    for (soc, low), (next_soc, high) in pairwise(curve):
        if volts <= high:
            return soc + (volts - low) * (next_soc - soc) / (high - low)
    return curve[-1][0]


def _sag_load_limit(capacity: float) -> float:
    """Return the maximum load kW for which learned sag may be removed."""
    return max(2.0, 0.3 * capacity)


@dataclass(slots=True)
class _Curve:
    """Rest-voltage bins and load sag learned for one voltage sensor."""

    bins: dict[int, float] = field(default_factory=dict)  # Reported SOC percent to V.
    sag: float | None = None  # V per kW of battery power, positive when charging.
    zero_volts: float | None = None  # Rest voltage when empty, if known.
    _recent: deque[tuple[datetime, float, float]] = field(default_factory=deque)
    _fit: _Fit | None = None  # Kept until a bin changes.

    def learn_sag(
        self, at: datetime, power_kw: float, volts: float, capacity: float
    ) -> bool:
        """Learn ohmic sag from a power step since the last settled reading."""
        recent = self._recent
        if recent and at < recent[-1][0]:
            return False
        recent.append((at, power_kw, volts))
        while len(recent) > 1 and at - recent[1][0] >= SETTLE_WINDOW:
            recent.popleft()
        then, settled_kw, settled_volts = recent[0]
        step = power_kw - settled_kw
        timely = SETTLE_WINDOW <= at - then <= _STEP_WINDOW
        if not timely or abs(step) < _notable_kw(capacity):
            return False
        sag = (volts - settled_volts) / step
        largest = max(abs(power_kw), abs(settled_kw), _sag_load_limit(capacity))
        if not 0 < sag * largest <= _MAX_SAG_FRACTION * volts:
            return False
        self.sag = sag if self.sag is None else 0.8 * self.sag + 0.2 * sag
        recent.clear()
        recent.append((at, power_kw, volts))
        return True

    def rest_volts(
        self, volts: float | None, power_kw: float, capacity: float
    ) -> float | None:
        """Remove the learned load sag, or return None if the load is too high."""
        if volts is None:
            return None
        if self.sag is not None and abs(power_kw) <= _sag_load_limit(capacity):
            return volts - self.sag * power_kw
        return volts if abs(power_kw) <= max(1.0, 0.05 * capacity) else None

    def learn(self, soc_bin: int, volts: float) -> None:
        """Blend a rest voltage into its SOC bin."""
        previous = self.bins.get(soc_bin)
        self.bins[soc_bin] = volts if previous is None else 0.7 * previous + 0.3 * volts
        self._fit = None

    def _fitted(self) -> _Fit:
        """Find the plateau's gates and the knees that the learned bins support."""
        curve = _isotonic(sorted(self.bins.items()))
        plateau = [p for p in curve if _PLATEAU_LOW <= p[0] <= _PLATEAU_HIGH]
        fit = _Fit()
        if len(plateau) < 3:
            return fit
        (first, low), (last, high) = plateau[0], plateau[-1]
        middle = median(v for _, v in plateau)
        margin = max(_HYSTERESIS_FRACTION * middle, 0.5 * (high - low))
        confirm = _KNEE_CONFIRM_FRACTION * middle
        lower_gate, upper_gate = low - margin, high + margin

        # A knee needs the adjacent end of the plateau, whose voltage would pass for it.
        if first <= 30 and curve[0][0] <= 22 and curve[0][1] <= lower_gate - confirm:
            knee = [p for p in curve if p[0] <= 30]
            zero_volts = self.zero_volts
            if zero_volts is None:
                # Extend the knee's slope below the lowest learned bin.
                (soc, bottom), *above = knee
                zero_volts = next(
                    (
                        bottom - soc * (v - bottom) / (s - soc)
                        for s, v in above
                        if v > bottom
                    ),
                    bottom,
                )
            if zero_volts < knee[0][1]:
                knee = [(0.0, zero_volts), *knee]
            fit = fit._replace(lower_gate=lower_gate, lower_knee=knee)
        if (
            last >= 80
            and curve[-1][0] >= 94
            and curve[-1][1] >= upper_gate + confirm
            and sum(soc >= 90 for soc, _ in curve) >= 2
        ):
            knee = [p for p in curve if p[0] >= 80]
            fit = fit._replace(
                upper_gate=upper_gate,
                upper_knee=knee,
                plateau_top=high + 0.5 * margin,
                plateau_cap=min(97.0, max(88.0, _interpolate(knee, upper_gate))),
            )
        return fit

    def knees(self, volts: float | None, *, allow_upper: bool) -> _Knees:
        """Locate a rest voltage relative to the learned plateau and its steep knees."""
        if volts is None:
            return _NO_KNEES
        if self._fit is None:
            # Fit once per change of the bins, not on every sensor report.
            self._fit = self._fitted()
        fit = self._fit
        lower = upper = plateau_cap = None
        if volts <= fit.lower_gate:
            lower = min(22.0, _interpolate(fit.lower_knee, volts))
        if allow_upper and volts >= fit.upper_gate:
            upper = min(99.5, max(90.0, _interpolate(fit.upper_knee, volts)))
        elif volts <= fit.plateau_top:
            plateau_cap = fit.plateau_cap
        return _Knees(lower, upper, plateau_cap)

    def storage(self) -> _CurveStorage:
        """Return the learned state in its saved form."""
        return {"bins": sorted(self.bins.items()), "sag": self.sag}


@dataclass(slots=True)
class VoltageProfile:
    """Learn rest voltages near a full charge, then read SOC drift from their knees."""

    capacity: float
    low_cell_voltage: float
    pack: _Curve = field(default_factory=_Curve)
    min_cell: _Curve = field(init=False)
    empty_floor: float = 0.0  # Reported SOC that the lower knee implies is empty.
    upper_anchor: tuple[float, float] | None = None  # Reported and stored percent.
    # Kind and stored SOC of a steady reading at a reported 99%.
    top: tuple[str, float] | None = None
    _charged: datetime | None = None  # Latest charging, or first reading after a gap.
    # Start of the current knee readings of one kind, then the weakest one's reported
    # and stored SOC.
    _evidence: tuple[datetime, str, float, float] | None = None

    def __post_init__(self) -> None:
        # The weakest cell is empty at the configured cutoff voltage.
        self.min_cell = _Curve(zero_volts=self.low_cell_voltage)

    def observe(
        self,
        at: datetime,
        soc: float | None,
        power_kw: float | None,
        learning: bool,
        battery_voltage: float | None,
        min_cell_voltage: float | None,
        max_cell_voltage: float | None,
    ) -> bool:
        """Learn while SOC is accurate, else latch drift; return whether to save."""
        return self._observe(
            at,
            soc,
            power_kw,
            learning,
            battery_voltage,
            min_cell_voltage,
            max_cell_voltage,
        )[0]

    def _observe(
        self,
        at: datetime,
        soc: float | None,
        power_kw: float | None,
        learning: bool,
        battery_voltage: float | None,
        min_cell_voltage: float | None,
        max_cell_voltage: float | None,
        *,
        teach: tuple[bool, bool] = (True, True),
        sag: tuple[bool, bool] = (True, True),
        sag_at: tuple[datetime | None, datetime | None] = (None, None),
    ) -> tuple[bool, tuple[bool, bool], tuple[bool, bool]]:
        """Observe voltages and also return which sensors were taught or used for sag."""
        none = (False, False)
        previous_top = self.top
        self.top = None
        if soc is None or power_kw is None:
            self._charged = self._evidence = None
            return False, none, none
        if self._charged is None or power_kw > _notable_kw(self.capacity):
            self._charged = at
        spread = (
            0.0
            if min_cell_voltage is None or max_cell_voltage is None
            else max_cell_voltage - min_cell_voltage
        )
        if spread < -0.02:  # The cell pair was sampled at different times.
            min_cell_voltage = None
        balanced = -0.02 <= spread <= _MAX_CELL_IMBALANCE_V
        sensors = ((self.pack, battery_voltage), (self.min_cell, min_cell_voltage))
        changed = False
        used_sag = [False, False]
        if learning and _PLATEAU_LOW <= soc <= _PLATEAU_HIGH:
            # The flat plateau keeps SOC movement out of the measured voltage step.
            for index, ((curve, volts), fresh, taken) in enumerate(
                zip(sensors, sag, sag_at, strict=True)
            ):
                if fresh and volts is not None:
                    changed |= curve.learn_sag(
                        taken or at, power_kw, volts, self.capacity
                    )
                    used_sag[index] = True
        pack_rest, cell_rest = (
            curve.rest_volts(volts, power_kw, self.capacity) for curve, volts in sensors
        )
        if learning:
            self._evidence = None
            soc_bin = round(soc)
            taught = [False, False]
            if balanced or soc_bin < 90:
                curves = ((self.pack, pack_rest), (self.min_cell, cell_rest))
                for index, ((curve, rest), new) in enumerate(
                    zip(curves, teach, strict=True)
                ):
                    if new and rest is not None:
                        curve.learn(soc_bin, rest)
                        taught[index] = True
                        changed = True
            return changed, (taught[0], taught[1]), (used_sag[0], used_sag[1])

        # Charging leaves a surface voltage that passes for the upper knee until it fades.
        settled = balanced and at - self._charged >= _SURFACE_CHARGE
        pack = self.pack.knees(pack_rest, allow_upper=settled)
        cell = self.min_cell.knees(cell_rest, allow_upper=settled and pack_rest is None)
        lowers = [k.lower for k in (pack, cell) if k.lower is not None]
        knees = _Knees(
            min(lowers, default=None),
            cell.upper if pack.upper is None else pack.upper,
            cell.plateau_cap if pack.plateau_cap is None else pack.plateau_cap,
        )
        kind, stored = "", None
        if knees.lower is not None and soc > knees.lower + 2:
            kind, stored = "lower", knees.lower  # The BMS reads high.
        elif knees.upper is not None and soc < knees.upper - 2:
            kind, stored = "upper", knees.upper  # The BMS reads low.
        elif 99 <= soc < 100:
            # Near full, the voltage refines the learned top-off instead.
            if knees.upper is not None:
                kind, stored = "full", knees.upper
            elif knees.plateau_cap is not None:
                kind, stored = "plateau", knees.plateau_cap
        if stored is None:
            self._evidence = None
            return False, none, none
        evidence = self._evidence
        if evidence is None or evidence[1] != kind:
            evidence = (at, kind, soc, stored)
        elif at - evidence[0] > _STEADY_WINDOW and kind in ("full", "plateau"):
            # Once confirmed steady, track genuine voltage changes while ignoring jitter.
            if (
                previous_top is None
                or previous_top[0] != kind
                or abs(stored - previous_top[1]) >= 0.5
            ):
                evidence = (evidence[0], kind, soc, stored)
        elif abs(stored - soc) < abs(evidence[3] - evidence[2]):
            evidence = (evidence[0], kind, soc, stored)
        self._evidence = evidence
        since, _, reported, stored = evidence
        if at - since < _STEADY_WINDOW:
            return False, none, none
        # One odd reading must not shift the scale, so use the steady reading that
        # disagrees least with the BMS.
        if kind in ("full", "plateau"):
            self.top = (
                previous_top
                if previous_top is not None
                and previous_top[0] == kind
                and abs(stored - previous_top[1]) < 0.5
                else (kind, stored)
            )
            return False, none, none
        # Latch it until the next full charge, then start over.
        self._evidence = None
        if kind == "lower":
            # Find the reported SOC at which the lower knee hits empty.
            floor = min(98.0, (reported - stored) / (1 - stored / 100))
            if floor < self.empty_floor + 1:
                return False, none, none
            self.empty_floor, self.upper_anchor = floor, None
        else:
            # The pack is nearly full below a reported 99%.
            anchor = self.upper_anchor
            if anchor and abs(reported - anchor[0]) < 1 and abs(stored - anchor[1]) < 1:
                return False, none, none
            # The floor protects the battery, so it stays until a confirmed full charge.
            self.upper_anchor = reported, stored
        return True, none, none

    def calibrate(
        self, scale: SocScale, soc: float | None, min_stored: float
    ) -> SocScale:
        """Apply the latched upper anchor and a steady reading at a reported 99%."""
        if scale.reported_empty >= 99:
            return scale
        anchor = self.upper_anchor
        if anchor is not None and scale.reported_empty < anchor[0]:
            scale = scale.with_anchor(*anchor, min_stored)
        if soc is not None and 99 <= soc < 100 and self.top is not None:
            kind, stored = self.top
            candidate = scale.with_anchor(soc, stored, min_stored)
            # A plateau voltage only caps the stored SOC.
            if kind == "full" or candidate.to_stored(soc) < scale.to_stored(soc):
                scale = candidate
        return scale


class VoltageCalibrator:
    """Feed the configured pack and cell voltages into a persisted profile."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        read_battery: Callable[[datetime], BatteryState],
        signal: SignalType[()],
        *,
        external_min_cell: bool = False,
    ) -> None:
        settings = entry_settings(entry)
        self._hass = hass
        self._entry = entry
        self._read_battery = read_battery
        self._signal = signal
        self._external_min_cell = external_min_cell
        self._sources: dict[str, str | None] = {
            key: settings.get(key) for key in _SOURCES
        }
        self._volts: dict[str, tuple[datetime, float | None]] = {}
        self._taught: dict[str, datetime] = {}  # Latest voltage report learned per key.
        self._sag_seen: dict[str, datetime] = {}  # Latest voltage report used for sag.
        # (steady_since, last_seen, power_kw) for battery power.
        self._steady: tuple[datetime, datetime, float] | None = None
        power_source: str | None = settings.get("battery_power")
        pack_source = self._sources["battery_voltage"]
        cell_source = self._sources["min_cell_voltage"]
        # Without measured power, a loaded voltage cannot be told from a rest voltage.
        self._enabled = bool(power_source and (pack_source or cell_source))
        self._scope: tuple[object, ...] = (
            settings["soc"],
            settings["capacity"],
            power_source,
            bool(settings.get("invert_battery_power", False)),
            pack_source,
            cell_source,
        )
        self.profile = VoltageProfile(
            settings["capacity"],
            settings.get("low_cell_voltage", DEFAULT_LOW_CELL_VOLTAGE),
        )
        # Every reading near a full charge refines the profile, so batch the writes.
        self._store = DelayedStore(
            hass, entry, "voltage", self._storage_data, delay=_SAVE_DELAY
        )

    async def async_setup(self, *, observe_seed: bool = True) -> None:
        """Restore the learned profile and watch the configured voltage sensors."""
        if not self._enabled:
            return
        try:
            stored = await self._store.async_load()
            if stored is not None and tuple(stored["scope"]) == self._scope:
                profile = self.profile
                curves: list[_Curve] = []
                for saved, curve in (
                    (stored["pack"], profile.pack),
                    (stored["min_cell"], profile.min_cell),
                ):
                    bins: dict[int, float] = {}
                    for raw_soc, raw_volts in saved["bins"]:
                        if (
                            not isinstance(raw_soc, int)
                            or isinstance(raw_soc, bool)
                            or not 0 <= raw_soc <= 100
                        ):
                            raise ValueError("Invalid stored voltage bin")
                        volts = number(raw_volts)
                        if volts <= 0:
                            raise ValueError("Invalid stored voltage bin")
                        bins[raw_soc] = volts
                    sag = None if saved["sag"] is None else number(saved["sag"])
                    if sag is not None and sag <= 0:
                        raise ValueError("Invalid stored voltage sag")
                    curves.append(_Curve(bins, sag, curve.zero_volts))
                floor = number(stored["empty_floor"])
                anchor = stored["upper_anchor"]
                if anchor is not None:
                    reported, stored_soc = map(number, anchor)
                    anchor = reported, stored_soc
                if not 0 <= floor <= 98 or (
                    anchor and not (0 < anchor[0] < 99 and 0 < anchor[1] <= 100)
                ):
                    raise ValueError("Invalid stored voltage drift")
                profile.pack, profile.min_cell = curves
                profile.empty_floor, profile.upper_anchor = floor, anchor
        except HomeAssistantError, OSError, KeyError, TypeError, ValueError:
            _LOGGER.warning(
                "Could not restore battery voltage calibration", exc_info=True
            )
        for key, source in self._sources.items():
            if source and not (self._external_min_cell and key == "min_cell_voltage"):
                if not observe_seed and (initial := self._hass.states.get(source)):
                    self.record_voltage(
                        key, initial.last_reported, voltage_volts(initial)
                    )
                async_track_meter(
                    self._hass,
                    self._entry,
                    source,
                    voltage_volts,
                    partial(self._observe_voltage, key),
                    seed=observe_seed,
                )

    @callback
    def record_voltage(self, key: str, at: datetime, volts: float | None) -> bool:
        """Store a voltage reading unless disabled or older than the latest one."""
        if not self._enabled:
            return False
        if (previous := self._volts.get(key)) is not None and at < previous[0]:
            return False
        self._volts[key] = (at, volts)
        return True

    @callback
    def _observe_voltage(
        self, key: str, at: datetime, volts: float | None, _previous: datetime | None
    ) -> None:
        if self.record_voltage(key, at, volts):
            self.observe(at)

    def _fresh_reading(self, key: str, at: datetime) -> tuple[datetime, float] | None:
        reading = self._volts.get(key)
        if (
            reading is None
            or reading[1] is None
            or not -SETTLE_WINDOW <= at - reading[0] <= MAX_READING_AGE
        ):
            return None
        return reading[0], reading[1]

    @callback
    def observe(self, at: datetime) -> None:
        """Learn from or read the latest voltages in their battery context."""
        if not self._enabled:
            return
        battery = self._read_battery(at)
        profile = self.profile
        kw, steady, power_at = battery.power_kw, self._steady, battery.power_at
        if kw is None:
            self._steady = None
        else:
            seen = at if power_at is None else power_at
            if (
                steady is None
                or not timedelta() <= seen - steady[1] <= MAX_READING_AGE
                or abs(kw - steady[2]) >= _notable_kw(profile.capacity)
            ):
                self._steady = (seen, seen, kw)
            else:
                self._steady = (steady[0], seen, steady[2])
        drift = (profile.empty_floor, profile.upper_anchor, profile.top)
        learning = (
            battery.last_full is not None
            and timedelta(0) <= at - battery.last_full <= _LEARN_WINDOW
            and battery.low_cell_floor == 0
        )
        pack_reading = self._fresh_reading(_SOURCES[0], at)
        cell_reading = self._fresh_reading(_SOURCES[1], at)
        max_reading = self._fresh_reading(_SOURCES[2], at)
        if learning:
            power_at = battery.power_at
            teach = (
                self._teaches(_SOURCES[0], pack_reading, power_at),
                self._teaches(_SOURCES[1], cell_reading, power_at),
            )
            sag = (
                self._sag_fresh(_SOURCES[0], pack_reading, power_at),
                self._sag_fresh(_SOURCES[1], cell_reading, power_at),
            )
        else:
            teach = sag = (False, False)
        save, taught_flags, sag_flags = profile._observe(
            at,
            battery.soc,
            kw,
            learning,
            pack_reading[1] if pack_reading is not None else None,
            cell_reading[1] if cell_reading is not None else None,
            max_reading[1] if max_reading is not None else None,
            teach=teach,
            sag=sag,
            sag_at=(
                pack_reading[0] if pack_reading is not None else None,
                cell_reading[0] if cell_reading is not None else None,
            ),
        )
        if save:
            self._store.schedule()
        if learning:
            # Mark a voltage report consumed only once the profile actually used it.
            for key, reading, taught, used_sag in zip(
                _SOURCES[:2],
                (pack_reading, cell_reading),
                taught_flags,
                sag_flags,
                strict=True,
            ):
                if reading is not None:
                    if taught:
                        self._taught[key] = reading[0]
                    if used_sag:
                        self._sag_seen[key] = reading[0]
        if drift != (profile.empty_floor, profile.upper_anchor, profile.top):
            async_dispatcher_send(self._hass, self._signal)

    def _sag_fresh(
        self,
        key: str,
        reading: tuple[datetime, float] | None,
        power_at: datetime | None,
    ) -> bool:
        """Return whether a voltage report is new and paired with a current power read."""
        if reading is None or power_at is None:
            return False
        taken = reading[0]
        return (
            taken != self._sag_seen.get(key)
            and -_SAG_PRE_SKEW <= taken - power_at <= SETTLE_WINDOW
        )

    def _teaches(
        self,
        key: str,
        reading: tuple[datetime, float] | None,
        power_at: datetime | None,
    ) -> bool:
        """Return whether a voltage report is new and paired with settled power."""
        if reading is None or self._steady is None or power_at is None:
            return False
        taken = reading[0]
        # Power must have been reported with this voltage and steady for SETTLE_WINDOW.
        return (
            taken != self._taught.get(key)
            and abs(power_at - taken) <= SETTLE_WINDOW
            and self._steady[0] <= min(taken, power_at) - SETTLE_WINDOW
        )

    @callback
    def reset(self) -> None:
        """Drop drift anchors once a confirmed full charge makes SOC accurate again."""
        profile = self.profile
        profile.top = None
        profile._evidence = None
        if profile.empty_floor or profile.upper_anchor:
            profile.empty_floor, profile.upper_anchor = 0.0, None
            self._store.schedule()

    def _storage_data(self) -> VoltageStorage:
        profile = self.profile
        return {
            "scope": self._scope,
            "pack": profile.pack.storage(),
            "min_cell": profile.min_cell.storage(),
            "empty_floor": profile.empty_floor,
            "upper_anchor": profile.upper_anchor,
        }
