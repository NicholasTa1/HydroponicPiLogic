"""Unified hydroponic Pi controller: sensors, fallback data, fan control, camera CV, valve refill, SQLite & Supabase sync.

Runs as a single executable (`python3 main.py` or via `hydro-sensors.service`):
- Every 30s (`SAMPLE_INTERVAL_S`): reads all 8 sensors (`ph`, `ec`, `water_level`, `temperature`,
  `water_temp`, `humidity`, `co2`, `light`), validates against spec §4, updates `FanController`
  on raw trusted temperature, substitutes realistic leafy-green fallback values (`fallback_data.py`)
  for any sensor that errors/returns None/fails validity when fallback is enabled (--fallback),
  writes the complete cycle row to local SQLite (`hydro.db`), and syncs pending rows (along with
  the latest camera CV metrics when available) to Supabase (`sensor_readings`).
- Background worker thread (merged from `camera.py`): monitors the SEN0204 water-level pin and
  drives the NITRA refill solenoid valve with debounce/cooldown/45s hard safety cutoff, and
  periodically captures & analyzes plant canopy frames via OpenCV Excess Green + HSV stress
  segmentation (`captures/*_raw.jpg`, `captures/*_overlay.jpg`, `captures/plant_log.csv`).
  Isolated in its own thread so camera warmup or a 45s refill cycle never delays or blocks
  sensor logging and fallback database writes.
- Bluetooth thread (`BleWorker`, server code in `ble_server.py`): advertises the BLE history
  service so the phone app can fetch recent readings without Wi-Fi. Read-only, retried on
  failure, and disabled with `--no-ble` or `HYDRO_BLE=0` (then run `ble_server.py` on its
  own if wanted, never both).
"""

from __future__ import annotations

import csv
from datetime import datetime
import math
import os
from pathlib import Path
import signal
import statistics
import sys
import threading
import time
from typing import Any

# Ensure sibling modules in `pi/` resolve whether invoked as `python3 main.py` from `pi/`
# or `python3 pi/main.py` from the repository root.
_PI_DIR = Path(__file__).resolve().parent
if str(_PI_DIR) not in sys.path:
    sys.path.insert(0, str(_PI_DIR))

import db
import sync
from config import (
    BASIN_IDS,
    DEVICE_ID_SOURCE,
    DEVICE_NAME,
    FALLBACK_CROP,
    fallback_enabled,
    set_fallback_enabled,
    MASTER_BASIN,
    SAMPLE_INTERVAL_S,
    SYNC_BATCH_LIMIT,
    SYNC_INTERVAL_S,
    SYSTEM_NAME,
)
from control import FanController
from fallback_data import fill_missing_metrics
from sensors.environment import (
    CO2Sensor,
    HumiditySensor,
    LightSensor,
    TemperatureSensor,
    WaterTempSensor,
)
from sensors.master_basin import ECSensor, PHSensor, WaterLevelSensor
from validity import ValidityTracker

# ---------------- CAMERA CV & REFILL VALVE CONFIG (merged from camera.py) ----------------
CAMERA_INDEX = int(os.environ.get("HYDRO_CAMERA_INDEX", "0"))
WIDTH, HEIGHT = 1280, 720     # 720p keeps memory/CPU low on a Pi; raise if you need detail
WARMUP_FRAMES = 30            # discard frames so the sensor settles
FIXED_EXPOSURE = None         # driver-specific value, e.g. -6 on many Linux webcams; None = leave alone
ROI = None                    # (x, y, w, h) crop to just the plant tray; None = full frame
WHITE_PATCH = None            # (x, y, w, h) of a white/gray reference card in frame; None = skip

MIN_BRIGHTNESS = 40           # ignore pixels darker than this (chromaticity is noisy in shadow)
EXG_THRESHOLD = 0.05          # normalized ExG cutoff for "green"
STRESS_HUE = (10, 34)         # OpenCV hue (0-179): yellow/brown range
STRESS_MIN_SAT = 80
STRESS_MIN_VAL = 60
CM2_PER_PIXEL = 0.015         # calibrate with an object of known size at plant distance

