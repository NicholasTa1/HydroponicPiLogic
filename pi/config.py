"""Central config for the Pi control subsystem. Tune values here, not in the modules."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

_PI_DIR = Path(__file__).resolve().parent
load_dotenv(_PI_DIR / ".env")  # picks up pi/.env regardless of cwd, no-op otherwise

# --- Timing ---
SAMPLE_INTERVAL_S = 30      # how often every sensor is read
# Default 30s (every sample cycle) so unified sensor/fallback + camera rows land in Supabase
# promptly during showcase; set HYDRO_SYNC_INTERVAL_S=300 in .env for 5-minute batching.
SYNC_INTERVAL_S = int(os.environ.get("HYDRO_SYNC_INTERVAL_S", "30"))

# --- Basins ---
# EC/pH/water level live on the shared reservoir. Everything else is per-basin.
MASTER_BASIN = "master"
BASIN_IDS = ["basin_1"]     # add one entry per physical basin as they come online

# --- Sensor validity (spec §4) ---
# Ranges are "is this physically plausible", deliberately wider than the control setpoints in
# §5: a reading can be valid and still be wrong for lettuce. pH 3-9 and EC 0-5 are from the
# spec; the rest bound what the hardware can legitimately report.
# max_change_per_s catches a probe jumping rather than drifting. Spec §4 gives pH as >1.5
# units in 30s, which is 0.05/s.
VALIDITY_RULES = {
    "ph":          {"min": 3.0, "max": 9.0, "max_change_per_s": 0.05},
    # No stuck check: EC comes from a cloud API that updates more slowly than we sample, so
    # repeated identical values are normal. A feed that has died is caught precisely by
    # EDENIC_MAX_READING_AGE_S instead, which also names the real fault.
    "ec":          {"min": 0.0, "max": 5.0, "max_change_per_s": 0.1, "stuck_check": False},
    "temperature": {"min": 0.0, "max": 40.0},
    "water_temp":  {"min": 0.0, "max": 40.0},
    "humidity":    {"min": 0.0, "max": 100.0},
    "co2":         {"min": 0.0, "max": 10000.0},
    "light":       {"min": 0.0, "max": 150000.0},
    # Binary by nature, so it would always look "stuck" and can never drift.
    "water_level": {"min": 0.0, "max": 1.0, "stuck_check": False},
}
STUCK_READING_COUNT = 20    # identical readings in a row before calling a probe dead
STUCK_VALUE_DECIMALS = 4    # spec §4: "identical value to 4 dp"

# --- Fan feedback loop (bang-bang, per basin) ---
# One threshold, no hysteresis: the fan runs whenever the air reads 75 F or above and stops
# below it. Setting the two equal is what disables the band -- the controller compares with
# >= against ON and < against OFF, so with both at 75 every reading falls into one or the
# other and nothing is held.
#
# Consequence to expect: air hovering around 75 F will switch the fan on and off at the 30s
# sample rate. That is cheap here (a sleeve-bearing fan wears from running, not from
# starting, and there is no compressor to protect) but it will look busy in the logs.
#
# Lettuce bolts, tipburns and turns bitter above roughly 75 F, so cooling now begins at that
# line rather than below it. To restore a band later, lower OFF alone -- but not below what
# the fan can actually reach: it exhausts to room air, so an OFF target under ambient is
# unreachable and leaves the fan latched on. The two must never cross.
FAN_ON_TEMP_F = 75.0
FAN_OFF_TEMP_F = 75.0

# --- Fan PWM ---
# The fans are 4-wire CFM-A225SG-123-374-22 units (120mm, 12V, 0.28 A typ / 0.42 A max). The
# Pi drives the BLUE wire only:
#
#   Red    +12V  -> Mean Well PT-6503 12V rail, always on
#   Black  GND   -> PT-6503 ground, TIED TO PI GROUND. An unshared ground has been the root
#                   cause of three faults on this build; see PROGRESS.md.
#   Blue   PWM   -> FAN_PWM_GPIO below. 10-60 kHz, VIH 2.5-6V, VIL 0-0.4V, so the Pi's 3.3V
#                   drives it directly: no transistor and no level shifter.
#   Yellow tach  -> not connected
#
# All fans share one PWM signal (every blue wire on the same pin); each input draws only
# microamps, so one GPIO fans out fine.
#
# Do NOT PWM the 12V supply line instead. The datasheet's starting voltage is 7V, so chopping
# the supply stalls the fan rather than slowing it.
#
# MUST be hardware PWM: gpiozero's software PWM cannot hold 25 kHz. One-time Pi setup, which
# nothing in this repo can do for you:
#   1. add `dtoverlay=pwm` to /boot/firmware/config.txt and reboot
#   2. pip install -r requirements.txt   (brings in rpi-hardware-pwm)
# Check the pin took the PWM alt-function afterwards with `pinctrl get 18` -- it should report
# a PWM function, not `ip` or `op`. If it does not, the overlay did not load.
FAN_PWM_GPIO = 18           # BCM. Taken: 2/3 (I2C), 4 (1-Wire), 10 (valve), 11, 17, 19
FAN_PWM_FREQ_HZ = 25_000    # mid-band of the datasheet's 10-60 kHz

# Duty cycle in percent for each state. INVERTED on this build: bench-tested 2026-12-07 with
# the Pi and 12V grounds joined, `pinctrl set 18 op dh` (high) stops the fans and `dl` (low)
# runs them flat out -- the opposite of the usual 4-wire convention. So ON is 0% (held low)
# and OFF is 100% (held high). Re-run test_fan.py after any change to the fan wiring.
FAN_ON_DUTY = 0.0
FAN_OFF_DUTY = 100.0


def _pwm_chip_and_channel(gpio: int) -> tuple[int, int]:
    """(sysfs chip, PWM channel) for a GPIO -- which differs between Pi 4 and Pi 5.

    Pi 4 drives PWM from the SoC: GPIO 12/18 are both channel 0, 13/19 both channel 1, on
    pwmchip0. Pi 5 moved PWM into the RP1 southbridge, where the four pins get their own
    channels 0-3 on pwmchip2. Hardcoding either set silently drives the wrong channel -- or
    nothing at all -- on the other board, and PI_CONTROL_SPEC.md allows both, so this is
    detected rather than assumed. Override with HYDRO_FAN_PWM_CHIP / _CHANNEL if the
    detection is ever wrong on a new board or kernel.
    """
    try:
        model = Path("/proc/device-tree/model").read_text(errors="ignore")
    except OSError:
        model = ""
    is_pi5 = "Raspberry Pi 5" in model

    if is_pi5:
        chip, channels = 2, {12: 0, 13: 1, 18: 2, 19: 3}
    else:
        chip, channels = 0, {12: 0, 18: 0, 13: 1, 19: 1}

    chip = int(os.environ.get("HYDRO_FAN_PWM_CHIP", chip))
    channel = int(os.environ.get("HYDRO_FAN_PWM_CHANNEL", channels.get(gpio, 0)))
    return chip, channel


# (chip, channel) per basin. A basin with no entry here keeps its fan state in software but
# drives nothing, which is what happens off a Pi.
FAN_PWM_CHANNELS: dict[str, tuple[int, int]] = {"basin_1": _pwm_chip_and_channel(FAN_PWM_GPIO)}

# How long to hold the fan at its last state when no trusted temperature arrives, before
# failing toward cooling. 10 min = 20 missed 30s cycles: long enough to ride out a glitch,
# short enough that a dead sensor does not quietly stop the crop being cooled.
FAN_STALE_READING_S = 600

# --- ADC (Adafruit ADS1115) ---
# The Pi has no analog inputs, so analog probes are read through this I2C ADC.
ADS1115_ADDRESS = 0x48      # ADDR pin to GND / unconnected; 0x49-0x4B if rewired
ADS1115_PGA = 1             # +/-4.096V full scale, covers the pH board's output swing
PH_ADC_CHANNEL = 0          # A0

# --- pH probe (DFRobot SEN0161/SEN0169 analog board) ---
# pH is linear in the board's output voltage: pH = PH_SLOPE * volts + PH_INTERCEPT.
# 3.5 / 0.0 are DFRobot's defaults for an UNCALIBRATED board — readings will be plausible
# but wrong until these are replaced with what calibrate_ph.py prints.
# PH_SLOPE = 3.5
# PH_INTERCEPT = 0.0
PH_SLOPE = 25.1572
PH_INTERCEPT = -18.6824
PH_SAMPLES_PER_READ = 5     # median of N ADC reads; raw analog pH output is noisy

# --- EC (Bluelab Guardian via the Edenic cloud API) ---
# Replaces the analog SenseCAP probe. The API key is a secret and lives in .env, never here.
# Note Edenic API keys expire after one year — EC will silently start faulting when it does.
EDENIC_API_BASE_URL = "https://api.edenic.io/api/v1"
EDENIC_API_KEY = os.environ.get("EDENIC_API_KEY", "")
EDENIC_ORGANIZATION_ID = os.environ.get("EDENIC_ORGANIZATION_ID", "")
EDENIC_DEVICE_ID = os.environ.get("EDENIC_DEVICE_ID", "")
# Edenic rate-limits to about one request per minute, while the loop samples every 30s, so
# responses are cached for this long and served from cache in between.
EDENIC_MIN_POLL_S = 60
EDENIC_REQUEST_TIMEOUT_S = 10
EDENIC_EC_KEY = "electrical_conductivity"   # already mS/cm, matching our unit
# How old the newest telemetry sample may be before it is refused. The API answers 200 with
# the last value it ever saw, however long ago that was, so without this a Guardian that went
# offline days ago still reads as a current measurement.
#
# Measured 2026-11-18: this Guardian posts every 60s, on the round minute, with one 120s gap
# over six minutes of sampling. 10 min therefore tolerates roughly nine missed reports — ample
# for a Wi-Fi blip — while spotting a dead device far sooner than the 30 min first guessed at.
# Tighten toward 300 if faster detection matters more than riding out a flaky link.
EDENIC_MAX_READING_AGE_S = 600

# --- EC probe (SenseCAP S-EC-01, analog) — superseded by the Guardian above, kept in case
# the analog path is revived. Nothing reads these while ECSensor uses Edenic. ---
EC_ADC_CHANNEL = 1          # A1

# The volts -> uS/cm multiplier depends on which output range the unit was ordered with, and
# getting it wrong scales every reading by up to 10x. Datasheet section 6:
#     0-2000 uS/cm  -> 1000      0-5000 uS/cm  -> 2500
#     0-10000 uS/cm -> 5000      0-20000 uS/cm -> 10000
# Confirm empirically: in 1413 uS/cm calibration solution the output should read
#     1.413V (1000) | 0.565V (2500) | 0.283V (5000) | 0.141V (10000)
# Those are far enough apart to be unambiguous — use read_adc.py to check.
EC_VOLTS_TO_US_CM = 1000
EC_SAMPLES_PER_READ = 5

# --- Water level (DFRobot SEN0204 / XKC-Y25-T12V non-contact detector) ---
# DANGER: this sensor's output swings to its supply voltage, and it needs 5V minimum. Its OUT
# pin therefore sits at 5V, which will damage a Pi GPIO — the Pi is not 5V tolerant. A level
# shifter or a divider (e.g. 10k from OUT to the GPIO, 20k from the GPIO to GND, giving 3.3V)
# is REQUIRED, not optional. See PROGRESS.md.
#
# It is also a point detector, not a gauge: HIGH means liquid is present at the height it is
# mounted at, LOW means it is not. It cannot report a percentage, which is what spec §5
# assumes. One unit gives a single threshold; more units at different heights give more bands.
WATER_LEVEL_GPIO_PIN = 17   # BCM numbering

# --- Water temperature (DS18B20, 1-Wire) ---
# Needs 1-Wire enabled: `sudo raspi-config nonint do_onewire 0` then reboot, plus the 4.7k
# pullup from DATA to VCC that ships with the probe. 3.0-5.5V, so run it from 3.3V and the
# data line is already Pi-safe — no divider needed, unlike the level sensor.
# Empty dict = auto-detect, which only works with exactly one probe on the bus. With more than
# one, map each basin to its probe's factory id (run `ls /sys/bus/w1/devices/` to list them).
WATER_TEMP_DEVICE_IDS: dict[str, str] = {}

# --- Light (Adafruit VEML7700, I2C 0x10) ---
# Gain and integration time trade range against resolution. 1/8 and 100ms is the library
# default and tops out near 30k lux; grow lights at canopy can exceed that, in which case the
# driver raises rather than silently reporting a saturated value. Drop to 25ms for more range.
VEML7700_GAIN = 0.125       # one of 0.125, 0.25, 1, 2
VEML7700_INTEGRATION_MS = 100   # one of 25, 50, 100, 200, 400, 800

# The sensor applies its own temperature compensation internally (2%/degC by default), which
# is what spec §4 requires — so unlike the EZO plan, nothing needs doing in software here.
# Calibration is also on-device (buttons SW2/SW3 against 1413 and 12880 uS/cm solutions),
# not a slope we fit ourselves, so there is no EC equivalent of calibrate_ph.py.

# --- SQLite ---
DB_PATH = str(_PI_DIR / "hydro.db")
SYNC_BATCH_LIMIT = 300      # rows per request; spec §8 caps a push at a few hundred
SQLITE_BUSY_TIMEOUT_S = 2   # wait out a brief lock instead of erroring; every process sets it

# --- Showcase / missing-sensor fallback ---
# OFF by default. A sensor that cannot be read stores NULL: that is the honest record, and it
# is what everything downstream expects -- the fan failsafe, the faults table, and anyone
# reading the history later. Fabricated readings are opt-in because the failure they cause is
# a silent one: a row that looks fine for a probe that is unplugged.
#
# Three ways to turn it on, highest priority first:
#   1. `python3 main.py --fallback`     one run, nothing to remember to undo
#   2. HYDRO_FALLBACK_ON_MISSING=1      in pi/.env, or Environment= in a systemd unit
#   3. set_fallback_enabled(True)       from code or a test
# systemd/hydro-showcase.service uses (1), so showcase mode lives in a committed file rather
# than in whatever the Pi's gitignored .env happens to say.
_FALLBACK_ON_MISSING = os.environ.get("HYDRO_FALLBACK_ON_MISSING", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}


def fallback_enabled() -> bool:
    """Whether missing metrics get fabricated values this run.

    A function rather than a constant so `--fallback` can flip it after import and every
    caller sees it -- including remote_record() below, which substitutes again at sync time.
    """
    return _FALLBACK_ON_MISSING


def set_fallback_enabled(enabled: bool) -> None:
    """Override the env default. Call once at startup, before the first read cycle."""
    global _FALLBACK_ON_MISSING
    _FALLBACK_ON_MISSING = bool(enabled)
FALLBACK_CROP = os.environ.get("HYDRO_FALLBACK_CROP", "leafy_greens").strip() or "leafy_greens"

# --- Shared schema ---
# Local sensor name -> the column the app knows it by. Used by BOTH the Supabase sync and the
# BLE server, so the two paths cannot drift into reporting the same reading under different
# names.
REMOTE_COLUMNS = {
    "ph": "ph",
    "ec": "ec",
    "temperature": "temperature_c",
    "humidity": "humidity",
    "light": "light_intensity",
    "co2": "co2",
    "water_temp": "water_temp",
    "water_level": "water_level",
}

# Local columns that hold a boolean as 0.0/1.0 (SQLite stores every sensor as REAL) and must
# leave the Pi as true/false. `water_level` is the SEN0204, now mounted at the low-water mark:
# true means water is at the sensor (normal), false means the level has dropped below it.
BOOLEAN_COLUMNS = {"water_level"}

# Local columns sent as whole numbers. The remote `co2` column is bigint (the CSV import that
# recreated the table inferred it from whole-number values), and Postgres rejects "445.0" for a
# bigint, failing the whole batch. The SCD41 only reports whole ppm, so nothing is lost.
INTEGER_COLUMNS = {"co2"}


def remote_value(local: str, value):
    """A local value as it should appear remotely (Supabase and BLE): booleans as true/false,
    whole-number columns as ints."""
    if value is None:
        return None
    if local in BOOLEAN_COLUMNS:
        return value >= 0.5
    if local in INTEGER_COLUMNS:
        return int(round(value))
    return value

# --- BLE ---
# Fixed UUIDs. The app hard-codes these same values; see docs/ble-protocol.md.
BLE_SERVICE_UUID = "6e3a1f80-5c21-4a7e-9d1b-2f8c4a0e7b31"
BLE_CONTROL_UUID = "6e3a1f81-5c21-4a7e-9d1b-2f8c4a0e7b31"
BLE_DATA_UUID = "6e3a1f82-5c21-4a7e-9d1b-2f8c4a0e7b31"
BLE_DEVICE_PREFIX = "HydroPi"
BLE_NOTIFY_GAP_S = 0.02     # pacing so Android's notification queue does not drop messages
BLE_MAX_ROWS = 50           # ceiling on what one GET may ask for
BLE_STALE_AFTER_S = 180     # readings older than this mean the sensor loop has stalled

# --- Supabase / app transmission ---
# Never hardcode these. Set them in a local .env (see .env.example) or the Pi's environment.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
# Remote table: one wide row per snapshot. Columns as of 2026-11-09 (after a CSV import
# recreated it): id, recorded_at, ph, ec, water_temp, temperature_c, humidity, light_intensity,
# co2 (bigint), username, water_level, system_name. Sensor columns come from REMOTE_COLUMNS;
# username and system_name are filled from the settings below; id is left to the database.
SUPABASE_READINGS_TABLE = "sensor_readings"

# --- Device identity ---
# Each Pi names itself HydroPi-<first 8 hex digits of SHA-256 of its hardware id>, e.g.
# HydroPi-3f9a0c12. The id is the SoC serial number burned in at the factory, so the name is
# unique per board, needs no setup, and survives reflashing the SD card. It identifies the Pi;
# it is not a secret (Pi serials are guessable, so the hash can be reversed by brute force).
DEVICE_HASH_LENGTH = 8

# Places a stable unique id can come from, most preferred first. The Pi's serial is in the
# device tree on Pi 4 and Pi 5; /proc/cpuinfo carries the same value on most kernels.
_SERIAL_PATHS = ("/sys/firmware/devicetree/base/serial-number", "/proc/device-tree/serial-number")


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="ascii", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def _usable(value: str) -> bool:
    """Empty or all-zero ids (some VMs and boards report 0000...) cannot tell devices apart."""
    return bool(value) and value.strip("0") != ""


def hardware_id() -> tuple[str, str]:
    """(source, value) of the most stable unique id available on this machine.

    On a Pi this is the SoC serial. The fallbacks exist so the code still runs on a laptop or
    another Linux box during development: /etc/machine-id (changes if the OS is reinstalled),
    then the MAC address, then the hostname (neither guaranteed unique or stable).
    """
    for path in _SERIAL_PATHS:
        serial = _read_text(path).strip("\x00 \n\t").lower()
        if _usable(serial):
            return path, serial
    for line in _read_text("/proc/cpuinfo").splitlines():
        if line.lower().startswith("serial"):
            serial = line.split(":", 1)[1].strip().lower()
            if _usable(serial):
                return "/proc/cpuinfo", serial
    machine_id = _read_text("/etc/machine-id").strip().lower()
    if _usable(machine_id):
        return "/etc/machine-id", machine_id
    import uuid

    node = uuid.getnode()
    if not (node >> 40) & 1:  # this bit set means uuid invented a random value, not a real MAC
        return "mac", f"{node:012x}"
    import socket

    return "hostname", socket.gethostname()


def device_name(hw_id: str) -> str:
    """HydroPi-<first DEVICE_HASH_LENGTH hex digits of SHA-256(hw_id)>."""
    import hashlib

    return f"{BLE_DEVICE_PREFIX}-{hashlib.sha256(hw_id.encode()).hexdigest()[:DEVICE_HASH_LENGTH]}"


DEVICE_ID_SOURCE, _DEVICE_ID = hardware_id()
DEVICE_NAME = device_name(_DEVICE_ID)  # also the Bluetooth advertised name

# Which growing system this Pi belongs to, written to `system_name` on every row (Supabase and
# BLE). The app builds one system per distinct name, so each Pi needs its own: by default its
# DEVICE_NAME. Set HYDRO_SYSTEM_NAME in .env for a friendly name such as "Tower A" instead.
SYSTEM_NAME = os.environ.get("HYDRO_SYSTEM_NAME") or DEVICE_NAME

# Placeholder for the remote `username` column, which no sensor provides. The app shows a
# signed-in user only the rows tagged with their username, so untagged rows never appear. There
# are no real accounts yet: every row is tagged with this test user until the app moves to
# Supabase Auth. Override with SUPABASE_USERNAME in .env.
SUPABASE_USERNAME = os.environ.get("SUPABASE_USERNAME", "pokemon67")

# Every column a local cycle row becomes remotely. Supabase sync and the BLE server both send
# exactly these, built by remote_record() below, so the two paths cannot drift apart.
REMOTE_RECORD_COLUMNS = ("id", "recorded_at", "username", "system_name", *REMOTE_COLUMNS.values())


def remote_record(row) -> dict:
    """One local cycle row as it appears remotely (Supabase and BLE), keyed by remote column
    names: the row id, the time, the username and system name settings, and every mapped
    sensor value.

    `id` is this Pi's local SQLite counter (1, 2, 3, ...), sent rather than left to the
    database to generate. It is therefore only unique within one Pi's hydro.db: see
    PROGRESS.md for what that costs, because a collision fails the whole insert batch.
    """
    import datetime  # local: config is otherwise plain settings

    recorded_at = datetime.datetime.fromtimestamp(row["ts"], tz=datetime.timezone.utc).isoformat()
    record = {
        "id": row["id"],
        "recorded_at": recorded_at,
        "username": SUPABASE_USERNAME,
        "system_name": SYSTEM_NAME,
    }
    for local, remote in REMOTE_COLUMNS.items():
        val = row[local]
        if val is None and fallback_enabled():
            from fallback_data import get_fallback_value

            val = get_fallback_value(local, basin_id="remote", crop=FALLBACK_CROP)
        record[remote] = remote_value(local, val)
    return record
