from types import SimpleNamespace
import unittest

import numpy as np

from opendbc.car.gm.interface import CarInterface
from opendbc.car.gm.tests.test_bolt_cc import params as bolt_params
from opendbc.car.gm.values import CAR
from opendbc.car.vehicle_model import VehicleModel
from openpilot.common.constants import CV
from openpilot.selfdrive.controls.lib.latcontrol_torque import LatControlTorque
from openpilot.starpilot.flm.controller_replay import (
  MAX_SNAPSHOT_VALUES,
  capture_snapshot,
  restore_snapshot,
)
from openpilot.starpilot.lateral import bolt_slow_turn
from openpilot.starpilot.lateral.torque_extension import selected_policy


def _make_controller(identity=CAR.CHEVROLET_BOLT_CC_2022_2023):
  cp = bolt_params(identity, alpha=True).as_reader()
  controller = LatControlTorque(cp, CarInterface(cp), 0.01)
  return cp, controller, selected_policy(controller), VehicleModel(cp)


def _make_state(v_ego=6.0, steering_angle_deg=0.0, steering_pressed=False):
  return SimpleNamespace(
    vEgo=v_ego,
    steeringAngleDeg=steering_angle_deg,
    steeringPressed=steering_pressed,
    steeringRateDeg=0.0,
    standstill=False,
  )


