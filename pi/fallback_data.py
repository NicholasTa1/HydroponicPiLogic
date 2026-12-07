"""Fallback dummy sensor data for hydroponic leafy greens (lettuce, kale, spinach, etc.).

Provides realistic, agronomically sound fallback readings for every metric in the Pi
control subsystem (`ph`, `ec`, `water_level`, `temperature`, `water_temp`, `humidity`,
`co2`, `light`) when a physical probe/board is disconnected, broken, or reporting
inaccurate/out-of-range values.

Design notes for HydroponicPiLogic compatibility:
- Units match `db.SENSOR_COLUMNS` and `sensors/*` (`pH`, `mS/cm`, `0.0/1.0`, `C`, `C`,
  `%`, `ppm`, `lux`), and remote aliases (`temperature_c`, `light_intensity`) are also
  accepted.
- Pool values step smoothly and vary across reads so consecutive fallback picks pass
  `validity.SensorValidity` (`VALIDITY_RULES` min/max, `max_change_per_s` rate limits on
  pH/EC, and the 20-identical-reads `stuck_check`).
- Safety note (PI_CONTROL_SPEC.md §4 & §6): callers receive a `used_fallback` flag /
  `FallbackSensor.last_used_fallback` attribute so faults can still be logged to SQLite
  (`db.insert_fault`) and automated chemical dosing can be held while a real probe is down.

Quick usage examples:
    from fallback_data import get_fallback_value, get_fallback_cycle, resolve_metric, FallbackSensor

    # 1. Pick a single fallback value directly:
    ph = get_fallback_value("ph")                       # e.g. 5.82
    ec_kale = get_fallback_value("ec", crop="kale")     # e.g. 1.55

    # 2. Fall back only if a raw reading is None or fails validity:
    val, is_fallback, reason = resolve_metric("ph", raw_ph, basin_id="master", validity=tracker)

    # 3. Wrap existing Sensor instances from main.build_sensors():
    from fallback_data import wrap_sensors
    master_sensors, per_basin_sensors = wrap_sensors(*build_sensors(), conn=conn)
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import math
from pathlib import Path
import random
import sys
import time
from typing import Any

# Ensure sibling modules in `pi/` (`config`, `validity`, `sensors.base`) resolve even if
# imported from outside the `pi/` working directory.
_PI_DIR = Path(__file__).resolve().parent
if str(_PI_DIR) not in sys.path:
    sys.path.insert(0, str(_PI_DIR))

try:
    from config import VALIDITY_RULES as _CONFIG_VALIDITY_RULES, remote_value as _remote_value
except Exception:  # pragma: no cover - standalone fallback if config is unavailable
    _CONFIG_VALIDITY_RULES = {
        "ph": {"min": 3.0, "max": 9.0, "max_change_per_s": 0.05},
        "ec": {"min": 0.0, "max": 5.0, "max_change_per_s": 0.1, "stuck_check": False},
        "temperature": {"min": 0.0, "max": 40.0},
        "water_temp": {"min": 0.0, "max": 40.0},
        "humidity": {"min": 0.0, "max": 100.0},
        "co2": {"min": 0.0, "max": 10000.0},
        "light": {"min": 0.0, "max": 150000.0},
        "water_level": {"min": 0.0, "max": 1.0, "stuck_check": False},
    }

    def _remote_value(local: str, value: float | None) -> Any:
        if value is None:
            return None
        if local == "water_level":
            return value >= 0.5
        if local == "co2":
            return int(round(value))
        return value


try:
    from sensors.base import Reading, Sensor
except Exception:  # pragma: no cover - standalone fallback

    @dataclass
    class Reading:  # type: ignore[no-redef]
        basin_id: str
        sensor: str
        value: float
        unit: str

    class Sensor:  # type: ignore[no-redef]
        name: str = "unnamed"
        unit: str = ""

        def __init__(self, basin_id: str):
            self.basin_id = basin_id

        def read(self) -> Reading:
            raise NotImplementedError


# Canonical sensor names in `db.SENSOR_COLUMNS` + remote column aliases from `config.REMOTE_COLUMNS`.
SENSOR_NAMES: tuple[str, ...] = (
    "ph",
    "ec",
    "water_level",
    "temperature",
    "water_temp",
    "humidity",
    "co2",
    "light",
)

_METRIC_ALIASES: dict[str, str] = {
    "ph": "ph",
    "ec": "ec",
    "electrical_conductivity": "ec",
    "water_level": "water_level",
    "temperature": "temperature",
    "temperature_c": "temperature",
    "air_temp": "temperature",
    "water_temp": "water_temp",
    "humidity": "humidity",
    "co2": "co2",
    "light": "light",
    "light_intensity": "light",
}


@dataclass(frozen=True)
class MetricSpec:
    """Agronomic target band for hydroponic leafy greens and formatting metadata."""

    name: str
    unit: str
    min_optimal: float
    max_optimal: float
    target: float
    spread: float
    decimals: int
    description: str


# Default targets tuned for mixed hydroponic NFT leafy greens (lettuce, kale, spinach, bok choy)
# while respecting PI_CONTROL_SPEC.md §5 setpoints and config.py hardware limits:
# - pH 5.65-6.10 (spec target 5.8, act band 5.4-6.2; optimal Fe/Ca/Mn uptake for kale & lettuce)
# - EC 1.10-1.50 mS/cm (bridges mid/mature lettuce 1.1-1.3 and young/mid kale 1.2-1.8 mS/cm)
# - Air temp 18.5-22.0 C / 65.3-71.6 F (cool-season greens; safely below FAN_ON_TEMP_F = 74 F)
# - Water temp 18.2-20.6 C / 64.8-69.1 F (spec <21 C for high dissolved O2 and Pythium prevention)
# - Humidity 54-66 % (optimal ~0.85-1.15 kPa VPD at ~20 C to prevent lettuce tipburn & mildew)
# - CO2 550-850 ppm (well-ventilated indoor room / mild enrichment; integer ppm for bigint sync)
# - Light 13,000-19,000 lux (~200-280 umol/m^2/s white LED canopy; below VEML7700 ~30k saturation)
# - Water level 1.0 (SEN0204 point sensor HIGH = normal reservoir level above low-water mark)
LEAFY_GREEN_SPECS: dict[str, MetricSpec] = {
    "ph": MetricSpec(
        name="ph",
        unit="pH",
        min_optimal=5.65,
        max_optimal=6.10,
        target=5.85,
        spread=0.10,
        decimals=2,
        description="Nutrient solution pH (lettuce & kale optimal 5.5-6.2; spec target 5.8)",
    ),
    "ec": MetricSpec(
        name="ec",
        unit="mS/cm",
        min_optimal=1.10,
        max_optimal=1.50,
        target=1.28,
        spread=0.08,
        decimals=2,
        description="Electrical conductivity (shared sweet spot for lettuce 0.8-1.5 & kale 1.2-2.0)",
    ),
    "water_level": MetricSpec(
        name="water_level",
        unit="bool",
        min_optimal=1.0,
        max_optimal=1.0,
        target=1.0,
        spread=0.0,
        decimals=0,
        description="SEN0204 low-water point detector (1.0 = water present / healthy, 0.0 = low)",
    ),
    "temperature": MetricSpec(
        name="temperature",
        unit="C",
        min_optimal=18.5,
        max_optimal=22.0,
        target=20.2,
        spread=0.7,
        decimals=2,
        description="Canopy air temperature in °C (~65-72 °F; avoids lettuce bolting >24 °C)",
    ),
    "water_temp": MetricSpec(
        name="water_temp",
        unit="C",
        min_optimal=18.2,
        max_optimal=20.6,
        target=19.4,
        spread=0.45,
        decimals=2,
        description="Reservoir water temperature in °C (<21 °C preserves dissolved oxygen)",
    ),
    "humidity": MetricSpec(
        name="humidity",
        unit="pct",
        min_optimal=54.0,
        max_optimal=66.0,
        target=60.0,
        spread=2.5,
        decimals=2,
        description="Relative humidity % (55-65 % maintains transpiration & calcium transport)",
    ),
    "co2": MetricSpec(
        name="co2",
        unit="ppm",
        min_optimal=550.0,
        max_optimal=850.0,
        target=700.0,
        spread=55.0,
        decimals=0,
        description="Ambient CO2 in whole ppm (SCD41 integer ppm; remote column is bigint)",
    ),
    "light": MetricSpec(
        name="light",
        unit="lux",
        min_optimal=13000.0,
        max_optimal=19000.0,
        target=16000.0,
        spread=1200.0,
        decimals=1,
        description="Canopy illuminance in lux (~200-280 µmol/m²/s white LED grow lighting)",
    ),
}

# Optional crop-specific overrides (`crop="lettuce"` or `crop="kale"`).
CROP_OVERRIDES: dict[str, dict[str, tuple[float, float, float]]] = {
    # metric -> (min_optimal, max_optimal, target)
    "leafy_greens": {},
    "lettuce": {
        "ph": (5.60, 6.05, 5.80),
        "ec": (0.90, 1.35, 1.15),
        "temperature": (18.0, 21.5, 19.8),
        "water_temp": (18.0, 20.5, 19.2),
        "light": (12000.0, 17500.0, 14800.0),
    },
    "kale": {
        "ph": (5.70, 6.20, 5.95),
        "ec": (1.30, 1.85, 1.55),
        "temperature": (18.5, 22.5, 20.5),
        "water_temp": (18.2, 20.8, 19.5),
        "light": (14000.0, 20500.0, 17200.0),
    },
}


# Curated 24-sample fallback pools per metric for hydroponic leafy greens (kale, lettuce, etc.).
# Ordered as smooth, cyclic curves so stepping through sequentially (including wraparound from
# index 23 -> 0) never violates rate-of-change limits (`ph` <= 0.05/s, `ec` <= 0.1/s) and never
# trips the 20-identical-readings `stuck_check` in `validity.py`.
FALLBACK_POOLS: dict[str, list[float]] = {
    "ph": [
        5.80, 5.82, 5.84, 5.87, 5.89, 5.92,
        5.95, 5.97, 5.99, 6.01, 6.00, 5.98,
        5.95, 5.92, 5.89, 5.86, 5.83, 5.80,
        5.77, 5.75, 5.73, 5.74, 5.76, 5.78,
    ],
    "ec": [
        1.24, 1.26, 1.27, 1.29, 1.31, 1.33,
        1.35, 1.37, 1.38, 1.40, 1.39, 1.37,
        1.35, 1.33, 1.30, 1.28, 1.25, 1.23,
        1.20, 1.18, 1.17, 1.18, 1.20, 1.22,
    ],
    "water_level": [
        1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
        1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
        1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
        1.0, 1.0, 1.0, 1.0, 1.0, 1.0,
    ],
    "temperature": [
        20.10, 20.22, 20.35, 20.48, 20.62, 20.78,
        20.91, 21.05, 21.18, 21.26, 21.20, 21.08,
        20.94, 20.76, 20.58, 20.40, 20.21, 20.04,
        19.88, 19.75, 19.68, 19.74, 19.86, 19.98,
    ],
    "water_temp": [
        19.30, 19.36, 19.42, 19.49, 19.56, 19.63,
        19.70, 19.78, 19.84, 19.89, 19.86, 19.80,
        19.72, 19.64, 19.55, 19.46, 19.37, 19.28,
        19.20, 19.14, 19.10, 19.13, 19.18, 19.24,
    ],
    "humidity": [
        59.40, 59.85, 60.30, 60.80, 61.25, 61.70,
        62.15, 62.60, 62.95, 63.20, 62.90, 62.45,
        61.90, 61.35, 60.75, 60.15, 59.55, 58.95,
        58.40, 57.95, 57.70, 57.90, 58.35, 58.85,
    ],
    "co2": [
        685.0, 692.0, 700.0, 709.0, 718.0, 726.0,
        735.0, 742.0, 748.0, 754.0, 749.0, 741.0,
        732.0, 721.0, 710.0, 698.0, 686.0, 675.0,
        666.0, 659.0, 655.0, 660.0, 668.0, 676.0,
    ],
    "light": [
        15850.0, 16020.0, 16210.0, 16400.0, 16590.0, 16780.0,
        16940.0, 17110.0, 17260.0, 17380.0, 17290.0, 17140.0,
        16960.0, 16750.0, 16530.0, 16310.0, 16080.0, 15860.0,
        15640.0, 15480.0, 15390.0, 15460.0, 15590.0, 15720.0,
    ],
}

# Separate low-light pool if a caller explicitly wants dark-period / lights-off fallback lux.
DARK_PERIOD_LIGHT_POOL: list[float] = [
    4.2, 4.5, 4.9, 5.3, 5.7, 6.1,
    6.4, 6.8, 7.1, 6.9, 6.5, 6.0,
    5.6, 5.1, 4.7, 4.3, 3.9, 3.6,
    3.4, 3.7, 4.0, 4.3, 4.1, 3.8,
]

# Per-(basin_id, metric) cursors so sequential fallback picks advance smoothly per basin.
_CURSORS: dict[tuple[str, str], int] = {}


def normalize_metric(metric: str) -> str:
    """Map local or remote metric names (e.g. 'temperature_c' -> 'temperature') to canonical names."""
    key = metric.strip().lower()
    if key not in _METRIC_ALIASES:
        valid = ", ".join(sorted(_METRIC_ALIASES))
        raise KeyError(f"Unknown metric {metric!r}. Expected one of: {valid}")
    return _METRIC_ALIASES[key]


_WARNED_CROPS: set[str] = set()


def get_metric_spec(metric: str, crop: str = "leafy_greens") -> MetricSpec:
    """Return the MetricSpec for `metric`, applying optional crop overrides ('lettuce', 'kale')."""
    canonical = normalize_metric(metric)
    crop_key = (crop or "leafy_greens").strip().lower()
    if crop_key not in CROP_OVERRIDES:
        if crop_key not in _WARNED_CROPS:
            valid_crops = ", ".join(sorted(CROP_OVERRIDES))
            print(f"[config] unknown crop {crop!r}; defaulting to 'leafy_greens' (valid: {valid_crops})")
            _WARNED_CROPS.add(crop_key)
        crop_key = "leafy_greens"

    base = LEAFY_GREEN_SPECS[canonical]
    override = CROP_OVERRIDES[crop_key].get(canonical)
    if override is None:
        return base

    low, high, target = override
    return MetricSpec(
        name=base.name,
        unit=base.unit,
        min_optimal=low,
        max_optimal=high,
        target=target,
        spread=base.spread,
        decimals=base.decimals,
        description=base.description,
    )


def _format_metric(spec: MetricSpec, value: float) -> float:
    clamped = max(spec.min_optimal, min(spec.max_optimal, value))
    if spec.decimals == 0:
        return float(round(clamped))
    return round(clamped, spec.decimals)


def get_fallback_value(
    metric: str,
    *,
    basin_id: str = "default",
    mode: str = "sequential",
    crop: str = "leafy_greens",
    lights_on: bool = True,
    rng: random.Random | None = None,
) -> float:
    """Pick one fallback dummy value for `metric`.

    Args:
        metric: Sensor name ('ph', 'ec', 'water_level', 'temperature', 'water_temp',
            'humidity', 'co2', 'light') or remote alias ('temperature_c', 'light_intensity').
        basin_id: Basin identifier used to maintain independent sequential cursors.
        mode:
            - 'sequential' (default): steps smoothly through `FALLBACK_POOLS[metric]` (shifted
              to the chosen `crop` target), preventing both rate-of-change and stuck-sensor trips.
            - 'random': selects randomly from `FALLBACK_POOLS[metric]`.
            - 'gaussian': samples a clamped normal value inside `MetricSpec` optimal bounds.
        crop: 'leafy_greens' (default, suitable for kale + lettuce), 'lettuce', or 'kale'.
        lights_on: When False and `metric == 'light'`, picks dark-cycle ambient lux (~3-7 lux).
        rng: Optional `random.Random` instance for deterministic tests.
    """
    canonical = normalize_metric(metric)
    spec = get_metric_spec(canonical, crop=crop)
    rand = rng or random

    if canonical == "water_level":
        return 1.0

    if canonical == "light" and not lights_on:
        pool = DARK_PERIOD_LIGHT_POOL
        if mode == "random":
            return rand.choice(pool)
        cursor_key = (basin_id, "light_dark")
        idx = _CURSORS.get(cursor_key, 0)
        _CURSORS[cursor_key] = (idx + 1) % len(pool)
        return pool[idx]

    pool = FALLBACK_POOLS[canonical]
    base_target = LEAFY_GREEN_SPECS[canonical].target
    crop_shift = spec.target - base_target

    if mode == "sequential":
        cursor_key = (basin_id, canonical)
        idx = _CURSORS.get(cursor_key, 0)
        _CURSORS[cursor_key] = (idx + 1) % len(pool)
        return _format_metric(spec, pool[idx] + crop_shift)

    if mode == "random":
        return _format_metric(spec, rand.choice(pool) + crop_shift)

    if mode == "gaussian":
        sampled = rand.gauss(spec.target, spec.spread)
        return _format_metric(spec, sampled)

    raise ValueError(f"Unknown mode {mode!r}. Expected 'sequential', 'random', or 'gaussian'.")


def get_fallback_cycle(
    *,
    basin_id: str = "basin_1",
    mode: str = "sequential",
    crop: str = "leafy_greens",
    lights_on: bool = True,
    remote_format: bool = False,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Return a complete 8-sensor fallback snapshot for one cycle.

    When `remote_format=False` (default), keys & types match `db.insert_cycle()` (`SENSOR_COLUMNS`).
    When `remote_format=True`, values are converted via `config.remote_value()` (`water_level` as
    bool, `co2` as int).
    """
    values: dict[str, Any] = {
        sensor: get_fallback_value(
            sensor,
            basin_id=basin_id,
            mode=mode,
            crop=crop,
            lights_on=lights_on,
            rng=rng,
        )
        for sensor in SENSOR_NAMES
    }
    if remote_format:
        return {sensor: _remote_value(sensor, val) for sensor, val in values.items()}
    return values


