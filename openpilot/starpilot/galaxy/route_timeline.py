"""Engagement spans and the thumbnail of a segment's qlog, for the Galaxy route player's timeline.

Run as `python -m openpilot.starpilot.galaxy.route_timeline <recordings> [<segment> <out_dir>]...` in a nice'd
subprocess; the log schema is only imported there, once per batch.
"""
import bz2
import json
import os
from pathlib import Path
import sys

from openpilot.starpilot.galaxy.drive_history import SEGMENT_NAME
from openpilot.starpilot.galaxy.recording_media import RecordingMediaMissing, VerifiedRecording

QLOG_NAMES = ('qlog.zst', 'qlog.bz2')
TIMELINE_NAME = 'timeline.json'
THUMBNAIL_NAME = 'thumbnail.jpg'
# Part of the cache key: bump it when the parsed output changes, so cached minutes are parsed again.
CACHE_VERSION = 1
# The camera writes one thumbnail per minute, a few seconds in; one this far in is the next minute's, written just
# before the rotation.
LATE_THUMBNAIL_SECONDS = 30
MAX_QLOG_BYTES = 256 * 1024 * 1024
MIN_WALL_TIME = 1577836800  # 2020: an earlier clock was never set
ALERT_LEVELS = {'normal': 0, 'userPrompt': 1, 'critical': 2}
MESSAGE_TYPES = frozenset(('selfdriveState', 'carState', 'starpilotCarState', 'aolAxisState', 'thumbnail', 'clocks'))


def open_qlog(root: Path, segment: str) -> VerifiedRecording:
  """The segment's closed qlog. Raises RecordingMediaMissing without one, RecordingMediaChanged while recording."""
  try:
    return VerifiedRecording(root, segment, QLOG_NAMES[0])
  except RecordingMediaMissing:
    return VerifiedRecording(root, segment, QLOG_NAMES[1])


def _state(state, enabled, aol, steering_pressed):
  # "overriding" counts as active in selfdrived; Always-On Lateral steers while selfdrived stays disabled.
  if state == 'overriding':
    return 'overriding'
  if enabled:
    return 'engaged'
  if aol:
    return 'overriding' if steering_pressed else 'aol'
  return 'disengaged'


def summarize(events):
  """events: (logMonoTime ns, which, message) in log order -> (timeline dict, thumbnail bytes or None, late thumbnail
  (seconds, bytes) or None).

  Each span is [from, to, state, alert level, stopped]; stopped (carState.standstill) is kept beside the state so the
  page can tell long stops from short ones. startedAt is the wall time of the segment's t=0, or None without a clock.

  Every segment's qlog starts with a copy of initData stamped at the *route* start; the next message (the logger's
  sentinel) is the segment's t=0. A few messages logged before it are clamped to 0.
  """
  start = started_at = None
  spans = []
  thumbnail, thumbnail_at, late = None, None, None
  # Latest values, kept with each selfdriveState as it is logged. A minute's first aolAxisState and carState stand for
  # the states logged before them, so until both arrive selfdriveStates wait (a qlog without them flushes them at the
  # end). Always-On Lateral is aolAxisState.lateralActive, which holds through a stop (carControl.latActive does not).
  # Drives recorded on 6.x have only starpilotCarState.alwaysOnLateralEnabled, which 7.0 leaves false.
  aol, has_axis, steering_pressed, standstill, waiting = None, False, None, None, []

  def add(seconds, state, enabled, alert, aol, steering_pressed, stopped):
    key = [_state(state, enabled, aol, steering_pressed), alert, bool(stopped)]
    if spans:
      spans[-1][1] = seconds
    if not spans or spans[-1][2:] != key:
      spans.append([seconds, seconds, *key])

  def fill_waiting(index, value):
    for waited in waiting:
      if waited[index] is None:
        waited[index] = value

  for mono_time, which, message in events:
    if start is None:
      if which != 'initData':
        start = mono_time
      continue
    seconds = round(max(0.0, (mono_time - start) / 1e9), 2)
    if which == 'carState':
      if standstill is None:
        fill_waiting(5, message.steeringPressed)
        fill_waiting(6, message.standstill)
      steering_pressed, standstill = message.steeringPressed, message.standstill
    elif which == 'starpilotCarState' and not has_axis:
      if aol is None:
        fill_waiting(4, message.alwaysOnLateralEnabled)
      aol = message.alwaysOnLateralEnabled
    elif which == 'aolAxisState':
      if not has_axis:
        for waited in waiting:
          waited[4] = message.lateralActive
      aol, has_axis = message.lateralActive, True
    elif which == 'selfdriveState':
      alert = ALERT_LEVELS.get(str(message.alertStatus), 0)
      waiting.append([seconds, str(message.state), message.enabled, alert, aol, steering_pressed, standstill])
    elif which == 'clocks':
      wall = message.wallTimeNanos / 1e9
      if wall >= MIN_WALL_TIME:
        started_at = round(wall - (mono_time - start) / 1e9, 3)  # the latest: a clock set mid-minute wins
    elif which == 'thumbnail' and seconds >= LATE_THUMBNAIL_SECONDS:
      late = seconds, bytes(message.thumbnail)
    elif which == 'thumbnail' and thumbnail is None:
      thumbnail, thumbnail_at = bytes(message.thumbnail), seconds
    if waiting and has_axis and standstill is not None:
      for waited in waiting:
        add(*waited)
      waiting = []
  for waited in waiting:
    add(*waited)
  return {'spans': spans, 'thumbnailAt': thumbnail_at, 'startedAt': started_at}, thumbnail, late


