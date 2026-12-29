"""A started trial is judged on its own drive, however many drives happen before a review finishes.

Real startup selection, claim, queue, review and storage. Recordings are declared unit observations.
"""

from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from openpilot.common.params import Params
from openpilot.starpilot.flm import offroad_worker as worker
from openpilot.starpilot.flm.learned_lifecycle import decode
from openpilot.starpilot.flm.offroad_cache import MAX_CHECKPOINTS, AssessmentCache, directory_for_params
from openpilot.starpilot.flm.offroad_processor import CompletedAssessment
from openpilot.starpilot.flm.offroad_quality import from_configuration
from openpilot.starpilot.flm.offroad_route import MAX_ANALYSIS_SECONDS, PartialRouteReceipt, RouteInputCancelled, RouteInputError, RouteReceipt
from openpilot.starpilot.flm.offroad_runtime import configure
from openpilot.starpilot.flm.offroad_store import KEY, MAX_BYTES, RouteStorage
from openpilot.starpilot.flm.offroad_surface import REVISION, stop_marker
from openpilot.starpilot.flm.tests import test_offroad_coordinate_policy as fixtures
from openpilot.starpilot.flm.tests.test_offroad_backend import scope, trial as declared_trial, values
from openpilot.starpilot.saved_source import read_saved


def name(number):
  return f'{number:08x}--aaaaaaaaaa'


def better():
  return fixtures.TestComparableNextDriveOutcomes.documents()[1].stable_groups


def worse():
  groups = better()
  groups[0]['cohorts'][0]['heldout']['error_reversal_hz'] = 2.0
  return groups