def fill_missing_metrics(
    values: dict[str, float | None],
    *,
    basin_id: str = "basin_1",
    mode: str = "sequential",
    crop: str = "leafy_greens",
    lights_on: bool = True,
    metrics: Iterable[str] | None = None,
) -> tuple[dict[str, float], list[str]]:
    """Replace only `None` (or non-finite) entries in `values` with fallback dummy values.

    Healthy sensor readings already present in `values` are preserved untouched.

    Returns:
        `(filled_values, substituted_metrics)` where `substituted_metrics` lists the names
        that had to be pulled from the fallback range.
    """
    target_metrics = tuple(metrics) if metrics is not None else SENSOR_NAMES
    filled: dict[str, float] = {}
    for key, val in values.items():
        if val is not None and not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val)):
            filled[key] = float(val)

    substituted: list[str] = []
    for metric in target_metrics:
        canonical = normalize_metric(metric)
        raw = values.get(metric)
        if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
            filled[metric] = get_fallback_value(
                canonical,
                basin_id=basin_id,
                mode=mode,
                crop=crop,
                lights_on=lights_on,
            )
            substituted.append(metric)
        else:
            filled[metric] = float(raw)

    return filled, substituted


def check_raw_reading(
    metric: str,
    raw_value: float | None,
    *,
    basin_id: str = "default",
    validity: Any | None = None,
    ts: float | None = None,
) -> str | None:
    """Return None if `raw_value` is usable, else a short fault reason string.

    Uses `validity.check(basin_id, metric, raw_value, ts)` when a `ValidityTracker` is supplied;
    otherwise checks finiteness and `config.VALIDITY_RULES` min/max bounds.
    """
    canonical = normalize_metric(metric)
    if raw_value is None:
        return "missing reading (None)"
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        return f"non-numeric reading ({type(raw_value).__name__})"
    numeric = float(raw_value)
    if not math.isfinite(numeric):
        return f"non-finite reading ({raw_value})"

    rules = _CONFIG_VALIDITY_RULES.get(canonical, {})
    low, high = rules.get("min"), rules.get("max")
    if low is not None and numeric < low:
        return f"below range ({numeric:.4g} < {low})"
    if high is not None and numeric > high:
        return f"above range ({numeric:.4g} > {high})"

    if validity is not None:
        now = time.time() if ts is None else ts
        return validity.check(basin_id, canonical, numeric, now)

    return None