class TestBoltSlowTurnDamping(unittest.TestCase):
  def test_damping_gates_speed_turn_pressed_and_ramp(self):
    _, _, policy, _ = _make_controller()

    # Ramp up over 1.0 s (100 frames at 100 Hz) in a slow turn.
    for _ in range(100):
      kd, err_rate = bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, 1.2, 1.2, False)
    self.assertAlmostEqual(kd, 1.0, places=6)
    self.assertAlmostEqual(err_rate, 0.0, places=6)

    # Above 30 mph -> kd == 0.0; midpoint 25 mph -> 0.5.
    kd_fast, _ = bolt_slow_turn.update_damping(policy, 31 * CV.MPH_TO_MS, 1.2, 1.2, False)
    self.assertEqual(kd_fast, 0.0)
    kd_mid, _ = bolt_slow_turn.update_damping(policy, 25 * CV.MPH_TO_MS, 1.2, 1.2, False)
    self.assertAlmostEqual(kd_mid, 0.5, places=6)

    # Near straight (<= 0.3 m/s^2) -> kd == 0.0; midpoint 0.55 -> 0.5.
    kd_straight, _ = bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, 0.25, 0.2, False)
    self.assertEqual(kd_straight, 0.0)
    kd_mid_turn, _ = bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, 0.55, 0.1, False)
    self.assertAlmostEqual(kd_mid_turn, 0.5, places=6)

    # Right turns and |measurement| > |setpoint| dominance.
    kd_right, _ = bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, -1.2, -1.2, False)
    self.assertAlmostEqual(kd_right, 1.0, places=6)
    kd_right_mid, _ = bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, -0.55, -0.1, False)
    self.assertAlmostEqual(kd_right_mid, 0.5, places=6)
    kd_meas_dom, _ = bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, 0.1, -0.8, False)
    self.assertAlmostEqual(kd_meas_dom, 1.0, places=6)

    # Steering pressed drops kd to 0 immediately, then ramps back over 1.0 s.
    kd_pressed, _ = bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, 1.2, 1.2, True)
    self.assertEqual(kd_pressed, 0.0)
    self.assertEqual(policy.turn_damping_kd, 0.0)
    kd_after_1, _ = bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, 1.2, 1.2, False)
    self.assertAlmostEqual(kd_after_1, 0.01, places=6)

  def test_damping_error_rate_cap_pid_d_wiring_and_inactive_reset(self):
    _, controller, policy, vm = _make_controller()
    # Jump setpoint sharply while measurement stays at 0 -> saturates at +3.0 m/s^3 at peak.
    bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, 0.0, 0.0, False)
    pos_rates = [bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, 3.0, 0.0, False)[1] for _ in range(5)]
    self.assertAlmostEqual(max(pos_rates), bolt_slow_turn.BOLT_TURN_DAMPING_MAX_ERROR_RATE, places=6)

    # Sharp negative step -> saturates at -3.0 m/s^3 at peak.
    neg_rates = [bolt_slow_turn.update_damping(policy, 15 * CV.MPH_TO_MS, -3.0, 0.0, False)[1] for _ in range(5)]
    self.assertAlmostEqual(min(neg_rates), -bolt_slow_turn.BOLT_TURN_DAMPING_MAX_ERROR_RATE, places=6)

    # Exercise full controller.update() path: active slow turn populates pid.d and exit_hold state.
    live = SimpleNamespace(angleOffsetDeg=0.0, roll=0.0)
    v_ego = 6.0
    curv = 1.5 / (v_ego ** 2)
    for _ in range(110):
      controller.update(True, _make_state(v_ego=v_ego, steering_angle_deg=0.0), vm, live, False, curv, False, 0.2)
    # Overshoot (negative steeringAngleDeg -> positive measurement > setpoint) drives negative error_rate and exit_hold_blend > 0.
    _, _, pid_log = controller.update(True, _make_state(v_ego=v_ego, steering_angle_deg=-180.0), vm, live, False, curv, False, 0.2)
    self.assertGreater(controller.pid._k_d[1][0], 0.0)
    self.assertLess(pid_log.d, 0.0)
    self.assertGreater(policy.exit_hold_engage_weight, 0.0)
    self.assertGreater(policy.exit_hold_release_weight, 0.0)
    self.assertGreater(policy.exit_hold_blend, 0.0)

    # steeringPressed=True zeroes pid.d immediately through controller.update().
    _, _, pressed_log = controller.update(
      True, _make_state(v_ego=v_ego, steering_angle_deg=-180.0, steering_pressed=True), vm, live, False, curv, False, 0.2
    )
    self.assertEqual(controller.pid._k_d[1][0], 0.0)
    self.assertEqual(pressed_log.d, 0.0)

    # Re-warm a frame, then deactivate via controller.update(False, ...) and verify all slow-turn state resets.
    controller.update(True, _make_state(v_ego=v_ego, steering_angle_deg=-180.0), vm, live, False, curv, False, 0.2)
    controller.update(False, _make_state(v_ego=v_ego, steering_angle_deg=-180.0), vm, live, False, curv, False, 0.2)
    self.assertEqual(policy.turn_damping_kd, 0.0)
    self.assertEqual(len(policy.turn_damping_setpoint_hist), 0)
    self.assertEqual(len(policy.turn_damping_measurement_hist), 0)
    self.assertEqual(policy.turn_damping_setpoint_rate_filter.x, 0.0)
    self.assertEqual(policy.turn_damping_measurement_rate_filter.x, 0.0)
    self.assertEqual(policy.exit_hold_engage_weight, 0.0)
    self.assertEqual(policy.exit_hold_release_weight, 0.0)
    self.assertEqual(policy.exit_hold_blend, 0.0)
    self.assertEqual(controller.pid._k_d[1][0], 0.0)

  def test_non_2022_bolts_unaffected(self):
    for identity in (CAR.CHEVROLET_BOLT_CC_2017, CAR.CHEVROLET_BOLT_CC_2018_2021):
      _, controller, policy, vm = _make_controller(identity)
      self.assertFalse(hasattr(policy, 'turn_damping_kd'))
      cs = _make_state(v_ego=6.0)
      live = SimpleNamespace(angleOffsetDeg=0.0, roll=0.0)
      for _ in range(50):
        controller.update(True, cs, vm, live, False, 0.03, False, 0.2)
      self.assertEqual(controller.pid._k_d[1][0], 0.0)


