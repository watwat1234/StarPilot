"""Torque learner (torqued) progress for the Troubleshoot page, read from its saved cache.

Read-only. Never construct TorqueEstimator here: its constructor can delete the cache.
"""
from datetime import UTC, datetime
import inspect
import math
import os
import threading
from types import SimpleNamespace

from openpilot.common.swaglog import cloudlog
from openpilot.starpilot.saved_source import read_saved
from openpilot.starpilot.schema_cache import inspect_cache

TITLE = 'Torque learner'
CACHE_KEY = 'LiveTorqueParameters'
MAX_CACHE_BYTES = 2_097_152
MAX_CP_BYTES = 1_048_576

_lock = threading.Lock()
_last_buckets: tuple | None = None


def sections(gateway) -> list[dict]:
  """One Troubleshoot section, or none when the settings source has no saved params (test stubs)."""
  params = getattr(gateway, 'params', None)
  runtime_vehicle = getattr(getattr(gateway, 'context', None), 'runtime_vehicle', None)
  if params is None or runtime_vehicle is None:
    return []
  try:
    rows = _rows(params, runtime_vehicle()[0])
  except Exception:  # a status row must never take the whole report down
    cloudlog.exception('torque learner status')
    rows = [('State', 'Unavailable: the learner data could not be read')]
  return [{'title': TITLE, 'rows': [{'label': label, 'value': value} for label, value in rows]}]


def _rows(params, cp) -> list[tuple[str, str]]:
  if cp is None:
    return [('State', 'No car has been recognized yet')]
  if cp.lateralTuning.which() != 'torque' or str(cp.steerControlType) != 'torque':
    return [('State', 'Not used: this car does not steer with a torque tune')]

  from openpilot.cereal import log
  from openpilot.starpilot.lateral.controller_selection import learning_allowed

  raw, readable = read_saved(params, CACHE_KEY, MAX_CACHE_BYTES)
  updated = _age(params, CACHE_KEY)
  if not learning_allowed(params, cp):
    rows = [('State', 'Learning is off for this car'), ('Reason', _off_reason(params, cp)),
            ('In use', 'No'), *_offline_rows(cp)]
    if raw or not readable:
      rows.append(('Saved data', f'Left from earlier, not used (saved {updated})'))
    return rows

  if not readable:
    return [('State', 'Unavailable: the saved data could not be read')]
  if not raw:
    return [('State', 'No saved data yet, it appears after a drive with learning on'), *_offline_rows(cp)]
  payload = inspect_cache(CACHE_KEY, raw).payload
  if payload is None:
    return [('State', 'Nothing learned yet: the saved data is from an older or different version and is not used'),
            ('Saved data', f'Saved {updated}'), *_offline_rows(cp)]
  with log.Event.from_bytes(payload) as event:
    learned = event.lateralTorqueParameters
    if not _same_tune(params, cp, learned.version):
      return [('State', 'The saved data is from another car, tune or learner version'), ('Saved data', f'Saved {updated}'),
              *_offline_rows(cp)]
    return _learner_rows(params, cp, learned, raw, updated)


def _learner_rows(params, cp, learned, raw, updated):
  from openpilot.selfdrive.locationd import torqued

  buckets, quick = _load_buckets(torqued, learned.points, raw, str(cp.carFingerprint))
  # torqued may run on a tenth of the points (wat-7-ioniq). Its own percentage tells which minimums it used.
  in_quick_mode = buckets.get_valid_percent() != learned.calPerc and quick.get_valid_percent() == learned.calPerc
  goal = quick if in_quick_mode else buckets
  tune = cp.lateralTuning.torque
  rows = [
    ('State', f'Learned ({learned.calPerc}%)' if learned.valid else f'Learning, {learned.calPerc}%'),
    ('In use', _in_use(params, cp, learned)),
    ('Lat accel factor', _value(learned, 'latAccelFactor', tune.latAccelFactor, '.2f')),
    ('Lat accel offset', _value(learned, 'latAccelOffset', tune.latAccelOffset, '+.2f')),
    ('Friction', _value(learned, 'frictionCoefficient', tune.friction, '.3f')),
    ('Total points', _progress(len(buckets), goal.min_points_total)),
  ]
  if in_quick_mode:
    rows.append(('Quick mode', f'On, needs a tenth of the points. Full mode is at {buckets.get_valid_percent()}%'))
  excusable = getattr(buckets, '_is_excusable', lambda bound: False)
  for bound, points in buckets.buckets.items():
    rows.append((_bucket_label(*bound), _progress(len(points), goal.buckets_min_points[bound], optional=excusable(bound))))
  rows.append(('Saved', updated))
  return rows


