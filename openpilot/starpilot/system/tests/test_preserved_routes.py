import os
from collections import namedtuple

import openpilot.system.loggerd.deleter as deleter
from openpilot.starpilot.system import preserved_routes

PRESERVED = '0000006a--9f0a7bdf9c'
OTHER = '0000006b--9f0a7bdf9d'
Stats = namedtuple('Stats', ['f_bavail', 'f_blocks', 'f_frsize'])


def segments(root, route, numbers, recorded=1_700_000_000, size=1):
  paths = []
  for number in numbers:
    path = root / f'{route}--{number}'
    path.mkdir(parents=True)
    (path / 'qlog.zst').write_bytes(b'x' * size)
    os.utime(path / 'qlog.zst', (recorded + number, recorded + number))
    paths.append(path)
  return paths


def flag(path, name=preserved_routes.ROUTE_PRESERVE_ATTR):
  os.setxattr(path, name, b'1')


def protected(root):
  candidates = deleter._directories_by_age(deleter.recording_roots(root))
  return {name for _, name in preserved_routes.preserved_route_segments(candidates)}


def delete(monkeypatch, root, count):
  monkeypatch.setenv('LOG_ROOT', str(root))
  monkeypatch.setattr(deleter, 'get_available_bytes', lambda default=None: 0)
  monkeypatch.setattr(deleter, 'get_available_percent', lambda default=None: 0)
  return [os.path.basename(deleter.deleter_step()[1] or '') for _ in range(count)]


def test_any_flagged_segment_protects_its_whole_route(tmp_path):
  flag(segments(tmp_path, PRESERVED, range(12))[7])
  segments(tmp_path, OTHER, range(2))
  (tmp_path / 'boot').mkdir()
  assert protected(tmp_path) == {f'{PRESERVED}--{n}' for n in range(12)}


def test_a_bookmark_alone_does_not_protect_the_route(tmp_path):
  flag(segments(tmp_path, OTHER, range(3))[1], deleter.PRESERVE_ATTR_NAME)
  assert protected(tmp_path) == set()


def test_deleter_hook_never_raises(monkeypatch, tmp_path):
  flag(segments(tmp_path, PRESERVED, (0,))[0])
  logged = []

  def broken(path):
    raise RuntimeError('boom')

  monkeypatch.setattr(preserved_routes, '_flagged', broken)
  monkeypatch.setattr(preserved_routes.cloudlog, 'exception', lambda *args, **kwargs: logged.append(args))
  assert protected(tmp_path) == set()
  assert logged


def test_deleter_takes_a_preserved_route_last_but_still_takes_it(monkeypatch, tmp_path):
  for path in segments(tmp_path, PRESERVED, range(8)):  # the oldest route, longer than a bookmark would keep
    flag(path)
  segments(tmp_path, OTHER, range(3), recorded=1_700_100_000)
  (tmp_path / 'boot').mkdir()
  order = [f'{OTHER}--{n}' for n in range(3)] + [f'{PRESERVED}--{n}' for n in range(8)] + ['boot']
  assert delete(monkeypatch, tmp_path, len(order)) == order


def test_many_preserved_routes_do_not_use_up_the_bookmarks(monkeypatch, tmp_path):
  bookmarked = segments(tmp_path, OTHER, range(3), recorded=1_600_000_000)
  flag(bookmarked[2], deleter.PRESERVE_ATTR_NAME)
  for number in range(7):
    for path in segments(tmp_path, f'{number:08x}--9f0a7bdf9c', range(2), recorded=1_700_000_000 + number * 1000):
      flag(path)
  segments(tmp_path, '000000ff--9f0a7bdf9c', range(1), recorded=1_800_000_000)
  # Only the unprotected drive goes first, although it is the newest.
  assert delete(monkeypatch, tmp_path, 2) == ['000000ff--9f0a7bdf9c--0', f'{OTHER}--0']


def test_preserved_storage_counts_only_preserved_routes(monkeypatch, tmp_path):
  flag(segments(tmp_path, PRESERVED, range(2), size=100)[0])
  segments(tmp_path, OTHER, range(1), size=1000)
  monkeypatch.setattr(preserved_routes.os, 'statvfs', lambda path: Stats(f_bavail=0, f_blocks=4, f_frsize=100))
  assert preserved_routes.preserved_storage(tmp_path) == {'routes': 1, 'bytes': 200, 'percent': 50.0, 'warnPercent': 40}


def test_preserved_storage_without_recordings(tmp_path):
  assert preserved_routes.preserved_storage(tmp_path)['routes'] == 0
  assert preserved_routes.preserved_storage(tmp_path / 'missing') is None