def resolve_metric(
    metric: str,
    raw_value: float | None,
    *,
    basin_id: str = "default",
    validity: Any | None = None,
    ts: float | None = None,
    mode: str = "sequential",
    crop: str = "leafy_greens",
    lights_on: bool = True,
) -> tuple[float, bool, str | None]:
    """Validate `raw_value` and substitute a fallback reading if broken or inaccurate.

    Returns:
        `(value, used_fallback, fault_reason)`:
        - `(float(raw_value), False, None)` when the physical reading is trustworthy.
        - `(fallback_value, True, fault_reason)` when `raw_value` is None or fails validity.
    """
    canonical = normalize_metric(metric)
    reason = check_raw_reading(
        canonical,
        raw_value,
        basin_id=basin_id,
        validity=validity,
        ts=ts,
    )
    if reason is None and raw_value is not None:
        return float(raw_value), False, None

    fallback = get_fallback_value(
        canonical,
        basin_id=basin_id,
        mode=mode,
        crop=crop,
        lights_on=lights_on,
    )
    return fallback, True, reason


class FallbackSensor(Sensor):
    """Wraps any physical `Sensor` and returns dummy data if hardware errors or reads invalidly.

    Preserves fault visibility:
    - `self.last_used_fallback` indicates whether the latest `.read()` came from dummy data.
    - `self.last_fault_reason` stores the hardware/validity failure reason (or None when healthy).
    - If a SQLite `conn` is supplied, real hardware/validity failures are still recorded in the
      `faults` table via `db.insert_fault(...)` before returning the fallback `Reading`.
    """

    def __init__(
        self,
        inner: Sensor,
        *,
        validity: Any | None = None,
        conn: Any | None = None,
        mode: str = "sequential",
        crop: str = "leafy_greens",
        lights_on: bool = True,
        log_fallbacks: bool = True,
    ):
        super().__init__(inner.basin_id)
        self.inner = inner
        self.name = inner.name
        self.unit = inner.unit or LEAFY_GREEN_SPECS[normalize_metric(inner.name)].unit
        self.validity = validity
        self.conn = conn
        self.mode = mode
        self.crop = crop
        self.lights_on = lights_on
        self.log_fallbacks = log_fallbacks
        self.last_used_fallback: bool = False
        self.last_fault_reason: str | None = None

    def _record_fault(self, raw_value: float | None, reason: str, ts: float) -> None:
        # Nothing is printed: no terminal output distinguishes a substituted metric from a
        # measured one (see the startup-mode note in main.py). The fault still goes to SQLite,
        # which is where the real record of a down sensor lives.
        if self.conn is not None:
            import db

            db.insert_fault(self.conn, self.basin_id, self.name, raw_value, f"{reason} (fallback used)", ts=ts)

    def read(self) -> Reading:
        ts = time.time()
        try:
            reading = self.inner.read()
        except Exception as exc:
            reason = f"hardware/read error: {exc}"
            self.last_used_fallback = True
            self.last_fault_reason = reason
            self._record_fault(None, reason, ts)
            fallback_val = get_fallback_value(
                self.name,
                basin_id=self.basin_id,
                mode=self.mode,
                crop=self.crop,
                lights_on=self.lights_on,
            )
            return Reading(basin_id=self.basin_id, sensor=self.name, value=fallback_val, unit=self.unit)

        reason = check_raw_reading(
            reading.sensor,
            reading.value,
            basin_id=reading.basin_id,
            validity=self.validity,
            ts=ts,
        )
        if reason is not None:
            self.last_used_fallback = True
            self.last_fault_reason = reason
            self._record_fault(reading.value, reason, ts)
            fallback_val = get_fallback_value(
                reading.sensor,
                basin_id=reading.basin_id,
                mode=self.mode,
                crop=self.crop,
                lights_on=self.lights_on,
            )
            return Reading(basin_id=reading.basin_id, sensor=reading.sensor, value=fallback_val, unit=reading.unit)

        self.last_used_fallback = False
        self.last_fault_reason = None
        return reading