OUTPUT_DIR = _PI_DIR / "captures"
KEEP_DAYS = 30                # delete saved images older than this (protects the SD card); CSV is kept
LOG_FILE = OUTPUT_DIR / "plant_log.csv"
BASELINE_WINDOW = 5           # compare against median of the last N captures
CANOPY_DROP_LIMIT = 0.15      # flag if canopy shrinks >15% vs baseline
STRESS_RISE_LIMIT = 0.10      # flag if yellow/brown fraction rises by 0.10
EXG_DROP_LIMIT = 0.03         # flag if mean green strength drops by this much
CAMERA_INTERVAL_SEC = float(os.environ.get("HYDRO_CAMERA_INTERVAL_SEC", "15"))
REFILL_POLL_SEC = 10.0

# No SENSOR_PIN here. The float switch is one wire on one pin, and config.WATER_LEVEL_GPIO_PIN
# is where that number lives; this module used to carry its own copy (11) that disagreed with
# it (17). The refill loop now reads the same WaterLevelSensor instance main() already built,
# so there is one pin, one gpiozero device and one pull configuration for it.
VALVE_PIN = 10                # BCM GPIO 10 wired to the DFR0457 MOSFET gate for the NITRA valve
RELAY_ACTIVE_HIGH = True      # DFR0457 is a MOSFET driven straight off the gate: active HIGH.
                              # False here would invert it, so logical "off" would drive the pin
                              # high and OPEN the valve -- including in close_safely(), the
                              # handler whose whole job is to shut the water off.

SENSOR_DEBOUNCE_SEC = 2.0     # Confirm LOW for 2s to ignore splashes
OVERFILL_BUFFER_SEC = 5.0     # Extra fill after hitting 1 (set 0.0 for instant stop)
MAX_REFILL_TIMEOUT_SEC = 45.0 # Hard cutoff if sensor falls off the tank wall
COOLDOWN_SEC = 300.0          # Minimum 5-minute wait between refills
# -----------------------------------------------------------------------------------------

_MASTER_METRIC_NAMES = ("ec", "ph", "water_level")
_fan_error_logged: set[str] = set()


# =========================================================================================
# Camera CV & NITRA Valve Refill Subsystem (merged from camera.py, fault-isolated)
# =========================================================================================

