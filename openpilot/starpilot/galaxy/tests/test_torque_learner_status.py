"""Torque learner section: each state is told apart, against torqued's and the controller's own rules."""
import http.client
import inspect
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest
from opendbc.car.car_helpers import interfaces
from opendbc.car.gm.values import CAR as GM
from opendbc.car.honda.values import CAR as HONDA
from opendbc.car.hyundai.values import CAR as HYUNDAI
from opendbc.car.toyota.values import CAR as TOYOTA

from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.selfdrive.locationd import torqued
from openpilot.starpilot.galaxy import torque_learner_status
from openpilot.starpilot.galaxy.settings import LiveContextSource, SettingsGateway
from openpilot.starpilot.lateral.gm_geometry_runtime import geometry_basis
from openpilot.starpilot.lateral.learning_preferences import KEY as PREFERENCE_KEY, replace_preference
from openpilot.starpilot.lateral.torque_runtime import TorqueHost
from openpilot.starpilot.lateral.torque_settings import DOCUMENT_KEY, replace_field, replace_geometry, serialize_document
from openpilot.starpilot.schema_cache import put_cache

CACHE = 'LiveTorqueParameters'
IONIQ, BOLT = HYUNDAI.HYUNDAI_IONIQ_6, GM.CHEVROLET_BOLT_ACC_2022_2023
FULL = (100, 300, 500, 1100, 1100, 500, 300, 100)
PARTIAL = (12, 90, 260, 500, 500, 240, 70, 5)


def cp_for(vehicle):
  if vehicle == BOLT:
    from openpilot.starpilot.longitudinal.tests.test_bolt_mode_transition import params as bolt_params
    return bolt_params(BOLT, alpha=True)
  return interfaces[vehicle].get_non_essential_params(vehicle)


def basis(cp):
  tune = cp.lateralTuning.torque
  return tune.latAccelFactor, tune.latAccelOffset, tune.friction


def points_for(counts):
  return [[(low + high) / 2, low] for (low, high), count in zip(torqued.STEER_BUCKET_BOUNDS, counts, strict=True) for _ in range(count)]


def learned_event(cp, counts, **changes):
  """The message torqued would save with these points; its own bucket class grades them."""
  buckets = torqued.TorqueBuckets(torqued.STEER_BUCKET_BOUNDS, torqued.MIN_BUCKET_POINTS, torqued.MIN_POINTS_TOTAL,
                                  torqued.POINTS_PER_BUCKET, 3)
  points = points_for(counts)
  buckets.load_points(points)
  factor, _, friction = basis(cp)
  valid = buckets.is_valid()
  event = messaging.new_message('lateralTorqueParameters', valid=True)
  values = {'version': torqued.VERSION, 'valid': valid, 'useParams': str(cp.brand) in torqued.ALLOWED_CARS, 'points': points,
            'totalBucketPoints': len(buckets), 'calPerc': buckets.get_valid_percent(),
            'latAccelFactorFiltered': factor * (1.1 if valid else 1), 'latAccelOffsetFiltered': 0.03 if valid else 0.,
            'frictionCoefficientFiltered': friction * (1.1 if valid else 1)}
  if buckets.is_calculable():
    values.update(latAccelFactorRaw=factor * 1.12, latAccelOffsetRaw=0.04, frictionCoefficientRaw=friction * 1.12)
  for name, value in (values | changes).items():
    setattr(event.lateralTorqueParameters, name, value)
  return event


def save_car(params, cp, key='CarParamsPersistent', at=1000):
  put_cache(params, key, cp, block=True)
  os.utime(params.get_param_path(key), (at, at))


def save_cache(params, event, at=2000):
  put_cache(params, CACHE, event, block=True)
  os.utime(params.get_param_path(CACHE), (at, at))


def save_document(params, profiles):
  params.put(DOCUMENT_KEY, json.loads(serialize_document(profiles)), block=True)


