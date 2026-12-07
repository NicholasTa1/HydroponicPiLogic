#!/usr/bin/env bash
# Switch GPIO 18 (physical pin 12, the fans' blue PWM wire) high and low by hand.
#
# Usage, from anywhere on the Pi:
#   bash pi/gpio18.sh            toggle high/low every 5 seconds
#   bash pi/gpio18.sh toggle 2   toggle every 2 seconds
#   bash pi/gpio18.sh hi         hold the pin high until Ctrl+C
#   bash pi/gpio18.sh lo         hold the pin low until Ctrl+C
#
# On this build the fans are inverted: HIGH = fans off, LOW = fans on.
#
# Uses the repo's venv (pi/.venv), creating it if missing. Ctrl+C stops the script and
# releases the pin. Afterwards GPIO 18 is no longer in PWM mode, so reboot (or restore it with
# pinctrl) before running main.py again.

set -euo pipefail

PIN=18
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv"

# main.py drives this pin for the fans, so a running service would fight the script.
for service in hydro-sensors hydro-showcase; do
    if systemctl is-active --quiet "$service" 2>/dev/null; then
        echo "The $service service is running and controls GPIO $PIN. Stop it first:"
        echo "  sudo systemctl stop $service"
        exit 1
    fi
done

# --- venv ---------------------------------------------------------------------------------
if [ ! -x "$VENV_DIR/bin/python" ]; then
    echo "Creating venv at $VENV_DIR ..."
    python3 -m venv "$VENV_DIR"
fi
# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

# gpiozero is the GPIO library the rest of the repo uses. lgpio is the backend it needs on a
# Pi 5 (and works on a Pi 4); inside a venv neither comes from the system packages.
if ! python -c "import gpiozero, lgpio" 2>/dev/null; then
    echo "Installing gpiozero and lgpio into the venv ..."
    if ! pip install --quiet gpiozero lgpio; then
        echo "pip could not install lgpio. Install its build dependencies and rerun:"
        echo "  sudo apt install swig liblgpio-dev"
        exit 1
    fi
fi
export GPIOZERO_PIN_FACTORY=lgpio

# --- the Python script --------------------------------------------------------------------
PY_SCRIPT="$(mktemp --suffix=.py)"
trap 'rm -f "$PY_SCRIPT"' EXIT

cat > "$PY_SCRIPT" <<'PYEOF'
"""Drive one GPIO pin high/low. Args: <pin> <mode: toggle|hi|lo> [toggle seconds]."""

import signal
import sys
import time

from gpiozero import DigitalOutputDevice

pin = int(sys.argv[1])
mode = sys.argv[2].lower()
interval = float(sys.argv[3]) if len(sys.argv) > 3 else 5.0

if mode not in ("toggle", "hi", "lo"):
    sys.exit(f"Unknown mode {mode!r}: use toggle, hi or lo")
if interval <= 0:
    sys.exit("Toggle interval must be more than 0 seconds")

# Fan wiring on this build is inverted, so label each level with what the fans should do.
LABEL = {True: "HIGH (fans should be OFF)", False: "LOW  (fans should be ON)"}

# Start high for toggle mode, so the fans begin in their off state.
start_high = mode != "lo"
output = DigitalOutputDevice(pin, active_high=True, initial_value=start_high)


def stop(*_):
    raise KeyboardInterrupt


signal.signal(signal.SIGTERM, stop)

try:
    if mode == "toggle":
        print(f"Toggling GPIO {pin} every {interval:g}s. Ctrl+C to stop.")
        state = start_high
        while True:
            output.value = state
            print(f"  GPIO {pin} {LABEL[state]}", flush=True)
            time.sleep(interval)
            state = not state
    else:
        print(f"Holding GPIO {pin} {LABEL[start_high]}. Ctrl+C to stop.", flush=True)
        signal.pause()
except KeyboardInterrupt:
    pass
finally:
    output.close()  # releases the pin back to an input
    print(f"\nReleased GPIO {pin}. Reboot (or restore PWM with pinctrl) before running main.py.")
PYEOF

MODE="${1:-toggle}"
INTERVAL="${2:-5}"
python "$PY_SCRIPT" "$PIN" "$MODE" "$INTERVAL"
