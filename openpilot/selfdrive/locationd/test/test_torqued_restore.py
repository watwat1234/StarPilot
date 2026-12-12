from unittest import mock

import numpy as np
import pytest

import openpilot.cereal.messaging as messaging
from opendbc.car.structs import car
from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.locationd import torqued
from openpilot.selfdrive.locationd.torqued import TorqueEstimator, MIN_FILTER_DECAY, MIN_POINTS_TOTAL_QLOG, STEER_BUCKET_BOUNDS, VERSION
from openpilot.starpilot.schema_cache import put_cache

OFFLINE_FACTOR = 4.5
OFFLINE_FRICTION = 0.09
OFFLINE = {'latAccelFactor': OFFLINE_FACTOR, 'latAccelOffset': 0.0, 'frictionCoefficient': OFFLINE_FRICTION}
LEARNED = {'latAccelFactor': 5.3, 'latAccelOffset': -0.05, 'frictionCoefficient': 0.08}


def make_cp(lat_accel_factor=OFFLINE_FACTOR, fingerprint="HYUNDAI_IONIQ_6"):
  CP = car.CarParams.new_message()
  CP.carFingerprint = fingerprint
  CP.brand = "hyundai"
  CP.lateralTuning.init('torque')
  CP.lateralTuning.torque.latAccelFactor = lat_accel_factor
  CP.lateralTuning.torque.friction = OFFLINE_FRICTION
  return CP


def make_estimator(CP, decimated):
  return TorqueEstimator(CP, decimated=decimated, allow_learning=True)


def filtered(est):
  return {k: est.filtered_params[k].x for k in LEARNED}


def bucket_points(counts):
  return [[low + (high - low) * (i + 0.5) / n, 0.0] for (low, high), n in zip(STEER_BUCKET_BOUNDS, counts, strict=True)
          for i in range(n)]


def write_prev_route(CP):
  put_cache(Params(), "CarParamsPrevRoute", CP, block=True)


def write_cache(CP, valid, decay, values=LEARNED, n_points=40, points=None):
  msg = messaging.new_message('lateralTorqueParameters')
  ltp = msg.lateralTorqueParameters
  ltp.version = VERSION
  ltp.valid = valid
  ltp.decay = decay
  ltp.latAccelFactorFiltered = values['latAccelFactor']
  ltp.latAccelOffsetFiltered = values['latAccelOffset']
  ltp.frictionCoefficientFiltered = values['frictionCoefficient']
  ltp.points = [[0.15, 0.75]] * n_points if points is None else points
  write_prev_route(CP)
  put_cache(Params(), "LiveTorqueParameters", msg, block=True)


def save_cache(est):
  put_cache(Params(), "LiveTorqueParameters", est.get_msg(with_points=True), block=True)


def fill_buckets(est, per_bucket, slope=5.3):
  # lat accel = slope * torque with a +-0.1 hysteresis band, so the fit is finite
  for low, high in STEER_BUCKET_BOUNDS:
    for i, x in enumerate(np.linspace(low, high, per_bucket, endpoint=False)):
      est.filtered_points.add_point(x, slope * x + (0.1 if i % 2 else -0.1))


def assert_values(est, expected):
  for k, v in expected.items():
    assert abs(est.filtered_params[k].x - v) < 1e-4, (k, est.filtered_params[k].x, v)


class StopLoop(Exception):
  pass


class FakeSubMaster:
  def __init__(self, *args, **kwargs):
    pass

  def update(self):
    raise StopLoop


# Normal-mode minimums are [100, 300, 500, 500, 500, 500, 300, 100]; decimated ones are a tenth.
SHORT_NORMAL = [100, 40, 1500, 1500, 1500, 1500, 300, 100]  # left 0.2-0.3 short
FULL_NORMAL = [100, 300, 1500, 1500, 1500, 1500, 300, 100]
# The Ioniq's 6.x cache shape: Hard Left empty, Hard Right short. Normal only with the Hard-bucket excuse.
IONIQ_SHAPE = [0, 593, 1500, 1500, 1500, 1500, 1500, 58]


