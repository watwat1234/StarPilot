"""Whole-route HLS playback and its timeline: playlists, remux cache, busy and onroad answers, HTTP."""

import http.client
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

import pytest

from openpilot.starpilot.galaxy import route_playback
from openpilot.starpilot.galaxy.access import GalaxyAccessOwner
from openpilot.starpilot.galaxy.drive_history import DriveHistory
from openpilot.starpilot.galaxy.recording_library import RecordingLibrary
from openpilot.starpilot.galaxy.recording_media import (RecordingMediaChanged, RecordingMediaMissing, RecordingMediaUnavailable,
                                                        _ffmpeg_binary)
from openpilot.starpilot.galaxy.route_playback import Onroad, Preparing, RoutePlayback
from openpilot.starpilot.galaxy.server import make_server
from openpilot.starpilot.galaxy.tests.test_recording_media import make_h264
from openpilot.starpilot.galaxy.tests.test_route_timeline import synthetic_qlog

ROUTE = '00000042--abcdef1234'
HEVC = (Path(__file__).with_name('fixtures') / 'tiny-camera.hevc.bin').read_bytes()


def segment_name(number):
  return f'{ROUTE}--{number}'


def make_segment(root, number, *, files=('fcamera.hevc', 'qlog.zst'), locked=False):
  segment = root / segment_name(number)
  segment.mkdir(parents=True, exist_ok=True)
  for name in files:
    (segment / name).write_bytes(HEVC if name.endswith('.hevc') else b'qlog')
  if locked:
    (segment / 'rlog.lock').touch()
  return segment


@pytest.fixture
def recordings(tmp_path):
  root = tmp_path / 'recordings'
  root.mkdir()
  return root


@pytest.fixture
def make_playback(tmp_path, recordings):
  made = []

  def make(parked=lambda: True):
    made.append(RoutePlayback(recordings, parked=parked, cache_root=tmp_path / 'cache'))
    return made[-1]
  yield make
  for playback in made:
    playback.close()


@pytest.fixture
def playback(make_playback):
  return make_playback()


# Playlists


def test_the_low_playlist_lists_segments_in_numeric_order_and_ends_with_the_real_length(recordings, playback):
  for number in (10, 2, 0):
    make_h264(make_segment(recordings, number) / 'qcamera.ts')
  lines = playback.playlist(ROUTE, 'qcamera').splitlines()
  assert lines[:5] == ['#EXTM3U', '#EXT-X-VERSION:3', '#EXT-X-PLAYLIST-TYPE:VOD', '#EXT-X-TARGETDURATION:60', '#EXT-X-MEDIA-SEQUENCE:0']
  assert [line for line in lines if not line.startswith('#')] == [f'../segment/{segment_name(n)}/qcamera/qcamera.ts' for n in (0, 2, 10)]
  assert lines.count('#EXT-X-DISCONTINUITY') == 3
  assert [line for line in lines if line.startswith('#EXTINF')] == ['#EXTINF:60.000,', '#EXTINF:60.000,', '#EXTINF:0.400,']
  assert lines[-1] == '#EXT-X-ENDLIST'


def test_a_full_quality_playlist_maps_an_init_part_per_segment(recordings, playback):
  make_segment(recordings, 0)
  make_segment(recordings, 1)
  lines = playback.playlist(ROUTE, 'fcamera').splitlines()
  base = f'../segment/{segment_name(1)}/fcamera'
  assert '#EXT-X-VERSION:7' in lines
  assert lines[-5:] == ['#EXT-X-DISCONTINUITY', f'#EXT-X-MAP:URI="{base}/init.mp4"', '#EXTINF:60.000,', f'{base}/media.m4s', '#EXT-X-ENDLIST']


def test_playlists_skip_segments_recording_or_without_the_camera(recordings, playback):
  make_segment(recordings, 0)
  make_segment(recordings, 1, files=('qlog.zst',))
  make_segment(recordings, 2)
  make_segment(recordings, 3, locked=True)
  assert [name for name, _ in playback.route_segments(ROUTE, 'fcamera')] == [segment_name(0), segment_name(2)]