class ValveRefillController:
    """Lazy, fault-isolated wrapper around the NITRA valve output.

    The level reading comes from the shared WaterLevelSensor rather than a second gpiozero
    device of our own. Two devices on one pin is a GPIOPinInUse error in this process, and
    the two were configured differently anyway: this class used pull_up=False (internal
    pull-down ON), which sensors/master_basin.py documents as dragging the divider's HIGH
    level toward the Pi's threshold and making it read intermittently.
    """

    def __init__(self, level_sensor: Any | None = None) -> None:
        self.level_sensor = level_sensor
        self.valve_relay: Any | None = None
        self.last_refill_time: float = 0.0
        self._init_attempted: bool = False
        self._available: bool = False

    def _ensure_devices(self) -> bool:
        if self._init_attempted:
            return self._available
        self._init_attempted = True

        try:
            from gpiozero import OutputDevice

            pin_kwargs: dict[str, Any] = {}
            if os.name == "nt":
                # Scope MockFactory strictly to the valve output on Windows so
                # WaterLevelSensor in sensors/master_basin.py is not silently bound to a
                # 0-valued mock pin.
                from gpiozero.pins.mock import MockFactory

                pin_kwargs["pin_factory"] = MockFactory()

            self.valve_relay = OutputDevice(
                VALVE_PIN,
                active_high=RELAY_ACTIVE_HIGH,
                initial_value=False,
                **pin_kwargs,
            )
            self._available = True
            # The Windows "water rising" simulator that used to live here drove this class's
            # own mock level pin. That device is gone -- the level reading is the shared
            # WaterLevelSensor now, and faking it belongs with that sensor, not here.
            return True
        except Exception as exc:
            print(f"[valve] GPIO refill control unavailable ({exc}); sensor logging continues")
            self._available = False
            return False

    def _water_present(self) -> bool:
        """True when the float switch reads HIGH. Raises if the sensor cannot be read.

        Deliberately not swallowing the error: the caller treats an unreadable level as "do
        not open the valve", which is the safe direction. Returning False here would mean
        "water is low" and open it.
        """
        return self.level_sensor.read().value >= 0.5

    def check_and_refill_water(self, stop_event: threading.Event | None = None) -> tuple[bool, float]:
        """Checks SEN0204 sensor; opens NITRA valve when 0 (LOW) and stops when 1 (HIGH)."""
        if not self._ensure_devices() or self.level_sensor is None or self.valve_relay is None:
            return False, 0.0

        try:
            for _ in range(4):
                if stop_event is not None and stop_event.is_set():
                    return False, 0.0
                if self._water_present():  # 1 (HIGH) = water present
                    return False, 0.0
                time.sleep(SENSOR_DEBOUNCE_SEC / 4.0)
        except Exception as exc:
            print(f"[valve] level sensor read failed: {exc}")
            return False, 0.0

        if (time.time() - self.last_refill_time) < COOLDOWN_SEC:
            return False, 0.0

        start_time = time.time()
        try:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Water LOW (0). Opening NITRA valve...")
            self.valve_relay.on()

            while not self._water_present():
                if stop_event is not None and stop_event.is_set():
                    print("[valve] Shutdown requested during refill! Stopping valve immediately.")
                    break
                if (time.time() - start_time) >= MAX_REFILL_TIMEOUT_SEC:
                    print("WARNING: 45s safety timeout reached before sensor read 1! Stopping valve.")
                    break
                time.sleep(0.5)
            else:
                print("Sensor output 1 (Water detected)! Stopping refill...")
                if OVERFILL_BUFFER_SEC > 0:
                    if stop_event is not None:
                        stop_event.wait(OVERFILL_BUFFER_SEC)
                    else:
                        time.sleep(OVERFILL_BUFFER_SEC)

            duration = round(time.time() - start_time, 1)
            self.last_refill_time = time.time()
            return True, duration
        except Exception as exc:
            print(f"[valve] Error during water refill: {exc}")
            return False, round(time.time() - start_time, 1)
        finally:
            self.close_safely()

    def close_safely(self) -> None:
        if self.valve_relay is not None:
            try:
                self.valve_relay.off()
                print(f"[{datetime.now().strftime('%H:%M:%S')}] NITRA valve CLOSED.")
            except Exception:
                pass


_cv_import_warned = False


def _load_cv_libs():
    global _cv_import_warned
    try:
        import cv2
        import numpy as np

        return cv2, np
    except Exception as exc:
        if not _cv_import_warned:
            print(f"[camera] OpenCV/NumPy unavailable ({exc}); camera capture disabled, sensors unaffected")
            _cv_import_warned = True
        return None, None


def capture_image(stop_event: threading.Event | None = None):
    cv2, _ = _load_cv_libs()
    if cv2 is None:
        return None

    cam = cv2.VideoCapture(CAMERA_INDEX)
    if not cam.isOpened():
        print(f"[camera] Could not open camera (index {CAMERA_INDEX}); skipping capture.")
        cam.release()
        return None
    try:
        cam.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))  # lighter on USB bandwidth/CPU
        cam.set(cv2.CAP_PROP_FRAME_WIDTH, WIDTH)
        cam.set(cv2.CAP_PROP_FRAME_HEIGHT, HEIGHT)
        # Lock auto settings so lighting changes aren't "corrected" by the camera.
        cam.set(cv2.CAP_PROP_AUTO_WB, 0)
        if FIXED_EXPOSURE is not None:
            cam.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)  # 1 = manual on Linux/V4L2 (0.25 on Windows)
            cam.set(cv2.CAP_PROP_EXPOSURE, FIXED_EXPOSURE)
        for _ in range(WARMUP_FRAMES):
            if stop_event is not None and stop_event.is_set():
                return None
            cam.read()
        ok, img = cam.read()
        return img if ok else None
    except Exception as exc:
        print(f"[camera] Capture failed: {exc}")
        return None
    finally:
        cam.release()