class TestTorquedRestore(OpenpilotTestCase):
  def test_invalid_cache_with_learned_decay_restores(self):
    CP = make_cp()
    write_cache(CP, valid=False, decay=179.0)
    est = make_estimator(CP, decimated=True)
    assert_values(est, LEARNED)
    assert est.decay == 179.0
    assert len(est.filtered_points) == 40

  def test_invalid_cache_with_min_decay_starts_from_offline(self):
    CP = make_cp()
    write_cache(CP, valid=False, decay=MIN_FILTER_DECAY)
    est = make_estimator(CP, decimated=True)
    assert_values(est, OFFLINE)
    assert len(est.filtered_points) == 40

  def test_valid_cache_restores(self):
    CP = make_cp()
    write_cache(CP, valid=True, decay=250.0)
    est = make_estimator(CP, decimated=False)
    assert_values(est, LEARNED)
    assert est.decay == 250.0

  def test_restore_key_mismatch_starts_from_offline(self):
    write_cache(make_cp(lat_accel_factor=4.0), valid=True, decay=250.0)
    est = make_estimator(make_cp(), decimated=True)
    assert_values(est, OFFLINE)
    assert est.decay == MIN_FILTER_DECAY
    assert len(est.filtered_points) == 0

  def test_learning_not_allowed_ignores_cache(self):
    CP = make_cp()
    write_cache(CP, valid=True, decay=250.0)
    est = TorqueEstimator(CP, allow_learning=False)
    assert_values(est, OFFLINE)
    assert len(est.filtered_points) == 0

  def test_decimated_normal_decimated_keeps_learned_values(self):
    CP = make_cp()
    write_prev_route(CP)

    # drive 1, decimated: enough points for the decimated minimums, filters learn
    est = make_estimator(CP, decimated=True)
    fill_buckets(est, per_bucket=80)
    for _ in range(200):
      msg = est.get_msg()
    assert msg.lateralTorqueParameters.valid
    save_cache(est)  # its get_msg takes one more filter step, so read the values after it
    learned = filtered(est)
    assert learned['latAccelFactor'] > OFFLINE_FACTOR + 0.01  # filters moved; the drive-3 check is the real test

    # drive 2, normal: below the normal minimums, holds the values and caches valid False
    est = make_estimator(CP, decimated=False)
    assert_values(est, learned)
    for _ in range(20):
      msg = est.get_msg()
    assert not msg.lateralTorqueParameters.valid
    assert_values(est, learned)
    save_cache(est)

    # drive 3, decimated: starts at the held values, not the offline ones
    est = make_estimator(CP, decimated=True)
    assert_values(est, learned)


class TestTorquedDecimatedBands(OpenpilotTestCase):
  # Stay-decimated runs this mode on the car, and the 7.0 torque host (TorqueHost._learned in
  # starpilot/lateral/torque_runtime.py) rejects a learned tune outside the normal bands, so decimated
  # mode must not publish outside them.
  def test_decimated_uses_normal_bands(self):
    CP = make_cp()
    normal, decimated = make_estimator(CP, decimated=False), make_estimator(CP, decimated=True)
    for name in ('min_lataccel_factor', 'max_lataccel_factor', 'min_friction', 'max_friction'):
      assert getattr(decimated, name) == getattr(normal, name), name
    assert decimated.min_points_total < normal.min_points_total  # still the smaller decimated minimums

  def test_decimated_fit_stays_inside_torque_host_envelope(self):
    CP = make_cp()
    write_prev_route(CP)
    for slope in (9.0, 1.5):  # far above 1.3x and below 0.7x of the offline 4.5
      est = make_estimator(CP, decimated=True)
      fill_buckets(est, per_bucket=80, slope=slope)
      with mock.patch.object(est, 'update_params', wraps=est.update_params) as update:
        for _ in range(500):
          ltp = est.get_msg().lateralTorqueParameters
      assert ltp.valid
      factor, offset, friction = ltp.latAccelFactorFiltered, ltp.latAccelOffsetFiltered, ltp.frictionCoefficientFiltered
      # the same comparisons as TorqueHost._learned
      assert 0.7 * OFFLINE_FACTOR <= factor <= 1.3 * OFFLINE_FACTOR, (slope, factor)
      assert abs(offset) <= min(0.5, 0.5 * OFFLINE_FACTOR), (slope, offset)
      assert 0.5 * OFFLINE_FRICTION <= friction <= max(0.1, 1.5 * OFFLINE_FRICTION), (slope, friction)
      edge = 1.3 * OFFLINE_FACTOR if slope > OFFLINE_FACTOR else 0.7 * OFFLINE_FACTOR
      fed = update.call_args.args[0]['latAccelFactor']  # the raw fit is published before the clip
      assert abs(fed - edge) < 1e-9, (slope, ltp.latAccelFactorRaw, fed)  # clipped to the edge, not dropped


