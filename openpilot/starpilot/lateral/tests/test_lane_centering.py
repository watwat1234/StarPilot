"""Native model-message fixtures for the standalone curvature contribution."""
from dataclasses import replace
from collections import deque
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
import unittest
from unittest.mock import patch

import numpy as np

from openpilot.cereal import log, messaging
from openpilot.selfdrive.controls.lib.drive_helpers import clip_curvature
from openpilot.starpilot.lateral.lane_centering import (ACQUIRE_TAU, ControlMode, LaneCenteringController,
                                                       LaneCenteringInput, LaneCenteringSettings, MAX_CORRECTION,
                                                       MAX_CORRECTION_JERK, RELEASE_TAU, raw_correction)


XS = [float(i) for i in range(51)]


def model(*, left=-1.5, right=2.1, path=0.0, path_std=0.1, prob=0.9, std=0.1):
  message = messaging.new_message("modelV2")
  m = message.modelV2
  m.init("laneLines", 4)
  for line, y in zip(m.laneLines, (0.0, left, right, 0.0), strict=True):
    line.x = XS
    line.y = [y] * len(XS)
  m.laneLineProbs = [0.0, prob, prob, 0.0]
  m.laneLineStds = [0.0, std, std, 0.0]
  m.position.x = XS
  m.position.y = [path] * len(XS)
  m.position.yStd = [path_std] * len(XS)
  return m


def observation(m=None, **updates):
  source = LaneCenteringInput(m if m is not None else model(), 1, True, 0.0002, 20.0,
                              ControlMode.LATERAL_ONLY, True, LaneCenteringSettings(True, 0.0, 0.0, True), 0.01)
  return replace(source, **updates)


def settled(controller, source, ticks=300):
  result = None
  for _ in range(ticks):
    result = controller.update(source)
  assert result is not None
  return result


