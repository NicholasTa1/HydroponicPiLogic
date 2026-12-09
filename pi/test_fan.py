"""Switch the fans on and off in a loop, to check the wiring and direction before trusting
the control loop. Pi 4.

Drives GPIO 18 with RPi.GPIO, holding it fully high or low -- the method that worked on the
bench (see gpio18_toggle.py). Needs:  pip install RPi.GPIO

Run on the Pi (stop the hydro-sensors service first -- main.py drives the same pin):
    python3 test_fan.py          5 s on, 5 s off, repeat
    python3 test_fan.py 10 3     10 s on, 3 s off, repeat

What you should see: the fans run while this says ON and stop while it says OFF. The levels
come from FAN_ON_DUTY / FAN_OFF_DUTY in config.py (0% = held low, 100% = held high). These
fans are inverted, so ON holds the pin LOW and OFF holds it HIGH.

If the fans run flat out in BOTH states, the signal is not reaching them:
  1. the 12V supply's ground is not tied to the Pi's ground -- the cause on 2026-12-07
  2. the blue wire is not on GPIO 18 (physical pin 12)
If ON and OFF are the wrong way round, swap FAN_ON_DUTY and FAN_OFF_DUTY in config.py.

This checks wiring and direction only. main.py drives the same pin with hardware PWM, so
reboot afterwards to put GPIO 18 back into PWM mode before running main.py.
"""

from __future__ import annotations

import signal
import sys
import time

import RPi.GPIO as GPIO

from config import FAN_OFF_DUTY, FAN_ON_DUTY, FAN_PWM_GPIO

PIN = FAN_PWM_GPIO  # BCM 18, physical pin 12


def level_for(duty: float) -> int:
    """A fully-on or fully-off duty is just a steady level: 100% = HIGH, 0% = LOW."""
    return GPIO.HIGH if duty >= 50 else GPIO.LOW


ON_LEVEL = level_for(FAN_ON_DUTY)
OFF_LEVEL = level_for(FAN_OFF_DUTY)


def level_name(level: int) -> str:
    return "HIGH" if level == GPIO.HIGH else "LOW"


def parse_times(argv: list[str]) -> tuple[float, float]:
    on_s = float(argv[1]) if len(argv) > 1 else 5.0
    off_s = float(argv[2]) if len(argv) > 2 else on_s  # one number = same for both
    if on_s <= 0 or off_s <= 0:
        sys.exit("Times must be more than 0 seconds")
    return on_s, off_s


def stop(*_):
    raise KeyboardInterrupt


def main():
    on_s, off_s = parse_times(sys.argv)
    if ON_LEVEL == OFF_LEVEL:
        sys.exit(f"FAN_ON_DUTY ({FAN_ON_DUTY}) and FAN_OFF_DUTY ({FAN_OFF_DUTY}) give the same level")

    # Treat `kill` / systemctl stop like Ctrl+C, so the fans are always left off.
    signal.signal(signal.SIGTERM, stop)

    GPIO.setwarnings(False)  # no "channel already in use" warning after a previous run
    GPIO.setmode(GPIO.BCM)
    GPIO.setup(PIN, GPIO.OUT, initial=OFF_LEVEL)  # start with the fans off

    print(
        f"GPIO {PIN}: ON = {level_name(ON_LEVEL)} for {on_s:g}s, "
        f"OFF = {level_name(OFF_LEVEL)} for {off_s:g}s. Ctrl+C to stop."
    )

    try:
        while True:
            for label, level, seconds in (("ON ", ON_LEVEL, on_s), ("OFF", OFF_LEVEL, off_s)):
                GPIO.output(PIN, level)
                print(f"  {label} (pin {level_name(level)}) for {seconds:g}s", flush=True)
                time.sleep(seconds)
    except KeyboardInterrupt:
        print("\nstopping.")
    finally:
        GPIO.output(PIN, OFF_LEVEL)  # leave the fans off before letting go of the pin
        GPIO.cleanup(PIN)
        print(f"Fans off, GPIO {PIN} released. Reboot before running main.py.")


if __name__ == "__main__":
    main()