def force_auto(params, cp, value='force_auto'):
  save_document(params, replace_geometry({}, str(cp.carFingerprint), basis(cp), geometry_basis(cp), 'learning', value))


def rows(params, cp):
  gateway = SimpleNamespace(params=params, context=SimpleNamespace(runtime_vehicle=lambda: (cp, b'')))
  section, = torque_learner_status.sections(gateway)
  labels = [row['label'] for row in section['rows']]
  assert section['title'] and len(set(labels)) == len(labels) <= 128  # the page rejects anything else
  assert all(0 < len(row['label']) <= 128 and 0 < len(row['value']) <= 1024 for row in section['rows'])
  return {row['label']: row['value'] for row in section['rows']}


@pytest.fixture
def params(tmp_path):
  return Params(str(tmp_path))


def test_settings_source_without_saved_params_has_no_section():
  assert torque_learner_status.sections(SimpleNamespace(diagnostics=dict)) == []


def test_no_car_and_a_car_without_a_torque_tune(params):
  assert rows(params, None) == {'State': 'No car has been recognized yet'}
  cp = cp_for(IONIQ)
  cp.lateralTuning.init('pid')
  assert rows(params, cp) == {'State': 'Not used: this car does not steer with a torque tune'}


def test_learning_in_progress(params):
  cp = cp_for(IONIQ)
  save_car(params, cp)
  event = learned_event(cp, PARTIAL)
  save_cache(params, event)
  result = rows(params, cp)
  percent = event.lateralTorqueParameters.calPerc
  assert 0 < percent < 100
  assert result['State'] == f'Learning, {percent}%'
  assert result['In use'] == 'Not until learning is done'
  assert result['Total points'] == '1,677 of 4,000 points'
  assert 'offline, estimate so far' in result['Lat accel factor'] and 'learned' not in result['Lat accel factor']
  assert result['Left curves, torque 0.3 to 0.5'].startswith('12 of 100 points')
  assert result['Right curves, torque 0.3 to 0.5'].startswith('5 of 100 points')
  assert result['Left curves, torque 0 to 0.1'] == '500 points, done'
  assert sum('curves' in label for label in result) == len(torqued.STEER_BUCKET_BOUNDS)


def test_learned_and_in_use(params):
  cp = cp_for(IONIQ)
  save_car(params, cp)
  save_cache(params, learned_event(cp, FULL))
  result = rows(params, cp)
  factor, offset, friction = basis(cp)
  assert result['State'] == 'Learned (100%)'
  assert result['In use'] == 'Yes, the steering controller uses the learned values'
  assert result['Lat accel factor'] == f'{factor * 1.1:.2f} learned, {factor:.2f} offline'
  assert result['Lat accel offset'] == f'+0.03 learned, {offset:+.2f} offline'
  assert result['Friction'] == f'{friction * 1.1:.3f} learned, {friction:.3f} offline'
  assert result['Total points'] == '4,000 points, done'


@pytest.mark.parametrize('changes', [{'latAccelFactorFiltered': 9.}, {'latAccelOffsetFiltered': 2.},
                                     {'frictionCoefficientFiltered': float('nan')}])
def test_values_the_controller_rejects_are_not_in_use(params, changes):
  cp = cp_for(IONIQ)
  save_car(params, cp)
  save_cache(params, learned_event(cp, FULL, **changes))
  assert rows(params, cp)['In use'] == 'No, the steering controller does not accept these values'


def test_no_estimate_yet_and_a_failed_fit(params):
  cp = cp_for(IONIQ)
  save_car(params, cp)
  save_cache(params, learned_event(cp, (0, *PARTIAL[1:])))
  assert rows(params, cp)['Lat accel factor'].endswith('offline, no estimate yet')
  save_cache(params, learned_event(cp, PARTIAL, latAccelFactorRaw=float('nan')))
  assert rows(params, cp)['Lat accel factor'].endswith('offline, no estimate yet')