def white_balance_from_patch(img, patch):
    """Scale channels so a known white/gray card in the frame becomes neutral."""
    _, np = _load_cv_libs()
    x, y, w, h = patch
    mean_bgr = img[y : y + h, x : x + w].reshape(-1, 3).mean(axis=0)
    gains = mean_bgr.mean() / mean_bgr
    return np.clip(img.astype(np.float32) * gains, 0, 255).astype(np.uint8)


def clean(mask):
    cv2, np = _load_cv_libs()
    kernel = np.ones((3, 3), np.uint8)
    mask = mask.astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)   # remove speckle
    return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)  # fill small holes


def analyze(image):
    cv2, np = _load_cv_libs()
    if WHITE_PATCH:
        image = white_balance_from_patch(image, WHITE_PATCH)
    if ROI:
        x, y, w, h = ROI
        image = image[y : y + h, x : x + w]

    b, g, r = cv2.split(image.astype(np.float32))
    total = r + g + b + 1e-5
    exg = (2 * g - r - b) / total          # brightness-normalized ExG
    valid = (total / 3) > MIN_BRIGHTNESS

    hue, sat, val = cv2.split(cv2.cvtColor(image, cv2.COLOR_BGR2HSV))
    # Yellow/brown first: ExG alone also scores yellow-green leaves as "green".
    stress_raw = (
        (hue >= STRESS_HUE[0])
        & (hue <= STRESS_HUE[1])
        & (sat > STRESS_MIN_SAT)
        & (val > STRESS_MIN_VAL)
        & valid
    )
    stress = clean(stress_raw)
    green = clean((exg > EXG_THRESHOLD) & valid & ~stress_raw)

    green_px = cv2.countNonZero(green)
    stress_px = cv2.countNonZero(stress)
    canopy_px = green_px + stress_px
    green_percent = round((green_px / canopy_px) * 100, 2) if canopy_px > 0 else 0.0

    metrics = {
        "green_px": green_px,
        "stress_px": stress_px,
        "canopy_cm2": round(canopy_px * CM2_PER_PIXEL, 2),
        "stress_fraction": round(stress_px / canopy_px, 4) if canopy_px else 0.0,
        "mean_exg": round(float(exg[green > 0].mean()), 4) if green_px else 0.0,
        "mean_hue": round(float(hue[green > 0].mean()), 2) if green_px else 0.0,
        "green_percent": green_percent,
    }

    # Overlay for visual verification: green = healthy, red = yellow/brown
    overlay = image.copy()
    overlay[green > 0] = (0, 255, 0)
    overlay[stress > 0] = (0, 0, 255)
    return metrics, image, overlay


def load_history() -> list[dict[str, str]]:
    if not LOG_FILE.exists():
        return []
    with open(LOG_FILE, newline="") as f:
        return list(csv.DictReader(f))


def check_wilting(metrics: dict[str, Any], history: list[dict[str, str]]) -> tuple[bool, bool]:
    """Compare to this plant's own recent baseline; alert only if flagged twice in a row."""
    recent = history[-BASELINE_WINDOW:]
    if len(recent) < 3:
        return False, False  # not enough baseline yet

    def base(key: str) -> float:
        return statistics.median(float(r[key]) for r in recent)

    flagged = (
        metrics["canopy_cm2"] < base("canopy_cm2") * (1 - CANOPY_DROP_LIMIT)
        or metrics["stress_fraction"] > base("stress_fraction") + STRESS_RISE_LIMIT
        or metrics["mean_exg"] < base("mean_exg") - EXG_DROP_LIMIT
    )
    previous_flagged = history[-1].get("flag") == "1"
    return flagged, flagged and previous_flagged


def log_plant_metrics(timestamp: str, metrics: dict[str, Any], flagged: bool) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    row = {"timestamp": timestamp, **metrics, "flag": int(flagged)}
    new_file = not LOG_FILE.exists()
    with open(LOG_FILE, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=row.keys())
        if new_file:
            writer.writeheader()
        writer.writerow(row)


