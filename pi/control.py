"""Simple bang-bang feedback loops. Dosing logic is deliberately out of scope for this skeleton."""

from __future__ import annotations

import time

from config import (
    FAN_OFF_DUTY,
    FAN_OFF_TEMP_F,
    FAN_ON_DUTY,
    FAN_ON_TEMP_F,
    FAN_PWM_CHANNELS,
    FAN_PWM_FREQ_HZ,
    FAN_PWM_GPIO,
    FAN_STALE_READING_S,
)


class FanController:
    """One per basin: decides the fan state from air temperature, and drives its PWM channel.

    Bang-bang against FAN_ON_TEMP_F / FAN_OFF_TEMP_F. Set apart they form a hysteresis band
    and readings inside it hold the current state; set equal, as they are now, there is no
    band and every reading decides.

    All the fan's policy lives here, including what to do with a cycle that produced no
    trusted reading -- see update(). The output is the fan's blue PWM wire, NOT its supply:
    12V is permanently applied to the fans, so "off" means FAN_OFF_DUTY rather than no power,
    and nothing this class does can guarantee the fans are stopped. config.FAN_PWM_GPIO has
    the wiring and the one-time Pi setup.
    """

    def __init__(self, basin_id: str, channel: tuple[int, int] | None = None):
        self.basin_id = basin_id
        self.channel = FAN_PWM_CHANNELS.get(basin_id) if channel is None else channel
        self.fan_on = False
        self._device = None
        self._last_trusted_at: float | None = None
        self._failsafe_announced = False

    def _duty(self) -> float:
        return FAN_ON_DUTY if self.fan_on else FAN_OFF_DUTY

    def _get_device(self):
        # Built on first use so constructing a controller stays side-effect free off the Pi,
        # the same way the sensors are built. A basin with no channel configured still tracks
        # its state in software, which is what the off-Pi checks exercise.
        if self._device is None and self.channel is not None:
            from rpi_hardware_pwm import HardwarePWM

            chip, pwm_channel = self.channel
            device = HardwarePWM(pwm_channel=pwm_channel, hz=FAN_PWM_FREQ_HZ, chip=chip)
            device.start(self._duty())
            self._device = device
        return self._device

    def _apply(self) -> None:
        device = self._get_device()
        if device is not None:
            device.change_duty_cycle(self._duty())

    def close(self) -> None:
        """Park the fans at the off duty and release the channel. Safe to call twice.

        The duty goes down before the channel goes away. Stopping the channel first leaves the
        pin wherever the kernel drops it, and a floating PWM input is exactly the case where a
        4-wire fan is free to run flat out.
        """
        device, self._device = self._device, None
        if device is None:
            return
        try:
            device.change_duty_cycle(FAN_OFF_DUTY)
            device.stop()
        except Exception as exc:
            print(f"[fan] {self.basin_id}: could not release PWM channel ({exc})")

    def _set(self, fan_on: bool, reason: str) -> None:
        if fan_on != self.fan_on:
            print(f"[fan] {self.basin_id}: {'ON' if fan_on else 'OFF'} ({reason})")
        self.fan_on = fan_on
        self._apply()

    def update(self, temperature_c: float | None = None, now: float | None = None) -> bool:
        """Feed in this cycle's air temperature, or None if nothing trusted was read.

        Returns the fan's new on/off state. Readings are Celsius (what the SCD41 reports, and
        what the remote column stores) while the thresholds stay Fahrenheit, which is how they
        were specified.
        """
        now = time.monotonic() if now is None else now
        if self._last_trusted_at is None:
            self._last_trusted_at = now  # start the failsafe clock at the first cycle

        if temperature_c is None:
            return self._update_without_reading(now)

        self._last_trusted_at = now
        self._failsafe_announced = False

        temperature_f = temperature_c * 9.0 / 5.0 + 32.0
        if temperature_f >= FAN_ON_TEMP_F:
            self._set(True, f"{temperature_f:.2f} F at or above {FAN_ON_TEMP_F:.0f} F")
        elif temperature_f < FAN_OFF_TEMP_F:
            self._set(False, f"{temperature_f:.2f} F below {FAN_OFF_TEMP_F:.0f} F")
        else:
            self._apply()  # inside the band: hold, but keep the duty matching our state
        return self.fan_on

    def _update_without_reading(self, now: float) -> bool:
        """No trusted temperature this cycle: hold briefly, then fail toward cooling.

        Spec §4 says never act on a reading that failed its checks, and holding the current
        state is right for a one-off glitch. It is wrong for a sensor that has died, because
        the hold lasts forever — and the two failure directions are not equal. A fan stuck off
        lets the crop cook; a fan stuck on costs some power and noise. So after
        FAN_STALE_READING_S the fan runs until a trusted reading says otherwise.
        """
        if now - self._last_trusted_at < FAN_STALE_READING_S:
            self._apply()
            return self.fan_on

        if not self._failsafe_announced:
            minutes = FAN_STALE_READING_S / 60
            print(f"[fan] {self.basin_id}: no trusted temperature for {minutes:.0f} min, running the fan")
            self._failsafe_announced = True
        self._set(True, "temperature unreadable")
        return self.fan_on