class TestBoltTurnExitHold(unittest.TestCase):
  def _warmed_policy(self):
    _, _, policy, _ = _make_controller()
    policy.exit_hold_engage_weight = 1.0
    policy.exit_hold_release_weight = 1.0
    return policy

  def test_full_floor_left_and_right_turns(self):
    policy = self._warmed_policy()
    # Left turn (+): 70% of min(1.5, 1.4, 1.2) = 0.84.
    held = bolt_slow_turn.update_exit_hold(
      policy, 15 * CV.MPH_TO_MS, (1.5, 1.4, 1.2), 0.2, False, -3.0, 3.0
    )
    self.assertAlmostEqual(held, 0.84, places=6)
    self.assertAlmostEqual(policy.exit_hold_blend, 1.0, places=6)

    # Right turn (-): 70% of -1.2 = -0.84.
    held_right = bolt_slow_turn.update_exit_hold(
      policy, 15 * CV.MPH_TO_MS, (-1.5, -1.4, -1.2), -0.2, False, -3.0, 3.0
    )
    self.assertAlmostEqual(held_right, -0.84, places=6)

    # Already past the floor -> unchanged.
    unchanged = bolt_slow_turn.update_exit_hold(
      policy, 15 * CV.MPH_TO_MS, (1.5, 1.4, 1.2), 1.0, False, -3.0, 3.0
    )
    self.assertAlmostEqual(unchanged, 1.0, places=6)
    self.assertEqual(policy.exit_hold_blend, 0.0)

  def test_straights_sign_mismatch_and_steering_pressed(self):
    policy = self._warmed_policy()
    # Straight (<= 0.3 m/s^2): no effect.
    out = bolt_slow_turn.update_exit_hold(policy, 15 * CV.MPH_TO_MS, (0.25, 0.25, 0.25), -0.4, False, -3.0, 3.0)
    self.assertAlmostEqual(out, -0.4, places=6)
    self.assertEqual(policy.exit_hold_blend, 0.0)

    # Sign mismatch across targets: no effect.
    out_mismatch = bolt_slow_turn.update_exit_hold(
      policy, 15 * CV.MPH_TO_MS, (1.0, -0.2, 1.0), -0.4, False, -3.0, 3.0
    )
    self.assertAlmostEqual(out_mismatch, -0.4, places=6)

    # Steering pressed: bypass and reset release_weight only.
    out_pressed = bolt_slow_turn.update_exit_hold(
      policy, 15 * CV.MPH_TO_MS, (1.5, 1.4, 1.2), -0.4, True, -3.0, 3.0
    )
    self.assertAlmostEqual(out_pressed, -0.4, places=6)
    self.assertEqual(policy.exit_hold_release_weight, 0.0)
    self.assertAlmostEqual(policy.exit_hold_engage_weight, 1.0, places=6)

    # Zero / -0.0 targets, speed >= 30 mph, and neg_limit/pos_limit clipping.
    policy.exit_hold_release_weight = 1.0
    for zero_targets in ((0.0, 1.0, 1.0), (-0.0, -1.0, -1.0)):
      out_zero = bolt_slow_turn.update_exit_hold(policy, 15 * CV.MPH_TO_MS, zero_targets, -0.4, False, -3.0, 3.0)
      self.assertAlmostEqual(out_zero, -0.4, places=6)
      self.assertEqual(policy.exit_hold_blend, 0.0)

    out_fast = bolt_slow_turn.update_exit_hold(
      policy, 30 * CV.MPH_TO_MS, (1.5, 1.4, 1.2), -0.4, False, -3.0, 3.0
    )
    self.assertAlmostEqual(out_fast, -0.4, places=6)
    self.assertEqual(policy.exit_hold_blend, 0.0)

    out_pos_clip = bolt_slow_turn.update_exit_hold(
      policy, 15 * CV.MPH_TO_MS, (1.5, 1.4, 1.2), 0.1, False, -0.5, 0.5
    )
    self.assertAlmostEqual(out_pos_clip, 0.5, places=6)
    out_neg_clip = bolt_slow_turn.update_exit_hold(
      policy, 15 * CV.MPH_TO_MS, (-1.5, -1.4, -1.2), -0.1, False, -0.5, 0.5
    )
    self.assertAlmostEqual(out_neg_clip, -0.5, places=6)

    # Non-zero road roll causing gravity_adjusted sign mismatch disables exit hold via controller.update().
    _, controller, roll_policy, vm = _make_controller()
    v_ego = 6.0
    curv = 0.5 / (v_ego ** 2)  # future = +0.5 m/s^2
    flat_live = SimpleNamespace(angleOffsetDeg=0.0, roll=0.0)
    for _ in range(110):
      controller.update(True, _make_state(v_ego=v_ego, steering_angle_deg=0.0), vm, flat_live, False, curv, False, 0.2)
    banked_live = SimpleNamespace(angleOffsetDeg=0.0, roll=0.1)  # roll*g ~= 0.98 > future (+0.5) -> gravity_adjusted < 0
    controller.update(True, _make_state(v_ego=v_ego, steering_angle_deg=-180.0), vm, banked_live, False, curv, False, 0.2)
    self.assertEqual(roll_policy.exit_hold_blend, 0.0)

  def test_fade_edges_never_pin_near_zero(self):
    # All 4 fade edges: when output wants -0.8 opposite to a positive turn,
    # a tiny fade weight must move output smoothly (a few %) rather than pinning it near 0.
    # 1. Small secondary target (targets[2] = 0.35 -> turn_weight = 0.1).
    policy = self._warmed_policy()
    out_small = bolt_slow_turn.update_exit_hold(
      policy, 15 * CV.MPH_TO_MS, (1.5, 1.5, 0.35), -0.8, False, -3.0, 3.0
    )
    self.assertLess(out_small, -0.65)
    self.assertAlmostEqual(policy.exit_hold_blend, 0.1, places=6)

    # 2. Speed fade near 30 mph (29.5 mph -> speed_weight = 0.05).
    policy = self._warmed_policy()
    out_speed = bolt_slow_turn.update_exit_hold(
      policy, 29.5 * CV.MPH_TO_MS, (1.5, 1.4, 1.2), -0.8, False, -3.0, 3.0
    )
    self.assertLess(out_speed, -0.65)
    self.assertAlmostEqual(policy.exit_hold_blend, 0.05, places=6)

    # 3. Release ramp (1 frame after steeringPressed release -> release_weight = 0.04).
    policy = self._warmed_policy()
    policy.exit_hold_release_weight = 0.0
    out_release = bolt_slow_turn.update_exit_hold(
      policy, 15 * CV.MPH_TO_MS, (1.5, 1.4, 1.2), -0.8, False, -3.0, 3.0
    )
    self.assertLess(out_release, -0.65)
    self.assertAlmostEqual(policy.exit_hold_blend, 0.04, places=6)

    # 4. Engage ramp (1 frame after engage -> engage_weight = 0.01).
    policy = self._warmed_policy()
    policy.exit_hold_engage_weight = 0.0
    out_engage = bolt_slow_turn.update_exit_hold(
      policy, 15 * CV.MPH_TO_MS, (1.5, 1.4, 1.2), -0.8, False, -3.0, 3.0
    )
    self.assertLess(out_engage, -0.75)
    self.assertAlmostEqual(policy.exit_hold_blend, 0.01, places=6)

  def test_anti_windup_prevents_integrator_winding_against_floor(self):
    _, controller, policy, vm = _make_controller()
    live = SimpleNamespace(angleOffsetDeg=0.0, roll=0.0)
    v_ego = 6.0  # ~13.4 mph
    curvature = 1.5 / (v_ego ** 2)  # +1.5 m/s^2 left turn

    # Warm up engage & release ramps and buffer.
    cs = _make_state(v_ego=v_ego, steering_angle_deg=0.0)
    for _ in range(110):
      controller.update(True, cs, vm, live, False, curvature, False, 0.2)

    # Simulate wheel overshooting past the plan (negative steeringAngleDeg -> positive measurement > setpoint -> negative error).
    controller.pid.i = 0.3
    cs_overshoot = _make_state(v_ego=v_ego, steering_angle_deg=-180.0)
    controller.update(True, cs_overshoot, vm, live, False, curvature, False, 0.2)
    self.assertAlmostEqual(policy.exit_hold_blend, 1.0, places=6)
    # With blend == 1.0 and floor active, pid.i must not drop below 0.3.
    self.assertGreaterEqual(controller.pid.i, 0.3 - 1e-9)

    # Partial blend (25 mph -> speed_weight == 0.5 -> blend == 0.5): use moderate overshoot so PID
    # isn't hitting neg_limit, verifying pid.i unwinds at half rate rather than zero or full.
    v_mid = 25 * CV.MPH_TO_MS
    curv_mid = 1.5 / (v_mid ** 2)
    for _ in range(110):
      controller.update(True, _make_state(v_ego=v_mid, steering_angle_deg=0.0), vm, live, False, curv_mid, False, 0.2)
    controller.pid.i = 0.3
    _, _, mid_log = controller.update(
      True, _make_state(v_ego=v_mid, steering_angle_deg=-45.0), vm, live, False, curv_mid, False, 0.2
    )
    self.assertAlmostEqual(policy.exit_hold_blend, 0.5, places=6)
    expected_half_step = 0.3 + 0.5 * controller.pid.k_i * controller.pid.i_dt * mid_log.error
    self.assertAlmostEqual(controller.pid.i, expected_half_step, places=6)
    self.assertLess(controller.pid.i, 0.3)
    # Moving toward the floor (understeer, positive error, not hitting pos_limit) is NOT blocked.
    pre_i = controller.pid.i
    controller.update(True, _make_state(v_ego=v_mid, steering_angle_deg=-15.0), vm, live, False, curv_mid, False, 0.2)
    self.assertGreater(controller.pid.i, pre_i)

    # Right turn anti-windup (negative curvature, positive steeringAngleDeg -> negative measurement < setpoint -> positive error).
    _, r_ctrl, r_policy, r_vm = _make_controller()
    r_curv = -1.5 / (v_ego ** 2)
    for _ in range(110):
      r_ctrl.update(True, _make_state(v_ego=v_ego, steering_angle_deg=0.0), r_vm, live, False, r_curv, False, 0.2)
    r_ctrl.pid.i = -0.3
    r_ctrl.update(True, _make_state(v_ego=v_ego, steering_angle_deg=180.0), r_vm, live, False, r_curv, False, 0.2)
    self.assertAlmostEqual(r_policy.exit_hold_blend, 1.0, places=6)
    self.assertLessEqual(r_ctrl.pid.i, -0.3 + 1e-9)