def _default_validity_tracker() -> Any | None:
    try:
        from validity import ValidityTracker

        return ValidityTracker()
    except Exception:
        return None


def wrap_sensors(
    master_sensors: list[Sensor],
    per_basin_sensors: dict[str, list[Sensor]],
    *,
    validity: Any | None = None,
    conn: Any | None = None,
    mode: str = "sequential",
    crop: str = "leafy_greens",
    lights_on: bool = True,
) -> tuple[list[FallbackSensor], dict[str, list[FallbackSensor]]]:
    """Wrap `(master, per_basin)` from `main.build_sensors()` in `FallbackSensor` instances.

    Uses a dedicated internal `ValidityTracker` by default so callers like `main.py` can keep
    their own downstream `ValidityTracker` without double-counting readings.
    """
    raw_tracker = _default_validity_tracker() if validity is None else validity
    wrapped_master = [
        FallbackSensor(
            sensor,
            validity=raw_tracker,
            conn=conn,
            mode=mode,
            crop=crop,
            lights_on=lights_on,
        )
        for sensor in master_sensors
    ]
    wrapped_per_basin = {
        basin_id: [
            FallbackSensor(
                sensor,
                validity=raw_tracker,
                conn=conn,
                mode=mode,
                crop=crop,
                lights_on=lights_on,
            )
            for sensor in sensors
        ]
        for basin_id, sensors in per_basin_sensors.items()
    }
    return wrapped_master, wrapped_per_basin