def test_target_duration_covers_a_long_last_segment():
  assert '#EXT-X-TARGETDURATION:62' in route_playback.build_playlist([('a', 60.0), ('b', 61.2)], 'qcamera')


def test_the_last_segments_length_is_probed_once_and_falls_back_to_a_minute(recordings, playback, monkeypatch):
  make_h264(make_segment(recordings, 0) / 'qcamera.ts')
  calls = []
  real = subprocess.run
  monkeypatch.setattr(route_playback.subprocess, 'run', lambda *args, **kwargs: calls.append((args[0], kwargs)) or real(*args, **kwargs))
  assert [playback.route_segments(ROUTE, 'fcamera')[-1][1] for _ in range(3)] == [pytest.approx(.4)] * 3
  assert len(calls) == 1 and calls[0][1]['timeout'] == route_playback.FFPROBE_TIMEOUT_SECONDS
  assert calls[0][0][:3] == ['nice', '-n', '19']

  (recordings / segment_name(0) / 'qcamera.ts').write_bytes(b'not video')
  assert [playback.route_segments(ROUTE, 'fcamera')[-1][1] for _ in range(3)] == [60.0] * 3
  assert len(calls) == 2, 'a failed probe is not repeated'


def test_a_probe_that_times_out_is_tried_again_and_does_not_hold_up_known_lengths(recordings, playback, monkeypatch):
  make_h264(make_segment(recordings, 0) / 'qcamera.ts')
  real = subprocess.run

  def late(*args, **kwargs):
    raise subprocess.TimeoutExpired(args[0], kwargs['timeout'])
  monkeypatch.setattr(route_playback.subprocess, 'run', late)
  assert playback.route_segments(ROUTE, 'fcamera')[-1][1] == 60.0
  monkeypatch.setattr(route_playback.subprocess, 'run', real)
  assert playback.route_segments(ROUTE, 'fcamera')[-1][1] == pytest.approx(.4)
  answer = []
  with playback._probing:
    reader = threading.Thread(target=lambda: answer.append(playback.route_segments(ROUTE, 'fcamera')), daemon=True)
    reader.start()
    reader.join(5)
    assert answer, 'a known length does not wait for another probe'


@pytest.mark.parametrize(('route', 'camera', 'error'), [
  ('../etc', 'qcamera', ValueError), (ROUTE, 'rlog', ValueError), (ROUTE, 'dcamera', RecordingMediaMissing),
  ('00000099--abcdef1234', 'fcamera', RecordingMediaMissing),
])
def test_bad_or_missing_playlists_are_refused(recordings, playback, route, camera, error):
  make_segment(recordings, 0)
  with pytest.raises(error):
    playback.playlist(route, camera)


# Video parts


def read_part(playback, number, part, camera='fcamera'):
  lease = playback.video_part(segment_name(number), camera, part)
  try:
    return os.pread(lease.video_fd, lease.size, 0)
  finally:
    lease.close()


def test_real_remux_gives_a_playable_pair_once(recordings, playback, tmp_path, monkeypatch):
  make_segment(recordings, 0)
  runs = []
  real = playback._children.run
  monkeypatch.setattr(playback._children, 'run', lambda *args, **kwargs: runs.append(args) or real(*args, **kwargs))
  init, media = read_part(playback, 0, 'init.mp4'), read_part(playback, 0, 'media.m4s')
  assert len(runs) == 1
  assert init[4:8] == b'ftyp' and media[4:8] == b'moof'
  joined = tmp_path / 'joined.mp4'
  joined.write_bytes(init + media)
  decoded = subprocess.run([str(_ffmpeg_binary()), '-nostdin', '-loglevel', 'error', '-i', str(joined), '-fps_mode', 'passthrough',
                            '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1'], capture_output=True, timeout=10, check=True)
  assert len(decoded.stdout) == 64 * 48 * 3 * 4
  assert [path.name for path in playback.video_cache.iterdir() if path.name.startswith('.tmp')] == []


