"""Engagement spans, stops and thumbnails read from a segment's qlog for the route player."""

import bz2
import json
from types import SimpleNamespace

import pytest

from openpilot.starpilot.galaxy import route_timeline

ROUTE = '00000042--abcdef1234'


def _state(enabled, active, alert='normal', state=None):
  state = state or ('enabled' if active else 'preEnabled' if enabled else 'disabled')
  return SimpleNamespace(enabled=enabled, active=active, alertStatus=alert, state=state)


def _aol(enabled):
  return SimpleNamespace(alwaysOnLateralEnabled=enabled)


def _car(steering_pressed, standstill=False):
  return SimpleNamespace(steeringPressed=steering_pressed, standstill=standstill)


def _events(start_ns, *timed):
  # initData carries the route start; the sentinel after it is the segment's t=0.
  return [(1, 'initData', None), (start_ns, 'sentinel', None), *[(start_ns + int(t * 1e9), w, m) for t, w, m in timed]]


def test_summarize_starts_at_the_sentinel_and_splits_spans_on_state_and_alert_changes():
  timeline, thumbnail, late = route_timeline.summarize(_events(
    2433_000_000_000,
    (-1.5, 'selfdriveState', _state(False, False)),
    (0.5, 'selfdriveState', _state(False, False)),
    (4.8, 'thumbnail', SimpleNamespace(thumbnail=b'\xff\xd8first')),
    (10.0, 'selfdriveState', _state(True, True)),
    (20.0, 'selfdriveState', _state(True, True)),
    (30.0, 'selfdriveState', _state(True, True, state='overriding')),
    (40.0, 'selfdriveState', _state(True, True, 'userPrompt')),
    (45.0, 'selfdriveState', _state(True, True, 'critical')),
    (50.0, 'selfdriveState', _state(True, True)),
    (59.9, 'selfdriveState', _state(True, True)),
    (59.95, 'thumbnail', SimpleNamespace(thumbnail=b'\xff\xd8second')),
  ))

  assert timeline == {'thumbnailAt': 4.8, 'startedAt': None, 'spans': [
    [0.0, 10.0, 'disengaged', 0, False],
    [10.0, 30.0, 'engaged', 0, False],
    [30.0, 40.0, 'overriding', 0, False],
    [40.0, 45.0, 'engaged', 1, False],
    [45.0, 50.0, 'engaged', 2, False],
    [50.0, 59.9, 'engaged', 0, False],
  ]}
  assert thumbnail == b'\xff\xd8first'
  # The next minute's, written just before the rotation.
  assert late == (59.95, b'\xff\xd8second')


def test_summarize_draws_aol_only_steered_aol_and_preenabled():
  timeline = route_timeline.summarize(_events(
    5,
    (0.0, 'starpilotCarState', _aol(False)),
    (0.0, 'carState', _car(False)),
    (0.0, 'selfdriveState', _state(False, False)),
    (1.0, 'starpilotCarState', _aol(True)),
    (1.0, 'selfdriveState', _state(False, False)),
    (2.0, 'carState', _car(True)),
    (2.0, 'selfdriveState', _state(False, False)),
    (3.0, 'carState', _car(False)),
    (3.0, 'selfdriveState', _state(False, False)),
    (4.0, 'selfdriveState', _state(False, False)),  # flags carried from the latest messages
    (5.0, 'selfdriveState', _state(True, False)),  # preEnabled
    (6.0, 'selfdriveState', _state(True, True)),  # engaged wins over AOL
    (7.0, 'carState', _car(True)),
    (7.0, 'selfdriveState', _state(True, True)),  # steering while engaged without an override state: engaged
    (7.5, 'selfdriveState', _state(True, True, state='overriding')),  # overriding wins over AOL
    (8.0, 'starpilotCarState', _aol(False)),
    (8.0, 'selfdriveState', _state(False, False)),
    (9.0, 'selfdriveState', _state(False, False)),
  ))[0]

  assert timeline['spans'] == [
    [0.0, 1.0, 'disengaged', 0, False],
    [1.0, 2.0, 'aol', 0, False],
    [2.0, 3.0, 'overriding', 0, False],
    [3.0, 5.0, 'aol', 0, False],
    [5.0, 7.5, 'engaged', 0, False],
    [7.5, 8.0, 'overriding', 0, False],
    [8.0, 9.0, 'disengaged', 0, False],
  ]


def test_summarize_classifies_states_logged_before_the_minutes_first_aol_message_with_it():
  # Each qlog starts fresh; a selfdriveState can come before the first starpilotCarState of the minute.
  timeline = route_timeline.summarize(_events(
    5,
    (0.0, 'selfdriveState', _state(False, False)),
    (0.05, 'selfdriveState', _state(False, False)),
    (0.08, 'starpilotCarState', _aol(True)),
    (0.1, 'selfdriveState', _state(False, False)),
    (1.0, 'selfdriveState', _state(False, False)),
  ))[0]
  assert timeline['spans'] == [[0.0, 1.0, 'aol', 0, False]]