class Car:
  """One car with a saved trial, configured after drive 1."""

  def __init__(self, directory):
    self.root = directory
    self.params = Params(directory)
    self.cache = AssessmentCache(directory_for_params(self.params))
    document = dict(fixtures.TestComparableNextDriveOutcomes.documents()[0], configured_after_route=name(1))
    self.trial_values, self.previous = document['values'], values()
    self.change = {'parameter': document['parameter'], 'delta': document['delta']}
    row = {'scope': scope().document(), 'values': self.trial_values, 'previous': self.previous, 'route_sha256s': [f'{1:064x}'],
           'source_start_ns': 1, 'source_end_ns': 2, 'analysis_sha256': self.cache.put(document), 'completed_wall_ns': 101,
           'sequence': 1, 'state': 'ready_for_next_drive'}
    assert RouteStorage(self.params).save(row, expected=None, authorized=lambda: True)
    self.drives, self.starts, self.reviewed, self.largest_queue, self.clock = {}, [], [], 0, 0.0
    self.worker = worker.OffroadWorker(self.params, directory, self.cache, permitted=lambda: True, assessor=self.assess,
      checker=lambda *args, **kwargs: {'qualified': True}, scope_for=lambda cp, params: scope())

  @property
  def row(self):
    return decode(read_saved(self.params, KEY, MAX_BYTES)[0])['routeSurfaces'][scope().key()]

  @property
  def reason(self):
    return self.cache.get(self.row['analysis_sha256']).get('reason')

  def stop(self):
    return ({'reason': stop_marker(scope().key(), self.trial_values, 'gross_tracking_or_oscillation_worse')},)

  def drive(self, number, *, current_route=None, groups=(), stops=(), recording='complete', completed=None):
    """Start the car, steer with whatever startup allows, park. True if a trial steered."""
    row = self.row
    self.params.put('CurrentRoute', name(number) if current_route is None else current_route, block=True)
    with (patch('openpilot.starpilot.flm.offroad_runtime.configuration_data', return_value=(scope(), (), ())),
          patch('openpilot.starpilot.flm.offroad_runtime.current_scope', return_value=scope())):
      owner, _ = configure(None, None, SimpleNamespace(), self.params, manual_status='not_configured')
      guard = from_configuration(None, self.params, self.cache.directory, vehicle_session=f'{number:032x}')
    trial = row['state'] == 'ready_for_next_drive' and owner is not None
    if trial:
      assert guard.stopped is None and guard.start_trial() is True, 'A permitted trial must be able to start'
      assert row['analysis_sha256'] not in self.starts, 'A trial steered twice'
      self.starts.append(row['analysis_sha256'])
    self.drives[number] = {'groups': groups, 'stops': stops, 'recording': recording, 'completed': completed or 100 + number}
    return trial

  def inventory(self):
    routes = [{'routeId': name(n), 'segments': [{'segmentName': name(n) + '--0', 'files': {'rlog': drive['recording'] != 'log_missing'}}]}
              for n, drive in self.drives.items() if drive['recording'] in ('complete', 'partial', 'unreadable', 'log_missing', 'too_long')]
    errors = [{'routeId': name(n), 'reason': 'declared bad directory'} for n, drive in self.drives.items() if drive['recording'] == 'bad_directory']
    return {'scanIncomplete': False, 'routes': routes, 'routeErrors': errors}

  def assess(self, params, root, previous, *, permitted, selected_route=None):
    route = selected_route or self.latest()
    number = int(route['routeId'].split('--')[0], 16)
    drive = self.drives[number]
    self.reviewed.append(number)
    if drive['recording'] in ('unreadable', 'bad_directory'):
      raise RouteInputError(route['routeId'], 'declared unreadable recording')
    if drive['recording'] == 'too_long':
      self.clock += MAX_ANALYSIS_SECONDS + 1
      raise RouteInputCancelled('declared time limit')
    assert drive['recording'] != 'log_missing' or not route['segments'], 'A gap must never be read as a complete recording'
    kind = PartialRouteReceipt if drive['recording'] in ('partial', 'log_missing') else RouteReceipt
    receipt = kind(route['routeId'], f'{number:064x}', ((name(number), f'{number:064x}', 1),), scope().cp_sha256, 1, 2, drive['completed'], ())
    route = next(row for row in self.inventory()['routes'] if row['routeId'] == route['routeId'])
    result = CompletedAssessment(receipt, (), {}, SimpleNamespace(carFingerprint='declared-unit-car'), (), route,
                                 quality_stop_markers=drive['stops'], stable_groups=drive['groups'])
    previous(result.cp)
    return result

  def latest(self):
    return self.inventory()['routes'][-1]

  def review(self, steps=100):
    """Parked reviews until nothing is left to do, or until the next drive interrupts."""
    self.reviewed.clear()
    original = worker.trial_drives_first

    def measured(*args):
      queue, order = original(*args)
      self.largest_queue = max(self.largest_queue, len(queue))
      assert queue[0] == self.latest() and sorted(map(str, queue)) == sorted(map(str, order))
      return queue, order

    result = None
    with (patch.object(worker, 'latest_route', side_effect=lambda *args, **kwargs: self.latest()),
          patch.object(worker, 'route_inventory', side_effect=lambda root: self.inventory()),
          patch.object(worker, 'trial_drives_first', measured),
          patch.object(worker, 'time', SimpleNamespace(monotonic=lambda: self.clock)),
          patch('openpilot.starpilot.flm.offroad_partial.partial_inventory',
                side_effect=lambda root, route, **kwargs: next(r for r in self.inventory()['routes'] if r['routeId'] == route))):
      for _ in range(steps):
        before = len(self.reviewed)
        try:
          result = self.worker.run_once()
        except (RouteInputError, ValueError) as error:
          self.worker.record_failure(error)
          assert steps < 100 or isinstance(error, (RouteInputError, RouteInputCancelled)), error
        if len(self.reviewed) == before:
          return result
    assert steps < 100, 'Reviews never finished'
    return result


