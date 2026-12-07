"""Switch GPIO 18 (physical pin 12, the fans' blue PWM wire) high and low by hand. Pi 4.

Needs one library:  pip install RPi.GPIO

Usage (stop the hydro-sensors service first -- main.py drives this pin):
    python3 gpio18_toggle.py              toggle: 5 s high, 5 s low, repeat
    python3 gpio18_toggle.py toggle 10 3  toggle: 10 s high, 3 s low, repeat
    python3 gpio18_toggle.py hi           hold high until Ctrl+C
    python3 gpio18_toggle.py lo           hold low until Ctrl+C

On this build the fans are inverted: HIGH = fans off, LOW = fans on.

Ctrl+C releases the pin. GPIO 18 is then out of PWM mode, so reboot before running main.py.
"""

import signal
import sys
import time

import RPi.GPIO as GPIO

PIN = 18  # BCM numbering (physical pin 12)

# What the inverted fans should do at each level.
LABEL = {GPIO.HIGH: "HIGH (fans should be OFF)", GPIO.LOW: "LOW  (fans should be ON)"}


def parse_args(argv):
    mode = argv[1].lower() if len(argv) > 1 else "toggle"
    if mode not in ("toggle", "hi", "lo"):
        sys.exit(f"Unknown mode {mode!r}: use toggle, hi or lo")

    high_s = float(argv[2]) if len(argv) > 2 else 5.0
    low_s = float(argv[3]) if len(argv) > 3 else high_s  # one number = same for both
    if high_s <= 0 or low_s <= 0:
        sys.exit("Times must be more than 0 seconds")
    return mode, high_s, low_s


def set_pin(level):
    GPIO.output(PIN, level)
    print(f"  GPIO {PIN} {LABEL[level]}", flush=True)


def stop(*_):
    raise KeyboardInterrupt


def main():
    mode, high_s, low_s = parse_args(sys.argv)

    # Treat `kill` / systemctl stop like Ctrl+C, so the pin is always released.
    signal.signal(signal.SIGTERM, stop)

    GPIO.setwarnings(False)  # no "channel already in use" warning after a previous run
    GPIO.setmode(GPIO.BCM)
    # Start high for toggle and hi, so the fans begin in their off state.
    GPIO.setup(PIN, GPIO.OUT, initial=GPIO.LOW if mode == "lo" else GPIO.HIGH)

    try:
        if mode == "toggle":
            print(f"Toggling GPIO {PIN}: {high_s:g}s high, {low_s:g}s low. Ctrl+C to stop.")
            while True:
                set_pin(GPIO.HIGH)
                time.sleep(high_s)
                set_pin(GPIO.LOW)
                time.sleep(low_s)
        else:
            level = GPIO.HIGH if mode == "hi" else GPIO.LOW
            print(f"Holding GPIO {PIN} {LABEL[level]}. Ctrl+C to stop.", flush=True)
            signal.pause()  # sleep until Ctrl+C
    except KeyboardInterrupt:
        pass
    finally:
        GPIO.cleanup(PIN)  # release the pin back to an input
        print(f"\nReleased GPIO {PIN}. Reboot before running main.py so the pin returns to PWM.")


if __name__ == "__main__":
    main()