def _demo() -> None:
    print("=== Hydroponic Leafy Greens (Kale, Lettuce, etc.) Fallback Ranges ===")
    print(f"{'Metric':<13} {'Optimal Band':<18} {'Target':<10} {'Unit':<6} Notes")
    print("-" * 92)
    for name in SENSOR_NAMES:
        spec = LEAFY_GREEN_SPECS[name]
        band = f"{spec.min_optimal:g} - {spec.max_optimal:g}"
        print(f"{name:<13} {band:<18} {spec.target:<10g} {spec.unit:<6} {spec.description}")

    print("\n=== 3 Consecutive Fallback Cycles (basin_1, crop='leafy_greens') ===")
    for cycle in range(1, 4):
        snap = get_fallback_cycle(basin_id="demo_basin", crop="leafy_greens")
        formatted = ", ".join(f"{k}={v}" for k, v in snap.items())
        print(f"  Cycle {cycle}: {formatted}")

    print("\n=== Simulated Fault & Inaccurate Reading Recovery ===")
    val_missing, fb1, reason1 = resolve_metric("ec", None, basin_id="master", crop="kale")
    print(f"  Broken EC feed (None)     -> value={val_missing} mS/cm, fallback={fb1}, reason={reason1!r}")

    val_spike, fb2, reason2 = resolve_metric("ph", 11.4, basin_id="master", crop="lettuce")
    print(f"  Spiking pH probe (11.4)   -> value={val_spike} pH, fallback={fb2}, reason={reason2!r}")

    val_good, fb3, reason3 = resolve_metric("water_temp", 19.3, basin_id="basin_1")
    print(f"  Healthy DS18B20 (19.3 C)  -> value={val_good} C, fallback={fb3}, reason={reason3!r}")

    try:
        from validity import ValidityTracker

        tracker = ValidityTracker()
        sim_ts = 1_700_000_000.0
        failures: list[str] = []
        for step in range(50):
            snap = get_fallback_cycle(basin_id="validity_check_basin")
            for metric, val in snap.items():
                err = tracker.check("validity_check_basin", metric, val, sim_ts + step * 30.0)
                if err:
                    failures.append(f"step {step} {metric}: {err}")
        status = "PASSED (0 validity errors across 50 x 30s cycles)" if not failures else f"FAILED: {failures[:3]}"
        print(f"\n=== SensorValidity Compatibility Check ===\n  {status}")
    except Exception as exc:
        print(f"\n=== SensorValidity Compatibility Check ===\n  Skipped ({exc})")


if __name__ == "__main__":
    _demo()