class TestBoltMagnitudeUnwind(unittest.TestCase):
  def test_symmetric_unwind_guards_left_right_near_zero_and_zero_cross(self):
    _, controller, policy, vm = _make_controller()
    live = SimpleNamespace(angleOffsetDeg=0.0, roll=0.0)
    v_ego = 20.0  # above 30 mph so slow-turn helpers are inactive

    # Prime curvature buffer for a -0.2 m/s^2 right turn (inside UNWIND_LAT_ACCEL_NEAR_ZERO = 0.3).
    curv_right = -0.2 / (v_ego ** 2)
    cs = _make_state(v_ego=v_ego, steering_angle_deg=0.0)
    for _ in range(policy.buffer_len):
      controller.update(False, cs, vm, live, False, curv_right, False, 0.2)

    # Right-turn unwind: previous_setpoint = -0.5 -> -0.2 shrinks |setpoint| rapidly -> MUST freeze I.
    policy.previous_setpoint = -0.5
    controller.pid.i = 0.25
    controller.update(True, cs, vm, live, False, curv_right, False, 0.2)
    self.assertAlmostEqual(controller.pid.i, 0.25, places=6)

    # Right-turn turn-in: previous_setpoint = 0.0 -> -0.2 grows |setpoint| -> must NOT freeze I.
    policy.previous_setpoint = 0.0
    controller.pid.i = 0.25
    controller.update(True, cs, vm, live, False, curv_right, False, 0.2)
    self.assertLess(controller.pid.i, 0.25)

    # Left-turn unwind: +0.5 -> +0.2 shrinks |setpoint| inside near-zero -> MUST freeze I.
    curv_left = 0.2 / (v_ego ** 2)
    for _ in range(policy.buffer_len):
      controller.update(False, cs, vm, live, False, curv_left, False, 0.2)
    policy.previous_setpoint = 0.5
    controller.pid.i = -0.25
    controller.update(True, cs, vm, live, False, curv_left, False, 0.2)
    self.assertAlmostEqual(controller.pid.i, -0.25, places=6)

    # Outside UNWIND_LAT_ACCEL_NEAR_ZERO (|setpoint| = 0.4 >= 0.3): rapid shrink -0.8 -> -0.4 must NOT freeze I.
    curv_outside = -0.4 / (v_ego ** 2)
    for _ in range(policy.buffer_len):
      controller.update(False, cs, vm, live, False, curv_outside, False, 0.2)
    policy.previous_setpoint = -0.8
    controller.pid.i = 0.25
    controller.update(True, cs, vm, live, False, curv_outside, False, 0.2)
    self.assertLess(controller.pid.i, 0.25)

    # Zero-crossing (+0.1 -> -0.1): |setpoint| unchanged (rate == 0) -> must NOT freeze I.
    curv_cross = -0.1 / (v_ego ** 2)
    for _ in range(policy.buffer_len):
      controller.update(False, cs, vm, live, False, curv_cross, False, 0.2)
    policy.previous_setpoint = 0.1
    controller.pid.i = 0.25
    controller.update(True, cs, vm, live, False, curv_cross, False, 0.2)
    self.assertLess(controller.pid.i, 0.25)