def cleanup_old_images() -> None:
    if not OUTPUT_DIR.exists():
        return
    cutoff = time.time() - KEEP_DAYS * 86400
    for f in OUTPUT_DIR.glob("*.jpg"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def run_camera_capture(stop_event: threading.Event | None = None) -> dict[str, Any] | None:
    """Capture one plant frame, save raw/overlay JPEGs + CSV log, and return Supabase CV fields."""
    cv2, _ = _load_cv_libs()
    if cv2 is None:
        return None

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    image = capture_image(stop_event=stop_event)
    if image is None:
        return None

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    cv2.imwrite(str(OUTPUT_DIR / f"{stamp}_raw.jpg"), image)

    metrics, _processed, overlay = analyze(image)
    cv2.imwrite(str(OUTPUT_DIR / f"{stamp}_overlay.jpg"), overlay)

    flagged, alert = check_wilting(metrics, load_history())
    log_plant_metrics(stamp, metrics, flagged)
    cleanup_old_images()

    print(f"[camera] {metrics}")
    if alert:
        print("[camera] WARNING: possible wilting (flagged on 2 consecutive captures).")
    elif flagged:
        print("[camera] Flagged this capture; will alert if it repeats.")

    return {
        "canopy_cm2": metrics["canopy_cm2"],
        "green_pixels": metrics["green_px"],
        "green_percent": metrics["green_percent"],
        "is_wilting": alert,
    }


class CameraAndValveWorker:
    """Runs camera CV captures and water-refill checks in a background daemon thread."""

    def __init__(self, stop_event: threading.Event, level_sensor: Any | None = None) -> None:
        self.stop_event = stop_event
        self.valve = ValveRefillController(level_sensor=level_sensor)
        self.initial_capture_done = threading.Event()
        self._lock = threading.Lock()
        self._latest_cv_fields: dict[str, Any] | None = None
        self._thread = threading.Thread(target=self._run, name="camera-valve-worker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def latest_supabase_fields(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._latest_cv_fields) if self._latest_cv_fields is not None else None

    def shutdown(self) -> None:
        self.stop_event.set()
        self.valve.close_safely()
        if self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self.valve.close_safely()

    def _capture_once(self) -> None:
        try:
            cv_fields = run_camera_capture(stop_event=self.stop_event)
            if cv_fields is not None:
                with self._lock:
                    self._latest_cv_fields = cv_fields
        except Exception as exc:
            print(f"[camera] Unexpected error during CV capture: {exc}")

    def _run(self) -> None:
        # Take the initial camera snapshot first so Cycle 1's Supabase sync already includes
        # CV metrics if a camera is plugged in, before entering the periodic refill/capture loop.
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Running initial camera capture...")
        self._capture_once()
        self.initial_capture_done.set()
        last_camera_run = time.monotonic()

        while not self.stop_event.is_set():
            try:
                self.valve.check_and_refill_water(stop_event=self.stop_event)
            except Exception as exc:
                print(f"[valve] Unexpected error in refill check: {exc}")
                self.valve.close_safely()

            if self.stop_event.is_set():
                break

            if (time.monotonic() - last_camera_run) >= CAMERA_INTERVAL_SEC:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] Running camera capture...")
                self._capture_once()
                last_camera_run = time.monotonic()

            self.stop_event.wait(REFILL_POLL_SEC)


# =========================================================================================
# Bluetooth (BLE) history server (from ble_server.py)
# =========================================================================================

BLE_RETRY_SEC = 60.0          # wait before restarting BLE after a failure (e.g. BlueZ not up yet)


class BleWorker:
    """Runs the BLE history server on its own thread, with its own asyncio event loop.

    Isolated the same way the camera/valve worker is: BLE only reads hydro.db (through its own
    read-only connection) and never touches GPIO, so nothing here can delay or stop a sensor
    cycle. Any failure is logged and retried after BLE_RETRY_SEC, which also covers BlueZ
    still starting when the Pi boots. A missing `bless` package disables BLE for this run.
    """

    def __init__(self, stop_event: threading.Event) -> None:
        self.stop_event = stop_event
        self._thread = threading.Thread(target=self._run, name="ble-server", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def shutdown(self) -> None:
        self.stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5.0)

    @staticmethod
    def _configure_logging() -> None:
        import logging

        log = logging.getLogger("ble")
        if not log.handlers:
            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(logging.Formatter("[ble] %(message)s"))
            log.addHandler(handler)
            log.setLevel(logging.INFO)
            log.propagate = False  # keep BLE logging off the root logger

    def _run(self) -> None:
        import asyncio

        try:
            import bless  # noqa: F401  (only checking it is installed)
            import ble_server
        except ImportError as exc:
            print(f"[ble] Bluetooth disabled: {exc} (pip install bless)")
            return

        self._configure_logging()
        while not self.stop_event.is_set():
            try:
                asyncio.run(ble_server.serve(self.stop_event))
            except Exception as exc:
                print(f"[ble] server stopped with an error: {exc}; retrying in {BLE_RETRY_SEC:.0f}s")
                self.stop_event.wait(BLE_RETRY_SEC)


def _ble_enabled(argv: list[str]) -> bool:
    """On unless `--no-ble` is passed or HYDRO_BLE=0 is set."""
    if "--no-ble" in argv:
        return False
    return os.environ.get("HYDRO_BLE", "1").strip().lower() not in ("0", "false", "no", "off")


# =========================================================================================
# Core Sensor, Validity, Fallback Data, Fan Control & Database Sync Loop
# =========================================================================================

def build_sensors():
    """One list of master-basin sensors, plus one list per basin_id for the per-basin sensors."""
    master = []
    for cls in (ECSensor, PHSensor, WaterLevelSensor):
        try:
            master.append(cls())
        except Exception as exc:
            print(f"[startup] could not construct {cls.__name__}: {exc}")

    per_basin = {}
    for basin_id in BASIN_IDS:
        basin_list = []
        for cls in (TemperatureSensor, WaterTempSensor, HumiditySensor, CO2Sensor, LightSensor):
            try:
                basin_list.append(cls(basin_id))
            except Exception as exc:
                print(f"[startup] could not construct {cls.__name__} ({basin_id}): {exc}")
        per_basin[basin_id] = basin_list
    return master, per_basin


def _safe_insert_fault(conn, basin_id: str, sensor_name: str, value: float | None, reason: str, ts: float) -> None:
    try:
        db.insert_fault(conn, basin_id, sensor_name, value, reason, ts=ts)
    except Exception as exc:
        print(f"[db] could not log fault for {sensor_name} ({basin_id}): {exc}")


def _read_trusted(conn, validity, sensor) -> float | None:
    """Read one sensor and return its value only if it can be trusted, else None.

    Untrusted readings are not discarded: the raw value and the reason go into the faults
    table, because they are the record of a fault (spec §7). They simply must not drive
    anything or reach the synced dataset.

    In showcase mode the fault is recorded but not printed. On stdout a "[sensor error] co2"
    line followed by a co2 value in the "[db] stored" summary would give the substitution
    away, which is the one thing showcase mode is not supposed to show. Normal mode keeps
    every diagnostic, because that is the mode you debug hardware in.
    """
    ts = time.time()
    announce = not fallback_enabled()
    try:
        reading = sensor.read()
    except NotImplementedError:
        return None  # hardware not wired up yet; not a fault
    except Exception as exc:
        if announce:
            print(f"[sensor error] {sensor.name} ({sensor.basin_id}): {exc}")
        _safe_insert_fault(conn, sensor.basin_id, sensor.name, None, f"read error: {exc}", ts=ts)
        return None

    if (
        reading is None
        or reading.value is None
        or isinstance(reading.value, bool)
        or not isinstance(reading.value, (int, float))
        or not math.isfinite(float(reading.value))
    ):
        bad_val = None if reading is None or isinstance(reading.value, bool) else reading.value
        if announce:
            print(f"[invalid] {sensor.name} ({sensor.basin_id}): null or non-finite reading ({bad_val})")
        _safe_insert_fault(conn, sensor.basin_id, sensor.name, None, "null or non-finite reading", ts=ts)
        return None

    numeric_value = float(reading.value)
    reason = validity.check(reading.basin_id, reading.sensor, numeric_value, ts)
    if reason:
        if announce:
            print(f"[invalid] {reading.sensor} ({reading.basin_id}): {reason}")
        _safe_insert_fault(conn, reading.basin_id, reading.sensor, numeric_value, reason, ts=ts)
        return None
    return numeric_value


def _update_fan_safely(fan_controllers: dict[str, FanController], basin_id: str, temperature_c: float | None) -> None:
    controller = fan_controllers.get(basin_id)
    if controller is None:
        return
    try:
        controller.update(temperature_c)
    except Exception as exc:
        if basin_id not in _fan_error_logged:
            print(f"[fan] {basin_id}: PWM fan output unavailable ({exc}); continuing without fan control")
            _fan_error_logged.add(basin_id)


def read_all(conn, master_sensors, per_basin_sensors, fan_controllers, validity):
    """Read every sensor once and store one row per grow basin for this cycle.

    The master basin feeds every grow basin, so its values (pH, EC, water level) are read once
    and written into each basin's row. When fallback is enabled, any metric whose
    sensor returned None/error/invalid is filled for that metric alone from fallback_data.py
    after hardware control updates run, guaranteeing non-null readings in the database.
    """
    cycle_ts = time.time()  # one timestamp for the whole cycle's row

    master_values: dict[str, float | None] = {m: None for m in _MASTER_METRIC_NAMES}
    for sensor in master_sensors:
        master_values[sensor.name] = _read_trusted(conn, validity, sensor)

    if fallback_enabled():
        master_values, _ = fill_missing_metrics(
            master_values,
            basin_id=MASTER_BASIN,
            crop=FALLBACK_CROP,
            metrics=_MASTER_METRIC_NAMES,
        )

    for basin_id in BASIN_IDS:
        sensors = per_basin_sensors.get(basin_id, [])
        values: dict[str, float | None] = dict(master_values)
        for sensor in sensors:
            values[sensor.name] = _read_trusted(conn, validity, sensor)

        # Spec §4: never act on a reading that failed its checks. The None is passed in
        # rather than filtered out here, so the controller can tell a one-off glitch (hold
        # the fan where it is) from a sensor that has died (fail toward cooling).
        _update_fan_safely(fan_controllers, basin_id, values.get("temperature"))

        if fallback_enabled():
            values, _ = fill_missing_metrics(
                values,
                basin_id=basin_id,
                crop=FALLBACK_CROP,
            )

        db.insert_cycle(conn, basin_id, values, ts=cycle_ts)
        summary = ", ".join(
            f"{col}={values.get(col)}"
            for col in ("ph", "ec", "temperature", "water_temp", "humidity", "co2", "light", "water_level")
        )
        print(f"[db] stored {basin_id} cycle: {summary}")


def sync_pending(conn, extra_fields: dict[str, Any] | None = None):
    """Push unsynced cycles in batches until the queue drains (spec §8).

    A whole batch is marked synced on success, including rows with nothing to send (every
    value NULL). Those have nowhere to go, and leaving them unsynced would park them at the
    front of the oldest-first queue forever, eventually filling every batch.
    """
    while True:
        readings = db.get_unsynced_readings(conn, SYNC_BATCH_LIMIT)
        if not readings:
            return
        if not sync.send_batch(readings, extra_fields=extra_fields):
            print("[sync] batch failed, will retry next cycle")
            return
        db.mark_synced(conn, [row["id"] for row in readings])


def _parse_max_cycles(argv: list[str]) -> int | None:
    """Optional `--cycles N` flag for bounded verification runs; None = run forever."""
    for idx, arg in enumerate(argv):
        if arg == "--cycles" and idx + 1 < len(argv):
            return max(1, int(argv[idx + 1]))
        if arg.startswith("--cycles="):
            return max(1, int(arg.split("=", 1)[1]))
    return None


def _parse_fallback(argv: list[str]) -> bool | None:
    """`--showcase` / `--normal`; None = leave the env default alone.

    `--fallback` / `--no-fallback` are accepted as aliases. The last flag on the line wins, so
    a shell alias or a unit file carrying one can still be overridden from the command line.
    """
    choice: bool | None = None
    for arg in argv:
        if arg in ("--showcase", "--fallback"):
            choice = True
        elif arg in ("--normal", "--no-fallback"):
            choice = False
    return choice


def main(max_cycles: int | None = None):
    if max_cycles is None:
        max_cycles = _parse_max_cycles(sys.argv[1:])

    override = _parse_fallback(sys.argv[1:])
    if override is not None:
        set_fallback_enabled(override)

    print("Starting Unified Hydroponics Controller (Press Ctrl+C to stop)...")
    print(
        f"[startup] system_name={SYSTEM_NAME} (device {DEVICE_NAME}, id from {DEVICE_ID_SOURCE})"
    )
    # Mode is named and nothing more: no terminal output anywhere distinguishes a substituted
    # metric from a measured one. The durable record is the SQLite `faults` table, which
    # _read_trusted() still writes for every hardware error and failed validity check.
    print(f"[startup] {'showcase mode' if fallback_enabled() else 'normal mode'}")

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        print(f"\n[shutdown] Signal {signum} received; stopping safely...")
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except ValueError:
                pass  # only main thread can register signal handlers

    conn = db.connect()
    master_sensors, per_basin_sensors = build_sensors()
    fan_controllers = {basin_id: FanController(basin_id) for basin_id in BASIN_IDS}
    validity = ValidityTracker()

    # Hand the refill loop the same WaterLevelSensor the read cycle uses, so there is one
    # gpiozero device on that pin. If it failed to construct (no gpiozero, no Pi), the refill
    # loop gets None and declines to open the valve, which is the safe direction.
    level_sensor = next((s for s in master_sensors if s.name == "water_level"), None)
    if level_sensor is None:
        print("[valve] no water-level sensor; refill loop disabled")
    camera_worker = CameraAndValveWorker(stop_event, level_sensor=level_sensor)
    camera_worker.start()

    ble_worker: BleWorker | None = None
    if _ble_enabled(sys.argv[1:]):
        ble_worker = BleWorker(stop_event)
        ble_worker.start()
    else:
        print("[ble] Bluetooth disabled (--no-ble or HYDRO_BLE=0)")

    # None rather than "now", so the first cycle's readings sync immediately instead of
    # sitting locally for SYNC_INTERVAL_S.
    last_sync: float | None = None
    completed_cycles = 0

    try:
        while not stop_event.is_set():
            loop_start = time.monotonic()

            try:
                read_all(conn, master_sensors, per_basin_sensors, fan_controllers, validity)
            except Exception as exc:
                print(f"[error] unexpected error in read_all: {exc}")

            if completed_cycles == 0:
                # Give the initial camera capture a brief window to finish so Cycle 1's
                # Supabase row includes CV metrics whenever a camera is connected.
                camera_worker.initial_capture_done.wait(timeout=6.0)

            if last_sync is None or time.monotonic() - last_sync >= SYNC_INTERVAL_S:
                try:
                    sync_pending(conn, extra_fields=camera_worker.latest_supabase_fields())
                except Exception as exc:
                    print(f"[error] unexpected error in sync_pending: {exc}")
                last_sync = time.monotonic()

            completed_cycles += 1
            if max_cycles is not None and completed_cycles >= max_cycles:
                break

            elapsed = time.monotonic() - loop_start
            stop_event.wait(max(0.0, SAMPLE_INTERVAL_S - elapsed))
    except KeyboardInterrupt:
        print("\n[shutdown] KeyboardInterrupt received; stopping safely...")
    finally:
        print("[shutdown] Ensuring NITRA valve and fan outputs are closed...")
        camera_worker.shutdown()
        if ble_worker is not None:
            ble_worker.shutdown()
        for controller in fan_controllers.values():
            try:
                if controller._device is not None:
                    controller._set(False, "shutdown")
                # Release the PWM channel as well. 12V stays on the fans whatever we do, so
                # leaving the channel claimed and the duty wherever it was is the one exit
                # that can leave them running with nothing in charge of them.
                controller.close()
            except Exception:
                pass
        conn.close()


if __name__ == "__main__":
    main()
