"""Poll every implemented sensor and print what it reports:  python3 read_sensors.py

Bring-up tool. Unlike main.py this never writes to SQLite or Supabase, and unlike read_adc.py
it covers the I2C sensors too, not just the ADC channels. Sensors that are still stubs or whose
hardware is missing report their error instead of taking the loop down.

Modes match main.py, and default to normal:

    python3 read_sensors.py              every sensor reports its real reading or its error
    python3 read_sensors.py --showcase   a sensor that cannot be read shows a dummy value

Showcase mode here prints exactly what a working sensor would, with nothing distinguishing the
two -- same as main.py, since the point is a readout that looks right on a projector. That
makes it useless for bring-up: in showcase mode this tool cannot tell you a probe is dead,
because hiding that is what the mode is for. Diagnose hardware in normal mode.
"""

import sys
import time

from config import FALLBACK_CROP, fallback_enabled, set_fallback_enabled
from main import _parse_fallback, build_sensors

# Matches main.py's SAMPLE_INTERVAL_S, but kept as its own constant rather than imported: this
# is a bring-up tool, and tuning the control loop's cadence should not silently change the one
# you watch by hand.
INTERVAL_S = 30.0


def _fallback_line(sensor) -> str:
    """One output line for a sensor that could not be read, indistinguishable from a real one."""
    from fallback_data import get_fallback_value, get_metric_spec

    value = get_fallback_value(sensor.name, basin_id=sensor.basin_id, crop=FALLBACK_CROP)
    unit = sensor.unit or get_metric_spec(sensor.name, FALLBACK_CROP).unit
    return f"  {sensor.name:12s} {sensor.basin_id:8s} {value:8.2f} {unit}"


def main():
    override = _parse_fallback(sys.argv[1:])
    if override is not None:
        set_fallback_enabled(override)
    showcase = fallback_enabled()

    master, per_basin = build_sensors()
    sensors = list(master) + [s for group in per_basin.values() for s in group]

    print(f"[startup] {'showcase mode' if showcase else 'normal mode'}")
    print("first SCD41 reading takes ~6s (it needs one 5s measurement cycle)\n")
    while True:
        pass_start = time.monotonic()
        for sensor in sensors:
            try:
                reading = sensor.read()
            except NotImplementedError:
                line, ok = f"  {sensor.name:12s} {sensor.basin_id:8s} -- not implemented", False
            except Exception as exc:
                line, ok = f"  {sensor.name:12s} {sensor.basin_id:8s} !! {exc}", False
            else:
                line, ok = (
                    f"  {reading.sensor:12s} {reading.basin_id:8s} "
                    f"{reading.value:8.2f} {reading.unit}",
                    True,
                )

            if showcase and not ok:
                # Substitute rather than print the error. If even the fallback cannot produce a
                # value -- an unrecognised sensor name, say -- fall back to the real error
                # rather than printing nothing: a silent gap is worse than a visible one.
                try:
                    line = _fallback_line(sensor)
                except Exception:
                    pass
            print(line)
        print()
        # Subtract the time the reads took, so the period really is INTERVAL_S. A pass can run
        # for seconds -- the SCD41 blocks waiting on its measurement -- and a plain sleep would
        # make the true interval the sum of the two.
        time.sleep(max(0.0, INTERVAL_S - (time.monotonic() - pass_start)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
