"""Whole-route playback for the route player: one HLS playlist per route and camera, and the timeline behind it.

qcamera.ts is already an MPEG-TS with H.264 and real timestamps, so each file is served as-is as an HLS media segment.
A full-quality camera's raw .hevc is stream-copied to a fragmented mp4 on first request and split into an fMP4 init +
media part. Each segment's qlog is parsed once, only while parked, into engagement spans and its thumbnail.

Every source is opened through VerifiedRecording, so links, recordings still open and changed files are refused.
"""
from collections.abc import Callable
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
from urllib.parse import quote, unquote

from openpilot.common.hardware.hw import Paths
from openpilot.starpilot.galaxy import route_timeline
from openpilot.starpilot.galaxy.drive_history import SEGMENT_NAME, DriveHistory, DriveHistoryUnavailable
from openpilot.starpilot.galaxy.recording_media import (CAMERA_SOURCES, FILE_FLAGS, MediaLease, RecordingMediaMissing,
                                                        RecordingMediaUnavailable, VerifiedRecording, _ffmpeg_binary)
from openpilot.starpilot.storage import starpilot_storage_root

QCAMERA = 'qcamera'
QCAMERA_PART = 'qcamera.ts'
INIT_NAME = 'init.mp4'
MEDIA_NAME = 'media.m4s'
SEGMENT_SECONDS = 60.0
FFPROBE_TIMEOUT_SECONDS = 5
REMUX_TIMEOUT_SECONDS = 60
# Requests give up long before the job does, so a slow one doesn't hold one of the server's few request slots; the
# player asks again and shares the job already running.
REMUX_WAIT_SECONDS = 8  # below hls.js's 10 s limit for a first byte
VIDEO_CACHE_BYTES = 512 * 1024 * 1024
MAX_QUEUED_REMUXES = 2
TEMP_PREFIX = '.tmp-'
# One interpreter + schema import is most of a parse's cost on the device, so minutes are parsed in batches.
TIMELINE_BATCH_SIZE = 5
TIMELINE_TIMEOUT_SECONDS = 15
TIMELINE_WAIT_SECONDS = TIMELINE_TIMEOUT_SECONDS + 5
TIMELINE_CACHE_BYTES = 32 * 1024 * 1024
MAX_QUEUED_PARSES = 4


class Preparing(Exception):
  """Not ready yet; ask again."""


class Onroad(Exception):
  """Logs are only parsed while parked."""


def _descriptor(source: VerifiedRecording) -> str:
  """A path to the already verified open file, for a child given its descriptor."""
  return f"{'/proc/self/fd' if Path('/proc/self/fd').is_dir() else '/dev/fd'}/{source.source_fd}"


def _valid_route(route: str) -> bool:
  return SEGMENT_NAME.fullmatch(f'{route}--0') is not None


def build_playlist(segments: list[tuple[str, float]], camera: str) -> str:
  """VOD playlist over [(segment name, seconds)]: qcamera.ts parts, or fMP4 init + media parts."""
  low = camera == QCAMERA
  lines = ['#EXTM3U', f'#EXT-X-VERSION:{3 if low else 7}', '#EXT-X-PLAYLIST-TYPE:VOD',
           f'#EXT-X-TARGETDURATION:{math.ceil(max(seconds for _, seconds in segments))}', '#EXT-X-MEDIA-SEQUENCE:0']
  for name, seconds in segments:
    base = f'../segment/{quote(name, safe="")}/{camera}'
    # Every segment restarts its timestamps (and gaps from aged-out segments are possible).
    lines.append('#EXT-X-DISCONTINUITY')
    if not low:
      lines.append(f'#EXT-X-MAP:URI="{base}/{INIT_NAME}"')
    lines += [f'#EXTINF:{seconds:.3f},', f'{base}/{QCAMERA_PART if low else MEDIA_NAME}']
  return '\n'.join([*lines, '#EXT-X-ENDLIST', ''])


def _init_size(path: Path) -> int:
  """Byte length of the leading top-level boxes up to and including moov: the fMP4 init segment."""
  offset = 0
  with path.open('rb') as file:
    while True:
      header = file.read(8)
      if len(header) < 8:
        raise ValueError('No moov box')
      size, kind = struct.unpack('>I4s', header)
      if size == 1:
        size = struct.unpack('>Q', file.read(8))[0]
      if size < 8:
        raise ValueError('Unsupported box size')
      offset += size
      if kind == b'moov':
        return offset
      file.seek(offset)


