import base64
import math
import tempfile
from pathlib import Path

import openpilot.cereal.messaging as messaging
from opendbc.car.structs import car
from openpilot.cereal import log
from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.locationd.torqued import TorqueEstimator
from openpilot.starpilot import schema_cache as cache
from tools.wat_dev import ioniq_torque_cache as tool

# A liveTorqueParameters Event built with the 6.x schema (Dom cereal/log.capnp, LiveTorqueParametersData):
# liveValid False, raw 4.61/-0.16/0.061, filtered 4.676/-0.170/0.0579, totalBucketPoints 8, decay 250,
# maxResets 1, one point per bucket, version 1, useParams True, calPerc 100; Event logMonoTime 123456789, valid True.
V6_CACHE = base64.b64decode("".join([
  "AAAAABsAAAAAAAAAAgABABXNWwcAAAAAXAAAAAAAAAAAAAAABgABAAJkAAAfhZNACtcjviPbeT3LoZVAexQuvo0obT0AAABBAAB6QwAAgD8B",
  "AAAAAAAAAAEAAABGAAAAHQAAABQAAAAdAAAAFAAAAB0AAAAUAAAAHQAAABQAAAAdAAAAFAAAAB0AAAAUAAAAHQAAABQAAAAdAAAAFAAAADMz",
  "s74AAIC/AACAvmZmZr+amRm+mpkZv83MTL3NzEy+zcxMPc3MTD6amRk+mpkZPwAAgD5mZmY/MzOzPgAAgD8=",
]))
V6_POINTS = [[-0.35, -1.0], [-0.25, -0.9], [-0.15, -0.6], [-0.05, -0.2], [0.05, 0.2], [0.15, 0.6], [0.25, 0.9], [0.35, 1.0]]


def f32(value):
  return float(log.Event.new_message(lateralTorqueParameters={'decay': value}).lateralTorqueParameters.decay)


def make_cp(lat_accel_factor=4.5, fingerprint="HYUNDAI_IONIQ_6"):
  CP = car.CarParams.new_message()
  CP.carFingerprint = fingerprint
  CP.brand = "hyundai"
  CP.lateralTuning.init('torque')
  CP.lateralTuning.torque.latAccelFactor = lat_accel_factor
  CP.lateralTuning.torque.friction = 0.09
  return CP


def make_v7(**changes):
  # Same layout as 6.x, so these stand in for 6.x bytes in the rejection cases
  msg = messaging.new_message('lateralTorqueParameters')
  ltp = msg.lateralTorqueParameters
  ltp.latAccelFactorFiltered = 4.676
  ltp.latAccelOffsetFiltered = -0.17
  ltp.frictionCoefficientFiltered = 0.0579
  ltp.decay = 250.0
  ltp.version = 1
  ltp.points = V6_POINTS
  ltp.totalBucketPoints = len(V6_POINTS)
  for name, value in changes.items():
    setattr(ltp, name, value)
  return msg.to_bytes()


def reject_reason(raw):
  try:
    tool.convert(raw)
  except tool.ConversionError as error:
    return str(error)
  raise AssertionError("conversion was not rejected")


class TestConvert(OpenpilotTestCase):
  def test_v6_cache_converts_and_reads_back(self):
    envelope, values = tool.convert(V6_CACHE)
    check = cache.inspect_cache("LiveTorqueParameters", envelope)
    assert check.status == "valid", check.reason
    with log.Event.from_bytes(check.payload) as event:
      assert event.logMonoTime == 123456789 and event.valid
      ltp = event.lateralTorqueParameters
      assert not ltp.valid
      assert ltp.version == 1 and ltp.useParams and ltp.calPerc == 100
      assert ltp.decay == 250.0 and ltp.maxResets == 1.0 and ltp.totalBucketPoints == 8
      for name, expected in (("latAccelFactorRaw", 4.61), ("latAccelOffsetRaw", -0.16), ("frictionCoefficientRaw", 0.061),
                             ("latAccelFactorFiltered", 4.676), ("latAccelOffsetFiltered", -0.170),
                             ("frictionCoefficientFiltered", 0.0579)):
        assert getattr(ltp, name) == f32(expected), name
      assert [list(p) for p in ltp.points] == [[f32(x), f32(y)] for x, y in V6_POINTS]
    assert len(values["points"]) == 8

  def test_converted_cache_restores_in_torqued(self):
    envelope, _ = tool.convert(V6_CACHE)
    params = Params()
    CP = make_cp()
    cache.put_cache(params, "CarParamsPrevRoute", CP, block=True)
    params.put("LiveTorqueParameters", envelope, block=True)
    est = TorqueEstimator(CP, allow_learning=True, allow_empty_buckets=True)
    assert math.isclose(est.filtered_params['latAccelFactor'].x, f32(4.676))
    assert math.isclose(est.filtered_params['latAccelOffset'].x, f32(-0.170))
    assert math.isclose(est.filtered_params['frictionCoefficient'].x, f32(0.0579))
    assert est.decay == 250.0
    assert len(est.filtered_points) == 8

  def test_rejections(self):
    envelope, _ = tool.convert(V6_CACHE)
    cases = {
      "already a 7.0 cache envelope": envelope,
      "is empty": b"",
      "could not be decoded": b"\x01\x02\x03",
      "not liveTorqueParameters": messaging.new_message('carState').to_bytes(),
      "cache version 2": make_v7(version=2),
      "non-finite values: latAccelFactorFiltered": make_v7(latAccelFactorFiltered=float("nan")),
      "non-finite values: latAccelOffsetRaw": make_v7(latAccelOffsetRaw=float("inf")),
      "latAccelFactorFiltered 6.000 outside": make_v7(latAccelFactorFiltered=6.0),
      "frictionCoefficientFiltered 0.0100 outside": make_v7(frictionCoefficientFiltered=0.01),
      "frictionCoefficientFiltered 0.0400 outside": make_v7(frictionCoefficientFiltered=0.04),
      "latAccelOffsetFiltered -0.600 outside": make_v7(latAccelOffsetFiltered=-0.6),
      "decay 0.0 outside": make_v7(decay=0.0),
      "decay 251.0 outside": make_v7(decay=251.0),
      "but totalBucketPoints is 9": make_v7(totalBucketPoints=9),
      "finite [torque, lateral accel] pairs": make_v7(points=[[0.1, float("nan")]], totalBucketPoints=1),
      "points must be finite": make_v7(points=[[0.1, 0.2, 0.3]], totalBucketPoints=1),
      "calPerc 101": make_v7(calPerc=101),
    }
    for expected, raw in cases.items():
      reason = reject_reason(raw)
      assert expected in reason, (expected, reason)