class TestTorquedStartupMode(OpenpilotTestCase):
  def run_main(self, monkeypatch):
    # main up to its first sm.update(), on the cache's CarParams; returns the estimator it learns with
    built = []

    class RecordingEstimator(TorqueEstimator):
      def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        built.append(self)

    params = Params()
    with car.CarParams.from_bytes(torqued.get_cache(params, "CarParamsPrevRoute")) as cp:
      params.put("CarParams", cp.as_builder().to_bytes())
    monkeypatch.setattr(torqued, "TorqueEstimator", RecordingEstimator)
    monkeypatch.setattr(torqued, "learning_allowed", lambda *args: True)
    monkeypatch.setattr(torqued, "prewarm_cache_contracts", lambda *args: None)
    monkeypatch.setattr(torqued, "config_realtime_process", lambda *args: None)
    monkeypatch.setattr(messaging, "PubMaster", lambda *args, **kwargs: None)
    monkeypatch.setattr(messaging, "SubMaster", FakeSubMaster)
    with pytest.raises(StopLoop):
      torqued.main()
    return built[-1]

  @staticmethod
  def mode(est):
    return "decimated" if est.min_points_total == MIN_POINTS_TOTAL_QLOG else "normal"

  def test_valid_cache_with_short_normal_buckets_stays_decimated(self, monkeypatch):
    # The last drive's valid flag (a valid decimated drive) doesn't switch the next drive to normal.
    write_cache(make_cp(), valid=True, decay=250.0, points=bucket_points(SHORT_NORMAL))
    est = self.run_main(monkeypatch)
    assert self.mode(est) == "decimated"
    assert_values(est, LEARNED)

  def test_full_normal_buckets_runs_normal(self, monkeypatch):
    write_cache(make_cp(), valid=False, decay=250.0, points=bucket_points(FULL_NORMAL))
    est = self.run_main(monkeypatch)
    assert self.mode(est) == "normal"
    assert_values(est, LEARNED)

  def test_without_cache_runs_decimated(self, monkeypatch):
    write_prev_route(make_cp())
    Params().remove("LiveTorqueParameters")
    est = self.run_main(monkeypatch)
    assert self.mode(est) == "decimated"
    assert_values(est, OFFLINE)

  def test_ioniq_shape_runs_normal_with_excuse(self, monkeypatch):
    write_cache(make_cp(), valid=True, decay=250.0, points=bucket_points(IONIQ_SHAPE))
    est = self.run_main(monkeypatch)
    assert est.allow_empty_buckets
    assert self.mode(est) == "normal"
    assert_values(est, LEARNED)

  def test_excuse_is_off_for_other_cars(self, monkeypatch):
    write_cache(make_cp(fingerprint="HYUNDAI_KONA_EV"), valid=True, decay=250.0, points=bucket_points(IONIQ_SHAPE))
    est = self.run_main(monkeypatch)
    assert not est.allow_empty_buckets
    assert self.mode(est) == "decimated"
    assert_values(est, LEARNED)