class TestCurvePositionFeedback(unittest.TestCase):
  @staticmethod
  def source(displacement=.6, curvature=.003, *, authority=.5):
    m = model()
    x = np.asarray(XS)
    center = .5 * curvature * x ** 2 - displacement
    for index, shift in ((1, -1.8), (2, 1.8)):
      m.laneLines[index].y = (center + shift).tolist()
    m.position.y = (.5 * curvature * x ** 2).tolist()
    return observation(m, base_curvature=curvature, measured_curvature=curvature,
                       speed_mps=25., lateral_delay_s=.1,
                       settings=LaneCenteringSettings(True, e2e_authority=authority))

  @staticmethod
  def run_fresh(controller, source, ticks, *, following=True):
    result = None
    start = (controller._tracker.last_id or 0) + 1
    for tick in range(ticks):
      current = replace(source, model_sample_id=start + tick // 5)
      if following and source.measured_curvature is not None:
        current = replace(current, measured_curvature=source.base_curvature + controller._correction)
      result = controller.update(current)
    assert result is not None
    return result

  def test_near_observed_single_line_reference_retains_position_feedback(self):
    for missing_right, sign in ((True, 1.), (False, -1.)):
      for slope in (-.001, .001):
        with self.subTest(missing_right=missing_right, slope=slope):
          m = single(missing_right=missing_right, line=-1.4, edge=10.)
          index = 1 if missing_right else 2
          m.laneLines[index].y = [m.laneLines[index].y[0] + slope * x for x in XS]
          m.laneLineStds[index] = .02
          m.position.y = [slope * x for x in XS]
          controller = LaneCenteringController()
          source = observation(m, base_curvature=0., measured_curvature=0., lateral_delay_s=.1,
                               settings=LaneCenteringSettings(True, e2e_authority=.5))
          result = self.run_fresh(controller, source, 500, following=False)
          self.assertEqual(result.reason, 'qualified')
          self.assertGreater(sign * controller._position_trim, .05)
          self.assertGreater(sign * result.correction, 0.)
          self.assertLessEqual(abs(result.correction), MAX_CORRECTION)

  def test_precise_lane_acquires_small_sustained_spacing_bias(self):
    for sign in (-1., 1.):
      with self.subTest(direction=sign):
        source = self.source(sign * .14, sign * .003)
        source.model.laneLineStds = [.1, .02, .02, .1]
        controller = LaneCenteringController()
        self.run_fresh(controller, source, 500)
        self.assertLess(sign * controller._position_trim, -.005)
        source = self.source(sign * .04, sign * .003)
        source.model.laneLineStds = [.1, .02, .02, .1]
        controller.reset()
        self.run_fresh(controller, source, 500)
        self.assertEqual(controller._position_trim, 0.)

  def test_position_feedback_does_not_extrapolate_a_distant_reference(self):
    m = single(line=-1.4, edge=10.)
    m.laneLines[1].x = [x + 1. for x in XS]
    m.laneLineStds[1] = .02
    controller = LaneCenteringController()
    result = self.run_fresh(controller, observation(m, base_curvature=0., measured_curvature=0., lateral_delay_s=.1), 500)
    self.assertEqual(result.reason, 'qualified')
    self.assertEqual(controller._position_trim, 0.)
    self.assertEqual(controller._position_age, 0.)

  def test_retained_spacing_bias_yields_to_opposing_curve_ahead(self):
    for sign in (-1., 1.):
      with self.subTest(direction=sign):
        source = self.source(sign * .3, sign * .003)
        source.model.laneLineStds = [.1, .02, .02, .1]
        controller = LaneCenteringController()
        self.run_fresh(controller, source, 500, following=False)
        self.assertLess(sign * controller._position_trim, -.005)
        x = np.asarray(XS)
        center = .5 * source.base_curvature * x ** 2 + sign * .03 * x - sign * .14
        for index, shift in ((1, -1.8), (2, 1.8)):
          source.model.laneLines[index].y = (center + shift).tolist()
        self.assertGreater(sign * cast(float, raw_correction(source.model, source.speed_mps, 0., .5)), 0.)
        self.run_fresh(controller, source, 1, following=False)
        self.assertEqual(controller._position_trim, 0.)
        self.run_fresh(controller, source, 500, following=False)
        self.assertEqual(controller._position_trim, 0.)

  def test_nominal_curve_response_can_build_a_bounded_position_bias(self):
    for sign in (-1., 1.):
      with self.subTest(direction=sign):
        source = self.source(sign * .6, sign * .003)
        controller = LaneCenteringController()
        result = self.run_fresh(controller, source, 1000, following=False)
        self.assertLess(sign * controller._position_trim, -.05)
        self.assertLessEqual(abs(controller._position_trim), MAX_CORRECTION * source.speed_mps ** 2 + 1e-12)
        self.assertLess(sign * result.correction, 0.)
        self.assertLessEqual(abs(result.correction), MAX_CORRECTION)

  def test_position_feedback_survives_loss_of_the_other_line(self):
    for sign in (-1., 1.):
      for missing in (1, 2):
        with self.subTest(direction=sign, missing=missing):
          source = self.source(sign * .6, sign * .003)
          # Cover the origin after projecting the line's normal spacing.
          for path, shift in ((source.model.position, 0.),
                              (source.model.laneLines[1], -1.8 - sign * .6),
                              (source.model.laneLines[2], 1.8 - sign * .6)):
            path.x = [-1., *XS]
            path.y = (.5 * sign * .003 * np.asarray(path.x) ** 2 + shift).tolist()
          source.model.position.yStd = [.1] * (len(XS) + 1)
          controller = LaneCenteringController()
          self.run_fresh(controller, source, 300)
          self.assertLess(sign * controller._position_trim, 0.)
          source.model.laneLineProbs[missing] = .05
          result = self.run_fresh(controller, source, 300)
          self.assertEqual(result.reason, 'qualified')
          self.assertEqual(controller._tracker.side, 1 if missing == 1 else 0)
          self.assertLess(sign * controller._position_trim, -.01)
          self.assertLess(sign * result.correction, 0.)
          self.assertLessEqual(abs(result.correction), MAX_CORRECTION)
          source.model.laneLineProbs = [0., .05, .05, 0.]
          controller.update(replace(source, model_sample_id=1000))
          self.assertEqual(controller._position_trim, 0.)

  def test_sustained_curve_position_error_extends_the_partial_path_nudge(self):
    for sign in (-1., 1.):
      source = self.source(sign * .6, sign * .003)
      controller = LaneCenteringController()
      result = self.run_fresh(controller, source, 1000)
      raw = raw_correction(source.model, source.speed_mps, 0., .5)
      assert raw is not None
      self.assertLess(sign * result.correction, 0.)
      self.assertGreater(abs(result.correction), abs(raw) * .3 * source.settings.strength * 1.1)
      self.assertLessEqual(abs(result.correction), MAX_CORRECTION)

  def test_mild_position_error_does_not_build_a_trim(self):
    source = self.source(.12)
    controller = LaneCenteringController()
    self.run_fresh(controller, source, 1000)
    self.assertEqual(controller._position_trim, 0.)

  def test_position_trim_does_not_wind_up_behind_the_steering_response(self):
    source = replace(self.source(), measured_curvature=.005)
    controller = LaneCenteringController()
    self.run_fresh(controller, source, 1000, following=False)
    self.assertEqual(controller._position_trim, 0.)

  def test_full_breakaway_releases_a_previously_acquired_trim(self):
    source = self.source()
    controller = LaneCenteringController()
    self.run_fresh(controller, source, 300)
    self.assertLess(controller._position_trim, 0.)
    source = replace(source, settings=replace(source.settings, e2e_authority=1.))
    result = self.run_fresh(controller, source, 1000)
    self.assertEqual(controller._position_trim, 0.)
    self.assertAlmostEqual(result.correction, 0., delta=1e-10)

  def test_feedback_cannot_wind_up_through_withdrawal_or_missing_motion(self):
    for reason in ('override', 'signal', 'confidence', 'motion', 'inactive'):
      source = self.source()
      controller = LaneCenteringController()
      self.run_fresh(controller, source, 300)
      self.assertLess(controller._position_trim, 0.)
      if reason == 'override':
        source = replace(source, driver_override=True)
      elif reason == 'signal':
        source = replace(source, turn_signal_active=True)
      elif reason == 'confidence':
        source.model.laneLineProbs = [.0, .1, .1, .0]
      elif reason == 'motion':
        source = replace(source, lateral_delay_s=None)
      else:
        source = replace(source, lateral_active=False)
      controller.update(replace(source, model_sample_id=1000))
      self.assertEqual(controller._position_trim, 0.)

  def test_planner_recovery_discards_opposing_position_memory(self):
    from openpilot.starpilot.lateral.lane_clearance import _center_motion
    source = self.source()
    controller = LaneCenteringController()
    self.run_fresh(controller, source, 300)
    source = self.source(0.)
    x, y, _ = _center_motion(source.base_curvature, source.base_curvature, source.speed_mps, .1)
    x, y = np.r_[0., x, 50.], np.r_[0., y, y[-1]]
    for index, shift in ((1, -1.8), (2, 1.8)):
      source.model.laneLines[index].x = x.tolist()
      source.model.laneLines[index].y = (y + shift).tolist()
    # wat: the guard no longer re-runs the tracking projection, so it passes the leftover push instead of
    # cutting it to zero in one tick. The update path drops the position memory and releases the push at the
    # jerk bound.
    assert source.measured_curvature is not None and source.lateral_delay_s is not None
    previous = None
    for tick in range(120):
      result = controller.update(replace(source, model_sample_id=1000 + tick // 5))
      assert result.candidate_curvature is not None
      final = controller.guard_applied(source.model, source.base_curvature, result.candidate_curvature,
                                       source.measured_curvature, source.speed_mps, source.lateral_delay_s)
      self.assertEqual(final, result.candidate_curvature)
      self.assertAlmostEqual(controller._position_trim, 0., delta=1e-5)
      applied = (final - source.base_curvature) * source.speed_mps ** 2
      self.assertLess(applied, 0.)
      if previous is not None:
        self.assertGreater(applied, previous)
        self.assertLessEqual(applied - previous, source.elapsed_seconds + 1e-12)
      previous = applied
    self.assertGreater(previous, -.05)

  def test_feedback_build_and_reversal_retain_the_acceleration_rate_bound(self):
    controller = LaneCenteringController()
    previous = 0.
    for tick in range(900):
      source = self.source(.8 if tick < 450 else -.8)
      result = controller.update(replace(source, model_sample_id=tick + 1))
      self.assertLessEqual(abs(result.correction), MAX_CORRECTION)
      self.assertLessEqual(abs(result.correction - previous) * source.speed_mps ** 2,
                           source.elapsed_seconds + 1e-12)
      previous = result.correction

  def test_delayed_curve_tracking_settles_a_biased_planner_within_the_quiet_zone(self):
    for speed in (25., 35.):
      for sign in (-1., 1.):
        with self.subTest(speed=speed, direction=sign):
          controller = LaneCenteringController()
          road, bias = sign * .003, sign * .6
          offset, heading, measured = bias, 0., road
          base = road
          commands = deque([road] * 20)
          x = np.asarray(XS)
          m = model()
          for tick in range(2000):
            if tick % 5 == 0:
              center = .5 * road * x ** 2 - offset - heading * x
              for index, shift in ((1, -1.8), (2, 1.8)):
                m.laneLines[index].y = (center + shift).tolist()
              lookahead = speed * 1.2
              base = road + 2 * (bias - offset - heading * lookahead) / lookahead ** 2
              m.position.y = (.5 * base * x ** 2).tolist()
            source = observation(m, model_sample_id=1 + tick // 5, base_curvature=base,
                                 measured_curvature=measured, speed_mps=speed, lateral_delay_s=.2,
                                 settings=LaneCenteringSettings(True, e2e_authority=.5))
            result = controller.update(source)
            assert result.candidate_curvature is not None
            command = controller.guard_applied(m, base, result.candidate_curvature, measured, speed, .2)
            commands.append(command)
            measured += (commands.popleft() - measured) * (1 - math.exp(-.01 / .15))
            heading += speed * (measured - road) * .01
            offset += speed * math.sin(heading) * .01
            self.assertLessEqual(abs(offset), .65)
            self.assertLessEqual(abs(result.correction), MAX_CORRECTION)
          self.assertLess(abs(offset), .10)


class TestLaneCentering(unittest.TestCase):
  def test_lane_width_avoids_first_use_numpy_median_import(self):
    from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
    tracker = SingleLineTracker()
    with patch.object(np, 'median', side_effect=AssertionError('No lazy masked-array import in Controls')):
      result = tracker.target(model(), 1, 10.0, 0.01, 0.0)
    self.assertFalse(result.blocked)
    assert tracker.width is not None
    self.assertAlmostEqual(tracker.width, 3.6, places=5)

  def test_single_line_spacing_avoids_first_use_numpy_median_import(self):
    from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
    tracker = SingleLineTracker()
    with patch.object(np, 'median', side_effect=AssertionError('No lazy masked-array import in Controls')):
      for frame in range(8):
        tracker.target(single(line=-1.7, edge=10.), frame, 20., .05, 0.)
    assert tracker.spacing is not None
    self.assertAlmostEqual(tracker.spacing, 1.7, places=5)

  def test_lane_width_rejects_nonfinite_gradient_before_median(self):
    from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
    for value in (float('nan'), float('inf'), float('-inf')):
      tracker = SingleLineTracker()
      with patch.object(np, 'gradient', return_value=np.full(len(XS), value)):
        result = tracker.target(model(), 1, 10.0, 0.01, 0.0)
      self.assertTrue(result.blocked)
      self.assertIsNone(tracker.width)

  def test_reader_cache_detects_mutation_samples_and_reset(self):
    from openpilot.starpilot.lateral import lane_centering as module
    builder = model()
    reader = builder.as_reader()
    source = observation(reader)
    controller = LaneCenteringController()
    with patch.object(module, '_path_xy', wraps=module._path_xy) as evaluate:
      first = controller.update(source)
      second = controller.update(source)
      self.assertGreater(second.correction, first.correction)
      self.assertEqual(evaluate.call_count, 4)
      builder.laneLines[2].y = [2.5] * len(XS)
      controller.update(source)
      self.assertEqual(evaluate.call_count, 8)
      builder.laneLineProbs = [0., .1, .1, 0.]
      self.assertEqual(controller.update(source).reason, 'unqualified_model')
      self.assertEqual(evaluate.call_count, 12)
      controller.update(replace(source, model_sample_id=0))
      self.assertEqual(evaluate.call_count, 16)
      controller.update(replace(source, model=reader.as_builder().as_reader()))
      self.assertEqual(evaluate.call_count, 20)
      controller.reset()
      controller.update(source)
      self.assertEqual(evaluate.call_count, 24)
      controller.update(replace(source, time_discontinuity=True))
      controller.update(source)
      self.assertEqual(evaluate.call_count, 28)

  def test_explicit_axis_authority(self):
    for mode, allowed in ((ControlMode.OFF, False), (ControlMode.LATERAL_ONLY, True),
                          (ControlMode.LONGITUDINAL_ONLY, False), (ControlMode.COMBINED, True)):
      with self.subTest(mode=mode):
        result = LaneCenteringController().update(observation(mode=mode))
        self.assertEqual(result.correction > 0.0, allowed)
        assert result.candidate_curvature is not None
        self.assertAlmostEqual(result.candidate_curvature, 0.0002 + result.correction)

  def test_held_model_sample_advances_filter_as_in_frozen_controller(self):
    controller = LaneCenteringController()
    source = observation()
    first = controller.update(source).correction
    second = controller.update(source).correction
    raw = raw_correction(source.model, 20.0, 0.0, 0.0)
    assert raw is not None
    expected_target = raw * 0.30 * 1.5
    self.assertAlmostEqual(first, expected_target * (1.0 - math.exp(-0.01 / 0.4)))
    self.assertAlmostEqual(second, expected_target * (1.0 - math.exp(-0.02 / 0.4)))
    self.assertGreater(second, first)

  def test_strength_increases_sublimit_correction_without_changing_default(self):
    source = observation()
    standard, explicit, stronger = LaneCenteringController(), LaneCenteringController(), LaneCenteringController()
    for _ in range(100):
      before = standard.update(source)
      same = explicit.update(replace(source, settings=replace(source.settings, strength=1.5)))
      boosted = stronger.update(replace(source, settings=replace(source.settings, strength=3.0)))
      self.assertEqual(before, same)
      self.assertAlmostEqual(boosted.correction, before.correction * 2, delta=1e-15)
      self.assertLess(abs(boosted.correction), MAX_CORRECTION)

  def test_strength_preserves_absolute_filter_and_axis_bounds(self):
    for strength in (0.5, 1.5, 3.0):
      controller = LaneCenteringController()
      source = observation(model(left=-0.3, right=3.3), settings=LaneCenteringSettings(True, strength=strength))
      previous = 0.0
      for index in range(200):
        source = replace(source, model=model(left=-0.3, right=3.3) if index < 100 else model(left=-3.3, right=0.3))
        correction = controller.update(source).correction
        self.assertLessEqual(abs(correction), MAX_CORRECTION)
        self.assertLessEqual(abs(correction - previous), 2 * MAX_CORRECTION * (1 - math.exp(-0.01 / 0.4)) + 1e-15)
        previous = correction
      self.assertEqual(controller.update(replace(source, lateral_active=False)).correction, 0)
      self.assertEqual(controller.update(replace(source, time_discontinuity=True)).correction, 0)
    for invalid in (True, float("nan"), 0.49, 3.001):
      self.assertEqual(LaneCenteringController().update(replace(observation(), settings=LaneCenteringSettings(True, strength=invalid))).reason,
                       "invalid_input")

  def test_stronger_centering_remains_bounded_with_lane_uncertainty_and_sign_changes(self):
    for speed in (5., 35.):
      controller = LaneCenteringController()
      previous = 0.
      for index in range(120):
        dt = (.01, .02, .05)[index % 3]
        displacement = (.079, .081, .159, .161)[index % 4] * (1 if index < 60 else -1)
        source = observation(model(left=-1.8 + displacement, right=1.8 + displacement, std=.29999998211860657),
                             speed_mps=speed, elapsed_seconds=dt,
                             settings=LaneCenteringSettings(True, e2e_authority=0., strength=3.0))
        result = controller.update(source)
        self.assertEqual(result.reason, "qualified")
        self.assertLessEqual(abs(result.correction), MAX_CORRECTION)
        self.assertLessEqual(abs(result.correction - previous),
                             2 * MAX_CORRECTION * (1 - math.exp(-dt / .4)) + 1e-15)
        previous = result.correction
      self.assertEqual(controller.update(replace(source, driver_override=True)).correction, 0.)

  def test_strength_does_not_replace_model_path_authority(self):
    shifted = model(path=0.5)
    for authority in (0.0, 0.5, 1.0):
      source = observation(shifted, settings=LaneCenteringSettings(True, e2e_authority=authority))
      normal = settled(LaneCenteringController(), source).correction
      stronger = settled(LaneCenteringController(), replace(source, settings=replace(source.settings, strength=3.0))).correction
      self.assertAlmostEqual(stronger, normal * 2, delta=1e-15)

  def test_native_builder_trace_matches_frozen_source(self):
    # Frozen controller at 678af783; native modelV2, ten held 0.01 s ticks.
    expected = (8.147727264677505e-06, 1.6094286426420937e-05, 2.3844644343388891e-05,
                3.1403645241574984e-05, 3.8776013742606983e-05, 4.5966357816788907e-05,
                5.2979171663232737e-05, 5.9818838518878981e-05, 6.6489633398162377e-05,
                7.2995725765035352e-05)
    controller = LaneCenteringController()
    source = observation()
    source = replace(source, settings=replace(source.settings, strength=1.0))
    for reference in expected:
      self.assertAlmostEqual(controller.update(source).correction, reference, delta=1e-15)

  def test_filter_elapsed_time_matches_repeated_frozen_10ms_ticks(self):
    source = observation()
    ten_ms, twenty_ms = LaneCenteringController(), LaneCenteringController()
    for _ in range(10):
      result_ten = ten_ms.update(source)
    for _ in range(5):
      result_twenty = twenty_ms.update(replace(source, elapsed_seconds=0.02))
    self.assertAlmostEqual(result_ten.correction, result_twenty.correction, delta=1e-15)

  def test_candidate_passes_through_existing_curvature_limiter(self):
    result = settled(LaneCenteringController(), observation())
    self.assertIsNotNone(result.candidate_curvature)
    clipped, _ = clip_curvature(20.0, 0.0, result.candidate_curvature, 0.0)
    self.assertGreater(clipped, 0.0)
    self.assertLessEqual(clipped, result.candidate_curvature)

  def test_both_directions_offset_deadband_and_bounds(self):
    right = settled(LaneCenteringController(), observation(model())).correction
    left = settled(LaneCenteringController(), observation(model(left=-2.1, right=1.5))).correction
    self.assertGreater(right, 0.0)
    self.assertLess(left, 0.0)
    self.assertEqual(settled(LaneCenteringController(), observation(model(left=-1.75, right=1.85))).correction, 0.0)
    settings = LaneCenteringSettings(True, 0.3, 0.0)
    narrow = observation(model(left=-1.3, right=1.3), settings=settings)
    safe_limit = replace(narrow, settings=replace(settings, offset_m=0.2))
    self.assertAlmostEqual(settled(LaneCenteringController(), narrow).correction,
                           settled(LaneCenteringController(), safe_limit).correction)
    extreme = settled(LaneCenteringController(), observation(model(left=0.0, right=3.0)))
    self.assertAlmostEqual(extreme.correction, MAX_CORRECTION, delta=1e-6)

  def test_e2e_break_in_requires_confident_path(self):
    shifted = model(left=-1.0, right=2.6)
    no_e2e = settled(LaneCenteringController(), observation(shifted)).correction
    full_e2e = settled(LaneCenteringController(), observation(
      shifted, settings=LaneCenteringSettings(True, 0.0, 1.0))).correction
    uncertain = settled(LaneCenteringController(), observation(
      model(left=-1.0, right=2.6, path_std=0.6), settings=LaneCenteringSettings(True, 0.0, 1.0))).correction
    self.assertGreater(no_e2e, 0.0)
    self.assertAlmostEqual(full_e2e, 0.0)
    self.assertAlmostEqual(uncertain, no_e2e)

  def test_hard_gates_reset_and_reenable(self):
    for change in ("disabled", "override", "lane_change", "low_speed", "invalid_model", "long_only"):
      with self.subTest(change=change):
        controller = LaneCenteringController()
        source = observation()
        before = settled(controller, source).correction
        if change == "disabled":
          blocked = replace(source, settings=replace(source.settings, enabled=False))
        elif change == "override":
          blocked = replace(source, driver_override=True)
        elif change == "low_speed":
          blocked = replace(source, speed_mps=4.9)
        elif change == "invalid_model":
          blocked = replace(source, model_valid=False)
        elif change == "long_only":
          blocked = replace(source, mode=ControlMode.LONGITUDINAL_ONLY)
        else:
          changed_model = model()
          changed_model.meta.laneChangeState = "laneChangeStarting"
          blocked = replace(source, model=changed_model)
        self.assertGreater(before, 0.0)
        self.assertEqual(controller.update(blocked).correction, 0.0)
        reacquired = controller.update(source).correction
        self.assertGreater(reacquired, 0.0)
        self.assertLess(reacquired, before)

  def test_signal_and_confidence_release_then_reacquire(self):
    controller = LaneCenteringController()
    source = observation()
    before = settled(controller, source).correction
    signal = controller.update(replace(source, turn_signal_active=True))
    self.assertGreater(signal.correction, 0.0)
    self.assertLess(signal.correction, before)
    self.assertEqual(signal.reason, "signal_release")
    no_pause = replace(source, settings=replace(source.settings, pause_on_signal=False), turn_signal_active=True)
    self.assertGreater(controller.update(no_pause).correction, signal.correction)
    fading = controller.update(replace(source, model=model(prob=0.2)))
    self.assertGreater(fading.correction, 0.0)
    self.assertLess(fading.correction, before)
    self.assertEqual(fading.reason, "unqualified_model")
    self.assertGreater(controller.update(source).correction, fading.correction)

  def test_lane_change_clears_seeded_correction_even_with_signal_pause(self):
    from openpilot.cereal import log
    for state in (log.LaneChangeState.preLaneChange, log.LaneChangeState.laneChangeStarting,
                  log.LaneChangeState.laneChangeFinishing):
      for signal in (False, True):
        for pause in (False, True):
          with self.subTest(state=state, signal=signal, pause=pause):
            controller = LaneCenteringController()
            source = observation(settings=LaneCenteringSettings(True, 0., 0., pause))
            self.assertGreater(settled(controller, source).correction, 0.)
            changed_model = model()
            changed_model.meta.laneChangeState = state
            changed = controller.update(replace(source, model=changed_model, turn_signal_active=signal))
            self.assertEqual(changed.reason, 'lane_change')
            self.assertEqual(changed.correction, 0.)
            self.assertEqual(changed.candidate_curvature, source.base_curvature)
            self.assertEqual(controller._correction, 0.)
            self.assertIsNone(controller._tracker.path)
            self.assertEqual(controller.guard_applied(changed_model, source.base_curvature, source.base_curvature,
                                                     source.base_curvature, source.speed_mps, .1), source.base_curvature)


  def test_unqualified_native_models_have_no_new_correction(self):
    for bad_model in (model(prob=0.2), model(std=0.4), model(left=-0.5, right=0.5),
                      model(path=float("nan"))):
      with self.subTest(model=bad_model):
        self.assertEqual(LaneCenteringController().update(observation(bad_model)).correction, 0.0)

  def test_missing_lookahead_and_nonmonotonic_path_rejected(self):
    short = model()
    short.laneLines[1].x = XS[:10]
    short.laneLines[1].y = [-1.5] * 10
    self.assertIsNone(raw_correction(short, 20.0, 0.0, 0.0))
    reversed_path = model()
    reversed_path.position.x = list(reversed(XS))
    self.assertIsNone(raw_correction(reversed_path, 20.0, 0.0, 0.0))

  def test_malformed_inputs_rejected_without_unsafe_candidate(self):
    for updates in ({"base_curvature": float("nan")}, {"speed_mps": float("inf")},
                    {"elapsed_seconds": float("nan")}, {"elapsed_seconds": -0.01},
                    {"base_curvature": True}, {"base_curvature": "0.0002"},
                    {"speed_mps": False}, {"speed_mps": "20"},
                    {"elapsed_seconds": True}, {"elapsed_seconds": "0.01"},
                    {"settings": LaneCenteringSettings(True, float("nan"))},
                    {"settings": LaneCenteringSettings(True, True)},
                    {"settings": LaneCenteringSettings(True, cast(Any, "0.2"))},
                    {"settings": LaneCenteringSettings(True, 0.0, cast(Any, "1.0"))},
                    {"time_discontinuity": "false"}):
      with self.subTest(updates=updates):
        controller = LaneCenteringController()
        settled(controller, observation())
        result = controller.update(observation(**updates))
        self.assertEqual(result.correction, 0.0)
        self.assertEqual(result.reason, "invalid_input")
        if "base_curvature" in updates:
          self.assertIsNone(result.candidate_curvature)

  def test_invalid_observation_type_is_inert(self):
    controller = LaneCenteringController()
    settled(controller, observation())
    result = controller.update(cast(Any, object()))
    self.assertEqual(result.reason, "invalid_input")
    self.assertIsNone(result.candidate_curvature)
    self.assertEqual(result.correction, 0.0)

  def test_numeric_strings_in_model_path_rejected(self):
    native_model = model()
    wrong_path = SimpleNamespace(x=[str(x) for x in XS], y=native_model.position.y,
                                 yStd=native_model.position.yStd)
    changed_model = SimpleNamespace(laneLines=native_model.laneLines, laneLineProbs=native_model.laneLineProbs,
                                    laneLineStds=native_model.laneLineStds, position=wrong_path)
    self.assertIsNone(raw_correction(changed_model, 20.0, 0.0, 0.0))

  def test_time_discontinuity_explicitly_resets(self):
    controller = LaneCenteringController()
    settled(controller, observation())
    result = controller.update(observation(elapsed_seconds=0.2, time_discontinuity=True))
    self.assertEqual(result.reason, "time_discontinuity")
    self.assertEqual(result.correction, 0.0)

  def test_elapsed_time_does_not_infer_a_discontinuity(self):
    controller = LaneCenteringController()
    result = controller.update(observation(elapsed_seconds=0.2))
    self.assertEqual(result.reason, "qualified")
    self.assertGreater(result.correction, 0.0)


def single(*, missing_right=True, line=-0.9, edge=3.0, path=0.0):
  m = model(left=line if missing_right else -3.0, right=2.0 if missing_right else -line, path=path)
  m.laneLineProbs = [0., .95 if missing_right else .05, .05 if missing_right else .95, 0.]
  m.init('roadEdges', 2)
  for item, y in zip(m.roadEdges, (-3.0 if missing_right else -edge, edge if missing_right else 3.0), strict=True):
    item.x = XS
    item.y = [y] * len(XS)
  m.roadEdgeStds = [.1, .1]
  return m


class TestSingleBoundary(unittest.TestCase):
  def test_recorded_bd_missing_right_line_recovers_bounded_clearance(self):
    fixture = json.loads((Path(__file__).parent / 'fixtures/route_bd_single_boundary.json').read_text())
    m = messaging.new_message('modelV2').modelV2
    m.from_dict(fixture['model'])
    self.assertTrue(fixture['recordedCarControl']['latActive'])
    self.assertEqual(fixture['recordedFeedback']['requestedCorrection'], 0.)
    self.assertEqual(fixture['recordedFeedback']['reason'], 'unqualified_model')
    self.assertLess(m.laneLineProbs[2], .6)
    raw = raw_correction(m, fixture['speedMps'], 0., 0.)
    assert raw is not None
    self.assertGreater(raw, 0.)
    self.assertAlmostEqual(raw, fixture['expectedRaw'], places=12)
    result = settled(LaneCenteringController(), observation(m, speed_mps=fixture['speedMps']))
    self.assertLessEqual(abs(result.correction), MAX_CORRECTION)
    # At the exact earlier bookmark BOTH line probabilities are low and the
    # left-line std is .919 m. Preserve that refusal rather than invent a lane.
    refused = messaging.new_message('modelV2').modelV2
    refused.from_dict(fixture['firstBookmarkRefusal']['model'])
    self.assertIsNone(raw_correction(refused, 15.75, 0., 0.))

  def test_missing_either_line_recovers_clearance_without_centering_on_edge(self):
    for missing_right, sign in ((True, 1), (False, -1)):
      for edge in (2.5, 3.0):
        with self.subTest(missing_right=missing_right, edge=edge):
          m = single(missing_right=missing_right, edge=edge)
          raw = raw_correction(m, 20., 0., 0.)
          assert raw is not None
          self.assertAlmostEqual(raw, sign * 2. * (.2 - .08) / 400., places=8)
          result = settled(LaneCenteringController(), observation(m))
          self.assertEqual(result.reason, 'qualified')
          self.assertGreater(sign * result.correction, 0.)
          self.assertLessEqual(abs(result.correction), MAX_CORRECTION)

  def test_safe_model_path_is_retained_and_missing_line_geometry_is_unused(self):
    m = single(line=-1.5)
    self.assertEqual(raw_correction(m, 20., 0., 0.), 0.)
    m.laneLines[2].x = []
    m.laneLines[2].y = []
    self.assertEqual(raw_correction(m, 20., 0., 0.), 0.)

  def test_refuses_both_missing_and_unqualified_path_edge_or_corridor(self):
    for defect in ('both', 'path_std', 'edge_std', 'nan_edge', 'no_edge', 'crossed', 'wide', 'narrow',
                   'path_outside', 'near_crossing', 'missing_std', 'short_edge', 'bad_x', 'nan_prob'):
      with self.subTest(defect=defect):
        m = single()
        if defect == 'both':
          m.laneLineProbs = [0., .05, .05, 0.]
        elif defect == 'path_std':
          m.position.yStd = [.36] * len(XS)
        elif defect == 'edge_std':
          m.roadEdgeStds = [.1, .31]
        elif defect == 'nan_edge':
          m.roadEdges[1].y = [float('nan')] * len(XS)
        elif defect == 'no_edge':
          m.roadEdges = []
        elif defect == 'crossed':
          m.roadEdges[1].y = [-2.] * len(XS)
        elif defect == 'wide':
          m.roadEdges[1].y = [4.] * len(XS)
        elif defect == 'narrow':
          m.roadEdges[1].y = [1.] * len(XS)
        elif defect == 'path_outside':
          m.position.y = [-1.] * len(XS)
        elif defect == 'near_crossing':
          m.roadEdges[1].y = [-2. if x <= 10 else 3. for x in XS]
        elif defect == 'missing_std':
          m.position.yStd = []
        elif defect == 'short_edge':
          m.roadEdges[1].x = XS[:10]
          m.roadEdges[1].y = [3.] * 10
        elif defect == 'bad_x':
          m.roadEdges[1].x = list(reversed(XS))
        else:
          m.laneLineProbs = [0., .95, float('nan'), 0.]
        self.assertIsNone(raw_correction(m, 20., 0., 0.))

  def test_current_edge_is_rechecked_for_held_reader(self):
    m = single()
    source = observation(m.as_reader())
    controller = LaneCenteringController()
    first = controller.update(source)
    self.assertGreater(first.correction, 0.)
    m.roadEdgeStds = [.1, .31]
    refused = controller.update(source)
    self.assertEqual(refused.reason, 'unqualified_model')
    self.assertAlmostEqual(refused.correction, first.correction * math.exp(-.01 / .2))
    m.roadEdgeStds = [.1, .1]
    self.assertEqual(controller.update(source).reason, 'qualified')

  def test_single_boundary_still_obeys_override_freshness_signal_and_axis(self):
    source = observation(single())
    for updates in ({'driver_override':True}, {'model_valid':False}, {'lateral_active':False},
                    {'time_discontinuity':True}):
      controller = LaneCenteringController()
      self.assertGreater(settled(controller, source).correction, 0.)
      self.assertEqual(controller.update(replace(source, **updates)).correction, 0.)
    controller = LaneCenteringController()
    prior = settled(controller, source).correction
    faded = controller.update(replace(source, turn_signal_active=True))
    self.assertEqual(faded.reason, 'signal_release')
    self.assertLess(faded.correction, prior)


class TestSingleLineTracking(unittest.TestCase):
  def test_large_single_line_disagreement_stays_bounded_without_dropping_tracking(self):
    from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
    for missing_right, sign in ((True, 1), (False, -1)):
      with self.subTest(missing_right=missing_right):
        m = single(missing_right=missing_right, line=-.7, edge=10.)
        m.laneLineStds[1 if missing_right else 2] = .02
        controller = LaneCenteringController()
        source = observation(m, base_curvature=0., measured_curvature=0., lateral_delay_s=.1,
                             settings=LaneCenteringSettings(True, e2e_authority=.5))
        for frame in range(10):
          result = controller.update(replace(source, model_sample_id=frame + 1, elapsed_seconds=.05))
        self.assertEqual(result.reason, 'qualified')
        self.assertGreater(sign * result.correction, 0.)
        self.assertIsNotNone(controller._tracker.path)
        assert controller._tracker.spacing is not None
        self.assertAlmostEqual(controller._tracker.spacing, 1.7)
        raw = raw_correction(m, 20., 0., .5, _single_target=sign * 1.)
        assert raw is not None
        self.assertAlmostEqual(sign * raw, (SingleLineTracker.MAX_PATH_DISAGREEMENT - .04) / 20. ** 2)
        self.assertEqual(raw_correction(m, 20., 0., 1., _single_target=sign * 1.), 0.)
        m.laneLineProbs = [0., .1, .1, 0.]
        released = controller.update(replace(source, model_sample_id=11, elapsed_seconds=.05))
        self.assertEqual(released.reason, 'unqualified_model')
        self.assertLess(abs(released.correction), abs(result.correction))

  def test_two_line_guard_uses_model_position_as_nominal_path(self):
    # wat: limit_tracking now uses model.position as the nominal trajectory instead of the constant-curvature arc.
    for direction in (-1., 1.):
      m = model(left=-1.8, right=1.8, path=direction * .5)
      controller = LaneCenteringController()
      source = observation(m, base_curvature=0., measured_curvature=0., lateral_delay_s=.1)
      result = controller.update(source)
      self.assertGreater(-direction * result.correction, 0.)
      centered = model(left=-1.8, right=1.8, path=0.)
      controller.reset()
      self.assertEqual(controller.update(observation(centered, base_curvature=0., measured_curvature=0., lateral_delay_s=.1)).correction, 0.)

  def test_centered_planned_curves_do_not_build_an_opposing_nudge(self):
    # wat: a planned curve whose model.position follows lane center produces zero nudge.
    from openpilot.starpilot.lateral.lane_clearance import _center_motion
    for curvature in (-.006, -.002, .002, .006):
      x, y, _ = _center_motion(curvature, curvature, 25., .1)
      x, y = np.r_[0., x, 50.], np.r_[0., y, y[-1]]
      m = model()
      for index, shift in ((1, -1.8), (2, 1.8)):
        m.laneLines[index].x, m.laneLines[index].y = x.tolist(), (y + shift).tolist()
      m.position.x, m.position.y = x.tolist(), y.tolist()
      m.position.yStd = [.1] * len(x)
      controller = LaneCenteringController()
      source = observation(m, base_curvature=curvature, measured_curvature=curvature,
                           speed_mps=25., lateral_delay_s=.1)
      self.assertAlmostEqual(controller.update(source).correction, 0., delta=1e-8)

  def test_curve_spacing_limit_shapes_the_target_before_it_ramps(self):
    # wat: target shaping passes model.position as base_path and reduces an oversized raw target before ramping.
    from openpilot.starpilot.lateral.lane_clearance import _center_motion, limit_tracking
    from openpilot.starpilot.lateral.lane_centering import ACQUIRE_TAU, MAX_CORRECTION_JERK
    for sign in (-1., 1.):
      base, speed = sign * .004, 20.
      x, y, _ = _center_motion(base, base, speed, .1)
      x, y = np.r_[0., x, 50.], np.r_[0., y, y[-1]]
      m = model()
      for index, shift in ((1, -1.8), (2, 1.8)):
        m.laneLines[index].x, m.laneLines[index].y = x.tolist(), (y + shift).tolist()
      m.position.x, m.position.y = x.tolist(), (y - sign * np.where((x >= 19.) & (x <= 21.), .60, .09)).tolist()
      m.position.yStd = [.1] * len(x)
      source = observation(m, base_curvature=base, measured_curvature=base, speed_mps=speed, lateral_delay_s=.1)
      controller = LaneCenteringController()
      first = controller.update(source)
      self.assertGreater(sign * first.correction, 0.)
      raw = raw_correction(m, speed, 0., 0.)
      assert raw is not None
      unshaped = min(MAX_CORRECTION, max(-MAX_CORRECTION, raw * .3 * 1.5))
      path = controller._tracker.path
      assert path is not None
      base_path = (np.asarray(m.position.x, dtype=float), np.asarray(m.position.y, dtype=float))
      target = limit_tracking(path, base, unshaped, base, speed, .1, recovery_budget=.7, base_path=base_path)
      self.assertLess(abs(target), abs(unshaped) * .8)
      max_step = MAX_CORRECTION_JERK * .01 / speed / speed
      expected_step = target * (1. - math.exp(-.01 / ACQUIRE_TAU))
      self.assertLess(abs(expected_step), max_step)
      self.assertAlmostEqual(first.correction, expected_step, delta=1e-12)
      assert first.candidate_curvature is not None
      applied = controller.guard_applied(m, base, first.candidate_curvature, base, speed, .1) - base
      self.assertAlmostEqual(applied, first.correction, delta=1e-12)

  def test_guard_passes_clipped_step_and_drops_it_without_a_delay(self):
    # wat: the guard used to reject this step by its tracking projection; it now passes it unchanged.
    speed = 22.
    for sign in (-1., 1.):
      controller = LaneCenteringController()
      source = observation(model(left=-1.8, right=1.8, path=0.), base_curvature=0., speed_mps=speed,
                           measured_curvature=0., lateral_delay_s=.3)
      controller.update(source)
      controller._correction = sign * .3 / speed ** 2
      clipped_step = sign * .05 / speed ** 2
      self.assertNotEqual(controller._tracking_correction(0., clipped_step, 0., speed, .3), clipped_step)

      self.assertEqual(controller.guard_applied(source.model, 0., clipped_step, 0., speed, .3), clipped_step)
      self.assertAlmostEqual(controller._correction * speed ** 2, sign * .3)

      self.assertEqual(controller.guard_applied(source.model, 0., clipped_step, 0., speed, None), 0.)
      self.assertEqual(controller._correction, 0.)

  def test_nudge_build_and_reversal_respect_lateral_acceleration_rate(self):
    for speed in (5., 20., 35.):
      controller = LaneCenteringController()
      previous = 0.
      for tick in range(160):
        sign = 1. if tick < 80 else -1.
        dt = (.01, .02, .05)[tick % 3]
        source = observation(model(left=-1.8 + sign * 1.4, right=1.8 + sign * 1.4),
                             speed_mps=speed, elapsed_seconds=dt, model_sample_id=tick,
                             settings=LaneCenteringSettings(True, e2e_authority=0., strength=3.))
        result = controller.update(source)
        self.assertLessEqual(abs(result.correction - previous) * speed * speed / dt, 1. + 1e-12)
        previous = result.correction
      self.assertLess(previous, 0.)
      self.assertEqual(controller.update(replace(source, driver_override=True)).correction, 0.)
      self.assertEqual(controller.update(replace(source, lateral_active=False)).correction, 0.)

  def test_two_line_tracking_interpolates_shared_coordinates_and_bounds_offset(self):
    m = model(left=-1.31, right=1.31)
    m.laneLines[2].x = [float(x) + .25 for x in XS]
    controller = LaneCenteringController()
    source = observation(m, base_curvature=0., settings=LaneCenteringSettings(True, .3, 0., True),
                         measured_curvature=0., lateral_delay_s=.1)
    controller.update(source)
    path = controller._tracker.path
    assert path is not None
    self.assertEqual(path[0][0], 1.)
    np.testing.assert_allclose(path[1], 0., atol=1e-6)
    # wat: the tracking projection runs only on the update path now, so check the offset path there.
    with patch('openpilot.starpilot.lateral.lane_centering.limit_tracking', return_value=0.) as guard:
      self.assertEqual(controller._tracking_correction(0., .002, 0., 20., .1), 0.)
    np.testing.assert_allclose(guard.call_args.args[0][1], .21, atol=1e-6)

  def test_tracking_guard_has_continuous_small_corrections_near_the_objective(self):
    from openpilot.starpilot.lateral.lane_clearance import _center_motion, limit_tracking
    for sign in (1., -1.):
      previous = 0.
      for step in range(1, 51):
        target = sign * step * 1e-6
        x, y, _ = _center_motion(target, 0., 20., .1)
        path = np.r_[0., x, 50.], np.r_[0., y, y[-1]]
        allowed = limit_tracking(path, 0., sign * .0012, 0., 20., .1)
        self.assertGreater(sign * allowed, 0.)
        self.assertLess(abs(allowed - previous), 2e-6)
        bx, by, _ = _center_motion(0., 0., 20., .1)
        cx, cy, _ = _center_motion(allowed, 0., 20., .1)
        selected = bx >= 2.
        self.assertLess(np.mean((cy[selected] - np.interp(cx[selected], *path)) ** 2),
                        np.mean((by[selected] - np.interp(bx[selected], *path)) ** 2))
        previous = allowed
      self.assertEqual(limit_tracking(path, 0., -sign * .0012, 0., 20., .1), 0.)

  def test_two_distinct_frames_confirm_line_without_learning_model_drift(self):
    from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
    tracker = SingleLineTracker()
    m = single(line=-1.5, edge=10.)
    self.assertIsNone(tracker.target(m, 1, 20., .01, 0., revision=0).y)
    m.position.y = [.3] * len(XS)
    for revision in range(1, 7):
      self.assertIsNone(tracker.target(m, 1, 20., .01, 0., revision=revision).y)
    target = tracker.target(m, 2, 20., .01, 0.)
    self.assertFalse(target.blocked)
    assert target.y is not None
    self.assertAlmostEqual(target.y, .2)
    assert tracker.spacing is not None
    self.assertAlmostEqual(tracker.spacing, 1.7)

  def test_precise_tracked_line_uses_smaller_quiet_zone_without_chasing_noise(self):
    for missing_right, sign in ((True, 1), (False, -1)):
      with self.subTest(missing_right=missing_right):
        m = single(missing_right=missing_right, line=-1.64, edge=10.)
        index = 1 if missing_right else 2
        m.laneLineStds[index] = .02
        raw = raw_correction(m, 20., 0., 0., _single_target=sign * .06)
        assert raw is not None
        self.assertAlmostEqual(raw, sign * .0001, places=8)
        self.assertEqual(raw_correction(m, 20., 0., 0., _single_target=sign * .03), 0.)
        self.assertEqual(raw_correction(m, 20., 0., 1., _single_target=sign * .6), 0.)
        m.laneLineStds[index] = .1
        self.assertEqual(raw_correction(m, 20., 0., 0., _single_target=sign * .06), 0.)
    self.assertEqual(raw_correction(model(left=-1.8, right=1.8, path=.06), 20., 0., 0.), 0.)

  def test_without_width_tracks_independent_spacing_in_both_directions(self):
    from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
    for missing_right, sign in ((True, 1), (False, -1)):
      for distance in (1.45, 1.5, 1.55):
        with self.subTest(missing_right=missing_right, distance=distance):
          tracker = SingleLineTracker()
          m = single(missing_right=missing_right, line=-distance, edge=10.)
          for frame in range(8):
            target = tracker.target(m, frame, 20., .05, 0.)
          self.assertIsNone(tracker.width)
          assert tracker.pending is not None and tracker.spacing is not None and target.y is not None
          self.assertAlmostEqual(tracker.pending, distance)
          self.assertAlmostEqual(tracker.spacing, 1.7)
          self.assertFalse(target.blocked)
          self.assertAlmostEqual(target.y, sign * (1.7 - distance))
          raw = raw_correction(m, 20., 0., 0., _single_target=target.y)
          assert raw is not None
          self.assertGreater(sign * raw, 0.)

  def test_observed_narrow_width_precedes_nominal_and_edge_still_vetoes(self):
    from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
    for known_width in (False, True):
      with self.subTest(known_width=known_width):
        tracker = SingleLineTracker()
        if known_width:
          tracker.target(model(left=-1.35, right=1.35), 0, 20., .05, 0.)
        blocked = False
        for frame in range(1, 10):
          target = tracker.target(single(line=-1.35, edge=1.35), frame, 20., .05, 0.)
          blocked |= target.blocked
          if not known_width:
            self.assertIsNone(target.y)
        if known_width:
          self.assertFalse(target.blocked)
          assert tracker.spacing is not None and target.y is not None
          self.assertAlmostEqual(tracker.spacing, 1.35)
          self.assertAlmostEqual(target.y, 0.)
        else:
          self.assertTrue(blocked)
          self.assertIsNone(target.y)

  def test_spacing_preference_cannot_bypass_current_line_geometry_or_path_uncertainty(self):
    m = single(line=-1.2, edge=10.)
    m.laneLines[1].x = XS[:10]
    m.laneLines[1].y = [-1.2] * 10
    self.assertIsNone(raw_correction(m, 20., 0., 0., _single_target=.6))
    m = single(line=-1.2, edge=10.)
    m.position.yStd = [.36] * len(XS)
    self.assertIsNone(raw_correction(m, 20., 0., 0., _single_target=.6))

  def test_trusted_width_transfers_to_current_line_across_wide_road(self):
    controller = LaneCenteringController()
    for frame in range(10):
      controller.update(observation(model(left=-1.8, right=1.8), model_sample_id=1_000_000_000 + frame * 50_000_000,
                                    elapsed_seconds=.05))
    for frame in range(10, 30):
      m = single(line=-1.2, edge=10.)
      result = controller.update(observation(m.as_reader(), model_sample_id=1_000_000_000 + frame * 50_000_000,
                                             elapsed_seconds=.05))
    self.assertEqual(result.reason, 'qualified')
    self.assertGreater(result.correction, .0002)
    assert controller._tracker.spacing is not None
    self.assertAlmostEqual(controller._tracker.spacing, 1.8, places=6)

  def test_normal_offset_tracks_a_sloping_line_in_both_directions(self):
    from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
    for side in (0, 1):
      tracker = SingleLineTracker()
      for frame in range(10):
        m = model(left=-1.8, right=1.8)
        for index, intercept in ((1, -1.8), (2, 1.8)):
          m.laneLines[index].y = [intercept + .15 * x for x in XS]
        m.position.y = [.15 * x for x in XS]
        tracker.target(m, frame, 20., .05, 0.)
      m.laneLineProbs = [0., .95 if side == 0 else .05, .05 if side == 0 else .95, 0.]
      for index, intercept in ((1, -1.8), (2, 1.8)):
        m.laneLines[index].y = [intercept + .2 + .15 * x for x in XS]
      target = tracker.target(m, 11, 20., .05, 0.)
      self.assertFalse(target.blocked)
      assert target.y is not None
      self.assertAlmostEqual(target.y, 3.2, places=5)

  def test_new_line_needs_acquisition_and_jumps_discard_spacing(self):
    from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
    tracker = SingleLineTracker()
    for frame in range(8):
      target = tracker.target(single(line=-1.7, edge=10.), frame, 20., .05, 0.)
      if frame == 0:
        self.assertIsNone(target.y)
      else:
        self.assertIsNotNone(target.y)
    assert tracker.spacing is not None
    self.assertAlmostEqual(tracker.spacing, 1.7, places=6)
    jump = tracker.target(single(line=-1.1, edge=10.), 9, 20., .05, 0.)
    self.assertTrue(jump.blocked)
    self.assertIsNone(jump.y)
    self.assertIsNone(tracker.spacing)

  def test_missing_sources_and_driver_override_cannot_keep_line_history(self):
    controller = LaneCenteringController()
    for frame in range(12):
      source = observation(single(line=-1.7, edge=10.), model_sample_id=frame + 1, elapsed_seconds=.05)
      controller.update(source)
    self.assertIsNotNone(controller._tracker.spacing)
    controller.update(replace(source, driver_override=True))
    self.assertIsNone(controller._tracker.spacing)
    for frame in range(20, 32):
      controller.update(replace(source, model_sample_id=frame))
    controller.update(replace(source, turn_signal_active=True, model_sample_id=33))
    self.assertIsNone(controller._tracker.spacing)

  def test_line_loss_and_reacquisition_remain_filtered_and_bounded(self):
    controller = LaneCenteringController()
    previous = 0.
    for frame in range(100):
      m = model(left=-1.8, right=1.8) if frame < 10 or frame >= 70 else single(line=-1.2, edge=10.)
      if 45 <= frame < 50:
        m.laneLineProbs = [0., .05, .05, 0.]
      result = controller.update(observation(m, model_sample_id=frame + 1, elapsed_seconds=.05))
      self.assertLessEqual(abs(result.correction), MAX_CORRECTION)
      self.assertLessEqual(abs(result.correction - previous), 2 * MAX_CORRECTION * (1 - math.exp(-.05 / .2)) + 1e-15)
      if 45 <= frame < 50:
        self.assertEqual(result.reason, 'unqualified_model')
        self.assertLessEqual(abs(result.correction), abs(previous))
      previous = result.correction


class TestTrackingRecovery(unittest.TestCase):
  def test_planner_recovery_reduces_the_added_nudge(self):
    # wat: recovery damping evaluates whether model.position itself is closing toward lane center.
    from openpilot.starpilot.lateral.lane_clearance import _center_motion, limit_tracking
    m = model(left=-1.5, right=2.1)
    rx, ry, _ = _center_motion(.0007, .0007, 20., .1)
    rx, ry = np.r_[0., rx, 60.], np.r_[0., ry, ry[-1]]
    m.position.x, m.position.y = rx.tolist(), ry.tolist()
    m.position.yStd = [.1] * len(rx)
    source = observation(m, base_curvature=.0007, measured_curvature=.0007, lateral_delay_s=.1)
    controller = LaneCenteringController()
    result = controller.update(source)
    path = controller._tracker.path
    assert path is not None
    raw = raw_correction(source.model, 20., 0., 0.)
    assert raw is not None
    base_path = (np.asarray(m.position.x, dtype=float), np.asarray(m.position.y, dtype=float))
    full = limit_tracking(path, .0007, min(MAX_CORRECTION, raw * .3 * 1.5), .0007, 20., .1, base_path=base_path)
    self.assertGreater(result.correction, 0.)
    self.assertLess(result.correction, full * (1. - math.exp(-.01 / .4)) * .95)
    assert result.candidate_curvature is not None
    self.assertAlmostEqual(controller.guard_applied(source.model, .0007, result.candidate_curvature,
                                                   .0007, 20., .1) - .0007, result.correction, delta=1e-12)

  def test_boundary_approach_preserves_nudge_and_immediate_override(self):
    from openpilot.starpilot.lateral.lane_clearance import limit_tracking
    source = observation(model(left=-.9, right=2.7), base_curvature=.0007,
                         measured_curvature=.0007, lateral_delay_s=.1)
    controller = LaneCenteringController()
    result = controller.update(source)
    path = controller._tracker.path
    assert path is not None
    raw = raw_correction(source.model, 20., 0., 0.)
    assert raw is not None
    full = limit_tracking(path, .0007, min(MAX_CORRECTION, raw * .3 * 1.5), .0007, 20., .1)
    expected = min(full * (1. - math.exp(-.01 / .4)), .01 / 20. / 20.)
    self.assertGreater(result.correction, 0.)
    self.assertAlmostEqual(result.correction, expected, delta=1e-12)
    self.assertEqual(controller.update(replace(source, driver_override=True)).correction, 0.)
    self.assertEqual(controller.update(replace(source, lateral_active=False)).correction, 0.)


class TestVehicleClearance(unittest.TestCase):
  def test_required_unknown_body_preserves_nominal_and_clears_retained_state(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions
    for body in (None, BodyDimensions(1.88, math.nan)):
      with self.subTest(body=body):
        controller = LaneCenteringController(body=body, body_required=True)
        controller._correction = .001
        controller._tracker.path = (np.array(XS), np.full(len(XS), .3))
        source = observation(base_curvature=-.006)
        result = controller.update(source)
        self.assertEqual((result.candidate_curvature, result.correction, result.reason), (-.006, 0., 'unqualified_body'))
        self.assertIsNone(controller._tracker.path)
        self.assertIsNone(controller._geometry_cache)
        controller._correction = .001
        controller._tracker.path = (np.array(XS), np.full(len(XS), .3))
        self.assertEqual(controller.guard_applied(source.model, -.006, -.005, -.006, 20., .1), -.006)
        self.assertEqual(controller._correction, 0.)
        self.assertIsNone(controller._tracker.path)

  def test_required_known_body_retains_prediction_and_withdraws_when_lost(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions
    controller = LaneCenteringController(body=BodyDimensions(1.88, 4.855), body_required=True)
    m = single(edge=10.)
    m.roadEdges[0].y = [-10.] * len(XS)
    for frame in range(30):
      source = observation(m, model_sample_id=frame + 1, elapsed_seconds=.05,
                           measured_curvature=0., lateral_delay_s=.1)
      result = controller.update(source)
    self.assertGreater(result.correction, 0.)
    self.assertIsNotNone(controller._tracker.path)
    controller._body = None
    result = controller.update(replace(source, turn_signal_active=True))
    self.assertEqual((result.candidate_curvature, result.correction), (source.base_curvature, 0.))
    self.assertIsNone(controller._tracker.path)

  def test_final_command_guard_rejects_worsening_tracking_and_preserves_limits(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions
    controller = LaneCenteringController(body=BodyDimensions(1.88, 4.855))
    m = single(edge=3.)
    controller._correction = .001
    result = controller.guard_applied(m, .006, .007, .006, 20., .1)
    self.assertEqual(result, .006)
    self.assertEqual(controller._correction, 0.)
    controller._tracker.path = (np.array(XS), np.full(len(XS), .3))
    self.assertEqual(controller.guard_applied(m, -.006, -.007, -.006, 20., .1), -.006)

  def test_commanded_curvature_is_checked_independently_of_model_position(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions, limit_correction
    body = BodyDimensions(1.88, 4.855)
    m = single(line=-1.8, edge=3.)
    self.assertEqual(m.position.y[20], 0.)
    # Same perceived path, different actual commanded motion: adding rightward
    # steering to an already rightward command must not worsen edge intrusion.
    self.assertEqual(limit_correction(m, .006, .001, .006, 20., .1, body), 0.)
    self.assertEqual(limit_correction(m, .006, -.001, .006, 20., .1, body), -.001)

  def test_wide_clear_corridor_keeps_the_requested_contribution(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions, limit_correction
    m = single(line=-1.8, edge=10.)
    m.roadEdges[0].y = [-10.] * len(XS)
    body = BodyDimensions(1.88, 4.855)
    for correction in (-.001, .001):
      self.assertEqual(limit_correction(m, 0., correction, 0., 20., .1, body), correction)

  def test_short_or_malformed_edge_does_not_gain_extrapolated_clearance(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions, limit_correction
    for bad in ('short', 'nan', 'reversed', 'negative_std'):
      with self.subTest(bad=bad):
        m = single(edge=10.)
        if bad == 'short':
          m.roadEdges[1].x = XS[:5]
          m.roadEdges[1].y = [10.] * 5
        elif bad == 'nan':
          m.roadEdges[1].y = [math.nan] * len(XS)
        elif bad == 'reversed':
          m.roadEdges[1].x = list(reversed(XS))
        else:
          m.roadEdgeStds = [.1, -.1]
        self.assertEqual(limit_correction(m, 0., .001, 0., 20., .1, BodyDimensions(1.88, 4.855)), 0.)

  def test_body_guard_withdraws_extra_correction_without_changing_nominal_command(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions
    controller = LaneCenteringController(body=BodyDimensions(1.88, 4.855))
    m = single(edge=10.)
    m.roadEdges[0].y = [-10.] * len(XS)
    for frame in range(30):
      source = observation(m, model_sample_id=frame + 1, elapsed_seconds=.05,
                           measured_curvature=0., lateral_delay_s=.1)
      result = controller.update(source)
    self.assertGreater(result.correction, 0.)
    refused = controller.update(replace(source, measured_curvature=None))
    self.assertEqual(refused.reason, 'clearance_limited')
    self.assertEqual(refused.correction, 0.)
    self.assertEqual(refused.candidate_curvature, source.base_curvature)
    self.assertEqual(controller.update(replace(source, driver_override=True)).correction, 0.)

  def test_dimensions_are_explicit_and_invalid_values_are_rejected(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions, interface_dimensions
    self.assertIsNone(interface_dimensions(object(), object()))
    for width, length in ((True, 4.8), (1.8, math.nan), (0., 4.8), (1.8, 20.)):
      self.assertFalse(BodyDimensions(width, length).valid)
    for dimensions in ((1.88,), (1.88, 4.855, 0.), 'unknown', (1.88, math.nan)):
      interface = SimpleNamespace(get_lateral_body_dimensions=lambda cp, bounds=dimensions: bounds)
      self.assertIsNone(interface_dimensions(interface, object()))

  def test_height_envelope_rejects_close_edges_and_keeps_wide_observed_space(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions, limit_correction
    body = BodyDimensions(1.88, 4.855, 1.495)
    for side in (0, 1):
      for distance, expected in ((1.8, 0.), (10., .001)):
        m = single(edge=10.)
        m.roadEdgeStds = [1., 1.]
        m.roadEdgeStds[side] = .1
        m.roadEdges[side].y = [distance * (-1 if side == 0 else 1)] * len(XS)
        contribution = .001 * (-1 if side == 0 else 1)
        self.assertEqual(abs(limit_correction(m, 0., contribution, 0., 20., .1, body)), expected)

  def test_height_envelope_requires_absolute_margin_on_the_same_left_edge(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions, _center_motion, limit_correction
    m = single(edge=10.)
    x, y, _ = _center_motion(.006, .006, 20., .1)
    m.roadEdges[0].y = (np.interp(XS, np.r_[0., x], np.r_[0., y]) - 1.8).tolist()
    m.roadEdgeStds = [0., 1.]
    self.assertEqual(limit_correction(m, .006, -.001, .006, 20., .1, BodyDimensions(1.88, 4.855, 1.495)), 0.)

  def test_height_clearance_transitions_preserve_native_curvature_rate_and_nominal(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions
    controller = LaneCenteringController(body=BodyDimensions(1.88, 4.855, 1.495), body_required=True)
    previous = 0.
    nonzero = 0
    for frame in range(90):
      m = model(left=-1.2, right=2.4)
      m.init('roadEdges', 2)
      for edge, side in zip(m.roadEdges, (-1., 1.), strict=True):
        edge.x, edge.y = XS, [10. * side] * len(XS)
      m.roadEdgeStds = [.1, .1]
      if frame >= 20:
        m.laneLineProbs = [0., .9, .1, 0.]
      if 40 <= frame < 60:
        m.roadEdges[1].y = [1.8] * len(XS)
      source = observation(m, model_sample_id=frame + 1, base_curvature=0., measured_curvature=0., lateral_delay_s=.1)
      result = controller.update(source)
      self.assertIsNotNone(result.candidate_curvature)
      proposed, _ = clip_curvature(20., previous, result.candidate_curvature, 0.)
      nominal, _ = clip_curvature(20., previous, 0., 0.)
      applied = controller.guard_applied(m, nominal, proposed, 0., 20., .1)
      self.assertLessEqual(abs(applied - previous), 5. / 20. ** 2 * .01 + 1e-12)
      if 40 <= frame < 60:
        self.assertEqual((result.correction, applied), (0., nominal))
      elif frame >= 60:
        nonzero += applied != nominal
      previous = applied
    self.assertGreater(nonzero, 0)
    controller._body = None
    refused = controller.update(replace(source, model_sample_id=100))
    self.assertEqual((refused.reason, refused.correction, refused.candidate_curvature), ('unqualified_body', 0., 0.))
    self.assertIsNone(controller._tracker.path)

  def test_height_envelope_checks_the_edge_between_rectangle_corners(self):
    from openpilot.starpilot.lateral.lane_clearance import _interval_edge_margin
    bounds = np.array([0.]), np.array([10.]), np.array([2.])
    margin = _interval_edge_margin(bounds, np.array([0., 4., 5., 6., 10.]), np.array([10., 10., 1., 10., 10.]), 1)
    self.assertLess(margin[0], 0.)

  def test_height_envelope_contains_unknown_camera_reference_and_initial_roll(self):
    from itertools import product
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions, _center_motion, _interval_body_bounds
    body = BodyDimensions(1.88, 4.855, 1.495)
    bounds = _interval_body_bounds(.015, -.003, 20., .2, body)
    x, y, heading = _center_motion(.015, -.003, 20., .2)
    poses = np.column_stack((np.r_[0., x], np.r_[0., y], np.r_[0., heading]))
    corners = list(product((-body.length / 2, body.length / 2), (-body.width / 2, body.width / 2), (0., body.height)))
    combinations = np.asarray(list(product(corners, corners, corners)))
    point, reference, camera = combinations[:, 0], combinations[:, 1], combinations[:, 2]
    for index in range(16):
      for fraction in (.25, .5, .75):
        tx, ty, angle = poses[index] * (1 - fraction) + poses[index + 1] * fraction
        relative = point - reference
        px = tx + reference[:, 0] - camera[:, 0] + np.cos(angle) * relative[:, 0] - np.sin(angle) * relative[:, 1]
        py = ty + reference[:, 1] - camera[:, 1] + np.sin(angle) * relative[:, 0] + np.cos(angle) * relative[:, 1]
        pz = point[:, 2] - camera[:, 2]
        self.assertGreaterEqual(float(np.min(px)), bounds[0][index] - 1e-12)
        self.assertLessEqual(float(np.max(px)), bounds[1][index] + 1e-12)
        for roll in (-math.pi, -.7, 0., math.pi / 2, math.pi):
          projected = py * math.cos(roll) - pz * math.sin(roll)
          self.assertLessEqual(float(np.max(np.abs(projected))), bounds[2][index] + 1e-12)

  def test_height_envelope_refuses_short_or_invalid_observation_and_bounds(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions, limit_correction
    for bad in ('short', 'nonfinite', 'duplicate', 'negative_std', 'nan_std'):
      m = single(edge=10.)
      m.roadEdges[0].y = [-10.] * len(XS)
      if bad == 'short':
        m.roadEdges[1].x, m.roadEdges[1].y = XS[:5], [10.] * 5
      elif bad == 'nonfinite':
        m.roadEdges[1].y = [math.nan] * len(XS)
      elif bad == 'duplicate':
        m.roadEdges[1].x = [0.] * len(XS)
      else:
        m.roadEdgeStds = [.1, -.1 if bad == 'negative_std' else math.nan]
      self.assertEqual(limit_correction(m, 0., .001, 0., 20., .1, BodyDimensions(1.88, 4.855, 1.495)), 0.)
    for height in (True, 0., math.nan, math.inf, 4.):
      self.assertFalse(BodyDimensions(1.88, 4.855, height).valid)



class TestCamryHighwayCentering(unittest.TestCase):
  def test_small_centering_correction_is_damped_at_speed(self):
    source = observation(model(left=-1.67, right=1.93), base_curvature=0., measured_curvature=0.,
                         speed_mps=26., lateral_delay_s=.32)
    baseline = TestCurvePositionFeedback.run_fresh(LaneCenteringController(), source, 300, following=False)
    damped = TestCurvePositionFeedback.run_fresh(LaneCenteringController(damp_centered_highway=True), source, 300, following=False)
    self.assertGreater(baseline.correction, 0.)
    self.assertAlmostEqual(damped.correction / baseline.correction, .25, places=4)

  def test_full_correction_remains_at_lower_speed_or_with_more_displacement(self):
    for speed, left, right in ((17., -1.67, 1.93), (26., -1.40, 2.20)):
      with self.subTest(speed=speed):
        source = observation(model(left=left, right=right), base_curvature=0., measured_curvature=0.,
                             speed_mps=speed, lateral_delay_s=.32)
        baseline = TestCurvePositionFeedback.run_fresh(LaneCenteringController(), source, 300, following=False)
        damped = TestCurvePositionFeedback.run_fresh(LaneCenteringController(damp_centered_highway=True), source, 300, following=False)
        self.assertGreater(baseline.correction, 0.)
        self.assertEqual(damped, baseline)

  def test_sustained_position_feedback_stays_active(self):
    source = observation(model(left=-1.58, right=2.02), base_curvature=0., measured_curvature=0.,
                         speed_mps=26., lateral_delay_s=.32)
    baseline = LaneCenteringController()
    damped = LaneCenteringController(damp_centered_highway=True)
    for controller in (baseline, damped):
      TestCurvePositionFeedback.run_fresh(controller, source, 300, following=False)
    self.assertGreater(baseline._position_trim, 0.)
    self.assertEqual(damped._position_trim, baseline._position_trim)


class TestCenteredDamping(unittest.TestCase):
  def test_reinforcement_is_reduced_but_needed_correction_is_preserved(self):
    for speed, base, offset, damped in ((11., .001, .13, True), (16., -.0005, -.13, True),
                                        (11., -.001, .13, False), (11., .001, .4, False),
                                        (11., .005, .13, False), (25., .0002, .13, False)):
      with self.subTest(speed=speed, base=base, offset=offset):
        source = TestCurvePositionFeedback.source(-offset, base, authority=0.)
        source = replace(source, speed_mps=speed, lateral_delay_s=.25)
        with patch('openpilot.starpilot.lateral.lane_centering._damp_centering_reinforcement', side_effect=lambda correction, *_: correction):
          baseline = TestCurvePositionFeedback.run_fresh(LaneCenteringController(), source, 80, following=False)
        candidate = TestCurvePositionFeedback.run_fresh(LaneCenteringController(), source, 80, following=False)
        self.assertGreater(abs(baseline.correction), 0.)
        if damped:
          self.assertLess(abs(candidate.correction), .5 * abs(baseline.correction))
          self.assertGreater(candidate.correction * baseline.correction, 0.)
        else:
          self.assertEqual(candidate, baseline)


# wat: the final-command guard keeps the road-edge limit but no longer re-runs the tracking projection.
class TestGuardWithoutTrackingProjection(unittest.TestCase):
  @staticmethod
  def centered(speed=22.):
    controller = LaneCenteringController()
    source = observation(model(left=-1.8, right=1.8, path=0.), base_curvature=0., speed_mps=speed,
                         measured_curvature=0., lateral_delay_s=.3)
    controller.update(source)
    assert controller._tracker.path is not None
    return controller, source

  def test_guard_passes_a_correction_the_tracking_check_would_cut(self):
    for delay in (0., .3, 1.):
      for sign in (-1., 1.):
        with self.subTest(delay=delay, sign=sign):
          base, delta = sign * .001, sign * .0004
          controller, source = self.centered()
          controller._correction = delta
          self.assertNotEqual(controller._tracking_correction(base, delta, base, 22., delay), delta)
          self.assertEqual(controller.guard_applied(source.model, base, base + delta, base, 22., delay), base + delta)
          self.assertEqual(controller._correction, delta)

  def test_guard_still_refuses_inputs_the_projection_refused(self):
    # A refused delay scales the correction to zero; other refusals remove the refused step from it.
    for delay, speed, measured, kept in ((None, 22., 0., 0.), (1.5, 22., 0., 0.), (-.1, 22., 0., 0.),
                                         (.3, 4., 0., .0004), (.3, 22., math.nan, .0004)):
      with self.subTest(delay=delay, speed=speed, measured=measured):
        controller, source = self.centered()
        controller._correction = .0008
        self.assertEqual(controller.guard_applied(source.model, 0., .0004, measured, speed, delay), 0.)
        self.assertAlmostEqual(controller._correction, kept, delta=1e-15)

  def test_guard_still_applies_the_road_edge_limit_with_a_body(self):
    from openpilot.starpilot.lateral.lane_clearance import BodyDimensions, limit_correction
    body = BodyDimensions(1.88, 4.855)
    m = single(line=-1.8, edge=3.)
    for base, delta in ((.006, .001), (.006, -.001)):
      with self.subTest(base=base, delta=delta):
        controller = LaneCenteringController(body=body)
        controller._tracker.path = (np.array(XS), np.full(len(XS), .3))
        expected = base + limit_correction(m, base, delta, base, 20., .1, body)
        self.assertEqual(controller.guard_applied(m, base, base + delta, base, 20., .1), expected)
    self.assertEqual(limit_correction(m, .006, .001, .006, 20., .1, body), 0.)

  def test_update_path_still_runs_the_tracking_check(self):
    from openpilot.starpilot.lateral import lane_clearance
    source = TestCurvePositionFeedback.source()
    controller = LaneCenteringController()
    with patch('openpilot.starpilot.lateral.lane_centering.limit_tracking', wraps=lane_clearance.limit_tracking) as tracking:
      result = TestCurvePositionFeedback.run_fresh(controller, source, 50)
      self.assertTrue(tracking.called)
      self.assertIn('recovery_budget', tracking.call_args.kwargs)
      tracking.reset_mock()
      assert result.candidate_curvature is not None and source.measured_curvature is not None
      controller.guard_applied(source.model, source.base_curvature, result.candidate_curvature,
                               source.measured_curvature, source.speed_mps, source.lateral_delay_s)
      self.assertFalse(tracking.called)


class TestPlanBaseMotion(unittest.TestCase):
  def test_curved_plan_hugging_off_center_keeps_correction_arc_would_reject(self):
    from openpilot.starpilot.lateral.lane_clearance import _center_motion, limit_tracking
    # Lane curves gently at base=0.002; constant-curvature arc at 0.003 overshoots lane center so arc rejects
    # positive correction, while model.position hugs 0.25 m outside lane center all along the curve.
    x_arc, y_arc, _ = _center_motion(.002, .002, 25., .1)
    x = np.r_[0., x_arc, 50.]
    lane_y = np.r_[0., y_arc, y_arc[-1]]
    plan_y = lane_y - 0.25
    arc_allowed = limit_tracking((x, lane_y), .003, .0006, .003, 25., .1, recovery_budget=.7)
    plan_allowed = limit_tracking((x, lane_y), .003, .0006, .003, 25., .1, recovery_budget=.7,
                                  base_path=(x, plan_y))
    self.assertEqual(arc_allowed, 0.0)
    self.assertGreater(plan_allowed, 0.0004)

  def test_overshooting_plan_rejects_correction_arc_would_accept(self):
    from openpilot.starpilot.lateral.lane_clearance import limit_tracking
    x = np.linspace(0., 50., 33)
    lane_y = np.zeros_like(x)
    # Arc at base=-0.002 sits below lane center so positive correction is accepted,
    # while model.position already overshoots at +0.25 so positive correction is rejected.
    plan_y = np.full_like(x, 0.25)
    self.assertEqual(limit_tracking((x, lane_y), -.002, .0005, -.002, 20., .1, recovery_budget=.7), .0005)
    self.assertEqual(limit_tracking((x, lane_y), -.002, .0005, -.002, 20., .1, recovery_budget=.7,
                                    base_path=(x, plan_y)), 0.0)

  def test_curved_partial_projection_scales_without_zeroing(self):
    from openpilot.starpilot.lateral.lane_clearance import _center_motion, limit_tracking
    x_arc, y_arc, _ = _center_motion(.002, .002, 25., .1)
    x = np.r_[0., x_arc, 50.]
    lane_y = np.r_[0., y_arc, y_arc[-1]]
    plan_y = lane_y - 0.10
    got = limit_tracking((x, lane_y), .003, .0012, .003, 25., .1, recovery_budget=0., base_path=(x, plan_y))
    self.assertGreater(got, 0.0)
    self.assertLess(got, 0.0012)

  def test_closing_plan_still_triggers_recovery_damping(self):
    from openpilot.starpilot.lateral.lane_clearance import limit_tracking
    x = np.linspace(0., 50., 33)
    lane_y = np.full_like(x, 0.3)
    # Plan starts at 0.0 and closes to 0.25 by 35 m (near error -0.30, far error -0.05).
    closing_y = np.minimum(0.25, 0.25 * x / 35.0)
    undamped = limit_tracking((x, lane_y), 0., .0005, 0., 20., .1, recovery_budget=0.,
                              base_path=(x, closing_y))
    damped = limit_tracking((x, lane_y), 0., .0005, 0., 20., .1, recovery_budget=.7,
                            base_path=(x, closing_y))
    self.assertGreater(undamped, 0.)
    self.assertGreater(damped, undamped * 0.4)
    self.assertLess(damped, undamped * 0.7)

  def test_invalid_or_short_base_path_falls_back_to_arc(self):
    from openpilot.starpilot.lateral.lane_clearance import limit_tracking
    x = np.linspace(0., 50., 33)
    lane_y = np.full_like(x, 0.3)
    expected = limit_tracking((x, lane_y), 0., .0005, 0., 20., .1, recovery_budget=.7)
    self.assertGreater(expected, 0.)
    # Use py=0.3 (matching lane_y, which would zero the correction if mistakenly accepted) so any
    # skipped validation guard fails the equality assertion against the arc fallback.
    bad_paths = [
      None,
      123,
      "not-a-path",
      np.array([[0., 50.], [.3, .3]]),
      (np.array([]), np.array([])),
      (np.array([0.]), np.array([.3])),
      (np.array(0.), np.array([.3, .3])),
      (np.array([[0., 50.], [0., 50.]]), np.array([.3, .3])),
      (np.array([0., 50.]), np.array([[.3, .3], [.3, .3]])),
      (np.array([0., 50.]), np.array([.3, .3, .3])),
      (np.array([0., 20., 10., 50.]), np.full(4, .3)),
      (np.array([0., 20., 20., 50.]), np.full(4, .3)),
      (np.array([0., math.inf]), np.array([.3, .3])),
      (np.array([-math.inf, 50.]), np.array([.3, .3])),
      (np.array([0., 50.]), np.array([.3, math.nan])),
      (np.array([0., 50.]), np.array([.3, math.inf])),
      (np.array([False, True]), np.array([.3, .3])),
      (np.array(["0.", "50."]), np.array([.3, .3])),
      (np.array([0., 50.]), np.array([False, True])),
      (np.array([0., 50.]), np.array(["0.3", "0.3"])),
      (np.array([5., 50.]), np.array([.3, .3])),
      (np.array([0., 20.]), np.array([.3, .3])),
    ]
    for bad in bad_paths:
      with self.subTest(bad=bad):
        got = limit_tracking((x, lane_y), 0., .0005, 0., 20., .1, recovery_budget=.7, base_path=bad)
        self.assertEqual(got, expected)
    # Integer dtype arrays are accepted as valid numeric paths.
    int_allowed = limit_tracking((x, lane_y), 0., .0005, 0., 20., .1, recovery_budget=.7,
                                 base_path=(np.array([0, 50]), np.array([0, 0])))
    self.assertEqual(int_allowed, expected)

  def test_update_passes_model_position_as_base_path(self):
    from openpilot.starpilot.lateral import lane_clearance
    source = TestCurvePositionFeedback.source()
    for label, obs in (('builder', source), ('reader', replace(source, model=source.model.as_reader()))):
      with self.subTest(kind=label):
        controller = LaneCenteringController()
        with patch('openpilot.starpilot.lateral.lane_centering.limit_tracking', wraps=lane_clearance.limit_tracking) as tracking:
          # Run two ticks to exercise both cache miss and _geometry_cache hit on the reader path.
          for _ in range(2):
            controller.update(obs)
            self.assertTrue(tracking.called)
            base_path = tracking.call_args.kwargs.get('base_path')
            self.assertIsNotNone(base_path)
            self.assertEqual(len(base_path), 2)
            np.testing.assert_allclose(base_path[0], source.model.position.x)
            np.testing.assert_allclose(base_path[1], source.model.position.y)


class TestWeaveDamping(unittest.TestCase):
  @staticmethod
  def _obs(error_m: float, *, speed: float = 13.4, base: float = 0.0, accel: float | None = 0.0,
           smoothing: bool = True, dt: float = 0.01, turn_signal: bool = False,
           measured: float | None = None, delay: float | None = None, sample_id: int = 1) -> LaneCenteringInput:
    m = model(left=-1.8 + error_m, right=1.8 + error_m)
    settings = LaneCenteringSettings(enabled=True, offset_m=0.0, e2e_authority=0.0,
                                     pause_on_signal=True, strength=1.0, smoothing=smoothing)
    return LaneCenteringInput(
      model=m, model_sample_id=sample_id, model_valid=True, base_curvature=base,
      speed_mps=speed, mode=ControlMode.COMBINED, lateral_active=True,
      settings=settings, elapsed_seconds=dt, turn_signal_active=turn_signal,
      measured_curvature=measured, lateral_delay_s=delay, accel_mps2=accel,
    )

  def test_oscillating_small_error_damped_and_speed_scheduled(self):
    def peak_corr(speed: float, smoothing: bool) -> float:
      ctl = LaneCenteringController()
      peaks = []
      for i in range(600):
        err = 0.14 * math.sin(2.0 * math.pi * (i * 0.01) / 4.0)
        res = ctl.update(self._obs(err, speed=speed, smoothing=smoothing, sample_id=i + 1))
        if i >= 200:
          peaks.append(abs(res.correction))
      return max(peaks)

    raw_30 = peak_corr(13.4, False)
    smooth_30 = peak_corr(13.4, True)
    raw_70 = peak_corr(31.3, False)
    smooth_70 = peak_corr(31.3, True)
    self.assertGreater(raw_30, 0.0)
    self.assertLess(smooth_30, raw_30 * 0.25)
    self.assertGreater(raw_70, 0.0)
    self.assertGreater(smooth_70, 0.0)
    self.assertLess(smooth_70, raw_70)
    # 30 mph (tau 2.25 s) attenuates more strongly than 70 mph (tau 0.75 s).
    self.assertLess(smooth_30 / raw_30, smooth_70 / raw_70)

  def test_large_error_and_curve_bypass(self):
    for label, kwargs in (
      ('large_error_pos', {'error_m': 0.32, 'speed': 13.4, 'base': 0.0}),
      ('large_error_neg', {'error_m': -0.32, 'speed': 13.4, 'base': 0.0}),
      ('curve_left', {'error_m': 0.12, 'speed': 20.0, 'base': 1.1 / (20.0 * 20.0)}),
      ('curve_right', {'error_m': -0.12, 'speed': 20.0, 'base': -1.1 / (20.0 * 20.0)}),
    ):
      with self.subTest(case=label):
        ctl_raw = LaneCenteringController()
        ctl_smooth = LaneCenteringController()
        r_raw = ctl_raw.update(self._obs(smoothing=False, **kwargs))
        r_smooth = ctl_smooth.update(self._obs(smoothing=True, **kwargs))
        self.assertAlmostEqual(r_smooth.correction, r_raw.correction, places=12)
    # Mid-ramp checks pin the lower/upper ramp endpoints (not a hard step at the upper clamp).
    for label, kwargs in (
      ('mid_error', {'error_m': -0.225, 'speed': 13.4, 'base': 0.0, 'accel': 0.0}),
      ('mid_curve', {'error_m': 0.12, 'speed': 20.0, 'base': -0.75 / 400.0, 'accel': 0.0}),
      ('mid_accel', {'error_m': 0.12, 'speed': 13.4, 'base': 0.0, 'accel': -1.5}),
    ):
      with self.subTest(case=label):
        ctl = LaneCenteringController()
        ctl.update(self._obs(smoothing=True, **kwargs))
        self.assertAlmostEqual(ctl._smoothing_fast, 0.5, places=5)

  def test_accel_bypass_and_none_vs_nonfinite(self):
    # High longitudinal accel and braking both bypass smoothing.
    for accel in (2.5, -2.5):
      ctl_raw = LaneCenteringController()
      ctl_fast = LaneCenteringController()
      self.assertAlmostEqual(
        ctl_fast.update(self._obs(0.12, accel=accel, smoothing=True)).correction,
        ctl_raw.update(self._obs(0.12, accel=accel, smoothing=False)).correction,
        places=12,
      )
    # Non-finite accel (nan, inf) forces safe bypass.
    for bad_accel in (float('nan'), float('inf')):
      ctl_bad = LaneCenteringController()
      ctl_raw2 = LaneCenteringController()
      self.assertAlmostEqual(
        ctl_bad.update(self._obs(0.12, accel=bad_accel, smoothing=True)).correction,
        ctl_raw2.update(self._obs(0.12, accel=0.0, smoothing=False)).correction,
        places=12,
      )
    # Omitted accel (None) keeps smoothing active.
    ctl_none = LaneCenteringController()
    ctl_none.update(self._obs(0.12, accel=None, smoothing=True))
    self.assertEqual(ctl_none._smoothing_fast, 0.0)
    self.assertLess(abs(ctl_none._smoothed_error * 13.4 * 13.4), 0.01)

  def test_fast_hold_releases_without_slow_drag(self):
    ctl = LaneCenteringController()
    # Enter a curve (triggers fast=1.0), then return immediately to straight & centered.
    ctl.update(self._obs(0.12, speed=20.0, base=1.2 / 400.0, smoothing=True, sample_id=1))
    self.assertAlmostEqual(ctl._smoothing_fast, 1.0, places=9)
    for i in range(10):
      ctl.update(self._obs(0.0, speed=20.0, base=0.0, smoothing=True, sample_id=2 + i))
    # Because fast hold stays near 1.0 over 0.1 s, tau stays small and smoothed error snaps toward 0
    # (~0.019 m vs ~0.113 m without fast hold at tau ~ 1.62 s).
    self.assertAlmostEqual(ctl._smoothing_fast, 0.9, places=9)
    self.assertLess(abs(ctl._smoothed_error * 20.0 * 20.0), 0.03)
    # After 1.0 s total straight, fast hold decays all the way back to 0.0.
    for i in range(95):
      ctl.update(self._obs(0.0, speed=20.0, base=0.0, smoothing=True, sample_id=12 + i))
    self.assertEqual(ctl._smoothing_fast, 0.0)

  def test_fade_decays_smoothed_error_and_reset_clears(self):
    ctl = LaneCenteringController()
    for i in range(100):
      ctl.update(self._obs(0.12, speed=20.0, accel=2.5, smoothing=True, sample_id=i + 1))
    before = ctl._smoothed_error
    self.assertGreater(before, 0.0)
    self.assertAlmostEqual(ctl._smoothing_fast, 1.0, places=9)
    # Signal release decays smoothed error at tau = 1.0 s and fast hold at 1.0 s, floored at 0.
    ctl.update(self._obs(0.12, speed=20.0, turn_signal=True, dt=0.1, smoothing=True, sample_id=101))
    self.assertAlmostEqual(ctl._smoothed_error, before * math.exp(-0.1), places=12)
    self.assertAlmostEqual(ctl._smoothing_fast, 0.9, places=9)
    ctl.update(self._obs(0.12, speed=20.0, turn_signal=True, dt=1.5, smoothing=True, sample_id=102))
    self.assertEqual(ctl._smoothing_fast, 0.0)
    # Disengage / reset zeroes both states.
    ctl.reset()
    self.assertEqual(ctl._smoothed_error, 0.0)
    self.assertEqual(ctl._smoothing_fast, 0.0)

  def test_unattenuated_probe_does_not_double_step(self):
    ctl = LaneCenteringController()
    speed = 20.0
    dt = 0.01
    # Providing measured + delay exercises the second raw_correction(..., authority=0.) call.
    ctl.update(self._obs(0.12, speed=speed, accel=0.0, measured=0.0, delay=0.1, dt=dt, smoothing=True))
    tau = float(np.interp(speed, (8.0, 13.4, 24.6, 31.3), (1.125, 2.25, 1.125, 0.75)))
    expected_scaled = (0.12 / (speed * speed)) * (1.0 - math.exp(-dt / tau))
    self.assertAlmostEqual(ctl._smoothed_error, expected_scaled, places=12)
    # Verify unattenuated_filter feeds the smoothed value (with la^2 scaling) into _position_trim weighting:
    # run past POSITION_ACQUIRE_SECONDS with e2e_authority=0.5 and error above acquire_error (0.2 m).
    ctl_trim = LaneCenteringController()
    for i in range(400):
      base_obs = self._obs(0.22, speed=13.4, accel=0.0, measured=0.0, delay=0.1, dt=0.01,
                           smoothing=True, sample_id=i + 1)
      ctl_trim.update(replace(base_obs, settings=replace(base_obs.settings, e2e_authority=0.5)))
    self.assertGreater(ctl_trim._position_trim, 0.0)
    # Place smoothed error inside the deadband while keeping _position_trim > 0, then feed an
    # instantaneous error above the deadband (0.14 m): unattenuated_filter must keep the probe
    # smoothed (unattenuated == 0 -> weight == 1) so _position_trim is preserved instead of reset.
    ctl_trim._smoothed_error = 0.02 / (13.4 * 13.4)
    trim_before = ctl_trim._position_trim
    probe_obs = self._obs(0.14, speed=13.4, accel=0.0, measured=ctl_trim._correction, delay=0.1, dt=0.01,
                          smoothing=True, sample_id=401)
    ctl_trim.update(replace(probe_obs, settings=replace(probe_obs.settings, e2e_authority=0.5)))
    self.assertLess(ctl_trim._smoothed_error * (13.4 * 13.4), 0.04)
    self.assertGreater(ctl_trim._position_trim, trim_before * 0.5)

  def test_single_line_clips_before_smoothing(self):
    ctl = LaneCenteringController()
    # Seed two-line tracker with a normal 3.6 m lane, then drop the right line with a huge jump.
    ctl.update(self._obs(0.0, speed=20.0, accel=0.0, smoothing=True, sample_id=1))
    m = single(missing_right=True, line=-0.5, edge=10.)
    m.laneLineStds[1] = 0.02
    settings = LaneCenteringSettings(enabled=True, offset_m=0.0, e2e_authority=0.0,
                                     pause_on_signal=True, strength=1.0, smoothing=True)
    obs = LaneCenteringInput(
      model=m, model_sample_id=2, model_valid=True, base_curvature=0.0, speed_mps=20.0,
      mode=ControlMode.COMBINED, lateral_active=True, settings=settings, elapsed_seconds=0.01,
      accel_mps2=2.5,
    )
    res = ctl.update(obs)
    self.assertEqual(res.reason, 'qualified')
    # Single-line clip runs before smoothing so smoothed error is positive and bounded by MAX_PATH_DISAGREEMENT / la^2.
    max_scaled = ctl._tracker.MAX_PATH_DISAGREEMENT / (20.0 * 20.0)
    self.assertGreater(ctl._smoothed_error, 0.0)
    self.assertLessEqual(abs(ctl._smoothed_error), max_scaled + 1e-12)

  def test_smoothing_false_clears_state_and_rejects_non_bool(self):
    ctl = LaneCenteringController()
    ctl.update(self._obs(0.12, accel=2.5, smoothing=True, sample_id=1))
    self.assertNotEqual(ctl._smoothed_error, 0.0)
    ctl.update(self._obs(0.12, accel=0.0, smoothing=False, sample_id=2))
    self.assertEqual(ctl._smoothed_error, 0.0)
    self.assertEqual(ctl._smoothing_fast, 0.0)
    # Clearing runs before signal_release so turning smoothing off during a blinker zeroes immediately.
    ctl.update(self._obs(0.12, accel=2.5, smoothing=True, sample_id=3))
    self.assertNotEqual(ctl._smoothed_error, 0.0)
    self.assertGreater(ctl._smoothing_fast, 0.0)
    res_sig = ctl.update(self._obs(0.12, accel=0.0, turn_signal=True, smoothing=False, sample_id=4))
    self.assertEqual(res_sig.reason, "signal_release")
    self.assertEqual(ctl._smoothed_error, 0.0)
    self.assertEqual(ctl._smoothing_fast, 0.0)
    bad_settings = LaneCenteringSettings(enabled=True, smoothing=1)  # type: ignore[arg-type]
    bad = replace(self._obs(0.12, smoothing=True), settings=bad_settings)
    self.assertEqual(ctl.update(bad).reason, "invalid_input")


class TestHandoffSoftening(unittest.TestCase):
  @staticmethod
  def _obs(error_m: float, *, speed: float = 20.0, base: float = 0.0, accel: float | None = 0.0,
           smoothing: bool = True, dt: float = 0.01, turn_signal: bool = False,
           driver_override: bool = False, lane_change: bool = False, lateral_active: bool = True,
           prob: float = 0.9, strength: float = 1.0,
           measured: float | None = None, delay: float | None = None, sample_id: int = 1) -> LaneCenteringInput:
    m = model(left=-1.8 + error_m, right=1.8 + error_m, prob=prob)
    if lane_change:
      m.meta.laneChangeState = log.LaneChangeState.laneChangeStarting
    settings = LaneCenteringSettings(enabled=True, offset_m=0.0, e2e_authority=0.0,
                                     pause_on_signal=True, strength=strength, smoothing=smoothing)
    return LaneCenteringInput(
      model=m, model_sample_id=sample_id, model_valid=True, base_curvature=base,
      speed_mps=speed, mode=ControlMode.COMBINED, lateral_active=lateral_active,
      settings=settings, elapsed_seconds=dt, turn_signal_active=turn_signal,
      driver_override=driver_override, measured_curvature=measured, lateral_delay_s=delay,
      accel_mps2=accel,
    )

  def test_smoothing_false_preserves_upstream_lane_change_and_acquire(self):
    ctl = LaneCenteringController()
    for i in range(100):
      ctl.update(self._obs(0.32, smoothing=False, sample_id=i + 1))
    self.assertGreater(ctl._correction, 0.0)
    res_lc = ctl.update(self._obs(0.32, smoothing=False, lane_change=True, sample_id=101))
    self.assertEqual(res_lc.reason, "lane_change")
    self.assertEqual(res_lc.correction, 0.0)
    # Re-acquire with smoothing=False must match a fresh un-ramped controller tick-for-tick.
    ref = LaneCenteringController()
    r_after = ctl.update(self._obs(0.32, smoothing=False, sample_id=102))
    r_ref = ref.update(self._obs(0.32, smoothing=False, sample_id=1))
    self.assertAlmostEqual(r_after.correction, r_ref.correction, places=12)

  def test_lane_change_fades_arms_and_hands_off_to_qualified(self):
    ctl = LaneCenteringController()
    base = 0.0004
    for i in range(200):
      ctl.update(self._obs(0.32, base=base, smoothing=True, measured=0.0, delay=0.1, sample_id=i + 1))
    before = ctl._correction
    self.assertGreater(before, 0.0)
    self.assertIsNotNone(ctl._tracker.path)
    # Seed non-zero ages to verify lane_change resets both _reacquire_age and _unqualified_age.
    ctl._position_trim = 0.05
    ctl._position_age = 0.8
    ctl._reacquire_age = 0.4
    ctl._unqualified_age = 0.6
    dt = 0.01
    res1 = ctl.update(self._obs(0.32, base=base, smoothing=True, lane_change=True, dt=dt, sample_id=201))
    self.assertEqual(res1.reason, "lane_change")
    self.assertAlmostEqual(res1.correction, before * math.exp(-dt / RELEASE_TAU), places=12)
    self.assertEqual(ctl._position_trim, 0.0)
    self.assertEqual(ctl._position_age, 0.0)
    self.assertIsNone(ctl._tracker.path)
    self.assertEqual(len(ctl._command_history), 1)
    self.assertTrue(ctl._reacquire_armed)
    self.assertEqual(ctl._reacquire_age, 0.0)
    self.assertEqual(ctl._unqualified_age, 0.0)
    res2 = ctl.update(self._obs(0.32, base=base, smoothing=True, lane_change=True, dt=dt, sample_id=202))
    self.assertLess(res2.correction, res1.correction)
    self.assertAlmostEqual(res2.correction, res1.correction * math.exp(-dt / RELEASE_TAU), places=12)
    # Full lane_change -> qualified handoff from non-zero residual correction ramps the step.
    residual = res2.correction
    res_q = ctl.update(self._obs(0.32, base=base, smoothing=True, dt=dt, sample_id=203))
    self.assertEqual(res_q.reason, "qualified")
    self.assertEqual(res_q.candidate_curvature, base + res_q.correction)
    # Target for error_m=0.32, speed=20.0, strength=1.0 is (0.32 - 0.08) * 2 / 400 * 0.30 = 0.00036.
    target = raw_correction(self._obs(0.32).model, 20.0, 0.0, 0.0) * 0.30
    expected_step = (target - residual) * (1.0 - math.exp(-dt / ACQUIRE_TAU)) * (dt / 1.5)
    self.assertAlmostEqual(res_q.correction, residual + expected_step, places=12)
    # Opposite-sign re-entry after lane_change fade also ramps cleanly without sign overshoot.
    res_lc3 = ctl.update(self._obs(0.32, base=base, smoothing=True, lane_change=True, dt=dt, sample_id=204))
    res_opp = ctl.update(self._obs(-0.32, base=base, smoothing=True, dt=dt, sample_id=205))
    self.assertEqual(res_opp.reason, "qualified")
    expected_opp = (-target - res_lc3.correction) * (1.0 - math.exp(-dt / ACQUIRE_TAU)) * (dt / 1.5)
    self.assertAlmostEqual(res_opp.correction, res_lc3.correction + expected_opp, places=12)
    self.assertEqual(res_opp.candidate_curvature, base + res_opp.correction)

  def test_signal_release_fades_arms_and_ramps_reacquire(self):
    ctl = LaneCenteringController()
    for i in range(100):
      ctl.update(self._obs(0.32, smoothing=True, sample_id=i + 1))
    before = ctl._correction
    self.assertGreater(before, 0.0)
    ctl._reacquire_age = 0.45
    ctl._unqualified_age = 0.7
    dt = 0.01
    res_sig = ctl.update(self._obs(0.32, smoothing=True, turn_signal=True, dt=dt, sample_id=101))
    self.assertEqual(res_sig.reason, "signal_release")
    self.assertAlmostEqual(res_sig.correction, before * math.exp(-dt / RELEASE_TAU), places=12)
    self.assertTrue(ctl._reacquire_armed)
    self.assertEqual(ctl._reacquire_age, 0.0)
    self.assertEqual(ctl._unqualified_age, 0.0)
    # After signal release fades to zero, qualified re-entry ramps on tick 1.
    for i in range(400):
      ctl.update(self._obs(0.32, smoothing=True, turn_signal=True, dt=dt, sample_id=102 + i))
    self.assertEqual(ctl._correction, 0.0)
    ref = LaneCenteringController()
    r_after = ctl.update(self._obs(0.32, smoothing=True, dt=dt, sample_id=600))
    r_ref = ref.update(self._obs(0.32, smoothing=True, dt=dt, sample_id=1))
    self.assertEqual(r_after.reason, "qualified")
    self.assertAlmostEqual(r_after.correction, r_ref.correction * (dt / 1.5), places=12)

  def test_driver_override_and_inactive_reset_immediately_and_arm_reacquire(self):
    for label, reset_kw, expected_reason in (
      ("driver_override", {"driver_override": True}, "driver_override"),
      ("inactive", {"lateral_active": False}, "inactive"),
    ):
      with self.subTest(case=label):
        ctl = LaneCenteringController()
        for i in range(100):
          ctl.update(self._obs(0.32, smoothing=True, sample_id=i + 1))
        self.assertGreater(ctl._correction, 0.0)
        # Seed non-zero ages to verify reset() clears both.
        ctl._reacquire_age = 0.5
        ctl._unqualified_age = 0.8
        res_rst = ctl.update(self._obs(0.32, smoothing=True, sample_id=101, **reset_kw))
        self.assertEqual(res_rst.reason, expected_reason)
        self.assertEqual(res_rst.correction, 0.0)
        self.assertTrue(ctl._reacquire_armed)
        self.assertEqual(ctl._reacquire_age, 0.0)
        self.assertEqual(ctl._unqualified_age, 0.0)
        # Tick 1 after reset scales step by exact ramp = dt / 1.5.
        ref = LaneCenteringController()
        r_after = ctl.update(self._obs(0.32, smoothing=True, dt=0.01, sample_id=102))
        r_ref = ref.update(self._obs(0.32, smoothing=True, dt=0.01, sample_id=1))
        self.assertEqual(r_after.reason, "qualified")
        self.assertAlmostEqual(r_after.correction, r_ref.correction * (0.01 / 1.5), places=12)

  def test_brief_vs_sustained_unqualified_model_arming(self):
    ctl = LaneCenteringController()
    for i in range(50):
      ctl.update(self._obs(0.32, smoothing=True, sample_id=i + 1))
    self.assertFalse(ctl._reacquire_armed)
    # 1.49 s (< 1.5 s) does NOT arm the re-acquire ramp; qualified tick matches un-ramped step.
    for i in range(149):
      res = ctl.update(self._obs(0.32, smoothing=True, prob=0.1, dt=0.01, sample_id=100 + i))
      self.assertEqual(res.reason, "unqualified_model")
    self.assertFalse(ctl._reacquire_armed)
    self.assertAlmostEqual(ctl._unqualified_age, 1.49, places=9)
    prev_corr = ctl._correction
    target = raw_correction(self._obs(0.32).model, 20.0, 0.0, 0.0) * 0.30
    res_back = ctl.update(self._obs(0.32, smoothing=True, dt=0.01, sample_id=250))
    self.assertEqual(res_back.reason, "qualified")
    self.assertEqual(ctl._unqualified_age, 0.0)
    self.assertFalse(ctl._reacquire_armed)
    expected_unramped = prev_corr + (target - prev_corr) * (1.0 - math.exp(-0.01 / ACQUIRE_TAU))
    self.assertAlmostEqual(res_back.correction, expected_unramped, places=12)
    # Exact binary-sum 1.50 s (6 * 0.25 s) pins >= boundary and DOES arm the re-acquire ramp.
    for i in range(6):
      ctl.update(self._obs(0.32, smoothing=True, prob=0.1, dt=0.25, sample_id=300 + i))
    self.assertTrue(ctl._reacquire_armed)
    self.assertEqual(ctl._reacquire_age, 0.0)
    prev_armed = ctl._correction
    res_ramped = ctl.update(self._obs(0.32, smoothing=True, dt=0.01, sample_id=310))
    expected_ramped = prev_armed + (target - prev_armed) * (1.0 - math.exp(-0.01 / ACQUIRE_TAU)) * (0.01 / 1.5)
    self.assertAlmostEqual(res_ramped.correction, expected_ramped, places=12)
    # Advance mid-ramp to 0.30 s, then inject a brief 0.20 s blip: ramp age persists and _unqualified_age tracks blip.
    for i in range(29):
      ctl.update(self._obs(0.32, smoothing=True, dt=0.01, sample_id=400 + i))
    self.assertAlmostEqual(ctl._reacquire_age, 0.30, places=9)
    for i in range(20):
      ctl.update(self._obs(0.32, smoothing=True, prob=0.1, dt=0.01, sample_id=500 + i))
    self.assertTrue(ctl._reacquire_armed)
    self.assertAlmostEqual(ctl._reacquire_age, 0.30, places=9)
    self.assertAlmostEqual(ctl._unqualified_age, 0.20, places=9)
    # Extending the dropout past 1.50 s resets non-zero _reacquire_age back to 0.0.
    for i in range(130):
      ctl.update(self._obs(0.32, smoothing=True, prob=0.1, dt=0.01, sample_id=600 + i))
    self.assertTrue(ctl._reacquire_armed)
    self.assertEqual(ctl._reacquire_age, 0.0)

  def test_smoothing_toggle_clears_reacquire_state(self):
    ctl = LaneCenteringController()
    ctl.update(self._obs(0.32, smoothing=True, driver_override=True, sample_id=1))
    # Advance mid-ramp and accumulate _unqualified_age so all 3 fields are non-zero before toggle.
    for i in range(20):
      ctl.update(self._obs(0.32, smoothing=True, dt=0.01, sample_id=2 + i))
    ctl.update(self._obs(0.32, smoothing=True, prob=0.1, dt=0.5, sample_id=30))
    self.assertTrue(ctl._reacquire_armed)
    self.assertAlmostEqual(ctl._reacquire_age, 0.20, places=9)
    self.assertAlmostEqual(ctl._unqualified_age, 0.50, places=9)
    # Direct True -> False into signal_release clears all 3 fields immediately and does not re-arm.
    res_sig = ctl.update(self._obs(0.32, smoothing=False, turn_signal=True, sample_id=31))
    self.assertEqual(res_sig.reason, "signal_release")
    self.assertFalse(ctl._reacquire_armed)
    self.assertEqual(ctl._reacquire_age, 0.0)
    self.assertEqual(ctl._unqualified_age, 0.0)
    # Sustained unqualified_model with smoothing=False must not arm re-acquire state.
    for i in range(160):
      ctl.update(self._obs(0.32, smoothing=False, prob=0.1, dt=0.01, sample_id=100 + i))
    self.assertFalse(ctl._reacquire_armed)
    self.assertEqual(ctl._unqualified_age, 0.0)
    # Direct True -> False into qualified clears non-zero ramp state and matches un-ramped acquire.
    ctl.update(self._obs(0.32, smoothing=True, driver_override=True, sample_id=300))
    ctl.update(self._obs(0.32, smoothing=True, dt=0.25, sample_id=301))
    self.assertTrue(ctl._reacquire_armed)
    self.assertAlmostEqual(ctl._reacquire_age, 0.25, places=9)
    ctl._correction = 0.0
    ref = LaneCenteringController()
    r_off = ctl.update(self._obs(0.32, smoothing=False, dt=0.01, sample_id=302))
    r_ref = ref.update(self._obs(0.32, smoothing=False, dt=0.01, sample_id=1))
    self.assertFalse(ctl._reacquire_armed)
    self.assertEqual(ctl._reacquire_age, 0.0)
    self.assertEqual(ctl._unqualified_age, 0.0)
    self.assertAlmostEqual(r_off.correction, r_ref.correction, places=12)

  def test_reacquire_ramp_shape_completion_and_command_history(self):
    ctl = LaneCenteringController()
    ref = LaneCenteringController()
    base = 0.0005
    dt = 0.01
    target = raw_correction(self._obs(0.32).model, 20.0, 0.0, 0.0) * 0.30
    ctl.update(self._obs(0.32, base=base, smoothing=True, driver_override=True, sample_id=1))
    self.assertTrue(ctl._reacquire_armed)
    prev_corr = 0.0
    for i in range(149):
      res = ctl.update(self._obs(0.32, base=base, smoothing=True, dt=dt, sample_id=2 + i))
      self.assertTrue(ctl._reacquire_armed)
      self.assertEqual(ctl._command_history[-1], (ctl._position_clock, base + res.correction, base))
      if i in (0, 74):
        ramp = ((i + 1) * dt) / 1.5
        expected_step = (target - prev_corr) * (1.0 - math.exp(-dt / ACQUIRE_TAU)) * ramp
        self.assertAlmostEqual(res.correction - prev_corr, expected_step, places=12)
      prev_corr = res.correction
    # Tick 150 reaches 1.50 s, disarms cleanly, and takes the full un-ramped acquire step.
    res_end = ctl.update(self._obs(0.32, base=base, smoothing=True, dt=dt, sample_id=151))
    self.assertFalse(ctl._reacquire_armed)
    self.assertEqual(ctl._reacquire_age, 0.0)
    self.assertEqual(ctl._command_history[-1], (ctl._position_clock, base + res_end.correction, base))
    expected_unramped_end = (target - prev_corr) * (1.0 - math.exp(-dt / ACQUIRE_TAU))
    self.assertAlmostEqual(res_end.correction - prev_corr, expected_unramped_end, places=12)
    # Exact binary-sum 1.50 s (6 * 0.25 s) pins >= disarm boundary.
    ctl_bin = LaneCenteringController()
    ctl_bin.update(self._obs(0.32, base=base, smoothing=True, driver_override=True, sample_id=1))
    for i in range(5):
      ctl_bin.update(self._obs(0.32, base=base, smoothing=True, dt=0.25, sample_id=2 + i))
      self.assertTrue(ctl_bin._reacquire_armed)
    ctl_bin.update(self._obs(0.32, base=base, smoothing=True, dt=0.25, sample_id=7))
    self.assertFalse(ctl_bin._reacquire_armed)
    self.assertEqual(ctl_bin._reacquire_age, 0.0)
    # After steady-state settling, converged correction matches an un-ramped reference exactly.
    for i in range(700):
      res_ctl = ctl.update(self._obs(0.32, base=base, smoothing=True, dt=dt, sample_id=200 + i))
      res_ref = ref.update(self._obs(0.32, base=base, smoothing=True, dt=dt, sample_id=200 + i))
    self.assertAlmostEqual(res_ctl.correction, res_ref.correction, places=9)
    # Large dt > ramp duration disarms cleanly on tick 1 and matches un-ramped tick-1 with dt=2.0.
    ctl.update(self._obs(0.32, base=base, smoothing=True, driver_override=True, sample_id=950))
    ref_big = LaneCenteringController()
    res_big_dt = ctl.update(self._obs(0.32, base=base, smoothing=True, dt=2.0, sample_id=951))
    res_big_ref = ref_big.update(self._obs(0.32, base=base, smoothing=True, dt=2.0, sample_id=1))
    self.assertFalse(ctl._reacquire_armed)
    self.assertEqual(ctl._reacquire_age, 0.0)
    self.assertAlmostEqual(res_big_dt.correction, res_big_ref.correction, places=12)

  def test_reacquire_jerk_cap_scaling_at_high_speed(self):
    ctl = LaneCenteringController()
    speed = 35.0
    dt = 0.01
    max_step_base = MAX_CORRECTION_JERK * dt / speed / speed
    ctl.update(self._obs(1.5, speed=speed, strength=3.0, smoothing=True, driver_override=True, sample_id=1))
    prev = 0.0
    for tick in range(1, 150):
      res = ctl.update(self._obs(1.5, speed=speed, strength=3.0, smoothing=True, dt=dt, sample_id=1 + tick))
      delta = res.correction - prev
      if tick in (30, 75, 149):
        ramp = (tick * dt) / 1.5
        expected_cap = max_step_base * (0.35 + 0.65 * ramp)
        self.assertAlmostEqual(delta, expected_cap, places=12)
      prev = res.correction