def test_an_entry_missing_a_part_is_remuxed_again(recordings, playback):
  make_segment(recordings, 0)
  media = read_part(playback, 0, 'media.m4s')
  next(playback.video_cache.glob('*/media.m4s')).unlink()
  assert read_part(playback, 0, 'media.m4s') == media


def test_a_changed_recording_gets_a_new_entry(recordings, playback):
  source = make_segment(recordings, 0) / 'fcamera.hevc'
  read_part(playback, 0, 'init.mp4')
  source.write_bytes(HEVC + HEVC)
  read_part(playback, 0, 'init.mp4')
  assert len(list(playback.video_cache.iterdir())) == 2


def test_setting_an_attribute_keeps_the_entry(recordings, playback):
  source = make_segment(recordings, 0) / 'fcamera.hevc'
  read_part(playback, 0, 'init.mp4')
  source.chmod(0o600)  # moves the change time only, like an upload mark
  read_part(playback, 0, 'init.mp4')
  assert len(list(playback.video_cache.iterdir())) == 1


def test_an_upload_mark_during_a_remux_does_not_fail_it(recordings, playback, monkeypatch):
  source = make_segment(recordings, 0) / 'fcamera.hevc'
  real = playback._children.run

  def run(*args, **kwargs):
    status = real(*args, **kwargs)
    source.chmod(0o600)
    return status
  monkeypatch.setattr(playback._children, 'run', run)
  lease = playback.video_part(segment_name(0), 'fcamera', 'init.mp4')
  try:
    assert lease.source.current()
  finally:
    lease.close()


def test_a_recording_that_changes_during_a_remux_is_not_kept(recordings, playback, monkeypatch):
  source = make_segment(recordings, 0) / 'fcamera.hevc'
  real = playback._children.run

  def run(*args, **kwargs):
    status = real(*args, **kwargs)
    source.write_bytes(HEVC + HEVC)
    return status
  monkeypatch.setattr(playback._children, 'run', run)
  with pytest.raises(RecordingMediaUnavailable):
    playback.video_part(segment_name(0), 'fcamera', 'init.mp4')
  assert list(playback.video_cache.iterdir()) == []


def test_jobs_keep_the_caches_within_their_budget(recordings, playback, monkeypatch):
  monkeypatch.setattr(route_playback, 'VIDEO_CACHE_BYTES', 0)
  monkeypatch.setattr(route_playback, 'TIMELINE_CACHE_BYTES', 0)
  for number in range(2):
    make_segment(recordings, number)
    read_part(playback, number, 'init.mp4')
  assert [path.name.split('~')[0] for path in playback.video_cache.iterdir()] == [segment_name(1)]
  (recordings / segment_name(1) / 'qlog.zst').unlink()
  fake_parser(monkeypatch, playback)
  playback.timeline_part(segment_name(0), 'timeline.json')
  (recordings / segment_name(1) / 'qlog.zst').write_bytes(b'qlog')
  playback.timeline_part(segment_name(1), 'timeline.json')
  assert [path.name.split('~')[0] for path in playback.timeline_cache.iterdir()] == [segment_name(1)]


def test_deleted_recordings_leave_the_cache(recordings, playback, monkeypatch):
  for number in range(2):
    make_segment(recordings, number)
    read_part(playback, number, 'init.mp4')
  fake_parser(monkeypatch, playback)
  playback.timeline_part(segment_name(0), 'timeline.json')
  (playback.video_cache / '.tmp-running').mkdir()
  (recordings / segment_name(0) / 'fcamera.hevc').unlink()
  playback.forget_deleted()
  assert sorted(path.name.split('~')[0] for path in playback.video_cache.iterdir()) == ['.tmp-running', segment_name(1)]
  assert len(list(playback.timeline_cache.iterdir())) == 2, 'their logs are still there'