def test_no_saved_data(params):
  cp = cp_for(IONIQ)
  save_car(params, cp)
  result = rows(params, cp)
  assert result['State'].startswith('No saved data yet') and '%' not in str(result)
  assert result['Friction'] == f'{cp.lateralTuning.torque.friction:.3f} offline'


def test_learning_off_by_default_on_gm_is_not_zero_percent(params):
  cp = cp_for(BOLT)
  save_car(params, cp)
  result = rows(params, cp)
  assert result['State'] == 'Learning is off for this car'
  assert result['Reason'] == 'Off by default for this brand'
  assert result['In use'] == 'No'
  assert 'Saved data' not in result and '%' not in str(result)
  save_cache(params, learned_event(cp, FULL))
  assert rows(params, cp)['Saved data'].startswith('Left from earlier, not used (saved ')
  assert 'learned,' not in str(rows(params, cp))


def test_learning_turned_off_by_preference_and_by_geometry(params):
  cp = cp_for(IONIQ)
  params.put(PREFERENCE_KEY, replace_preference(None, cp, False), block=True)
  assert rows(params, cp)['Reason'] == 'Turned off in the steering settings'
  Path(params.get_param_path(PREFERENCE_KEY)).write_bytes(b'{')
  assert rows(params, cp)['Reason'] == 'The saved learning setting could not be read'
  params.remove(PREFERENCE_KEY)
  bolt = cp_for(BOLT)
  force_auto(params, bolt, 'force_off')
  assert rows(params, bolt)['Reason'] == 'Turned off in the steering settings'


def test_custom_values_turn_learning_off(params):
  cp = cp_for(IONIQ)
  save_document(params, replace_field({}, str(cp.carFingerprint), basis(cp), 'friction', 'custom', basis(cp)[2] * 1.2))
  result = rows(params, cp)
  assert result['State'] == 'Learning is off for this car' and result['Reason'] == 'Custom steering values are set'


@pytest.mark.parametrize('custom,learned_fields,text', [
  (('friction',), ('lat_accel_factor', 'lat_accel_offset'), 'Partly: lat accel factor and offset are learned, your custom friction takes priority'),
  (('factor',), ('friction',), 'Partly: friction is learned, your custom lat accel factor takes priority'),
  (('friction', 'factor'), (), 'No, your custom steering values take priority')])
def test_custom_values_where_learning_stays_on(params, monkeypatch, custom, learned_fields, text):
  cp = cp_for(HONDA.HONDA_FIT_4G)  # a car on the shared controller
  save_car(params, cp)
  save_cache(params, learned_event(cp, FULL))
  assert rows(params, cp)['In use'].startswith('Yes')
  factor, offset, friction = basis(cp)
  profiles = {}
  for field in custom:
    profiles = replace_field(profiles, str(cp.carFingerprint), basis(cp), field, 'custom',
                             {'friction': friction, 'factor': factor}[field] * 1.2)
  save_document(params, profiles)

  selected, select = [], TorqueHost._select
  monkeypatch.setattr(TorqueHost, '_select', lambda *args: selected.append(select(*args)) or selected[-1])
  assert rows(params, cp)['In use'] == text
  # The words must match what the controller's own selection holds
  expected = {'lat_accel_factor': factor * 1.1, 'lat_accel_offset': 0.03, 'friction': friction * 1.1}
  assert {name for name, value in expected.items() if getattr(selected[-1], name) == pytest.approx(value, abs=1e-5)} == set(learned_fields)

  # Nothing is partly used before learning is done
  save_cache(params, learned_event(cp, PARTIAL))
  assert rows(params, cp)['In use'] == (text if not learned_fields else 'Not until learning is done')