def read_events(source: VerifiedRecording):
  import capnp
  from openpilot.cereal import log

  with os.fdopen(os.dup(source.source_fd), 'rb') as file:
    file.seek(0)
    if source.source_name.endswith('.zst'):
      import zstandard
      data = zstandard.ZstdDecompressor().stream_reader(file).read(MAX_QLOG_BYTES + 1)
    else:
      data = bz2.BZ2Decompressor().decompress(file.read(), MAX_QLOG_BYTES + 1)
  if len(data) > MAX_QLOG_BYTES:
    raise ValueError('Log is too large')
  try:
    for event in log.Event.read_multiple_bytes(data):
      which = event.which()
      yield event.logMonoTime, which, getattr(event, which) if which in MESSAGE_TYPES else None
  except capnp.KjException:
    return  # cut off mid-message (power lost while recording): keep what was read, as LogReader does


def _summary(root: Path, segment: str):
  source = open_qlog(root, segment)
  try:
    result = summarize(read_events(source))
    if not source.current():
      raise ValueError('Log changed while it was read')
    return result
  finally:
    source.close()


def previous_late_thumbnail(root: Path, segment: str):
  """This minute's thumbnail when it landed at the end of the previous segment's qlog, or None."""
  match = SEGMENT_NAME.fullmatch(segment)
  if match is None or int(match['number']) == 0:
    return None
  try:
    late = _summary(root, f"{match['route']}--{int(match['number']) - 1}")[2]
  except Exception:
    return None
  return None if late is None else late[1]


def parse(root: Path, segment: str, out_dir: Path) -> None:
  timeline, thumbnail, late = _summary(root, segment)
  if thumbnail is None:
    thumbnail = previous_late_thumbnail(root, segment)
    if thumbnail is not None:
      timeline['thumbnailAt'] = 0.0  # written just before this minute started
    elif late is not None:
      # None of its own anywhere (e.g. a route's first minute): the next minute's, from this minute's end, is closest.
      timeline['thumbnailAt'], thumbnail = late
  if thumbnail is not None:
    (out_dir / THUMBNAIL_NAME).write_bytes(thumbnail)
  # timeline.json marks a finished pair (kept even if the batch is killed later), so it appears whole or not at all.
  partial = out_dir / f'{TIMELINE_NAME}.partial'
  partial.write_text(json.dumps(timeline, separators=(',', ':')))
  partial.replace(out_dir / TIMELINE_NAME)


def main(args: list[str]) -> int:
  """Parse (segment, out_dir) pairs in order. A failed pair doesn't stop the rest; only the first (requested) one
  sets the exit status."""
  root, status = Path(args[0]), 0
  for index in range(1, len(args) - 1, 2):
    try:
      parse(root, args[index], Path(args[index + 1]))
    except Exception as error:
      print(f'route_timeline: {args[index]}: {error!r}', file=sys.stderr)
      if index == 1:
        status = 1
  return status


if __name__ == '__main__':
  sys.exit(main(sys.argv[1:]))