class TestMain(OpenpilotTestCase):
  def setup_input(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.dir = Path(tmp.name)
    path = self.dir / "LiveTorqueParameters"
    path.write_bytes(V6_CACHE)
    return path

  def test_check_only_does_not_write(self):
    path = self.setup_input()
    out = self.dir / "envelope"
    params = Params()
    params.put("LiveTorqueParameters", b"untouched", block=True)
    assert tool.main(["--input", str(path), "--output", str(out)]) == 0
    assert cache.inspect_cache("LiveTorqueParameters", out.read_bytes()).status == "valid"
    assert params.get("LiveTorqueParameters") == b"untouched"

  def test_rejected_input_fails(self):
    path = self.setup_input()
    path.write_bytes(make_v7(latAccelFactorFiltered=6.0))
    assert tool.main(["--input", str(path), "--write"]) == 1

  def test_write_refused_without_7_0_car_params(self):
    path = self.setup_input()
    params = Params()
    params.put_bool("IsOffroad", True)
    assert tool.main(["--input", str(path), "--write"]) == 1
    assert params.get("LiveTorqueParameters") is None

  def test_write_refused_on_key_mismatch(self):
    path = self.setup_input()
    params = Params()
    params.put_bool("IsOffroad", True)
    cache.put_cache(params, "CarParamsPersistent", make_cp(lat_accel_factor=3.0), block=True)
    assert tool.main(["--input", str(path), "--write"]) == 1
    cache.put_cache(params, "CarParamsPersistent", make_cp(fingerprint="HYUNDAI_KONA_EV"), block=True)
    assert tool.main(["--input", str(path), "--write"]) == 1
    assert params.get("LiveTorqueParameters") is None

  def test_write_refused_onroad(self):
    path = self.setup_input()
    params = Params()
    params.put_bool("IsOffroad", False)
    cache.put_cache(params, "CarParamsPersistent", make_cp(), block=True)
    assert tool.main(["--input", str(path), "--write"]) == 1
    assert params.get("LiveTorqueParameters") is None

  def test_write_offroad_then_next_ignition_restores(self):
    path = self.setup_input()
    params = Params()
    params.put_bool("IsOffroad", True)
    CP = make_cp()
    cache.put_cache(params, "CarParamsPersistent", CP, block=True)
    first_drive = b"7.0 first ignition cache"
    params.put("LiveTorqueParameters", first_drive, block=True)

    assert tool.main(["--input", str(path), "--write"]) == 0
    assert (self.dir / "LiveTorqueParameters.7.0-before-convert").read_bytes() == first_drive
    assert cache.inspect_cache("LiveTorqueParameters", params.get("LiveTorqueParameters")).status == "valid"

    # next ignition: card copies CarParamsPersistent to CarParamsPrevRoute, then torqued restores
    cache.put_cache(params, "CarParamsPrevRoute", CP, block=True)
    est = TorqueEstimator(CP, allow_learning=True, allow_empty_buckets=True)
    assert math.isclose(est.filtered_params['latAccelFactor'].x, f32(4.676))
    assert est.decay == 250.0
    assert len(est.filtered_points) == 8