def test_summarize_reads_aol_from_the_axis_state_of_7_0_drives():
  # 7.0 logs the old starpilotCarState flag as false. The first axis state stands for the states before it.
  def axis(active):
    return SimpleNamespace(lateralActive=active)

  timeline = route_timeline.summarize(_events(
    5,
    (0.0, 'starpilotCarState', _aol(False)),
    (0.0, 'carState', _car(False)),
    (0.0, 'selfdriveState', _state(False, False)),
    (0.05, 'aolAxisState', axis(True)),
    (0.1, 'selfdriveState', _state(False, False)),
    (1.0, 'starpilotCarState', _aol(False)),
    (2.0, 'carState', _car(True)),
    (2.0, 'selfdriveState', _state(False, False)),
    (3.0, 'carState', _car(False, standstill=True)),
    (3.0, 'selfdriveState', _state(False, False)),  # still on while stopped
    (4.0, 'carState', _car(False)),
    (4.0, 'aolAxisState', axis(False)),
    (4.0, 'selfdriveState', _state(False, False)),
    (5.0, 'aolAxisState', axis(True)),
    (5.0, 'selfdriveState', _state(True, True)),  # engaged wins
    (6.0, 'selfdriveState', _state(True, True)),
  ))[0]
  assert timeline['spans'] == [
    [0.0, 2.0, 'aol', 0, False],
    [2.0, 3.0, 'overriding', 0, False],
    [3.0, 4.0, 'aol', 0, True],
    [4.0, 5.0, 'disengaged', 0, False],
    [5.0, 6.0, 'engaged', 0, False],
  ]


def test_summarize_without_aol_messages_ignores_steering_while_disengaged():
  timeline = route_timeline.summarize(_events(
    5, (0.0, 'carState', _car(True)), (0.0, 'selfdriveState', _state(False, False)), (1.0, 'selfdriveState', _state(False, False))))[0]
  assert timeline['spans'] == [[0.0, 1.0, 'disengaged', 0, False]]


def test_summarize_splits_spans_on_standstill_and_keeps_the_state():
  timeline = route_timeline.summarize(_events(
    5,
    (0.0, 'starpilotCarState', _aol(False)),
    (0.0, 'carState', _car(False)),
    (0.0, 'selfdriveState', _state(True, True)),
    (1.0, 'carState', _car(False, standstill=True)),
    (1.0, 'selfdriveState', _state(True, True)),
    (2.0, 'selfdriveState', _state(True, True, 'userPrompt')),  # an alert at a stop is its own span, still stopped
    (3.0, 'selfdriveState', _state(False, False)),
    (4.0, 'carState', _car(False)),
    (4.0, 'selfdriveState', _state(False, False)),
    (5.0, 'selfdriveState', _state(False, False)),
  ))[0]
  assert timeline['spans'] == [
    [0.0, 1.0, 'engaged', 0, False],
    [1.0, 2.0, 'engaged', 0, True],
    [2.0, 3.0, 'engaged', 1, True],
    [3.0, 4.0, 'disengaged', 0, True],
    [4.0, 5.0, 'disengaged', 0, False],
  ]


def test_summarize_gives_states_before_the_minutes_first_car_state_its_standstill_and_keeps_each_states_own():
  # Stopped across the minute boundary: a state logged before the minute's first carState must not read as moving
  # (it would split the stop in two on the page). States waiting for starpilotCarState keep their own standstill.
  timeline = route_timeline.summarize(_events(
    5,
    (0.0, 'selfdriveState', _state(True, True)),
    (0.03, 'carState', _car(False, standstill=True)),
    (0.05, 'selfdriveState', _state(True, True)),
    (0.1, 'carState', _car(False)),
    (0.15, 'selfdriveState', _state(True, True)),
    (0.5, 'starpilotCarState', _aol(False)),
    (1.0, 'selfdriveState', _state(True, True)),
  ))[0]
  assert timeline['spans'] == [[0.0, 0.15, 'engaged', 0, True], [0.15, 1.0, 'engaged', 0, False]]


def test_summarize_gives_states_before_the_minutes_first_car_state_its_steering():
  # AOL on and the driver steering from the minute's start: no teal sliver before the first carState.
  timeline = route_timeline.summarize(_events(
    5,
    (0.0, 'selfdriveState', _state(False, False)),
    (0.03, 'carState', _car(True)),
    (0.05, 'selfdriveState', _state(False, False)),
    (0.5, 'starpilotCarState', _aol(True)),
    (1.0, 'selfdriveState', _state(False, False)),
  ))[0]
  assert timeline['spans'] == [[0.0, 1.0, 'overriding', 0, False]]


