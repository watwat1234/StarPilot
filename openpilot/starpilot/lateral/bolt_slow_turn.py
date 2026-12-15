"""Bolt 2022/23 slow-turn damping and turn exit hold (hardcoded, FLM-snapshot-safe).

All persistent state lives directly on BoltTorquePolicy as plain floats,
FirstOrderFilter instances, and flat float deques so FLM Auto Learn's
capture_snapshot / restore_snapshot round-trips cleanly without custom objects.
"""

from collections import deque

import numpy as np

from opendbc.car import rate_limit
from openpilot.common.constants import CV
from openpilot.common.filter_simple import FirstOrderFilter

# Hardcoded 6.x Bolt 2022/23 backup tuning values (no Params/UI sliders on 7.0).
BOLT_TURN_DAMPING_PERCENT = 100
BOLT_TURN_EXIT_HOLD_PERCENT = 70

# Smooth Slow Turns (low-speed derivative damping on tracking-error rate).
BOLT_TURN_DAMPING_MAX_KD = 1.0
BOLT_TURN_DAMPING_RAMP_TIME = 1.0  # s, from 0 to 100% gain
BOLT_TURN_DAMPING_SPEED_BP = [20 * CV.MPH_TO_MS, 30 * CV.MPH_TO_MS]
BOLT_TURN_DAMPING_SPEED_V = [1.0, 0.0]
BOLT_TURN_DAMPING_LAT_ACCEL_BP = [0.3, 0.8]  # m/s^2
BOLT_TURN_DAMPING_LAT_ACCEL_V = [0.0, 1.0]
BOLT_TURN_DAMPING_MAX_ERROR_RATE = 3.0  # m/s^3
BOLT_TURN_DAMPING_RATE_FRAMES = 5  # 20 Hz model steps every 5 control frames
BOLT_TURN_DAMPING_RATE_RC = 1 / (2 * np.pi * 2.0)  # s, passes ~0.5 Hz swing

# Turn Exit Hold (low-speed floor on output_lataccel with unified fade-edge blend).
BOLT_TURN_EXIT_HOLD_ENGAGE_RAMP_TIME = 1.0  # s, fade in on engage
BOLT_TURN_EXIT_HOLD_RELEASE_RAMP_TIME = 0.25  # s, fade in after steeringPressed release
BOLT_TURN_EXIT_HOLD_TURN_BP = [0.3, 0.8]  # m/s^2 of smallest aligned target
BOLT_TURN_EXIT_HOLD_TURN_V = [0.0, 1.0]


def init_state(policy):
  """Attach FLM-snapshot-safe slow-turn state directly onto BoltTorquePolicy."""
  hist_len = BOLT_TURN_DAMPING_RATE_FRAMES + 1
  policy.turn_damping_setpoint_hist = deque(maxlen=hist_len)
  policy.turn_damping_measurement_hist = deque(maxlen=hist_len)
  policy.turn_damping_setpoint_rate_filter = FirstOrderFilter(0.0, BOLT_TURN_DAMPING_RATE_RC, policy.dt)
  policy.turn_damping_measurement_rate_filter = FirstOrderFilter(0.0, BOLT_TURN_DAMPING_RATE_RC, policy.dt)
  policy.turn_damping_kd = 0.0
  policy.exit_hold_engage_weight = 0.0
  policy.exit_hold_release_weight = 0.0
  policy.exit_hold_blend = 0.0


def reset_state(policy):
  """Reset slow-turn state when lateral control is inactive."""
  policy.turn_damping_kd = 0.0
  policy.turn_damping_setpoint_hist.clear()
  policy.turn_damping_measurement_hist.clear()
  policy.turn_damping_setpoint_rate_filter.x = 0.0
  policy.turn_damping_measurement_rate_filter.x = 0.0
  policy.exit_hold_engage_weight = 0.0
  policy.exit_hold_release_weight = 0.0
  policy.exit_hold_blend = 0.0
  policy.parent.pid._k_d[1][0] = 0.0