def test_a_recording_deleted_while_its_job_finishes_is_not_kept(recordings, playback, monkeypatch):
  make_segment(recordings, 0)
  split = route_playback._split_fmp4

  def split_then_delete(*args):
    split(*args)
    (recordings / segment_name(0) / 'fcamera.hevc').unlink()
  monkeypatch.setattr(route_playback, '_split_fmp4', split_then_delete)
  with pytest.raises(RecordingMediaMissing):
    playback.video_part(segment_name(0), 'fcamera', 'init.mp4')
  assert list(playback.video_cache.iterdir()) == []

  fake_parser(monkeypatch, playback)
  parse = playback._children.run

  def parse_then_delete(*args, **kwargs):
    parse(*args, **kwargs)
    (recordings / segment_name(0) / 'qlog.zst').unlink()
  monkeypatch.setattr(playback._children, 'run', parse_then_delete)
  with pytest.raises(RecordingMediaUnavailable):
    playback.timeline_part(segment_name(0), 'timeline.json')
  assert list(playback.timeline_cache.iterdir()) == []


def test_a_failed_remux_is_an_error_and_leaves_nothing(recordings, playback):
  (make_segment(recordings, 0) / 'fcamera.hevc').write_bytes(b'not video')
  with pytest.raises(RecordingMediaUnavailable):
    playback.video_part(segment_name(0), 'fcamera', 'init.mp4')
  assert list(playback.video_cache.iterdir()) == []


@pytest.mark.parametrize(('camera', 'part'), [('fcamera', 'qcamera.ts'), ('qcamera', 'init.mp4'), ('fcamera', '../init.mp4'), ('qlog', 'qlog.zst')])
def test_bad_parts_are_refused(recordings, playback, camera, part):
  make_segment(recordings, 0)
  with pytest.raises(ValueError):
    playback.video_part(segment_name(0), camera, part)


def test_locked_missing_and_linked_video_is_refused(recordings, playback):
  make_segment(recordings, 0, locked=True)
  make_segment(recordings, 1, files=())
  (make_segment(recordings, 2, files=()) / 'fcamera.hevc').symlink_to(__file__)
  for number, error in ((0, RecordingMediaChanged), (1, RecordingMediaMissing), (2, RecordingMediaChanged)):
    with pytest.raises(error):
      playback.video_part(segment_name(number), 'fcamera', 'init.mp4')


class BlockedChildren:
  """Stands in for the subprocess runner: each run waits for `release`."""
  def __init__(self, monkeypatch, playback):
    self.started, self.release, self.commands = threading.Semaphore(0), threading.Event(), []
    monkeypatch.setattr(playback._children, 'run', self.run)

  def run(self, command, timeout, **kwargs):
    self.commands.append(command)
    self.started.release()
    self.release.wait(10)
    return 1


def test_requests_share_one_remux_time_out_and_the_backlog_is_capped(recordings, playback, monkeypatch):
  for number in range(3):
    make_segment(recordings, number)
  monkeypatch.setattr(route_playback, 'REMUX_WAIT_SECONDS', .05)
  children = BlockedChildren(monkeypatch, playback)
  try:
    for number in (0, 0, 1, 2):  # running, shared, queued, over the cap
      with pytest.raises(Preparing):
        playback.video_part(segment_name(number), 'fcamera', 'init.mp4')
    assert children.started.acquire(timeout=5)
    assert len(children.commands) == 1
    assert len(playback._remuxes._futures) == route_playback.MAX_QUEUED_REMUXES == 2
  finally:
    children.release.set()


def test_shutdown_kills_a_running_child(playback):
  result = []
  worker = threading.Thread(target=lambda: result.append(playback._children.run(['sleep', '30'], 30)))
  started = time.monotonic()
  worker.start()
  while not playback._children._running and time.monotonic() - started < 5:
    time.sleep(.01)
  playback.close()
  worker.join(5)
  assert not worker.is_alive() and result[0] not in (0, None)
  assert playback._children.run(['true'], 1) is None