def test_force_auto_on_gm_uses_values_without_use_params(params):
  cp = cp_for(BOLT)
  save_car(params, cp)
  force_auto(params, cp)
  assert rows(params, cp)['State'].startswith('No saved data yet')
  event = learned_event(cp, FULL)
  assert not event.lateralTorqueParameters.useParams
  save_cache(params, event)
  result = rows(params, cp)
  assert result['State'] == 'Learned (100%)' and result['In use'].startswith('Yes')
  save_cache(params, learned_event(cp, PARTIAL))
  assert rows(params, cp)['In use'] == 'Not until learning is done'


def test_raw_6x_cache_is_not_shown_as_progress(params):
  cp = cp_for(IONIQ)
  save_car(params, cp)
  Path(params.get_param_path(CACHE)).write_bytes(learned_event(cp, FULL).to_bytes())
  result = rows(params, cp)
  assert 'older or different version' in result['State'] and not any('curves' in label for label in result)


def test_cache_from_another_car_tune_or_learner_version(params):
  cp, other = cp_for(IONIQ), cp_for(TOYOTA.TOYOTA_RAV4_TSS2)
  # The other car wrote the cache, then this car started: card moved the old CarParams to PrevRoute.
  save_cache(params, learned_event(other, FULL), at=2000)
  save_car(params, other, 'CarParamsPrevRoute', at=3000)
  save_car(params, cp, at=3000)
  assert 'another car' in rows(params, cp)['State']
  params.remove('CarParamsPrevRoute')
  assert 'another car' in rows(params, cp)['State']
  # Same car across a restart
  save_car(params, cp, 'CarParamsPrevRoute', at=3000)
  assert rows(params, cp)['State'] == 'Learned (100%)'
  # This car has written since: PrevRoute no longer matters
  save_car(params, other, 'CarParamsPrevRoute', at=3000)
  save_cache(params, learned_event(cp, FULL), at=4000)
  assert rows(params, cp)['State'] == 'Learned (100%)'
  # Tune changed by an update
  retuned = cp.as_reader().as_builder()
  retuned.lateralTuning.torque.friction += .01
  assert 'another car' in rows(params, retuned)['State']


def test_cache_from_another_learner_version(params):
  cp = cp_for(IONIQ)  # no saved car, so only the version can tell
  save_cache(params, learned_event(cp, FULL))
  assert rows(params, cp)['State'] == 'Learned (100%)'
  save_cache(params, learned_event(cp, FULL, version=torqued.VERSION + 1))
  assert 'another car' in rows(params, cp)['State']


def quick_event(cp, counts):
  # What a decimated torqued would have saved: its own class and minimums (the Ioniq branch also excuses the outer buckets).
  options = {'allow_empty_buckets': True} if 'allow_empty_buckets' in inspect.signature(torqued.TorqueBuckets).parameters else {}
  quick = torqued.TorqueBuckets(torqued.STEER_BUCKET_BOUNDS, torqued.MIN_BUCKET_POINTS / 10, torqued.MIN_POINTS_TOTAL_QLOG,
                                torqued.POINTS_PER_BUCKET, 3, **options)
  quick.load_points(points_for(counts))
  return learned_event(cp, counts, valid=quick.is_valid(), calPerc=quick.get_valid_percent())


def test_quick_mode_is_graded_with_its_own_minimums(params):
  cp = cp_for(IONIQ)
  save_car(params, cp)
  save_cache(params, quick_event(cp, [9, 30, 50, 200, 200, 50, 30, 10]))
  result = rows(params, cp)
  assert result['Quick mode'].startswith('On, needs a tenth of the points')
  assert result['Total points'] == '579 of 600 points'
  assert result['Left curves, torque 0.3 to 0.5'].startswith('9 of 10 points')
  # Learned in quick mode: the same minimums that made it valid, so nothing reads as unfinished
  save_cache(params, quick_event(cp, [10, 30, 60, 250, 250, 60, 30, 10]))
  result = rows(params, cp)
  assert result['State'] == 'Learned (100%)' and result['Quick mode'].startswith('On')
  assert result['Total points'] == '700 points, done'
  assert all(value.endswith('done') for label, value in result.items() if 'curves' in label)


