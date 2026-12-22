"""Whole-route preserve, set from Galaxy and honored by the deleter.

Stock bookmarks flag one segment with user.preserve, which the deleter keeps with the 2 segments before it (newest 5
only). A Galaxy preserve flags every segment of the route with its own attribute instead, so the deleter keeps the
whole route and bookmarks don't count against it. Preserved routes are deleted last, not never: recording must go on.
Must not import the deleter, which imports this.
"""
import os

from openpilot.common.swaglog import cloudlog
from openpilot.system.loggerd.storage_roots import recording_roots

ROUTE_PRESERVE_ATTR = 'user.sp_preserve_route'
ROUTE_PRESERVE_VALUE = b'1'
# Galaxy warns when preserved routes take this share of storage or more.
PRESERVED_WARN_PERCENT = 40


def _route_name(segment: str) -> str | None:
  route, _, number = segment.rpartition('--')
  return route if route and number.isdecimal() else None


def _flagged(path: str) -> bool:
  # Read directly: loggerd's xattr_cache never sees a flag set after its first read.
  try:
    return os.getxattr(path, ROUTE_PRESERVE_ATTR, follow_symlinks=False) == ROUTE_PRESERVE_VALUE
  except (AttributeError, OSError):  # AttributeError: no os.getxattr (macOS)
    return False


def _preserved_segments(segments: list) -> set:
  """Of (root, name) pairs, those whose route carries the flag on any segment."""
  routed = [(key, (key[0], route)) for key in segments if (route := _route_name(key[1])) is not None]
  routes = set()
  for (root, name), route in routed:
    if route not in routes and _flagged(os.path.join(root.path, name)):
      routes.add(route)
  return {key for key, route in routed if route in routes}


def preserved_route_segments(candidates) -> set:
  """Deleter hook: keys of the candidates that belong to a preserved route. Never raises; on error, stock behavior."""
  try:
    return _preserved_segments([candidate.key for candidate in candidates])
  except Exception:
    cloudlog.exception('preserved_routes: failed to read route preserve flags')
    return set()


def listed_first(root, segments, max_routes: int, max_segments: int) -> set:
  """The preserved routes a drive list shows even when newer drives fill it, at most half of it. Takes its
  [(segment name, route)] in newest-first order."""
  sizes: dict = {}
  preserved: dict = {}
  for name, route in segments:
    sizes[route] = sizes.get(route, 0) + 1
    if route not in preserved and _flagged(os.path.join(root, name)):
      preserved[route] = None
  first, room = set(), max_segments // 2
  for route in preserved:
    if len(first) < max_routes // 2 and sizes[route] <= room:
      first.add(route)
      room -= sizes[route]
  return first


def preserved_storage(log_root) -> dict | None:
  """How much storage preserved routes take, over every root the deleter manages. None if it can't be read."""
  try:
    roots = recording_roots(log_root)
    preserved = _preserved_segments([(root, name) for root in roots for name in os.listdir(root.path)])
    disk = os.statvfs(log_root)
  except OSError:
    return None
  used = 0
  for root, name in preserved:
    try:
      with os.scandir(os.path.join(root.path, name)) as entries:
        used += sum(entry.stat(follow_symlinks=False).st_size for entry in entries if entry.is_file(follow_symlinks=False))
    except OSError:
      continue  # deleted since the listing
  total = disk.f_blocks * disk.f_frsize
  return {'routes': len({(root.path, _route_name(name)) for root, name in preserved}), 'bytes': used,
          'percent': round(used * 100 / total, 1) if total > 0 else 0, 'warnPercent': PRESERVED_WARN_PERCENT}
