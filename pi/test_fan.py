"""Switch the fans between full speed and the off duty, to check the PWM wiring before
trusting the control loop.

Run on the Pi:  python3 test_fan.py [basin_id]

What you should see: the fans spin up to full speed while this says ON. On OFF, note what
they actually do -- the datasheet does not say whether this fan stops at 0% duty or idles at
a minimum speed, and either is normal. Set FAN_OFF_DUTY in config.py to whatever gives you
the behaviour you want.

If the fans run flat out in BOTH states, the PWM signal is not reaching them. In order of
likelihood:
  1. the overlay is not loaded -- `pinctrl get 18` should report a PWM function, not `ip`/`op`
  2. the blue wire is not on GPIO 18, or the 12V supply's ground is not tied to the Pi's
  3. this fan treats 0% duty as "no signal" and defaults to full speed, which some 4-wire
     fans do deliberately. Try FAN_OFF_DUTY = 1.0 and work up; if nothing below full speed
     stops them, the fans cannot be switched off through PWM alone.
Case 3 is not a wiring fault and nothing in software can fix it -- it needs a switch in the
12V line. The first two are.
"""

from __future__ import annotations

import sys
import time

from config import (
    BASIN_IDS,
    FAN_OFF_DUTY,
    FAN_ON_DUTY,
    FAN_PWM_CHANNELS,
    FAN_PWM_FREQ_HZ,
    FAN_PWM_GPIO,
)
from control import FanController


def main():
    basin_id = sys.argv[1] if len(sys.argv) > 1 else BASIN_IDS[0]
    channel = FAN_PWM_CHANNELS.get(basin_id)
    if channel is None:
        print(f"No fan PWM channel configured for {basin_id} — add it to FAN_PWM_CHANNELS in config.py.")
        return

    chip, pwm_channel = channel
    fan = FanController(basin_id)
    print(
        f"{basin_id}: pwmchip{chip} channel {pwm_channel} (BCM {FAN_PWM_GPIO}) "
        f"at {FAN_PWM_FREQ_HZ / 1000:.0f} kHz, duty {FAN_ON_DUTY:.0f}% on / {FAN_OFF_DUTY:.0f}% off."
    )
    print("Ctrl-C to stop (the duty returns to off and the channel is released on exit).")

    try:
        while True:
            for state, seconds in ((True, 5), (False, 5)):
                duty = FAN_ON_DUTY if state else FAN_OFF_DUTY
                print(f"  {'ON ' if state else 'OFF'} ({duty:.0f}% duty) for {seconds}s")
                fan._set(state, "manual test")
                time.sleep(seconds)
    except KeyboardInterrupt:
        print("\nstopping.")
    finally:
        fan._set(False, "test ended")
        fan.close()
        print("fan off, PWM channel released.")


if __name__ == "__main__":
    main()
