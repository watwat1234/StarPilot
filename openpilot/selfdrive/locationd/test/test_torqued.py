import itertools

import numpy as np
from openpilot.cereal import log
from openpilot.selfdrive.locationd.helpers import NPQueue, Pose, PoseCalibrator
from opendbc.car.structs import car
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.locationd.torqued import TorqueEstimator


class TestTorqued(OpenpilotTestCase):
  def test_queue_exposes_only_latest_complete_points(self):
    queue = NPQueue(maxlen=3, rowsize=2)
    assert queue.arr.shape == (0, 2)
    points = [[float(i), -i / 3] for i in range(8)]
    for i, point in enumerate(points):
      queue.append(point)
      np.testing.assert_array_equal(queue.arr, points[:i + 1][-3:])

  def test_calibrated_measurements_match_full_pose(self):
    calibrator = PoseCalibrator()
    msg = log.DeviceMotion.new_message()
    msg.orientationNED = {'x': -.15, 'y': .06, 'z': .7}
    msg.accelerationDevice = {'x': -.8, 'y': 1.5, 'z': .2, 'xStd': .1, 'yStd': .03, 'zStd': .2}
    msg.angularVelocityDevice = {'x': .1, 'y': -.3, 'z': .02, 'xStd': .001, 'yStd': .002, 'zStd': .004}
    for rpy in ([0., 0., 0.], [.1, -.15, .03]):
      calibrator.feed_extrinsics_calibration(log.ExtrinsicsCalibration.new_message(rpyCalib=rpy))
      expected = calibrator.build_calibrated_pose(Pose.from_device_motion(msg))
      for actual in (calibrator.calibrated_attitude(msg), calibrator.calibrated_dynamics(msg)):
        for name, measurement in actual._asdict().items():
          np.testing.assert_array_equal(measurement.xyz, getattr(expected, name).xyz)
          np.testing.assert_array_equal(measurement.xyz_std, getattr(expected, name).xyz_std)

  def test_cal_percent(self):
    est = TorqueEstimator(car.CarParams())
    msg = est.get_msg()
    assert msg.lateralTorqueParameters.calPerc == 0

    for (low, high), min_pts in zip(est.filtered_points.buckets.keys(),
                                    est.filtered_points.buckets_min_points.values(), strict=True):
      for _ in range(int(min_pts)):
        est.filtered_points.add_point((low + high) / 2.0, 0.0)

    # enough bucket points, but not enough total points
    msg = est.get_msg()
    assert msg.lateralTorqueParameters.calPerc == (len(est.filtered_points) / est.min_points_total * 100 + 100) / 2

    # add enough points to bucket with most capacity
    key = list(est.filtered_points.buckets)[0]
    for _ in range(est.min_points_total - len(est.filtered_points)):
      est.filtered_points.add_point((key[0] + key[1]) / 2.0, 0.0)

    msg = est.get_msg()
    assert msg.lateralTorqueParameters.calPerc == 100


def _add(est, key, count):
  for _ in range(count):
    est.filtered_points.add_point((key[0] + key[1]) / 2.0, 0.0)


def _top_up(est, keys):
  # NPQueue caps each bucket at POINTS_PER_BUCKET, so spread the remainder over several buckets
  cycle = itertools.cycle(keys)
  for _ in range(max(int(est.min_points_total - len(est.filtered_points)), 0)):
    _add(est, next(cycle), 1)


class TestTorquedExcusedBuckets(OpenpilotTestCase):
  def test_no_crash_when_all_empty(self):
    # is_calculable()'s ">= 3 points" floor keeps estimate_params()'s SVD off an empty point set
    est = TorqueEstimator(car.CarParams(), allow_empty_buckets=True)
    msg = est.get_msg()
    assert msg.lateralTorqueParameters.calPerc == 0

  def test_valid_percent_and_validity(self):
    est = TorqueEstimator(car.CarParams(), allow_empty_buckets=True)
    keys = list(est.filtered_points.buckets.keys())
    min_pts = est.filtered_points.buckets_min_points
    excused_bounds = (keys[0], keys[-1])
    excused_key = keys[0]  # Hard Left, empty throughout
    partial_key = keys[1]  # a middle bucket must still clear its own minimum
    full_keys = [k for k in keys if k not in (excused_key, partial_key)]

    for key in full_keys:
      _add(est, key, int(min_pts[key]))
    half_partial = int(min_pts[partial_key]) // 2
    _add(est, partial_key, half_partial)

    # Calculable, but the middle bucket and the total are still short
    assert est.filtered_points.is_calculable()
    assert not est.filtered_points.is_valid()
    total_points_perc = min(len(est.filtered_points) / est.min_points_total * 100, 100)
    bucket_percs = [len(v) / min_pts[k] * 100 for k, v in est.filtered_points.buckets.items() if k not in excused_bounds]
    msg = est.get_msg()
    assert msg.lateralTorqueParameters.calPerc == int((total_points_perc + min(min(bucket_percs), 100)) / 2)
    assert msg.lateralTorqueParameters.valid is False

    _add(est, partial_key, int(min_pts[partial_key]) - half_partial)
    _top_up(est, full_keys)
    assert len(est.filtered_points.buckets[excused_key]) == 0
    msg = est.get_msg()
    assert msg.lateralTorqueParameters.calPerc == 100
    assert msg.lateralTorqueParameters.valid is True

  def test_partial_fill_stays_excused(self):
    # An outer bucket that goes from empty to a few points below its minimum must not become a blocker
    est = TorqueEstimator(car.CarParams(), allow_empty_buckets=True)
    keys = list(est.filtered_points.buckets.keys())
    min_pts = est.filtered_points.buckets_min_points
    excused_key = keys[-1]  # Hard Right
    other_keys = keys[:-1]
    for key in other_keys:
      _add(est, key, int(min_pts[key]))
    _top_up(est, other_keys)
    assert est.filtered_points.is_valid()
    empty_msg = est.get_msg()
    assert empty_msg.lateralTorqueParameters.valid is True

    _add(est, excused_key, max(1, int(min_pts[excused_key]) // 10))
    assert 0 < len(est.filtered_points.buckets[excused_key]) < min_pts[excused_key]
    assert est.filtered_points.is_valid()
    partial_msg = est.get_msg()
    assert partial_msg.lateralTorqueParameters.valid is True
    assert partial_msg.lateralTorqueParameters.calPerc >= empty_msg.lateralTorqueParameters.calPerc

  def test_middle_buckets_are_never_excused(self):
    est = TorqueEstimator(car.CarParams(), allow_empty_buckets=True)
    keys = list(est.filtered_points.buckets.keys())
    min_pts = est.filtered_points.buckets_min_points
    for key in keys[:3] + keys[4:]:
      _add(est, key, int(min_pts[key]))
    _top_up(est, keys[1:3] + keys[4:-1])
    assert len(est.filtered_points.buckets[keys[3]]) == 0
    assert not est.filtered_points.is_calculable()
    assert not est.filtered_points.is_valid()

  def test_default_path_unchanged(self):
    est = TorqueEstimator(car.CarParams())
    assert est.filtered_points.allow_empty_buckets is False
    assert not est.filtered_points.is_calculable()
    # several points in one bucket still leave the others empty, so nothing is calculable
    _add(est, list(est.filtered_points.buckets.keys())[1], 3)
    assert not est.filtered_points.is_calculable()
