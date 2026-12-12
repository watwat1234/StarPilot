#!/usr/bin/env python3
"""Convert the Ioniq 6's 6.x LiveTorqueParameters cache to the 7.0 cache envelope.

6.x stored the torque learner as raw `liveTorqueParameters` Event bytes. 7.0 reads only a typed envelope
(`schema_cache.put_cache`) of `lateralTorqueParameters`, which has the same ordinal and fields (only
`liveValid` was renamed to `valid`), so without this the car relearns from scratch.

The input is decoded once, every field is checked against what 6.x torqued could have produced, and a new
7.0 message is built field by field, as `legacy_cache_migration.migrate_legacy_cache` does for calibration.
The envelope is then verified with `inspect_cache` and read back.

Run it on the car, offroad, after one parked ignition on the 7.0 build (that ignition writes the 7.0
CarParamsPersistent, which the next ignition copies to CarParamsPrevRoute for torqued's restore key):
  python3 tools/wat_dev/ioniq_torque_cache.py --input /path/to/LiveTorqueParameters          # check only
  python3 tools/wat_dev/ioniq_torque_cache.py --input /path/to/LiveTorqueParameters --write  # store it
"""
import argparse
import math
import sys
from pathlib import Path

if __package__ in (None, ""):
  sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import capnp

from opendbc.car.structs import car
from openpilot.cereal import log
from openpilot.selfdrive.locationd.torqued import FACTOR_SANITY, FRICTION_SANITY, MAX_FILTER_DECAY, \
                                                   POINTS_PER_BUCKET, STEER_BUCKET_BOUNDS, VERSION
from openpilot.starpilot import schema_cache as cache

KEY = "LiveTorqueParameters"
SERVICE = "lateralTorqueParameters"
FINGERPRINT = "HYUNDAI_IONIQ_6"
OFFLINE_FACTOR = 4.5  # opendbc torque_data/override.toml
OFFLINE_FRICTION = 0.09
MAX_OFFSET = min(0.5, 0.5 * OFFLINE_FACTOR)
MAX_POINTS = len(STEER_BUCKET_BOUNDS) * POINTS_PER_BUCKET
FLOAT_FIELDS = ("latAccelFactorRaw", "latAccelOffsetRaw", "frictionCoefficientRaw", "latAccelFactorFiltered",
                "latAccelOffsetFiltered", "frictionCoefficientFiltered", "totalBucketPoints", "decay", "maxResets")
SCALAR_FIELDS = ("valid", *FLOAT_FIELDS, "version", "useParams", "calPerc")


class ConversionError(ValueError):
  pass


class _EnvelopeSink:
  def put(self, key, value, *, block):
    self.raw = value