class TestBoltSlowTurnFlmSnapshotReplay(unittest.TestCase):
  def test_flm_snapshot_and_restore_roundtrip_bit_for_bit(self):
    identities = (
      CAR.CHEVROLET_BOLT_CC_2022_2023,
      CAR.CHEVROLET_BOLT_ACC_2022_2023,
      CAR.CHEVROLET_BOLT_ACC_2022_2023_PEDAL,
    )
    for identity in identities:
      _, controller, policy, vm = _make_controller(identity)
      live = SimpleNamespace(angleOffsetDeg=0.0, roll=0.0)

      # 1. Snapshot while idle (empty history deques).
      snap_idle = capture_snapshot(controller, vm)
      self.assertLess(len(snap_idle.values), MAX_SNAPSHOT_VALUES)

      # 2. Run through a slow turn ending in overshoot so exit_hold_blend > 0 at snapshot time.
      v_ego = 6.5
      curv_turn = 1.6 / (v_ego ** 2)
      for tick in range(120):
        angle = -180.0 if tick >= 115 else -10.0 * np.sin(tick * 0.05)
        cs = _make_state(v_ego=v_ego, steering_angle_deg=float(angle), steering_pressed=(tick == 90))
        controller.update(True, cs, vm, live, False, curv_turn, False, 0.2)

      self.assertGreater(len(policy.turn_damping_setpoint_hist), 0)
      self.assertGreater(controller.pid._k_d[1][0], 0.0)
      self.assertGreater(policy.exit_hold_blend, 0.0)

      snap_mid = capture_snapshot(controller, vm)
      self.assertLess(len(snap_mid.values), MAX_SNAPSHOT_VALUES)

      _, restored, _, vm_restored = _make_controller(identity)
      restore_snapshot(restored, vm_restored, snap_mid)

      # 3. Continue 30 frames of turn exit + overshoot + steering press; assert bit-for-bit match.
      for tick in range(30):
        curv = (1.6 - 0.04 * tick) / (v_ego ** 2)
        cs = _make_state(v_ego=v_ego, steering_angle_deg=-140.0 + 3.0 * tick, steering_pressed=(tick == 15))
        orig_out = controller.update(True, cs, vm, live, False, curv, False, 0.2)
        rest_out = restored.update(True, cs, vm_restored, live, False, curv, False, 0.2)
        self.assertEqual(orig_out[:2], rest_out[:2], (identity, tick))
        self.assertEqual(orig_out[2].to_dict(), rest_out[2].to_dict(), (identity, tick))

      # 4. Restore idle snapshot onto the populated controller and verify bit-for-bit match with a fresh controller.
      restore_snapshot(restored, vm_restored, snap_idle)
      _, fresh, _, vm_fresh = _make_controller(identity)
      for tick in range(15):
        cs = _make_state(v_ego=v_ego, steering_angle_deg=-15.0 * np.sin(tick * 0.1))
        fresh_out = fresh.update(True, cs, vm_fresh, live, False, curv_turn, False, 0.2)
        rest_out = restored.update(True, cs, vm_restored, live, False, curv_turn, False, 0.2)
        self.assertEqual(fresh_out[:2], rest_out[:2], (identity, 'idle-restore', tick))
        self.assertEqual(fresh_out[2].to_dict(), rest_out[2].to_dict(), (identity, 'idle-restore', tick))


if __name__ == '__main__':
  unittest.main()