def _split_fmp4(joined: Path, directory: Path) -> None:
  init_size = _init_size(joined)
  with joined.open('rb') as source:
    (directory / INIT_NAME).write_bytes(source.read(init_size))
    with (directory / MEDIA_NAME).open('wb') as media:
      shutil.copyfileobj(source, media)
  if joined.stat().st_size <= init_size:
    raise ValueError('No media fragments')


def _is_video(directory: Path) -> bool:
  return (directory / INIT_NAME).is_file() and (directory / MEDIA_NAME).is_file()


def _is_timeline(directory: Path) -> bool:
  return (directory / route_timeline.TIMELINE_NAME).is_file()


def _touched(directory: Path) -> bool:
  """Mark a cache hit for the oldest-first prune; False if it was pruned just now."""
  try:
    os.utime(directory)
    return True
  except OSError:
    return False


def _prune(cache: Path, max_bytes: int) -> None:
  """Evict whole entries oldest-first until the cache fits its budget.

  Runs on the cache's only worker before each job, so any temp directory left there is from a crash.
  """
  entries = []
  for path in cache.iterdir():
    if path.name.startswith(TEMP_PREFIX):
      shutil.rmtree(path, ignore_errors=True)
      continue
    try:
      entries.append((path.stat().st_mtime, sum(entry.stat().st_size for entry in path.iterdir()), path))
    except OSError:
      continue
  total = sum(size for _, size, _ in entries)
  for _, size, path in sorted(entries):
    if total <= max_bytes:
      break
    shutil.rmtree(path, ignore_errors=True)
    total -= size


class _Children:
  """Runs subprocesses in their own process groups, so a timeout or shutdown stops them whole."""
  def __init__(self):
    self._lock = threading.Lock()
    self._running: set[subprocess.Popen] = set()
    self.closed = False

  def run(self, command: list[str], timeout: float, *, pass_fds: tuple[int, ...] = ()) -> int | None:
    """The exit status, or None when it was stopped (timeout or shutdown)."""
    with self._lock:
      if self.closed:
        return None
      process = subprocess.Popen(['nice', '-n', '19', *command], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, pass_fds=pass_fds, start_new_session=True)
      self._running.add(process)
    try:
      return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
      self._kill(process)
      process.wait()
      return None
    finally:
      with self._lock:
        self._running.discard(process)

  @staticmethod
  def _kill(process: subprocess.Popen) -> None:
    if process.poll() is None:
      try:
        os.killpg(process.pid, signal.SIGKILL)
      except ProcessLookupError:
        pass

  def close(self) -> None:
    with self._lock:
      self.closed = True
      for process in self._running:
        self._kill(process)


class _Jobs:
  """One worker; concurrent requests for the same cache entry share its job, and the backlog is capped."""
  def __init__(self, name: str, max_queued: int):
    self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
    self._max_queued = max_queued
    self._futures: dict[Path, Future] = {}
    self._lock = threading.Lock()

  def _forget(self, key: Path, future: Future) -> None:
    with self._lock:
      if self._futures.get(key) is future:
        del self._futures[key]

  def run(self, key: Path, wait_seconds: float, job: Callable[[], None]) -> None:
    """Wait for the job. Raises Preparing when it is not done in time or the backlog is full."""
    created = False
    with self._lock:
      future = self._futures.get(key)
      if future is None:
        # Seeking abandons requests but not their jobs.
        if len(self._futures) >= self._max_queued:
          raise Preparing
        try:
          future = self._executor.submit(job)
        except RuntimeError:  # shut down
          raise RecordingMediaUnavailable from None
        self._futures[key] = future
        created = True
    # Outside the lock: a callback on an already finished future runs right here and takes the lock.
    if created:
      future.add_done_callback(lambda completed: self._forget(key, completed))
    try:
      future.result(timeout=wait_seconds)
    except FutureTimeoutError:
      raise Preparing from None
    except CancelledError:
      raise RecordingMediaUnavailable from None

  def close(self) -> None:
    self._executor.shutdown(wait=False, cancel_futures=True)