def _read_source(raw):
  if not raw:
    raise ConversionError("input is empty")
  if raw.startswith(cache.MAGIC):
    raise ConversionError("input is already a 7.0 cache envelope")
  if len(raw) > cache.MAX_PAYLOAD_BYTES:
    raise ConversionError("input exceeds the cache size limit")
  try:
    with log.Event.from_bytes(raw, traversal_limit_in_words=cache.MAX_PAYLOAD_BYTES // 8) as event:
      if event.which() != SERVICE:
        raise ConversionError(f"input is a {event.which()} Event, not liveTorqueParameters")
      src = getattr(event, SERVICE)
      values = {name: getattr(src, name) for name in SCALAR_FIELDS}
      values["points"] = [list(point) for point in src.points]
      return {"logMonoTime": event.logMonoTime, "eventValid": event.valid, **values}
  except ConversionError:
    raise
  except (capnp.KjException, ValueError, TypeError, OverflowError) as error:
    raise ConversionError("input could not be decoded as an Event") from error


def _validate(values):
  if values["version"] != VERSION:
    raise ConversionError(f"cache version {values['version']}, expected {VERSION}")
  bad = [name for name in FLOAT_FIELDS if not math.isfinite(values[name])]
  if bad:
    raise ConversionError(f"non-finite values: {', '.join(bad)}")
  if not 0 < values["decay"] <= MAX_FILTER_DECAY:
    raise ConversionError(f"decay {values['decay']} outside (0, {MAX_FILTER_DECAY}]")
  factor = values["latAccelFactorFiltered"]
  if abs(factor / OFFLINE_FACTOR - 1.0) > FACTOR_SANITY:
    raise ConversionError(f"latAccelFactorFiltered {factor:.3f} outside {OFFLINE_FACTOR} +/-{FACTOR_SANITY:.0%}")
  # The 7.0 torque host rejects a learned tune with |offset| above min(0.5, 0.5 x factor).
  offset = values["latAccelOffsetFiltered"]
  if abs(offset) > MAX_OFFSET:
    raise ConversionError(f"latAccelOffsetFiltered {offset:.3f} outside +/-{MAX_OFFSET}")
  friction = values["frictionCoefficientFiltered"]
  if abs(friction / OFFLINE_FRICTION - 1.0) > FRICTION_SANITY:
    raise ConversionError(f"frictionCoefficientFiltered {friction:.4f} outside {OFFLINE_FRICTION} +/-{FRICTION_SANITY:.0%}")
  if not 0 <= values["calPerc"] <= 100:
    raise ConversionError(f"calPerc {values['calPerc']} outside [0, 100]")
  points = values["points"]
  if len(points) > MAX_POINTS:
    raise ConversionError(f"{len(points)} points, at most {MAX_POINTS}")
  if any(len(point) != 2 or not all(math.isfinite(v) for v in point) for point in points):
    raise ConversionError("points must be finite [torque, lateral accel] pairs")
  if len(points) != values["totalBucketPoints"]:
    raise ConversionError(f"{len(points)} points but totalBucketPoints is {values['totalBucketPoints']}")


def convert(raw):
  """Return (7.0 envelope bytes, decoded values) for raw 6.x cache bytes, or raise ConversionError."""
  values = _read_source(raw)
  _validate(values)
  # put_cache warns against re-labelling old bytes as current. Nothing old is re-labelled: each field was
  # checked above and is written into a message built from the current schema.
  event = log.Event.new_message(logMonoTime=values["logMonoTime"], valid=values["eventValid"])
  ltp = event.init(SERVICE)
  for name in SCALAR_FIELDS:
    setattr(ltp, name, values[name])
  ltp.points = values["points"]

  sink = _EnvelopeSink()
  cache.put_cache(sink, KEY, event, block=True)
  check = cache.inspect_cache(KEY, sink.raw)
  if check.status != "valid":
    raise ConversionError(f"converted envelope failed validation: {check.reason}")
  with log.Event.from_bytes(check.payload) as result:
    out = getattr(result, SERVICE)
    if any(getattr(out, name) != getattr(ltp, name) for name in SCALAR_FIELDS) or \
       [list(p) for p in out.points] != [list(p) for p in ltp.points] or \
       result.logMonoTime != values["logMonoTime"] or result.valid != values["eventValid"]:
      raise ConversionError("converted envelope reads back differently")
  return sink.raw, values


def target_check(params):
  """Compare the 7.0 CarParamsPersistent with this build's Ioniq 6 restore key. Returns (ok, message)."""
  payload = cache.get_cache(params, "CarParamsPersistent")
  if payload is None:
    return False, "no verified 7.0 CarParamsPersistent yet (run one parked ignition on this build first)"
  with car.CarParams.from_bytes(payload) as CP:
    if CP.lateralTuning.which() != 'torque':
      return False, f"CarParamsPersistent lateral tuning is {CP.lateralTuning.which()}, not torque"
    torque = CP.lateralTuning.torque
    ok = (CP.carFingerprint == FINGERPRINT and math.isclose(torque.latAccelFactor, OFFLINE_FACTOR, rel_tol=1e-6) and
          math.isclose(torque.friction, OFFLINE_FRICTION, rel_tol=1e-6))
    found = f"({CP.carFingerprint}, {torque.latAccelFactor:.4g}, {torque.friction:.4g})"
    return ok, f"CarParamsPersistent {found}, expected ({FINGERPRINT}, {OFFLINE_FACTOR}, {OFFLINE_FRICTION})"


def learner_warnings(params):
  """Settings on the car that would make torqued ignore the cache."""
  from openpilot.starpilot.lateral.controller_selection import learning_allowed
  from openpilot.starpilot.lateral.torque_runtime import manual_overrides_present
  payload = cache.get_cache(params, "CarParamsPersistent")
  if payload is None:
    return []
  warnings = []
  with car.CarParams.from_bytes(payload) as CP:
    if not learning_allowed(params, CP):
      warnings.append("torque learning is turned off, so torqued won't restore the cache")
    if manual_overrides_present(CP, params):
      warnings.append("a custom torque factor or friction is set, so torqued starts fresh")
  return warnings


def describe(values):
  return "\n".join([
    f"  points {len(values['points'])}, decay {values['decay']:.1f}, valid {values['valid']}, calPerc {values['calPerc']}",
    f"  latAccelFactor {values['latAccelFactorFiltered']:.3f}, offset {values['latAccelOffsetFiltered']:.3f}, " +
    f"friction {values['frictionCoefficientFiltered']:.4f}",
  ])


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument("--input", required=True, type=Path, help="raw 6.x LiveTorqueParameters bytes (from a backup)")
  parser.add_argument("--output", type=Path, help="write the 7.0 envelope to this file")
  parser.add_argument("--write", action="store_true", help="store the envelope in Params (on the car, offroad)")
  args = parser.parse_args(argv)

  try:
    envelope, values = convert(args.input.read_bytes())
  except ConversionError as error:
    print(f"REJECTED: {error}")
    return 1
  print(f"OK: {args.input} converts to a verified 7.0 envelope ({len(envelope)} bytes)")
  print(describe(values))

  if args.output:
    args.output.write_bytes(envelope)
    print(f"wrote {args.output}")

  params = None
  try:
    from openpilot.common.params import Params
    params = Params()
  except Exception as error:  # host without built Params
    print(f"Params not available ({error}); skipping the car checks")
  if params is not None:
    ok, message = target_check(params)
    print(("OK: " if ok else "MISMATCH: ") + message)
    for warning in learner_warnings(params):
      print(f"WARNING: {warning}")

  if not args.write:
    return 0
  if params is None or not ok:
    print("not written: the 7.0 CarParamsPersistent must match first")
    return 1
  if not params.get_bool("IsOffroad"):
    print("not written: the car must be offroad (torqued overwrites the cache every 60 s while onroad)")
    return 1
  previous = params.get(KEY)
  if previous is not None:
    backup = args.input.with_name(args.input.name + ".7.0-before-convert")
    backup.write_bytes(previous)
    print(f"saved the current {KEY} to {backup}")
  params.put(KEY, envelope, block=True)
  if params.get(KEY) != envelope:
    print(f"FAILED: {KEY} reads back differently")
    return 1
  print(f"wrote {KEY}; torqued restores it on the next ignition")
  return 0


if __name__ == "__main__":
  sys.exit(main())