def test_children_run_at_the_lowest_priority(playback):
  assert playback._children.run(['sh', '-c', 'exit $(nice)'], 5) == 19


def test_a_child_over_its_time_is_stopped(playback):
  assert playback._children.run(['sleep', '30'], .05) is None


def test_prune_evicts_the_oldest_entries_and_clears_temp_directories(tmp_path):
  for index, name in enumerate(('old', 'middle', 'new', '.tmp-crashed')):
    (tmp_path / name).mkdir()
    (tmp_path / name / 'media').write_bytes(b'x' * 100)
    os.utime(tmp_path / name, (1000 + index, 1000 + index))
  route_playback._prune(tmp_path, 250)
  assert sorted(path.name for path in tmp_path.iterdir()) == ['middle', 'new']


# Timeline


def fake_parser(monkeypatch, playback, *, finish=None, thumbnail=True):
  """Writes a timeline for each requested segment, or for the first `finish` ones."""
  batches = []

  def run(command, timeout, **kwargs):
    pairs = list(zip(command[4::2], command[5::2], strict=True))
    batches.append([int(name.rsplit('--', 1)[1]) for name, _ in pairs])
    for name, out in pairs[:finish]:
      if thumbnail:
        (Path(out) / 'thumbnail.jpg').write_bytes(b'\xff\xd8' + name.encode())
      (Path(out) / 'timeline.json').write_text(json.dumps({'spans': [], 'thumbnailAt': 5, 'startedAt': None}))
    return 0
  monkeypatch.setattr(playback._children, 'run', run)
  return batches


def test_a_parse_takes_the_nearest_unparsed_segments_along(recordings, playback, monkeypatch):
  for number in range(8):
    make_segment(recordings, number, locked=number == 3)
  batches = fake_parser(monkeypatch, playback)
  playback.timeline_part(segment_name(4), 'timeline.json')
  assert batches == [[4, 5, 2, 6, 1]]
  assert playback.timeline_part(segment_name(2), 'thumbnail.jpg') == b'\xff\xd8' + segment_name(2).encode()
  playback.timeline_part(segment_name(0), 'timeline.json')
  assert batches == [[4, 5, 2, 6, 1], [0, 7]]


def test_a_batch_keeps_what_finished_and_a_failed_request_is_an_error(recordings, playback, monkeypatch):
  for number in range(3):
    make_segment(recordings, number)
  fake_parser(monkeypatch, playback, finish=2)
  playback.timeline_part(segment_name(0), 'timeline.json')
  assert len(list(playback.timeline_cache.iterdir())) == 2
  fake_parser(monkeypatch, playback, finish=0)
  with pytest.raises(RecordingMediaUnavailable):
    playback.timeline_part(segment_name(2), 'timeline.json')
  assert len(list(playback.timeline_cache.iterdir())) == 2


def test_onroad_serves_only_what_is_cached(recordings, make_playback, monkeypatch):
  parked = [True]
  playback = make_playback(lambda: parked[0])
  make_segment(recordings, 0)
  batches = fake_parser(monkeypatch, playback)
  playback.timeline_part(segment_name(0), 'timeline.json')
  make_segment(recordings, 1)
  parked[0] = False
  playback.timeline_part(segment_name(0), 'timeline.json')
  with pytest.raises(Onroad):
    playback.timeline_part(segment_name(1), 'timeline.json')
  assert batches == [[0]]
  segments = playback.timeline_index(ROUTE, 'fcamera')['segments']
  assert [(entry['number'], entry['start'], entry['duration'], 'timeline' in entry) for entry in segments] == [(0, 0, 60, True), (1, 60, 60, False)]


def test_a_parse_queued_while_parked_does_not_run_once_onroad(recordings, make_playback, monkeypatch):
  answers = iter([True, False])
  playback = make_playback(lambda: next(answers))
  make_segment(recordings, 0)
  batches = fake_parser(monkeypatch, playback)
  with pytest.raises(Onroad):
    playback.timeline_part(segment_name(0), 'timeline.json')
  assert batches == []