@pytest.mark.skipif('allow_empty_buckets' not in inspect.signature(torqued.TorqueBuckets).parameters, reason='wat-7-ioniq only')
def test_outer_buckets_are_optional_on_the_ioniq_only(params):
  for vehicle, optional in ((IONIQ, True), (TOYOTA.TOYOTA_RAV4_TSS2, False)):
    cp = cp_for(vehicle)
    save_car(params, cp)
    save_cache(params, learned_event(cp, PARTIAL))
    assert rows(params, cp)['Left curves, torque 0.3 to 0.5'].endswith('optional on this car') == optional


def test_direction_matches_torqued_sign():
  # torqued stores -actuatorsOutput.torque; negative is a left curve
  assert torque_learner_status._bucket_label(-0.5, -0.3) == 'Left curves, torque 0.3 to 0.5'
  assert torque_learner_status._bucket_label(-0.1, 0) == 'Left curves, torque 0 to 0.1'
  assert torque_learner_status._bucket_label(0, 0.1) == 'Right curves, torque 0 to 0.1'


@pytest.mark.parametrize('age,text', [(-50, 'at an unknown time'), (20, 'less than a minute ago'), (150, '2 min ago'),
                                      (7300, '2 h ago'), (90000, '1 day ago'), (200000, '2 days ago')])
def test_age(params, age, text):
  from datetime import UTC, datetime
  path = Path(params.get_param_path(CACHE))
  path.write_bytes(b'x')
  saved = datetime.now(UTC).timestamp() - age
  os.utime(path, (saved, saved))
  assert torque_learner_status._age(params, CACHE) == text


def test_failure_is_a_row_and_unreadable_cache_is_not_empty(params, monkeypatch):
  cp = cp_for(IONIQ)
  Path(params.get_param_path(CACHE)).mkdir()
  assert rows(params, cp)['State'] == 'Unavailable: the saved data could not be read'
  monkeypatch.setattr(torque_learner_status, '_rows', lambda *_: 1 / 0)
  assert rows(params, cp) == {'State': 'Unavailable: the learner data could not be read'}


def test_troubleshoot_endpoint_shows_the_section_first_and_writes_nothing(params, tmp_path):
  from openpilot.starpilot.galaxy.server import make_server
  cp = cp_for(IONIQ)
  save_car(params, cp)
  save_cache(params, learned_event(cp, PARTIAL))
  Path(params.get_param_path('CarParamsPrevRoute')).write_bytes(b'bad')
  params_dir = Path(params.get_param_path(CACHE)).parent
  before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in params_dir.iterdir() if path.is_file()}

  class NoMessages:
    seen, valid, alive, logMonoTime, updated = {}, {}, {}, {}, {}
    def update(self, timeout=0):
      pass

  settings = SettingsGateway(params, LiveContextSource(params, NoMessages()))
  settings.diagnostics = lambda: {'schemaVersion': 1, 'sections': [{'title': 'Existing', 'rows': []}]}
  server = make_server(port=0, parked=lambda: True, settings=settings)
  thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
  thread.start()
  try:
    connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)
    connection.request('GET', '/api/auth/session')
    response = connection.getresponse()
    response.read()
    cookie = (response.getheader('Set-Cookie') or '').split(';')[0]
    connection.request('GET', '/api/troubleshoot', headers={'Cookie': cookie})
    response = connection.getresponse()
    body = json.loads(response.read())
    assert response.status == 200, body
  finally:
    server.shutdown()
    thread.join(2)
    server.server_close()
  assert [section['title'] for section in body['sections']] == [torque_learner_status.TITLE, 'Existing']
  assert body['sections'][0]['rows'][0]['value'].startswith('Learning, ')
  after = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in params_dir.iterdir() if path.is_file()}
  assert after == before