class TestTrialDriveReview(unittest.TestCase):
  def setUp(self):
    temporary = tempfile.TemporaryDirectory()
    self.addCleanup(temporary.cleanup)
    self.car = Car(temporary.name)

  def assert_rolled_back(self, reason, *, retry):
    row = self.car.row
    self.assertEqual((row['state'], self.car.reason), ('rolled_back', reason))
    self.assertEqual(row['values'], self.car.previous)
    self.assertEqual(worker.rejected_trial_change(self.car.cache, row, self.car.change), not retry)

  def test_driving_again_before_the_review_keeps_the_trial_and_judges_its_own_drive(self):
    for groups, state in ((better(), 'accepted_after_drive'), (worse(), 'rolled_back')):
      with self.subTest(state=state), tempfile.TemporaryDirectory() as directory:
        car = Car(directory)
        self.assertTrue(car.drive(2, groups=groups))
        self.assertFalse(car.drive(3), 'The started trial is not applied to another drive')
        self.assertFalse(car.drive(4))
        result = car.review()
        self.assertEqual(car.reviewed[0], 2, 'The trial drive is reviewed before newer drives')
        self.assertEqual(car.row['state'], state)
        self.assertEqual(car.row['values'], car.trial_values if state == 'accepted_after_drive' else car.previous)
        self.assertEqual(len(car.starts), 1)
        self.assertEqual(result['completed_route'], name(4))
        self.assertTrue(result['source_is_latest'])

  def test_a_trial_drive_older_than_the_recent_drives_is_still_reviewed_first(self):
    self.assertTrue(self.car.drive(2, groups=better()))
    for number in range(3, 20):
      self.assertFalse(self.car.drive(number))
    result = self.car.review()
    self.assertEqual(self.car.reviewed[0], 2)
    self.assertEqual(self.car.row['state'], 'accepted_after_drive')
    self.assertEqual(self.car.largest_queue, MAX_CHECKPOINTS, 'More would evict each other and never finish')
    self.assertEqual(result['completed_route'], name(19))

  def test_an_interrupted_review_decides_nothing(self):
    self.car.drive(2, groups=better())
    saved = self.car.row
    for number in range(3, 7):
      with patch.object(self.car.worker, 'assessor', side_effect=ValueError('declared interruption')):
        with patch.object(self.car.worker, 'record_failure'):
          self.car.review(steps=1)
      self.assertFalse(self.car.drive(number))
      self.assertEqual(self.car.row, saved)
    self.car.review()
    self.assertEqual(self.car.row['state'], 'accepted_after_drive')

  def test_drives_before_the_trial_drive_never_resolve_or_count(self):
    saved = self.car.row
    outcome = worker.review_without_trial_drive(saved, {'configured_after_route': name(1)}, name(3),
      SimpleNamespace(route_id=name(2), completed_wall_ns=10**6), withdrawn=False, is_latest=False, unreviewed=[])
    self.assertEqual((outcome['outcome'], outcome['reason']), ('pending', 'trial_drive_waiting_for_review'))
    self.assertFalse(outcome['counts_as_new_drive'])
    for clock in (saved['completed_wall_ns'] - 1, saved['completed_wall_ns']):
      outcome = worker.review_without_trial_drive(saved, {}, None, SimpleNamespace(route_id=name(9), completed_wall_ns=clock), withdrawn=True,
                                                   is_latest=True, unreviewed=[])
      self.assertEqual(outcome['outcome'], 'pending')

  def test_an_unjudged_trial_waits_for_unreviewed_drives_unless_a_stop_is_known(self):
    # A trial without any recorded drive or boundary may be in every unreviewed drive.
    for trial, trial_route in (({}, None), ({'configured_after_route': name(1)}, None), ({'configured_after_route': name(1)}, name(2))):
      for withdrawn, reason in ((False, 'trial_drive_waiting_for_review'), (True, 'onroad_quality_guard_withdrew_map')):
        with self.subTest(trial=trial, trial_route=trial_route, withdrawn=withdrawn):
          outcome = worker.review_without_trial_drive(self.car.row, trial, trial_route, SimpleNamespace(route_id=name(4), completed_wall_ns=10**6),
                                                       withdrawn=withdrawn, is_latest=True, unreviewed=[name(3)])
          self.assertEqual(outcome['reason'], reason)

  def test_an_inconclusive_trial_drive_allows_one_more_start_only_after_its_review(self):
    self.assertTrue(self.car.drive(2))
    self.assertFalse(self.car.drive(3))
    self.car.review()
    self.assertEqual(self.car.row['state'], 'ready_for_next_drive')
    self.assertEqual(self.car.cache.get(self.car.row['analysis_sha256'])['inconclusive_drives'], 1, 'Only the trial drive counts')
    self.assertTrue(self.car.drive(4, groups=better()))
    self.assertFalse(self.car.drive(5))
    self.car.review()
    self.assertEqual(self.car.row['state'], 'accepted_after_drive')
    self.assertEqual(len(set(self.car.starts)), 2)

  def test_a_trial_drive_that_cannot_be_reviewed_restores_the_prior_tune_and_may_be_retried(self):
    for recording in ('missing', 'unreadable', 'bad_directory', 'partial'):
      with self.subTest(recording=recording), tempfile.TemporaryDirectory() as directory:
        self.car = Car(directory)
        self.car.drive(2, groups=better(), recording=recording)
        if recording in ('unreadable', 'partial'):
          self.car.review()
          self.assertEqual(self.car.row['state'], 'ready_for_next_drive', 'Its own failed review decides nothing')
        self.assertFalse(self.car.drive(3, groups=better()))
        self.car.review()
        self.assert_rolled_back('trial_drive_never_reviewed', retry=True)
        self.assertEqual(self.car.cache.get(self.car.row['analysis_sha256'])['comparisons'], [])

  def test_a_claim_without_a_usable_drive_name_cannot_be_judged_on_another_drive(self):
    for current_route in ('', 'not-a-local-route'):
      with self.subTest(current_route=current_route), tempfile.TemporaryDirectory() as directory:
        self.car = Car(directory)
        self.assertTrue(self.car.drive(2, current_route=current_route, groups=better()), 'A missing name never blocks the start')
        self.assertFalse(self.car.drive(3))
        self.car.review()
        self.assert_rolled_back('trial_drive_never_reviewed', retry=True)

  def test_a_damaged_claim_still_blocks_a_second_start(self):
    self.car.drive(2, groups=better())
    (self.car.cache.directory / f"trial-{self.car.row['analysis_sha256']}.json").write_bytes(b'{')
    self.assertFalse(self.car.drive(3))
    self.car.review()
    self.assert_rolled_back('trial_drive_never_reviewed', retry=True)

  def test_a_real_stop_in_the_trial_drive_still_rolls_back_and_blocks_a_retry(self):
    self.car.drive(2, groups=better(), stops=self.car.stop())
    self.car.drive(3)
    self.car.review()
    self.assert_rolled_back('onroad_quality_guard_withdrew_map', retry=False)

  def test_a_real_stop_seen_only_in_an_unfinished_recording_still_blocks_a_retry(self):
    self.car.drive(2, recording='partial', stops=self.car.stop())
    self.car.review()
    self.assertEqual(self.car.row['state'], 'ready_for_next_drive')
    self.car.drive(3)
    self.car.review()
    self.assert_rolled_back('onroad_quality_guard_withdrew_map', retry=False)

  def test_a_recorder_restart_during_the_trial_keeps_the_first_name_and_a_later_stop(self):
    # One trip, two recordings. The claim names the first; the stop is only in the second.
    self.car.drive(2)
    self.car.drives[3] = dict(self.car.drives[2], completed=103, stops=self.car.stop())
    self.assertEqual(self.car.cache.trial_route(self.car.row['analysis_sha256']), name(2))
    self.car.review()
    self.assertEqual(self.car.reviewed[0], 2)
    self.assertEqual(self.car.row['state'], 'rolled_back')
    self.assertEqual(self.car.reason, 'onroad_quality_guard_withdrew_map')

  def test_a_real_stop_in_another_unreviewed_drive_still_blocks_a_retry(self):
    # An old or damaged claim names no drive, so the stop is found only by reviewing every possible drive.
    self.car.drive(2, current_route='', stops=self.car.stop())
    self.car.drive(3)
    self.car.drive(4)
    self.car.review()
    self.assert_rolled_back('onroad_quality_guard_withdrew_map', retry=False)
    # The recorder restarted mid-trial: the named recording is lost and the stop is in the second one.
    for recording in ('missing', 'partial', 'unreadable'):
      with self.subTest(recording=recording), tempfile.TemporaryDirectory() as directory:
        self.car = Car(directory)
        self.car.drive(2, recording=recording)
        self.car.drives[3] = {'groups': (), 'stops': self.car.stop(), 'recording': 'complete', 'completed': 103}
        self.car.drive(4)
        self.car.review()
        self.assert_rolled_back('onroad_quality_guard_withdrew_map', retry=False)

  def test_a_trial_drive_with_a_missing_log_still_reports_its_stop_but_is_never_judged(self):
    for stopped in (True, False):
      with self.subTest(stopped=stopped), tempfile.TemporaryDirectory() as directory:
        self.car = Car(directory)
        self.car.drive(2, groups=better(), recording='log_missing', stops=self.car.stop() if stopped else ())
        self.car.drive(3)
        self.car.review()
        self.assertEqual(self.car.reviewed[0], 2)
        self.assert_rolled_back('onroad_quality_guard_withdrew_map' if stopped else 'trial_drive_never_reviewed', retry=not stopped)

  def test_a_trial_drive_too_long_to_review_does_not_block_newer_drives(self):
    self.car.drive(2, groups=better(), recording='too_long')
    self.car.drive(3)
    self.car.review()
    self.assertEqual(self.car.reviewed[:2], [2, 3])
    self.assert_rolled_back('trial_drive_never_reviewed', retry=True)

  def test_a_bad_newer_drive_cannot_leave_a_lost_trial_waiting(self):
    for lost in ('missing', 'partial'):
      for recording in ('too_long', 'unreadable', 'partial', 'bad_directory'):
        with self.subTest(lost=lost, recording=recording), tempfile.TemporaryDirectory() as directory:
          self.car = Car(directory)
          self.car.drive(2, groups=better(), recording=lost)
          self.car.drive(3, recording=recording)
          self.car.drive(4)
          self.car.review()
          self.assert_rolled_back('trial_drive_never_reviewed', retry=True)
    # The recorder restarted mid-trial, and the second recording is partial but holds the stop.
    self.car = Car(self.enterContext(tempfile.TemporaryDirectory()))
    self.car.drive(2, recording='missing')
    self.car.drives[3] = {'groups': (), 'stops': self.car.stop(), 'recording': 'partial', 'completed': 103}
    self.car.drive(4)
    self.car.review()
    self.assert_rolled_back('onroad_quality_guard_withdrew_map', retry=False)

  def test_a_drive_too_long_to_review_does_not_block_older_drives_without_a_trial(self):
    self.car.drive(2, groups=better())
    self.car.review()
    self.assertEqual(self.car.row['state'], 'accepted_after_drive')
    self.car.drive(3)
    self.car.drive(4, recording='too_long')
    self.car.review()
    self.assertEqual(self.car.reviewed.count(4), 1)
    self.assertIn(3, self.car.reviewed)

  def test_a_drive_too_long_to_review_is_not_read_again_for_new_evidence(self):
    self.car.drive(2, groups=better())
    self.car.review()
    self.car.drive(3)
    self.car.drive(4, recording='too_long')
    # Every completed review adds evidence, which normally refreshes the latest drive's review.
    self.car.worker.evidence_bank = SimpleNamespace(revision=lambda: str(sum(number != 4 for number in self.car.reviewed)))
    self.car.worker.assessor = lambda *args, evidence_bank, history_identity, **kwargs: self.car.assess(*args, **kwargs)
    self.car.review()
    self.assertEqual(self.car.reviewed, [4, 3])

  def test_another_setups_undecided_trial_does_not_let_an_older_drive_overrule_the_latest(self):
    now = replace(scope(), controller_revision='updated-controller')
    record = declared_trial()
    before = record['before']
    group = {'original_metadata': {'route_values': tuple(values().items()), 'route_revision': REVISION, 'controller_mode': 'starpilot',
                                   'route_scope': now.key()},
             'original_context_sha256': 'f' * 64, 'original_tracking_context_sha256': 'f' * 64,
             'selected_original_windows': record['gross_baseline'],
             'cohorts': [{'cohort': 'declared', 'whole_windows': 6, 'training': dict(before['training'], reference_rms=.05),
                          'heldout': dict(before['heldout'], reference_rms=.05),
                          'proposal': {'parameter': 'center_taper_max', 'delta': .01, 'values': values(.01)}}]}
    for recording in ('missing', 'complete'):
      for refused in (True, False):
        with self.subTest(recording=recording, refused=refused), tempfile.TemporaryDirectory() as directory:
          car = Car(directory)
          car.drive(2, recording=recording)
          for number in (3, 4, 5):
            car.drives[number] = {'groups': (), 'stops': (), 'recording': 'complete', 'completed': 100 + number}
          car.worker.scope_for = lambda cp, params: now
          car.worker.assessor = lambda *args, car=car, **kwargs: replace(car.assess(*args, **kwargs), groups=(group,))
          checked = []

          def check(assessment, *args, checked=checked, refused=refused, **kwargs):
            checked.append(assessment.receipt.route_id)
            return {'qualified': not refused, 'windows': []}

          car.worker.checker = check
          car.review()
          row = decode(read_saved(car.params, KEY, MAX_BYTES)[0])['routeSurfaces'].get(now.key())
          self.assertEqual(checked[0], name(5), 'Only the latest drive may start a trial before it is reviewed')
          self.assertEqual(row and row['state'], None if refused else 'ready_for_next_drive')
          self.assertEqual(car.row['state'], 'ready_for_next_drive', 'The other setup is not judged')

  def test_a_cancelled_trial_review_is_retried(self):
    self.car.drive(2, groups=better())
    with patch.object(self.car.worker, 'assessor', side_effect=RouteInputCancelled('declared lost permission')):
      self.car.review(steps=1)
    self.assertEqual(self.car.cache.checkpoints(), [])
    self.car.review()
    self.assertEqual(self.car.row['state'], 'accepted_after_drive')

  def test_a_counter_reset_cannot_leave_a_lost_trial_waiting_forever(self):
    self.car.drive(0x50, recording='missing')
    self.car.drive(0, completed=1000)
    self.car.review()
    self.assert_rolled_back('trial_drive_never_reviewed', retry=True)

  def test_a_newer_trial_drive_of_another_setup_does_not_end_this_trial(self):
    for groups, stopped, reason in ((better(), False, 'independent_actual_tracking_improved'),
                                    (worse(), False, 'next_drive_observed_tracking_worse'),
                                    (better(), True, 'onroad_quality_guard_withdrew_map')):
      with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
        self.car = Car(directory)
        self.car.drive(2, groups=groups, stops=self.car.stop() if stopped else ())
        self.car.drive(3)
        other = replace(scope(), cp_sha256='d' * 64)
        digest = self.car.cache.put({'kind': 'next_drive_trial', 'declared': 'other setup'})
        row = dict(self.car.row, scope=other.document(), analysis_sha256=digest)
        assert RouteStorage(self.car.params).save(row, expected=read_saved(self.car.params, KEY, MAX_BYTES)[0], authorized=lambda: True)
        self.assertTrue(self.car.cache.claim_trial(digest, 'e' * 32, name(3)))
        self.car.review()
        self.assertEqual(self.car.reviewed[0], 3)
        self.assertEqual(self.car.reason, reason)

  def test_a_second_start_is_refused_and_stops_the_map(self):
    self.assertTrue(self.car.drive(2))
    with patch('openpilot.starpilot.flm.offroad_runtime.current_scope', return_value=scope()):
      guard = from_configuration(None, self.car.params, self.car.cache.directory, vehicle_session='f' * 32)
    self.assertIsNone(guard.stopped)
    self.assertFalse(guard.start_trial())

  def test_queue_order_keeps_drives_newest_first_and_reviews_the_latest_last(self):
    routes = [{'routeId': name(n), 'segments': [{'files': {'rlog': 'x'}}]} for n in range(20, 12, -1)]
    with patch.object(worker, 'route_inventory', side_effect=AssertionError('A trial in the queue needs no scan')):
      self.assertEqual(worker.trial_drives_first(Path('/'), routes, set()), (routes, routes))
      newest, order = worker.trial_drives_first(Path('/'), routes, {name(15)})
    self.assertEqual(newest, routes)
    self.assertEqual(order, [routes[5], *routes[1:5], *routes[6:], routes[0]])
    old = {'routeId': name(2), 'segments': [{'files': {'rlog': 'x'}}]}
    with patch.object(worker, 'route_inventory', return_value={'routes': [*routes, old], 'routeErrors': []}):
      newest, order = worker.trial_drives_first(Path('/'), routes, {name(2)})
    self.assertEqual(newest, [*routes[:7], old])
    self.assertEqual(order, [old, *routes[1:7], routes[0]])
    # Stale trials of other setups must not push out the most recent one.
    trials = [{'routeId': name(n), 'segments': [{'files': {'rlog': 'x'}}]} for n in range(2, 11)]
    with patch.object(worker, 'route_inventory', return_value={'routes': [*trials, *routes], 'routeErrors': []}):
      newest, order = worker.trial_drives_first(Path('/'), routes, {route['routeId'] for route in trials})
    self.assertEqual(newest, [routes[0], *reversed(trials[2:])])
    self.assertEqual(order, [*reversed(trials[2:]), routes[0]])


if __name__ == '__main__':
  unittest.main()