def update_damping(policy, v_ego, setpoint, measurement, steering_pressed, percent=BOLT_TURN_DAMPING_PERCENT):
  """Return (D gain, tracking-error rate) for Bolt 2022/23 slow turns."""
  dt = policy.dt
  rate_span = BOLT_TURN_DAMPING_RATE_FRAMES * dt
  ramp_step = dt * BOLT_TURN_DAMPING_MAX_KD / BOLT_TURN_DAMPING_RAMP_TIME

  if not policy.turn_damping_setpoint_hist or not policy.turn_damping_measurement_hist:
    policy.turn_damping_setpoint_hist.clear()
    policy.turn_damping_measurement_hist.clear()
    policy.turn_damping_setpoint_hist.extend([float(setpoint)] * BOLT_TURN_DAMPING_RATE_FRAMES)
    policy.turn_damping_measurement_hist.extend([float(measurement)] * BOLT_TURN_DAMPING_RATE_FRAMES)

  policy.turn_damping_setpoint_hist.append(float(setpoint))
  policy.turn_damping_measurement_hist.append(float(measurement))
  old_setpoint = policy.turn_damping_setpoint_hist[0]
  old_measurement = policy.turn_damping_measurement_hist[0]

  setpoint_rate = policy.turn_damping_setpoint_rate_filter.update((setpoint - old_setpoint) / rate_span)
  measurement_rate = policy.turn_damping_measurement_rate_filter.update((measurement - old_measurement) / rate_span)
  error_rate = float(np.clip(setpoint_rate - measurement_rate, -BOLT_TURN_DAMPING_MAX_ERROR_RATE,
                             BOLT_TURN_DAMPING_MAX_ERROR_RATE))

  if steering_pressed:
    # D on wheel motion would resist the driver; drop at once and fade back in after release.
    policy.turn_damping_kd = 0.0
    return 0.0, error_rate

  target = BOLT_TURN_DAMPING_MAX_KD * float(np.clip(percent, 0, 100)) / 100.0
  policy.turn_damping_kd = float(rate_limit(target, policy.turn_damping_kd, -ramp_step, ramp_step))
  speed_weight = float(np.interp(v_ego, BOLT_TURN_DAMPING_SPEED_BP, BOLT_TURN_DAMPING_SPEED_V))
  turn_weight = float(np.interp(max(abs(setpoint), abs(measurement)), BOLT_TURN_DAMPING_LAT_ACCEL_BP,
                                BOLT_TURN_DAMPING_LAT_ACCEL_V))
  return float(policy.turn_damping_kd * speed_weight * turn_weight), error_rate


def update_exit_hold(policy, v_ego, targets, output_lataccel, steering_pressed, neg_limit, pos_limit,
                     hold_percent=BOLT_TURN_EXIT_HOLD_PERCENT):
  """Blend output_lataccel toward the low-speed turn-exit floor when all targets align.

  All fade factors (engage ramp, steeringPressed release ramp, 20-30 mph speed fade,
  and 0.3-0.8 m/s^2 turn-size gate on the smallest target) multiply into a single
  blend weight so no fade edge can pin output near zero and slam back in.
  """
  dt = policy.dt
  engage_step = dt / BOLT_TURN_EXIT_HOLD_ENGAGE_RAMP_TIME
  release_step = dt / BOLT_TURN_EXIT_HOLD_RELEASE_RAMP_TIME

  policy.exit_hold_engage_weight = float(min(policy.exit_hold_engage_weight + engage_step, 1.0))
  policy.exit_hold_blend = 0.0
  if steering_pressed:
    policy.exit_hold_release_weight = 0.0
    return float(output_lataccel)
  policy.exit_hold_release_weight = float(min(policy.exit_hold_release_weight + release_step, 1.0))

  direction = float(np.sign(targets[0]))
  if direction == 0.0 or any(np.sign(target) != direction for target in targets):
    return float(output_lataccel)

  min_target = min(abs(float(target)) for target in targets)
  share = float(np.clip(hold_percent, 0, 100)) / 100.0
  full_floor = float(np.clip(share * direction * min_target, neg_limit, pos_limit))
  if full_floor == 0.0 or (output_lataccel - full_floor) * direction >= 0.0:
    return float(output_lataccel)

  speed_weight = float(np.interp(v_ego, BOLT_TURN_DAMPING_SPEED_BP, BOLT_TURN_DAMPING_SPEED_V))
  turn_weight = float(np.interp(min_target, BOLT_TURN_EXIT_HOLD_TURN_BP, BOLT_TURN_EXIT_HOLD_TURN_V))
  blend = float(policy.exit_hold_engage_weight * policy.exit_hold_release_weight * speed_weight * turn_weight)
  policy.exit_hold_blend = blend
  return float(output_lataccel + blend * (full_floor - output_lataccel))