def test_summarize_without_aol_messages_keeps_each_states_own_standstill():
  # From before StarPilot: everything waits to the end, but a stop that ended mid-minute stays where it was.
  timeline = route_timeline.summarize(_events(
    5,
    (0.0, 'carState', _car(False)),
    (0.0, 'selfdriveState', _state(True, True)),
    (10.0, 'carState', _car(False, standstill=True)),
    (10.0, 'selfdriveState', _state(True, True)),
    (20.0, 'selfdriveState', _state(True, True)),
  ))[0]
  assert timeline['spans'] == [[0.0, 10.0, 'engaged', 0, False], [10.0, 20.0, 'engaged', 0, True]]


@pytest.mark.parametrize('events', [[], [(1, 'initData', None)], _events(5, (1.0, 'carState', _car(True)))])
def test_summarize_without_state_or_thumbnail_is_empty(events):
  assert route_timeline.summarize(events) == ({'spans': [], 'thumbnailAt': None, 'startedAt': None}, None, None)


@pytest.mark.parametrize(('seconds', 'own', 'late'), [(0.3, b't', None), (29.9, b't', None), (30.0, None, (30.0, b't')), (59.97, None, (59.97, b't'))])
def test_summarize_takes_a_thumbnail_30_s_or_more_in_as_the_next_minutes(seconds, own, late):
  timeline, thumbnail, late_thumbnail = route_timeline.summarize(_events(5, (seconds, 'thumbnail', SimpleNamespace(thumbnail=b't'))))
  assert (thumbnail, late_thumbnail) == (own, late)
  assert timeline['thumbnailAt'] == (seconds if own else None)

def _clock(seconds):
  return SimpleNamespace(wallTimeNanos=int(seconds * 1e9))


def test_summarize_takes_the_segments_start_from_the_latest_valid_clock():
  timeline = route_timeline.summarize(_events(
    5_000_000_000, (1.0, 'clocks', _clock(1000)), (2.0, 'clocks', _clock(1_790_000_002)), (30.0, 'clocks', _clock(1_790_003_630))))[0]
  assert timeline['startedAt'] == 1_790_003_600.0


def test_summarize_ignores_a_clock_that_was_never_set():
  assert route_timeline.summarize(_events(5, (1.0, 'clocks', _clock(1000))))[0]['startedAt'] is None


def _segment(root, number, qlog='qlog.zst', data=b'qlog'):
  segment = root / f'{ROUTE}--{number}'
  segment.mkdir(parents=True, exist_ok=True)
  (segment / qlog).write_bytes(data)
  return segment


def _thumbnail_events(*thumbnails):
  return _events(5, *[(seconds, 'thumbnail', SimpleNamespace(thumbnail=data)) for seconds, data in thumbnails])


def _parse_with(tmp_path, monkeypatch, qlogs, number):
  """parse() of a segment with fake qlogs {segment number: events, or an exception to raise}."""
  reads = []

  def read_events(source):
    reads.append(int(source.name.rsplit('--', 1)[1]))
    events = qlogs[reads[-1]]
    if isinstance(events, Exception):
      raise events
    return events
  monkeypatch.setattr(route_timeline, 'read_events', read_events)
  for present in qlogs:
    _segment(tmp_path / 'recordings', present)
  out = tmp_path / 'out'
  out.mkdir()
  route_timeline.parse(tmp_path / 'recordings', f'{ROUTE}--{number}', out)
  thumbnail = out / 'thumbnail.jpg'
  timeline = json.loads((out / 'timeline.json').read_text())
  assert not list(out.glob('*.partial'))
  return timeline['thumbnailAt'], thumbnail.read_bytes() if thumbnail.exists() else None, reads


def test_a_minute_without_its_thumbnail_takes_it_from_the_end_of_the_previous_qlog(tmp_path, monkeypatch):
  qlogs = {11: _thumbnail_events((0.3, b'eleven'), (59.97, b'twelve')), 12: _thumbnail_events()}
  assert _parse_with(tmp_path, monkeypatch, qlogs, 12) == (0.0, b'twelve', [12, 11])


def test_a_minute_with_its_own_thumbnail_reads_no_other_qlog(tmp_path, monkeypatch):
  qlogs = {12: _thumbnail_events((4.8, b'own')), 13: _thumbnail_events((4.8, b'thirteen'), (59.9, b'late'))}
  assert _parse_with(tmp_path, monkeypatch, qlogs, 13) == (4.8, b'thirteen', [13])