class RoutePlayback:
  def __init__(self, root: Path | None = None, *, parked: Callable[[], bool], cache_root: Path | None = None):
    self.root = root if root is not None else Path(Paths.log_root())
    self.parked = parked
    # Not the temp directory: that is a small tmpfs on the device.
    cache_root = cache_root if cache_root is not None else starpilot_storage_root() / 'route_playback'
    self.video_cache, self.timeline_cache = cache_root / 'video', cache_root / 'timeline'
    self._children = _Children()
    self._remuxes = _Jobs('route-remux', MAX_QUEUED_REMUXES)
    self._parses = _Jobs('route-timeline', MAX_QUEUED_PARSES)
    self._durations: dict[Path, float] = {}
    self._probing = threading.Lock()

  def stop_child(self) -> None:
    self._children.close()
    self._remuxes.close()
    self._parses.close()

  close = stop_child

  # Sources and cache entries

  @staticmethod
  def _entry(cache: Path, source: VerifiedRecording, version: int = 1) -> Path:
    # Not the change time: setting an attribute (an upload mark, a preserved route) moves it without touching the data.
    _, inode, size, mtime_ns, _ = source.identity
    key = f'{version}|{source.root}|{source.name}|{source.source_name}|{inode}|{size}|{mtime_ns}'
    return cache / f'{source.name}~{source.source_name}~{hashlib.sha256(key.encode()).hexdigest()[:32]}'

  def forget_deleted(self) -> None:
    """Drop the entries of recordings that are gone, so deleted footage doesn't live on in the cache."""
    for cache in (self.video_cache, self.timeline_cache):
      for entry in list(cache.glob('*~*~*')):
        segment, source_name, _ = entry.name.split('~')
        if not (self.root / segment / source_name).exists():
          shutil.rmtree(entry, ignore_errors=True)

  def _segments(self, route: str) -> list[dict]:
    """The route's segments in order; one still recording has no files."""
    try:
      return DriveHistory(self.root).detail(route)['segments']
    except DriveHistoryUnavailable as error:
      raise RecordingMediaMissing from error

  def _last_seconds(self, segment: str) -> float:
    """Only a route's last segment is normally short. Its qcamera.ts has real timestamps; without one, a full minute."""
    try:
      source = VerifiedRecording(self.root, segment, QCAMERA)
    except RecordingMediaUnavailable:
      return SEGMENT_SECONDS
    try:
      return self._probe(source)
    finally:
      source.close()

  def _probe(self, source: VerifiedRecording) -> float:
    key = self._entry(Path(), source)
    known = self._durations.get(key)
    if known is not None:
      return known
    with self._probing:  # one at a time; the others then find its answer
      if key not in self._durations:
        seconds = SEGMENT_SECONDS
        try:
          result = subprocess.run(['nice', '-n', '19', str(_ffmpeg_binary().with_name('ffprobe')), '-v', 'error', '-f', 'mpegts',
                                   '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1',
                                   _descriptor(source)], capture_output=True, text=True, check=True,
                                  timeout=FFPROBE_TIMEOUT_SECONDS, pass_fds=(source.source_fd,))
          seconds = float(result.stdout)
        except (ValueError, subprocess.CalledProcessError):
          pass  # kept as a full minute, so a damaged file is not probed on every request
        except (OSError, subprocess.SubprocessError):
          return SEGMENT_SECONDS  # a busy device; the next request tries again
        if len(self._durations) > 256:
          self._durations.clear()
        self._durations[key] = seconds if math.isfinite(seconds) and seconds > 0 else SEGMENT_SECONDS
      return self._durations[key]

  def route_segments(self, route: str, camera: str) -> list[tuple[str, float]]:
    """[(segment name, seconds)] of the camera's playlist. The timeline uses it too, so its offsets are the video's."""
    if camera not in CAMERA_SOURCES or not _valid_route(route):
      raise ValueError('Invalid route or camera')
    names = [segment['segmentName'] for segment in self._segments(route) if segment['files'][camera]]
    if not names:
      raise RecordingMediaMissing
    return [(name, SEGMENT_SECONDS) for name in names[:-1]] + [(names[-1], self._last_seconds(names[-1]))]

  # Video

  def playlist(self, route: str, camera: str) -> str:
    return build_playlist(self.route_segments(route, camera), camera)

  def video_part(self, segment: str, camera: str, part: str) -> MediaLease:
    """A segment's qcamera.ts, or its full-quality camera's init or media part (remuxed on first request)."""
    if camera not in CAMERA_SOURCES or part not in ((QCAMERA_PART,) if camera == QCAMERA else (INIT_NAME, MEDIA_NAME)):
      raise ValueError('Invalid camera or part')
    source = VerifiedRecording(self.root, segment, camera)
    try:
      if camera == QCAMERA:
        return MediaLease(source, os.dup(source.source_fd))
      entry = self._entry(self.video_cache, source)
      if not (_is_video(entry) and _touched(entry)):
        self._remuxes.run(entry, REMUX_WAIT_SECONDS, lambda: self._remux(segment, camera, entry))
        # Opened again: an upload mark set during the wait makes the first one look changed.
        source.close()
        source = VerifiedRecording(self.root, segment, camera)
      try:
        return MediaLease(source, os.open(entry / part, FILE_FLAGS))
      except FileNotFoundError:
        raise Preparing from None  # pruned since; the next request remuxes it again
    except BaseException:
      source.close()
      raise

  def _unchanged(self, segment: str, camera: str, entry: Path) -> bool:
    source = VerifiedRecording(self.root, segment, camera)
    try:
      return self._entry(self.video_cache, source) == entry
    finally:
      source.close()

  def _remux(self, segment: str, camera: str, entry: Path) -> None:
    if _is_video(entry):
      return
    # Opened again: the request that queued this may have given up and closed its own.
    source = VerifiedRecording(self.root, segment, camera)
    temp = None
    try:
      if self._entry(self.video_cache, source) != entry:
        raise RecordingMediaUnavailable('Recording changed')
      self.video_cache.mkdir(parents=True, exist_ok=True)
      # An entry missing a part (an interrupted prune) would otherwise stay in the way forever.
      shutil.rmtree(entry, ignore_errors=True)
      _prune(self.video_cache, VIDEO_CACHE_BYTES)
      temp = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=self.video_cache))
      joined = temp / 'joined.mp4'
      # The device's ffmpeg has no hls muxer, so write one fragmented mp4 and split it here.
      status = self._children.run([
        str(_ffmpeg_binary()), '-nostdin', '-hide_banner', '-loglevel', 'error', '-protocol_whitelist', 'file,pipe',
        '-f', 'hevc', '-r', '20', '-i', _descriptor(source), '-map', '0:v:0', '-c:v', 'copy',
        '-tag:v', 'hvc1', '-movflags', 'frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', '-y', str(joined),
      ], REMUX_TIMEOUT_SECONDS, pass_fds=(source.source_fd,))
      if status != 0 or not self._unchanged(segment, camera, entry):
        raise RecordingMediaUnavailable('Camera recording could not be prepared')
      _split_fmp4(joined, temp)
      joined.unlink()
      temp.rename(entry)  # last, so a half-written one is never served
      self.forget_deleted()  # it may have been deleted meanwhile
    except (OSError, ValueError) as error:
      raise RecordingMediaUnavailable('Camera recording could not be prepared') from error
    finally:
      source.close()
      if temp is not None:
        shutil.rmtree(temp, ignore_errors=True)

  # Timeline

  def _timeline_entry(self, segment: str) -> Path:
    source = route_timeline.open_qlog(self.root, segment)
    try:
      return self._entry(self.timeline_cache, source, route_timeline.CACHE_VERSION)
    finally:
      source.close()

  def timeline_index(self, route: str, camera: str) -> dict:
    """Where each segment sits in the camera's playlist, with the timelines already parsed. Never parses, so it works
    onroad too."""
    entries, start = [], 0.0
    for name, seconds in self.route_segments(route, camera):
      entry = {'segment': name, 'number': int(name.rsplit('--', 1)[1]), 'start': round(start, 3), 'duration': round(seconds, 3)}
      try:
        directory = self._timeline_entry(name)
        entry['timeline'] = json.loads((directory / route_timeline.TIMELINE_NAME).read_bytes())
        _touched(directory)
      except (OSError, ValueError, RecordingMediaUnavailable):
        pass
      entries.append(entry)
      start += seconds
    return {'segments': entries}

  def timeline_part(self, segment: str, part: str) -> bytes:
    """A segment's timeline.json or thumbnail.jpg. Raises FileNotFoundError for a minute without a thumbnail."""
    if part not in (route_timeline.TIMELINE_NAME, route_timeline.THUMBNAIL_NAME):
      raise ValueError('Invalid timeline part')
    entry = self._timeline_entry(segment)
    if not (_is_timeline(entry) and _touched(entry)):
      if not self.parked():
        raise Onroad
      batch = [(segment, entry), *self._unparsed_neighbours(segment)]
      self._parses.run(entry, TIMELINE_WAIT_SECONDS, lambda: self._parse(batch))
    return (entry / part).read_bytes()

  def _unparsed_neighbours(self, segment: str) -> list[tuple[str, Path]]:
    """The route's nearest unparsed segments, the earlier one first on a tie (the player's order)."""
    route, number = segment.rsplit('--', 1)
    try:
      others = [other for other in self._segments(route) if other['segmentName'] != segment and other['files']['qlog']]
    except (ValueError, RecordingMediaUnavailable):
      return []
    others.sort(key=lambda other: (abs(other['number'] - int(number)), other['number']))
    batch: list[tuple[str, Path]] = []
    for other in others:
      if len(batch) == TIMELINE_BATCH_SIZE - 1:
        break
      try:
        entry = self._timeline_entry(other['segmentName'])
      except RecordingMediaUnavailable:
        continue
      if not _is_timeline(entry):
        batch.append((other['segmentName'], entry))
    return batch

  def _parse(self, batch: list[tuple[str, Path]]) -> None:
    """Parse [(segment, cache entry)] in one subprocess. The first is the requested one."""
    requested = batch[0][1]
    if _is_timeline(requested):
      return
    if not self.parked():
      raise Onroad  # queued while parked but reached after the drive started
    batch = [pair for pair in batch if not _is_timeline(pair[1])]  # an earlier batch may have done some
    temps: list[Path] = []
    try:
      self.timeline_cache.mkdir(parents=True, exist_ok=True)
      _prune(self.timeline_cache, TIMELINE_CACHE_BYTES)
      for _ in batch:
        temps.append(Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=self.timeline_cache)))
      pairs = [value for (name, _), temp in zip(batch, temps, strict=True) for value in (name, str(temp))]
      # After a timeout the segments finished before it are still kept.
      self._children.run([sys.executable, '-m', 'openpilot.starpilot.galaxy.route_timeline', str(self.root), *pairs],
                         TIMELINE_TIMEOUT_SECONDS)
      for (_, entry), temp in zip(batch, temps, strict=True):
        if _is_timeline(temp):
          shutil.rmtree(entry, ignore_errors=True)
          temp.rename(entry)
      self.forget_deleted()  # some may have been deleted meanwhile
    except OSError as error:
      if not _is_timeline(requested):
        raise RecordingMediaUnavailable('Drive log could not be read') from error
    finally:
      for temp in temps:
        shutil.rmtree(temp, ignore_errors=True)
    if not _is_timeline(requested):
      raise RecordingMediaUnavailable('Drive log could not be read')