def test_a_minute_without_a_thumbnail_is_missing_it(recordings, playback, monkeypatch):
  make_segment(recordings, 0)
  fake_parser(monkeypatch, playback, thumbnail=False)
  playback.timeline_part(segment_name(0), 'timeline.json')
  with pytest.raises(FileNotFoundError):
    playback.timeline_part(segment_name(0), 'thumbnail.jpg')


def test_timeline_refuses_recording_segments_missing_logs_and_other_files(recordings, playback):
  make_segment(recordings, 0, locked=True)
  make_segment(recordings, 1, files=('fcamera.hevc',))
  with pytest.raises(RecordingMediaChanged):
    playback.timeline_part(segment_name(0), 'timeline.json')
  with pytest.raises(RecordingMediaMissing):
    playback.timeline_part(segment_name(1), 'timeline.json')
  with pytest.raises(ValueError):
    playback.timeline_part(segment_name(1), 'qlog.zst')


def test_the_real_parser_runs_in_a_subprocess(recordings, playback):
  (make_segment(recordings, 0) / 'qlog.zst').write_bytes(synthetic_qlog()[1])
  timeline = json.loads(playback.timeline_part(segment_name(0), 'timeline.json'))
  assert timeline['startedAt'] == 1_790_000_000.0 and len(timeline['spans']) == 12
  assert playback.timeline_part(segment_name(0), 'thumbnail.jpg') == b'\xff\xd8synthetic50'


# HTTP


class Client:
  def __init__(self, server):
    self.server, self.cookie = server, ''

  def __call__(self, path, method='GET', payload=None, **headers):
    if self.cookie:
      headers['Cookie'] = self.cookie
    body = None
    if method == 'POST':
      headers.update({'Content-Type': 'application/json', 'Origin': f'http://127.0.0.1:{self.server.server_port}'})
      body = json.dumps({'password': 'password123'} if path.endswith('/login') else payload or {})
    connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
    try:
      connection.request(method, path, body, headers)
      response = connection.getresponse()
      return response.status, response.read(), dict(response.getheaders())
    finally:
      connection.close()


@pytest.fixture
def client(recordings, playback):
  with tempfile.TemporaryDirectory() as access_root:
    access = GalaxyAccessOwner(Path(access_root) / 'access')
    access.configure('password123', lambda: True)
    server = make_server(port=0, owner=access, recordings=DriveHistory(recordings))
    server.route_playback_source = playback  # its cache is this test's
    worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    worker.start()
    try:
      yield Client(server)
    finally:
      server.shutdown()
      worker.join(5)
      server.server_close()
      assert playback._children.closed, 'closing the server stops its playback jobs'


