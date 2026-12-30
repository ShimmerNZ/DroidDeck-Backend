#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WALL-E Head Motion

HeadFollower estimates where the head servos really are, for screens that show
the head's direction.

HeadLag uses the body turn rate from the lidar's built-in IMU so the head keeps
pointing the way it was looking when the body turns, then catches up after a
short pause. When the attention controller has someone in focus, the turn is
fed into its look direction instead, so the gaze stays on that person while
the body turns underneath.

Runs as an additive motion layer on Head Pan, stepped from the mixer tick,
the same way the attention gaze and joystick layers work.
"""

import logging
import math
from typing import Any, Callable, Dict, Iterable, Optional

from modules.motion_system import BlendMode, LayerState, MotionLayer
from modules.task_utils import spawn

logger = logging.getLogger(__name__)

# Full head pan travel each side of centre, in degrees
HEAD_PAN_RANGE_DEG = 90.0

# Maestro speed units are 0.25 us per 10 ms, acceleration units 0.25 us per 10 ms per 80 ms
MAESTRO_SPEED_US_PER_S = 25.0
MAESTRO_ACCEL_US_PER_S2 = 312.5


class HeadFollower:
    """
    Tracks where servos are on their way to the commanded position.

    The mixer output is the target. The Maestro moves the servo there at the
    speed and acceleration from servo_config.json, so the same ramp is run here
    on every mixer tick. A speed or acceleration of 0, or none set, is no limit.
    """

    def __init__(self, mixer: Any, channels: Iterable[str]):
        self._mixer = mixer
        self._position = {channel: mixer.constraints.get_home_position(channel) for channel in channels}
        self._velocity = {channel: 0.0 for channel in self._position}
        mixer.add_tick_callback(self.step)

    def position(self, channel: str) -> float:
        """Estimated servo position in us"""
        return self._position[channel]

    def step(self, dt: float):
        """One mixer tick: move each servo towards its commanded position."""
        dt = min(dt, 0.1)
        if dt <= 0.0:
            return
        for channel in self._position:
            state = self._mixer.constraints.states.get(channel)
            if state is None:
                continue
            cfg = self._mixer.dispatcher.servo_config.get(channel, {})
            self._advance(channel, state.last_output,
                          float(cfg.get("speed") or 0) * MAESTRO_SPEED_US_PER_S,
                          float(cfg.get("accel") or 0) * MAESTRO_ACCEL_US_PER_S2, dt)

    def _advance(self, channel: str, target: float, max_speed: float, accel: float, dt: float):
        gap = target - self._position[channel]
        speed = abs(gap) / dt
        if max_speed > 0.0:
            speed = min(speed, max_speed)
        if accel > 0.0:
            # Slow enough to stop at the target, allowing for the distance covered in this tick
            half_step = accel * dt / 2.0
            speed = min(speed, math.sqrt(half_step * half_step + 2.0 * accel * abs(gap)) - half_step)
        wanted = math.copysign(speed, gap)
        velocity = self._velocity[channel]
        if accel > 0.0:
            change = accel * dt
            wanted = max(velocity - change, min(velocity + change, wanted))
        self._velocity[channel] = wanted
        self._position[channel] += wanted * dt


class HeadLag:
    LAYER_NAME = "head_lag"
    # Priority 0 for the same reason as the attention gaze layer: the mixer
    # treats priority > 0 as a scene for dispatch. Being additive, priority
    # does not affect blending.
    LAYER_PRIORITY = 0

    def __init__(self, mixer: Any, lidar: Any, config: Dict[str, Any],
                 holding_gaze: Optional[Callable[[], bool]] = None,
                 shift_gaze: Optional[Callable[[float], None]] = None,
                 pan_channel: str = "m1_ch1",
                 is_inverted: Optional[Callable[[str], bool]] = None):
        self._mixer = mixer
        self._lidar = lidar
        self.config = config
        self._holding_gaze = holding_gaze
        self._shift_gaze = shift_gaze
        self._pan_channel = pan_channel
        self._is_inverted = is_inverted
        self.offset_deg = 0.0
        self._offset_vel = 0.0
        self._since_turn = 0.0
        self._was_active = False
        self._written: Optional[float] = None

        self._layer = MotionLayer(
            name=self.LAYER_NAME,
            priority=self.LAYER_PRIORITY,
            blend_mode=BlendMode.ADDITIVE,
            weight=1.0,
            target_weight=1.0,
            auto_remove=False,
        )
        self._layer.state = LayerState.ACTIVE
        spawn(mixer.add_layer(self._layer))
        mixer.add_tick_callback(self.step)
        logger.info("Head lag ready (needs the lidar IMU)")

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("enabled", True))

    def step(self, dt: float):
        """One mixer tick: counter-rotate the head against the body turn, then ease back."""
        dt = min(dt, 0.1)
        active = self.enabled and self._lidar.imu_fresh()
        if active != self._was_active:
            self._was_active = active
            logger.info("Head lag active" if active else "Head lag paused (no IMU data or disabled)")

        turn_deg = math.degrees(self._lidar.yaw_rate) * dt if active else 0.0
        if self.config.get("invert", False):
            turn_deg = -turn_deg

        if turn_deg != 0.0:
            self._since_turn = 0.0
            holding = bool(self.config.get("hold_gaze", True) and self._holding_gaze and self._holding_gaze())
            if holding and self._shift_gaze is not None:
                self._shift_gaze(turn_deg / HEAD_PAN_RANGE_DEG)
            else:
                limit = float(self.config.get("max_offset_deg", 35.0))
                self.offset_deg = max(-limit, min(limit, self.offset_deg + turn_deg))
                self._offset_vel = 0.0
        else:
            self._since_turn += dt
            if self._since_turn >= float(self.config.get("catch_up_delay_s", 0.25)):
                self._ease_back(dt)

        self._write()

    def _ease_back(self, dt: float):
        """Critically damped return of the offset to zero, so the head catches up smoothly."""
        if abs(self.offset_deg) < 0.05 and abs(self._offset_vel) < 0.05:
            self.offset_deg = 0.0
            self._offset_vel = 0.0
            return
        tau = max(0.05, float(self.config.get("catch_up_time_s", 0.6))) / 3.0
        accel = -self.offset_deg / (tau * tau) - 2.0 * self._offset_vel / tau
        self._offset_vel += accel * dt
        self.offset_deg += self._offset_vel * dt

    def _write(self):
        if self._written is not None and abs(self.offset_deg - self._written) < 0.01:
            return
        self._written = self.offset_deg
        c = self._mixer.constraints.get_constraints(self._pan_channel)
        normalized = max(-1.0, min(1.0, self.offset_deg / HEAD_PAN_RANGE_DEG))
        if self._is_inverted is not None and self._is_inverted(self._pan_channel):
            normalized = -normalized
        if normalized >= 0:
            pulse = c.home_position + normalized * (c.max_position - c.home_position)
        else:
            pulse = c.home_position + normalized * (c.home_position - c.min_position)
        self._layer.set_channel(self._pan_channel, pulse)

    def status(self) -> Dict[str, Any]:
        return {"enabled": self.enabled, "active": self._was_active, "offset_deg": round(self.offset_deg, 1)}