def _load_buckets(torqued, points, raw, fingerprint):
  """torqued's own buckets with its normal and its decimated minimums, sharing one load of the points."""
  global _last_buckets
  with _lock:  # loading appends point by point, and the page polls
    if _last_buckets is None or _last_buckets[0] != (raw, fingerprint):
      options = {}
      if 'allow_empty_buckets' in inspect.signature(torqued.TorqueBuckets).parameters:  # wat-7-ioniq, same rule as torqued.main
        from opendbc.car.hyundai.values import CAR
        options['allow_empty_buckets'] = fingerprint == CAR.HYUNDAI_IONIQ_6

      def make(min_points, min_points_total):
        return torqued.TorqueBuckets(x_bounds=torqued.STEER_BUCKET_BOUNDS, min_points=min_points, min_points_total=min_points_total,
                                     points_per_bucket=torqued.POINTS_PER_BUCKET, rowsize=3, **options)

      buckets = make(torqued.MIN_BUCKET_POINTS, torqued.MIN_POINTS_TOTAL)
      quick = make(torqued.MIN_BUCKET_POINTS / 10, torqued.MIN_POINTS_TOTAL_QLOG)
      buckets.load_points([list(point) for point in points])
      quick.buckets = buckets.buckets
      _last_buckets = ((raw, fingerprint), buckets, quick)
    return _last_buckets[1:]


def _same_tune(params, cp, version) -> bool:
  """Compare the way torqued does. The cache names no car, so the car it was saved under is worked out from file times.

  card saves CarParamsPersistent at each start, after moving the old one to CarParamsPrevRoute.
  """
  from opendbc.car.structs import car
  from openpilot.selfdrive.locationd import torqued

  key = torqued.TorqueEstimator.get_restore_key
  if version != torqued.VERSION:
    return False
  saved, started = _mtime(params, CACHE_KEY), _mtime(params, 'CarParamsPersistent')
  source = 'CarParamsPrevRoute' if saved is not None and started is not None and saved < started else 'CarParamsPersistent'
  raw, readable = read_saved(params, source, MAX_CP_BYTES)
  payload = inspect_cache(source, raw).payload if readable and raw else None
  if payload is None:
    return source == 'CarParamsPersistent'  # a live car without a saved copy yet
  with car.CarParams.from_bytes(payload) as saved_cp:
    return key(saved_cp, version) == key(cp, torqued.VERSION)


def _off_reason(params, cp) -> str:
  """Why learning_allowed said no, asked in its order."""
  from openpilot.selfdrive.locationd.torqued import ALLOWED_CARS
  from openpilot.starpilot.lateral.gm_geometry_runtime import read_geometry
  from openpilot.starpilot.lateral.learning_preferences import read_preference
  from openpilot.starpilot.lateral.torque_runtime import manual_overrides_present

  preference = read_preference(params, cp)
  if not preference.valid:
    return 'The saved learning setting could not be read'
  if not preference.enabled or read_geometry(params, cp).force_off:
    return 'Turned off in the steering settings'
  if manual_overrides_present(cp, params):
    return 'Custom steering values are set'
  if str(cp.brand) not in ALLOWED_CARS:
    return 'Off by default for this brand'
  return 'The current steering controller settings do not allow it'