def serve(handler, path: str, playback: Callable[[], RoutePlayback]) -> None:
  """GET <route>/<camera>.m3u8, <route>/<camera>.json, segment/<segment>/<camera>/<part> or
  segment/<segment>/timeline/<part>, below /api/recordings/playback/."""
  if not handler.require_session():
    return
  parts = [unquote(part) for part in path.split('/')]
  try:
    if parts[0] == 'segment' and len(parts) == 4:
      _, segment, kind, part = parts
      if kind != 'timeline':
        lease = playback().video_part(segment, kind, part)
        handler.send_recording(lease, 'video/mp2t' if part == QCAMERA_PART else 'video/mp4')
        return
      body = playback().timeline_part(segment, part)
      if handler.require_session():
        if part == route_timeline.THUMBNAIL_NAME:
          handler.respond(200, body, 'image/jpeg', cache_control='private, max-age=86400')
        else:
          handler.respond(200, body)
      return
    if len(parts) != 2:
      raise ValueError('Unknown playback request')
    camera, _, kind = parts[1].partition('.')
    if kind == 'm3u8':
      result = playback().playlist(parts[0], camera).encode()
      if handler.require_session():
        handler.respond(200, result, 'application/vnd.apple.mpegurl')
    elif kind == 'json':
      result = playback().timeline_index(parts[0], camera)
      if handler.require_session():
        handler.json(200, result)
    else:
      raise ValueError('Unknown playback request')
    return
  except ValueError:
    status, body = 400, {'error': 'Invalid playback request'}
  except (RecordingMediaMissing, FileNotFoundError):
    status, body = 404, {'error': 'Recording unavailable'}
  except Onroad:
    status, body = 503, {'error': 'The timeline is built after the drive', 'code': 'onroad'}
  except Preparing:
    status, body = 503, {'error': 'Still being prepared', 'code': 'preparing'}
  except (RecordingMediaUnavailable, OSError):
    status, body = 409, {'error': 'Recording could not be prepared'}
  if handler.require_session():
    handler.json(status, body)