def test_http_playback(recordings, client, monkeypatch, playback):
  video = make_segment(recordings, 0) / 'qcamera.ts'
  make_h264(video)
  (video.parent / 'qlog.zst').write_bytes(synthetic_qlog()[1])
  base = '/api/recordings/playback/'
  paths = [f'{ROUTE}/qcamera.m3u8', f'{ROUTE}/fcamera.json', f'segment/{segment_name(0)}/qcamera/qcamera.ts',
           f'segment/{segment_name(0)}/timeline/timeline.json']
  assert [client(base + path)[0] for path in paths] == [401] * 4
  client.cookie = client('/api/auth/login', 'POST')[2]['Set-Cookie'].split(';', 1)[0]

  status, body, headers = client(base + paths[0])
  assert (status, headers['Content-Type']) == (200, 'application/vnd.apple.mpegurl') and body.startswith(b'#EXTM3U')
  status, body, headers = client(base + paths[2])
  assert (status, headers['Content-Type'], body) == (200, 'video/mp2t', video.read_bytes())
  status, body, headers = client(base + paths[2], Range='bytes=5-19')
  assert (status, body) == (206, video.read_bytes()[5:20])
  status, body, headers = client(f'{base}segment/{segment_name(0)}/fcamera/init.mp4')
  assert (status, headers['Content-Type'], body[4:8]) == (200, 'video/mp4', b'ftyp')

  assert 'timeline' not in json.loads(client(base + paths[1])[1])['segments'][0]
  assert len(json.loads(client(base + paths[3])[1])['spans']) == 12
  assert len(json.loads(client(base + paths[1])[1])['segments'][0]['timeline']['spans']) == 12
  status, body, headers = client(f'{base}segment/{segment_name(0)}/timeline/thumbnail.jpg')
  assert (status, headers['Content-Type'], headers['Cache-Control']) == (200, 'image/jpeg', 'private, max-age=86400')

  for path, expected in ((f'{ROUTE}/qcamera.mp4', 400), (f'{ROUTE}', 400), (f'{ROUTE}/rlog.m3u8', 400), ('..%2F..%2Fetc/qcamera.m3u8', 400),
                         (f'segment/..%2F{segment_name(0)}/qcamera/qcamera.ts', None), (f'{ROUTE}/dcamera.m3u8', 404),
                         (f'segment/{segment_name(7)}/qcamera/qcamera.ts', 404)):
    status = client(base + path)[0]
    assert status == expected if expected else status in (400, 404), path

  for error, code in ((Preparing(), 'preparing'), (Onroad(), 'onroad')):
    def refuse(*args, error=error):
      raise error
    monkeypatch.setattr(playback, 'timeline_part', refuse)
    status, body, _ = client(base + paths[3])
    assert (status, json.loads(body)['code']) == (503, code)


def test_http_the_servers_own_playback_knows_parked_and_forgets_deleted_drives(recordings, tmp_path, monkeypatch):
  monkeypatch.setattr(route_playback, 'starpilot_storage_root', lambda: tmp_path / 'storage')
  for number in range(2):
    make_segment(recordings, number)
  access = GalaxyAccessOwner(tmp_path / 'access')
  access.configure('password123', lambda: True)
  parked = [False]
  server = make_server(port=0, owner=access, recordings=DriveHistory(recordings), parked=lambda: parked[0])
  worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
  worker.start()
  try:
    client = Client(server)
    client.cookie = client('/api/auth/login', 'POST')[2]['Set-Cookie'].split(';', 1)[0]
    base = '/api/recordings/playback/segment/'
    status, body, _ = client(f'{base}{segment_name(0)}/timeline/timeline.json')
    assert (status, json.loads(body)['code']) == (503, 'onroad')
    parked[0] = True
    for number in range(2):
      assert client(f'{base}{segment_name(number)}/fcamera/init.mp4')[0] == 200
    cache = tmp_path / 'storage' / 'route_playback' / 'video'
    assert len(list(cache.iterdir())) == 2
    assert client('/api/recordings/delete-videos', 'POST', {'segmentName': segment_name(0)})[0] == 200
    assert [path.name.split('~')[0] for path in cache.iterdir()] == [segment_name(1)]
    assert client('/api/recordings/action', 'POST', {'action': 'delete', 'routeId': ROUTE, 'confirmed': True})[0] == 200
    assert list(cache.iterdir()) == []

    # A delete that stops partway still clears what is gone.
    make_segment(recordings, 0)
    assert client(f'{base}{segment_name(0)}/fcamera/init.mp4')[0] == 200

    def stops_partway(*args, **kwargs):
      (recordings / segment_name(0) / 'fcamera.hevc').unlink()
      raise ValueError('In use')
    monkeypatch.setattr(RecordingLibrary, 'action', stops_partway)
    assert client('/api/recordings/action', 'POST', {'action': 'delete', 'routeId': ROUTE, 'confirmed': True})[0] == 400
    assert list(cache.iterdir()) == []
  finally:
    server.shutdown()
    worker.join(5)
    server.server_close()