def _in_use(params, cp, learned) -> str:
  """Ask the controller's own checks, as if the saved message had just arrived."""
  from openpilot.starpilot.flm.manual_coordinates import load as load_manual_coordinates
  from openpilot.starpilot.flm.native_baseline import native_source
  from openpilot.starpilot.lateral.controller_selection import read_selection
  from openpilot.starpilot.lateral.torque_runtime import TorqueHost, read_settings, runtime_enabled
  from openpilot.starpilot.lateral.torque_tuning import TorqueSource

  if load_manual_coordinates(cp, read_selection(params, cp).mode, params)[1] not in ('not_configured', 'configured'):
    return 'No, the current steering settings do not allow it'

  now_ns = 1_000_000_000
  name = 'lateralTorqueParameters'

  class Received(SimpleNamespace):
    def __getitem__(self, service):
      return learned

  sm = Received(logMonoTime={name: now_ns}, recv_time={name: now_ns / 1e9}, all_checks=lambda services: True)
  forced = False
  if runtime_enabled(cp, params):
    host = TorqueHost(params, cp, allow_learning=True)
    host.settings = read_settings(params, host.vehicle, allow_learning=True, CP=cp)
    settings = host.settings
    source = host._select(sm, now_ns).source
    if source == TorqueSource.USER:
      # _select mixes: a custom factor also takes the car's offset, and whatever is not custom stays learned
      if settings.user_factor is not None and settings.user_friction is not None:
        return 'No, your custom steering values take priority'
      if host._learned(sm, now_ns) is not None:
        return ('Partly: friction is learned, your custom lat accel factor takes priority' if settings.user_factor is not None else
                'Partly: lat accel factor and offset are learned, your custom friction takes priority')
    accepted = source == TorqueSource.LEARNED
    forced = settings.force_auto
  else:
    accepted = native_source(sm, cp, now_ns) is not None
  if accepted:
    return 'Yes, the steering controller uses the learned values'
  if not learned.useParams and not forced:
    return 'No, learned values are not used on this car'
  return 'No, the steering controller does not accept these values' if learned.valid else 'Not until learning is done'


def _value(learned, name, offline, spec) -> str:
  offline_text = f'{offline:{spec}} offline'
  if learned.valid:
    return f"{getattr(learned, name + 'Filtered'):{spec}} learned, {offline_text}"
  estimate = getattr(learned, name + 'Raw')
  # torqued leaves the raw fields at 0 until every bucket has points
  has_estimate = learned.latAccelFactorRaw and math.isfinite(estimate)
  return f'{offline_text}, estimate so far {estimate:{spec}}' if has_estimate else f'{offline_text}, no estimate yet'


def _offline_rows(cp):
  tune = cp.lateralTuning.torque
  return [('Lat accel factor', f'{tune.latAccelFactor:.2f} offline'), ('Lat accel offset', f'{tune.latAccelOffset:+.2f} offline'),
          ('Friction', f'{tune.friction:.3f} offline')]


def _bucket_label(low, high) -> str:
  # torqued negates carOutput torque, so negative is a left curve (checked against GPS on both cars, 2026-10-25)
  side = 'Left curves' if high <= 0 else 'Right curves'
  near, far = sorted((abs(low), abs(high)))
  return f'{side}, torque {near:g} to {far:g}'


def _progress(count, needed, *, optional=False) -> str:
  if count >= needed:
    return f'{count:,} points, done'
  return f'{count:,} of {needed:,.0f} points' + (', optional on this car' if optional else '')


def _mtime(params, key) -> float | None:
  try:
    return os.stat(params.get_param_path(key)).st_mtime
  except OSError:
    return None


def _age(params, key) -> str:
  saved = _mtime(params, key)
  age = -1 if saved is None else datetime.now(UTC).timestamp() - saved
  if age < 0:
    return 'at an unknown time'
  if age < 60:
    return 'less than a minute ago'
  for limit, seconds, unit in ((3600, 60, 'min'), (86400, 3600, 'h')):
    if age < limit:
      return f'{int(age // seconds)} {unit} ago'
  days = int(age // 86400)
  return f'{days} day{"" if days == 1 else "s"} ago'