@pytest.mark.parametrize('qlogs', [
  {0: _thumbnail_events()},
  {4: _thumbnail_events()},  # the previous segment is gone
  {3: ValueError('corrupt'), 4: _thumbnail_events()},
  {3: _thumbnail_events((0.3, b'own only')), 4: _thumbnail_events()},
])
def test_a_minute_without_a_thumbnail_anywhere_has_none(tmp_path, monkeypatch, qlogs):
  assert _parse_with(tmp_path, monkeypatch, qlogs, max(qlogs))[:2] == (None, None)


@pytest.mark.parametrize('qlogs', [
  {0: _thumbnail_events((59.01, b'late'))},
  {3: _thumbnail_events((0.3, b'own only')), 4: _thumbnail_events((59.01, b'late'))},
])
def test_a_minute_with_none_of_its_own_falls_back_to_the_next_minutes_from_its_end(tmp_path, monkeypatch, qlogs):
  assert _parse_with(tmp_path, monkeypatch, qlogs, max(qlogs))[:2] == (59.01, b'late')


def synthetic_qlog(cut=0, thumbnails=(50,), wall=1_790_000_000):
  """A minute of drive: AOL 2-8 s (steered 4-5), engaged from 10 s, stopped 12-25, overriding 30-35, critical 50-52."""
  from openpilot.cereal import log
  import zstandard
  messages = []

  def event(seconds, which):
    message = log.Event.new_message()
    message.logMonoTime = int(seconds * 1e9)
    messages.append(message)
    return message.init(which)

  event(32.0, 'initData')
  event(2400.0, 'sentinel')
  event(2401.0, 'clocks').wallTimeNanos = (wall + 1) * 10**9
  for tenth in range(600):
    at = 2400.0 + tenth / 10
    event(at, 'starpilotCarState').alwaysOnLateralEnabled = 20 <= tenth < 80
    car = event(at, 'carState')
    car.steeringPressed = 40 <= tenth < 50 or 300 <= tenth < 350
    car.standstill = 120 <= tenth < 250
    state = event(at, 'selfdriveState')
    state.enabled = state.active = tenth >= 100
    state.state = 'overriding' if 300 <= tenth < 350 else 'enabled' if tenth >= 100 else 'disabled'
    state.alertStatus = 'critical' if 500 <= tenth < 520 else 'normal'
    if tenth in thumbnails:
      event(at, 'thumbnail').thumbnail = b'\xff\xd8synthetic' + str(tenth).encode()
  raw = b''.join(message.to_bytes() for message in messages)
  return raw[:len(raw) - cut], zstandard.ZstdCompressor().compress(raw[:len(raw) - cut])


# Cut 7 bytes: power lost mid-message. The partial last message is dropped and the rest is kept.
@pytest.mark.parametrize(('cut', 'last_end', 'name'), [(0, 59.9, 'qlog.zst'), (7, 59.8, 'qlog.zst'), (0, 59.9, 'qlog.bz2')])
def test_main_parses_real_logs_and_keeps_going_after_a_bad_one(tmp_path, cut, last_end, name):
  raw, compressed = synthetic_qlog(cut)
  _segment(tmp_path, 0, name, compressed if name.endswith('zst') else bz2.compress(raw))
  _segment(tmp_path, 1, name, b'not a log')
  _segment(tmp_path, 2, name, compressed if name.endswith('zst') else bz2.compress(raw))
  pairs = []
  for number in range(3):
    (tmp_path / f'out{number}').mkdir()
    pairs += [f'{ROUTE}--{number}', str(tmp_path / f'out{number}')]

  assert route_timeline.main([str(tmp_path), *pairs]) == 0
  assert not (tmp_path / 'out1' / 'timeline.json').exists()
  for out in ('out0', 'out2'):
    assert (tmp_path / out / 'thumbnail.jpg').read_bytes() == b'\xff\xd8synthetic50'
    assert json.loads((tmp_path / out / 'timeline.json').read_text()) == {'thumbnailAt': 5.0, 'startedAt': 1_790_000_000.0, 'spans': [
      [0.0, 2.0, 'disengaged', 0, False],
      [2.0, 4.0, 'aol', 0, False],
      [4.0, 5.0, 'overriding', 0, False],
      [5.0, 8.0, 'aol', 0, False],
      [8.0, 10.0, 'disengaged', 0, False],
      [10.0, 12.0, 'engaged', 0, False],
      [12.0, 25.0, 'engaged', 0, True],
      [25.0, 30.0, 'engaged', 0, False],
      [30.0, 35.0, 'overriding', 0, False],
      [35.0, 50.0, 'engaged', 0, False],
      [50.0, 52.0, 'engaged', 2, False],
      [52.0, last_end, 'engaged', 0, False],
    ]}


def test_main_fails_when_the_requested_log_cannot_be_read(tmp_path):
  _segment(tmp_path, 0, data=b'not a log')
  (tmp_path / 'out').mkdir()
  assert route_timeline.main([str(tmp_path), f'{ROUTE}--0', str(tmp_path / 'out')]) == 1
