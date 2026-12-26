"""Device history: 12V battery voltage and device temperatures, as 10-minute buckets plus one summary row per drive
or park.

hardwared feeds DeviceHistory.update() at 2 Hz with the panda's instant voltage and the thermal readings it already
takes for deviceState. update() only does in-memory work; SQLite writes happen on a background writer thread, so a
slow disk can never stall hardwared's loop. The Galaxy reads the database through read_history().

Battery: the device is off for most of a parked car's life (it shuts down DeviceShutdown hours after parking), so
the long-term signal is the per-park summary: the smoothed voltage 1/3/6 hours after parking, with the device's own
load included, plus the parked drop rate.

Temperatures: the question is what staying on while parked in a hot car does to the device. Each park records the
peak and mean SoC temperature, the cabin air at the intake and how much the device adds over it (self-heating), the
fan (capped at PARKED_FAN_CAP_PCT without ignition) and the time over hardwared's parked limit (s_hot). For a
park that starts at boot, intake_at_start is the cabin air the device sat in while it was off.

Storage is bounded by row count, never by age: a device clock that is wrong (invalid at boot, corrected later) must not
be able to delete good history. The newest MAX_SAMPLE_ROWS buckets and MAX_SESSION_ROWS finished sessions are kept.
Everything here fails soft: a locked, full, corrupt or slow database only costs history, never hardwared's loop.
"""
import datetime
import os
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import DT_HW
from openpilot.common.swaglog import cloudlog
from openpilot.common.time_helpers import MAX_DATE, min_date
from openpilot.common.hardware import PC
from openpilot.common.hardware.hw import Paths

SAMPLE_INTERVAL_S = 600
MAX_SAMPLE_ROWS = 10_000              # about 70 days of 10-minute buckets, a little over 1 MB
MAX_SESSION_ROWS = 10_000
MAX_DB_PAGES = 8192                   # hard cap on the file (32 MB at 4 KB pages); a write past it fails like a full disk
TRIM_INTERVAL_S = 24 * 3600           # monotonic, in the writer
TRIM_ROWS = 500                       # or once this many rows were added, so the tables stay within this much of the caps
MIN_EDGE_FLUSH_S = 60.                # an ignition edge hands data to the writer at most this often
MAX_QUEUE = 8                         # snapshots waiting for the writer; past it nothing is handed over until it catches up
MAX_PENDING_SESSIONS = 64
FUTURE_SLACK_S = 3600.                # readers ignore rows stamped more than this ahead of now
RESUME_GAP_S = 15 * 60                 # a restart within this gap continues the open session instead of splitting it
PARK_OFFSETS_H = (1, 3, 6)
# The v_at_Nh marks are timed from when the battery started resting: switch-off, or the end of a charge while parked
# (the DC-DC topping up the 12V, plug-in charging). Charging is told from the raw voltage, which drops within seconds
# when it stops; the smoothed one takes minutes.
CHARGE_V = 13.5                        # above the surface charge left after a charge (~13.0-13.3 V), below the DC-DC's 14+ V
CHARGE_MIN_S = 60.                     # held this long above CHARGE_V is a charge, not the seconds after switch-off
REST_CONFIRM_S = 60.                   # held this long below CHARGE_V ends a charge; a shorter dip doesn't
SMOOTHING_TAU_S = 45.                  # matches PowerMonitoring's car voltage filter
MAX_PENDING_BUCKETS = 24 * 3600 // SAMPLE_INTERVAL_S  # buckets held in memory while the clock is invalid
DEFAULT_CUTOFF_V = 11.8                # PowerMonitoring's VBATT_PAUSE_CHARGING, without importing it into the Galaxy
STOP_TIMEOUT_S = 2.0                   # how long stop() waits for the writer; manager SIGKILLs hardwared after 5 s
# hardwared's limits per device type, duplicated to keep hardwared out of the Galaxy (a test pins them). They only
# label the Galaxy charts: hardwared tells the recorder itself when the parked limit is hit (Thermal.hot).
# dangerC: OFFROAD_DANGER_TEMP, offroad above it (for 5 min) the thermal status goes critical and no drive starts.
# overheatedC: THERMAL_BANDS[ok].max_temp, above it overheated (left again below THERMAL_BANDS[overheated].min_temp).
THERMAL_LIMITS = {
  "mici": {"dangerC": 85., "overheatedC": 100.},
  "other": {"dangerC": 75., "overheatedC": 96.},
}
PARKED_FAN_CAP_PCT = 30                # TiciFanController's limit without ignition


def thermal_limits(device_type: str) -> dict:
  return {**THERMAL_LIMITS["mici" if device_type == "mici" else "other"], "parkedFanCapPct": PARKED_FAN_CAP_PCT}
# The first version of the tables. Every column added since is nullable and comes from the stats tables or
# REST_COLUMNS below; _Writer adds whichever are missing, so a fresh database and one from an older version end up
# the same.
SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  ts_start REAL NOT NULL,
  ts_end REAL NOT NULL,
  v_min REAL NOT NULL,
  v_mean REAL NOT NULL,
  v_max REAL NOT NULL,
  onroad INTEGER NOT NULL,
  draw_w REAL
);
CREATE INDEX IF NOT EXISTS samples_ts_end ON samples(ts_end);
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  start_ts REAL NOT NULL,
  end_ts REAL NOT NULL,
  v_start REAL,
  v_end REAL,
  v_min REAL,
  v_max REAL,
  v_mean REAL,
  n INTEGER NOT NULL DEFAULT 0,
  v_at_1h REAL,
  v_at_3h REAL,
  v_at_6h REAL,
  start_flag TEXT NOT NULL,
  end_reason TEXT
);
CREATE INDEX IF NOT EXISTS sessions_end_ts ON sessions(end_ts);
"""

# (column, kind, reading key). kind: min / max / mean / sum / first / last, all over the readings that have the key
BUCKET_STATS = (
  ("v_min", "min", "v"),
  ("v_mean", "mean", "v"),
  ("v_max", "max", "v"),
  ("draw_w", "mean", "draw_w"),
  ("soc_mean", "mean", "soc"),
  ("soc_max", "max", "soc"),
  ("cpu_max", "max", "cpu"),
  ("gpu_max", "max", "gpu"),
  ("mem_max", "max", "mem"),
  ("intake_mean", "mean", "intake"),
  ("intake_max", "max", "intake"),
  ("exhaust_mean", "mean", "exhaust"),
  ("fan_pct_mean", "mean", "fan_pct"),
  ("fan_rpm_mean", "mean", "fan_rpm"),
  ("s_hot", "sum", "s_hot"),
  ("s_overheated", "sum", "s_overheated"),
)
SESSION_STATS = (
  ("v_start", "first", "v"),
  ("v_end", "last", "v_smooth"),
  ("v_min", "min", "v"),
  ("v_max", "max", "v"),
  ("v_mean", "mean", "v"),
  ("soc_max", "max", "soc"),
  ("soc_mean", "mean", "soc"),
  ("intake_max", "max", "intake"),
  ("intake_mean", "mean", "intake"),
  ("intake_at_start", "first", "intake"),
  ("self_heat_mean", "mean", "self_heat"),
  ("fan_pct_mean", "mean", "fan_pct"),
  ("fan_rpm_mean", "mean", "fan_rpm"),
  ("s_hot", "sum", "s_hot"),
  ("s_overheated", "sum", "s_overheated"),
)
# A park's rest window, which the v_at_Nh marks are timed from (NULL for drives):
# rest_start_ts: when the battery started resting; NULL while unknown (the device booted in a park at rest) or charging
# rest_end_ts, v_rest_end: the window's last reading (smoothed voltage), for the drop rate
# rest_from: "ignition" (switch-off) or "charge" (the end of a charge)
# topups: charges during the park; rest_closed: a charge came after a mark was taken, so the later marks stay empty
REST_COLUMNS = (
  ("rest_start_ts", "REAL"),
  ("rest_end_ts", "REAL"),
  ("v_rest_end", "REAL"),
  ("rest_from", "TEXT"),
  ("topups", "INTEGER"),
  ("rest_closed", "INTEGER"),
)
SAMPLE_COLUMNS = ("ts_start", "ts_end", "onroad", *(column for column, _, _ in BUCKET_STATS))
# what read_history returns per metric; sessions always carry every column
METRIC_SAMPLE_COLUMNS = {
  "battery": ("ts_start", "ts_end", "onroad", "v_min", "v_mean", "v_max", "draw_w"),
  "thermal": ("ts_start", "ts_end", "onroad", "soc_mean", "soc_max", "cpu_max", "gpu_max", "mem_max", "intake_mean",
              "intake_max", "exhaust_mean", "fan_pct_mean", "fan_rpm_mean", "s_hot", "s_overheated"),
}
_NO_THERMAL = dict.fromkeys(("soc", "cpu", "gpu", "mem", "intake", "exhaust", "fan_pct", "fan_rpm", "self_heat",
                             "s_hot", "s_overheated"))


def default_db_path() -> str:
  """The same file 6.x used, so history carries on across an update and a return to 6.x. A named OPENPILOT_PREFIX gets its
  own directory. Never /tmp: it is a small tmpfs on the device."""
  if PC:
    root = Path(Paths.comma_home()) / "device_history"
  else:
    root = Path("/data/media/0/device_history" + os.environ.get("OPENPILOT_PREFIX", ""))
  return str(root / "device.db")


def _make_clock_valid():
  """time_helpers.system_time_valid(), with its one file stat (the build date of systemd) done now, not at every call:
  the recorder checks the clock on hardwared's thread."""
  earliest = min_date()
  return lambda: earliest < datetime.datetime.now() < MAX_DATE


def _r(value: float | None) -> float | None:
  return None if value is None else round(value, 3)


@dataclass(frozen=True, slots=True)
class Thermal:
  """One thermal reading, from the values hardwared already puts in deviceState. °C unless noted; None for a zone
  the device doesn't have (the comma 3 has no intake or exhaust)."""
  soc: float                 # max of CPU, GPU, memory and PMIC: the unfiltered input to hardwared's all_comp_temp
  cpu: float | None = None
  gpu: float | None = None
  mem: float | None = None
  intake: float | None = None   # air at the fan intake: cabin air, the reference for self-heating
  exhaust: float | None = None
  fan_pct: float | None = None  # desired fan speed, %
  fan_rpm: float | None = None
  hot: bool = False             # hardwared's parked limit: offroad 5 min and over OFFROAD_DANGER_TEMP, no drive starts
  overheated: bool = False      # thermal status overheated or critical


class _Stats:
  """Running aggregates over readings, as declared by one of the stats tables."""
  __slots__ = ("spec", "acc", "count")

  def __init__(self, spec: tuple):
    self.spec = spec
    self.acc: dict[str, float | None] = {column: None for column, _, _ in spec}
    self.count: dict[str, int] = {column: 0 for column, _, _ in spec}

  def add(self, reading: dict):
    acc = self.acc
    for column, kind, key in self.spec:
      x = reading[key]
      if x is None:
        continue
      current = acc[column]
      if kind == "mean" or kind == "sum":
        acc[column] = x if current is None else current + x
        self.count[column] += 1
      elif kind == "max":
        if current is None or x > current:
          acc[column] = x
      elif kind == "min":
        if current is None or x < current:
          acc[column] = x
      elif kind == "first":
        if current is None:
          acc[column] = x
      else:  # last
        acc[column] = x

  def values(self) -> dict:
    out = {}
    for column, kind, _ in self.spec:
      value = self.acc[column]
      if kind == "mean" and value is not None:
        value /= self.count[column]
      out[column] = _r(value)
    return out


def _merge_stat(kind: str, new, n_new: int, old, n_old: int):
  """Combine one session stat from a resumed row (old) with this run's (new)."""
  if old is None:
    return new
  if new is None:
    return old
  if kind == "first":
    return old
  if kind == "last":
    return new
  if kind == "min":
    return min(new, old)
  if kind == "max":
    return max(new, old)
  if kind == "sum":
    return _r(new + old)
  # mean, weighted by the session's reading count: a zone missing for some readings of a session skews it slightly
  total = n_new + n_old
  return _r((new * n_new + old * n_old) / total) if total else new


@dataclass
class _Bucket:
  start: float
  end: float
  onroad: bool
  stats: _Stats = field(default_factory=lambda: _Stats(BUCKET_STATS))
  n: int = 0

  def add(self, now: float, reading: dict):
    self.end = now
    self.stats.add(reading)
    self.n += 1

  def row(self, offset: float) -> tuple:
    values = self.stats.values()
    return (self.start + offset, self.end + offset, int(self.onroad), *(values[column] for column, _, _ in BUCKET_STATS))


@dataclass
class _Session:
  kind: str             # "drive" or "park"
  start: float          # monotonic
  last: float
  start_flag: str       # "clean" (ignition edge), "ign_on_at_boot" or "ign_off_at_boot"
  seq: int = 0          # identifies the session to the writer, which owns its database id
  stats: _Stats = field(default_factory=lambda: _Stats(SESSION_STATS))
  n: int = 0
  v_at: dict = field(default_factory=dict)
  end_reason: str | None = None
  # the rest window (parks only, see REST_COLUMNS); monotonic times
  rest_start: float | None = None
  rest_from: str | None = None
  rest_end: float | None = None
  v_rest_end: float | None = None
  rest_closed: bool = False
  topups: int = 0               # charges confirmed in this run
  charging: bool = False
  above_since: float | None = None
  below_since: float | None = None

  def __post_init__(self):
    if self.kind == "park" and self.start_flag == "clean":
      self.rest_start, self.rest_from = self.start, "ignition"

  def add(self, now: float, reading: dict):
    self.last = now
    self.stats.add(reading)
    self.n += 1
    if self.kind != "park":
      return
    self._track_charge(now, reading["v"])
    # readings above CHARGE_V may be the start of a charge: leave them out, so its first minute doesn't end the window
    if self.rest_start is None or self.rest_closed or self.charging or self.above_since is not None:
      return
    self.rest_end, self.v_rest_end = now, reading["v_smooth"]
    for hours in PARK_OFFSETS_H:
      if hours not in self.v_at and now - self.rest_start >= hours * 3600:
        self.v_at[hours] = reading["v_smooth"]

  def _track_charge(self, now: float, v: float):
    if v >= CHARGE_V:
      self.below_since = None
      if self.above_since is None:
        self.above_since = now
      if not self.charging and now - self.above_since >= CHARGE_MIN_S:
        self.charging = True
        self.topups += 1
        if any(value is not None for value in self.v_at.values()):
          self.rest_closed = True  # keep every mark from one window
        elif not self.rest_closed:
          self.rest_start = self.rest_end = self.v_rest_end = None
          self.v_at = {}
      return
    self.above_since = None
    if not self.charging:
      return
    if self.below_since is None:
      self.below_since = now
    if now - self.below_since >= REST_CONFIRM_S:
      self.charging = False
      if not self.rest_closed:
        self.rest_start, self.rest_from = self.below_since, "charge"
      self.below_since = None

  def adopt_rest(self, resumed: dict, offset: float) -> bool:
    """Continue the rest window of the session this run resumes; False when this run keeps its own.

    A charge this run found before the resume landed (the wall clock was still invalid) came after that window, and is
    handled like a charge within one run: with no mark taken in it yet, this run's window replaces it; otherwise it
    closes it, so every mark in the park comes from one rest."""
    charged = self.topups or self.charging
    if charged and (resumed["rest_start_ts"] is None or not (resumed["v_at"] or resumed["rest_closed"])):
      return False
    def mono(ts):
      return None if ts is None else ts - offset
    self.rest_start, self.rest_end = mono(resumed["rest_start_ts"]), mono(resumed["rest_end_ts"])
    self.rest_from, self.v_rest_end = resumed["rest_from"], resumed["v_rest_end"]
    self.rest_closed = bool(charged or resumed["rest_closed"])
    return True

  def values(self, offset: float) -> dict:
    park = self.kind == "park"
    def wall(t):
      return None if t is None else t + offset
    return {
      "kind": self.kind,
      "start_ts": self.start + offset,
      "end_ts": self.last + offset,
      **self.stats.values(),
      "n": self.n,
      "v_at_1h": _r(self.v_at.get(1)),
      "v_at_3h": _r(self.v_at.get(3)),
      "v_at_6h": _r(self.v_at.get(6)),
      "start_flag": self.start_flag,
      "end_reason": self.end_reason,
      "rest_start_ts": wall(self.rest_start),
      "rest_end_ts": wall(self.rest_end),
      "v_rest_end": _r(self.v_rest_end),
      "rest_from": self.rest_from,
      "topups": self.topups if park else None,
      "rest_closed": int(self.rest_closed) if park else None,
    }


class DeviceHistory:
  # Rows outlive reboots, so they are stamped with wall time (once it is valid), not monotonic time
  def __init__(self, db_path: str | None = None, clock_valid=None, wall_time=time.time):  # noqa: TID251
    self.db_path = db_path or default_db_path()
    self._clock_valid = clock_valid or _make_clock_valid()
    self._wall_time = wall_time
    self._filter = FirstOrderFilter(0., SMOOTHING_TAU_S, DT_HW, initialized=False)
    self._writer = _Writer(self.db_path)
    self._offset: float | None = None   # wall time minus monotonic time, measured at each flush once the clock is valid
    self._pending: list[_Bucket] = []   # finished buckets not yet handed to the writer
    self._bucket: _Bucket | None = None
    self._session: _Session | None = None
    self._ended: list[_Session] = []    # finished sessions not yet handed to the writer
    self._seq = 0
    self._closed = False
    self._handed_off = False          # a snapshot has gone to the writer
    self._last_flush: float | None = None

  def update(self, now: float, voltage_mv: float | None, ignition: bool, power_draw_w: float = 0.,
             thermal: Thermal | None = None):
    """Feed one reading. now is time.monotonic(); voltage_mv is the panda's instant voltage. Nothing is recorded
    without a voltage (no panda), temperatures included."""
    if self._closed or not voltage_mv or voltage_mv <= 0 or self._writer.disabled:
      return
    self._apply_resume(now)
    v = voltage_mv / 1000.
    reading = {"v": v, "v_smooth": self._filter.update(v), "draw_w": power_draw_w, **self._thermal_reading(thermal)}

    kind = "drive" if ignition else "park"
    edge = False
    if self._session is None:
      self._session = self._new_session(kind, now, "ign_on_at_boot" if ignition else "ign_off_at_boot")
    elif self._session.kind != kind:
      self._end_bucket()
      self._end_session("ignition")
      self._session = self._new_session(kind, now, "clean")
      edge = True

    if self._bucket is None:
      self._bucket = _Bucket(now, now, ignition)
    self._bucket.add(now, reading)
    self._session.add(now, reading)

    if now - self._bucket.start >= SAMPLE_INTERVAL_S:
      self._end_bucket()
      self._flush(now)
    elif (edge or not self._handed_off) and (self._last_flush is None or now - self._last_flush >= MIN_EDGE_FLUSH_S):
      # hand the boot session over at once (as soon as the clock is valid): the writer then finds a session the
      # last run left open, and the resume lands before any v_at_Nh mark this run records could fall. An edge that
      # comes within a minute of the last hand-over waits for the next one (a flapping ignition line must not
      # become a stream of disk writes); the session stays in memory until then.
      self._flush(now)

  def _thermal_reading(self, thermal: Thermal | None) -> dict:
    if thermal is None:
      return _NO_THERMAL
    return {
      "soc": thermal.soc,
      "cpu": thermal.cpu,
      "gpu": thermal.gpu,
      "mem": thermal.mem,
      "intake": thermal.intake,
      "exhaust": thermal.exhaust,
      "fan_pct": thermal.fan_pct,
      "fan_rpm": thermal.fan_rpm,
      "self_heat": None if thermal.intake is None else thermal.soc - thermal.intake,
      # each reading stands for one hardwared cycle
      "s_hot": DT_HW if thermal.hot else 0.,
      "s_overheated": DT_HW if thermal.overheated else 0.,
    }

  def close(self, reason: str, now: float | None = None):
    """End the open session (e.g. reason="low_voltage" when hardwared decides to shut down) and hand everything
    to the writer. Doesn't wait for it; stop() does that once hardwared's loop exits."""
    if self._closed:
      return
    now = time.monotonic() if now is None else now
    self._end_bucket()
    if self._session is not None:
      self._end_session(reason)
    self._flush(now, final=True)
    self._closed = True

  def stop(self, now: float | None = None, timeout: float | None = STOP_TIMEOUT_S) -> bool:
    """hardwared is exiting: hand off the open bucket and session, then wait up to timeout for the writer.
    The session is left open, so the next run resumes it or closes it as "unknown"."""
    if not self._closed:
      now = time.monotonic() if now is None else now
      self._end_bucket()
      self._flush(now, final=True)
      self._closed = True
    return self._writer.drain(timeout)

  def drain(self, timeout: float | None = None) -> bool:
    """Wait until everything handed to the writer so far is processed."""
    return self._writer.drain(timeout)

  def _new_session(self, kind: str, now: float, start_flag: str) -> _Session:
    self._seq += 1
    return _Session(kind, now, now, start_flag, seq=self._seq)

  def _apply_resume(self, now: float):
    # The writer found that this run continues a session the previous run left open: adopt its start and rest
    # window, so v_at_Nh is measured from when the battery really started resting
    resumed = self._writer.resumed()
    if resumed is None or self._session is None or self._session.seq != resumed["seq"]:
      return
    session = self._session
    session.start = resumed["start_ts"] - self._offset
    if session.kind != "park":
      return
    if not session.adopt_rest(resumed, self._offset) or session.rest_start is None:
      return
    v_at = {}
    for hours in PARK_OFFSETS_H:
      if hours in resumed["v_at"]:
        v_at[hours] = resumed["v_at"][hours]
      elif session.rest_start + hours * 3600 <= now:
        # the mark fell while the device was off (or earlier in this run, timed from the wrong start): there is
        # no reading from then, so leave it empty rather than store a later one
        v_at[hours] = None
    session.v_at = v_at

  def _end_bucket(self):
    if self._bucket is not None and self._bucket.n:
      self._pending.append(self._bucket)
      del self._pending[:-MAX_PENDING_BUCKETS]
    self._bucket = None

  def _end_session(self, reason: str):
    self._session.end_reason = reason
    self._ended.append(self._session)
    del self._ended[:-MAX_PENDING_SESSIONS]
    self._session = None

  def _flush(self, now: float, final: bool = False):
    # Measured again at every flush, so a later NTP/GPS correction also moves the rows stamped after it
    if self._clock_valid():
      self._offset = self._wall_time() - now
    elif self._offset is None:
      if final:
        cloudlog.warning(f"device_history: wall clock never became valid, dropping {len(self._pending)} buckets")
      return

    sessions = self._ended + ([self._session] if self._session is not None else [])
    self._last_flush = now
    accepted = self._writer.submit(_Snapshot(
      rows=[b.row(self._offset) for b in self._pending],
      sessions=[(s.seq, s.values(self._offset)) for s in sessions],
      wall_now=now + self._offset,
    ))
    if not accepted:  # the writer is not keeping up (or is off): keep the data, bounded, for the next hand-over
      return
    self._handed_off = True
    self._pending.clear()
    self._ended.clear()


@dataclass
class _Snapshot:
  rows: list[tuple]                 # finished buckets, in SAMPLE_COLUMNS order
  sessions: list[tuple[int, dict]]  # (seq, column values), oldest first; the open session last
  wall_now: float


def _add_missing_columns(db: sqlite3.Connection):
  session_columns = [(column, "REAL") for column, _, _ in SESSION_STATS] + list(REST_COLUMNS)
  added = set()
  for table, columns in (("samples", [(column, "REAL") for column in SAMPLE_COLUMNS]), ("sessions", session_columns)):
    existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    for column, sql_type in columns:
      if column not in existing:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
        added.add(column)
  if "rest_start_ts" in added:
    # parks recorded before the rest window: those that began at switch-off rested from their start
    db.execute("""UPDATE sessions SET rest_start_ts = start_ts, rest_end_ts = end_ts, v_rest_end = v_end,
                  rest_from = 'ignition', topups = 0, rest_closed = 0 WHERE kind = 'park' AND start_flag = 'clean'""")


def _is_full(error: Exception) -> bool:
  return isinstance(error, sqlite3.OperationalError) and "full" in str(error).lower()


def _is_corrupt(error: Exception) -> bool:
  """sqlite3 raises a plain DatabaseError (not OperationalError, which is locked, full, unwritable) for a damaged file."""
  if isinstance(error, sqlite3.OperationalError):
    return False
  text = str(error).lower()
  return isinstance(error, sqlite3.DatabaseError) and ("malformed" in text or "not a database" in text or "corrupt" in text)


class _Writer:
  """Owns the SQLite connection and does every write on its own thread. Data from a failed write is kept (bounded) and
  retried with the next snapshot. A damaged file is set aside once as <db>.corrupt and a new one started; damage again in
  the same run turns recording off until the next start."""
  def __init__(self, db_path: str):
    self.db_path = db_path
    self._queue: queue.Queue = queue.Queue(maxsize=MAX_QUEUE)
    self._resumed: queue.Queue = queue.Queue()
    self._thread: threading.Thread | None = None
    self._db: sqlite3.Connection | None = None
    self._rows: list[tuple] = []        # not yet written
    self._sessions: dict[int, dict] = {}  # seq -> latest values, not yet written
    self._ids: dict[int, int] = {}      # seq -> sessions.id
    self._base: dict[int, dict] = {}    # seq -> the row a resumed session continues
    self._reconciled = False
    self._last_trim: float | None = None  # monotonic; None makes the next write trim first
    self._added = 0                     # rows inserted since the last trim
    self._failing = False               # the last write failed: logged once per outage
    self._corrupt_count = 0
    self.disabled = False

  def submit(self, snapshot: _Snapshot) -> bool:
    """Never blocks. False when the data was not taken (writer off, or it is behind): the caller keeps it."""
    if self.disabled:
      return False
    try:
      if self._thread is None:
        self._thread = threading.Thread(target=self._run, name="device-history-writer", daemon=True)
        self._thread.start()
      self._queue.put_nowait(snapshot)
    except (queue.Full, RuntimeError):
      return False
    return True

  def drain(self, timeout: float | None = None) -> bool:
    if self._thread is None:
      return True
    done = threading.Event()
    started = time.monotonic()
    try:
      self._queue.put(done, timeout=timeout)  # drain() is for stop() and tests, never for the loop
    except queue.Full:
      return False
    return done.wait(None if timeout is None else max(0., timeout - (time.monotonic() - started)))

  def resumed(self) -> dict | None:
    try:
      return self._resumed.get_nowait()
    except queue.Empty:
      return None

  def _run(self):
    while True:
      item = self._queue.get()
      if isinstance(item, threading.Event):
        item.set()
        continue
      if self.disabled:
        continue
      try:
        self._write(item)
      except Exception:
        cloudlog.exception("device_history: writer failed")

  def _write(self, snapshot: _Snapshot):
    self._rows += snapshot.rows
    del self._rows[:-MAX_PENDING_BUCKETS]
    for seq, values in snapshot.sessions:
      self._sessions[seq] = values
    while len(self._sessions) > MAX_PENDING_SESSIONS:
      del self._sessions[min(self._sessions)]  # the oldest unwritten one; the open session has the highest seq

    inserted: list[int] = []
    try:
      db = self._connect()
      if not self._reconciled:
        self._reconcile(db)
        self._reconciled = True

      # Before the inserts and in its own transaction, so it frees room for them when the file is at its size cap
      if self._last_trim is None or self._added >= TRIM_ROWS or time.monotonic() - self._last_trim >= TRIM_INTERVAL_S:
        with db:
          _trim(db)
        self._last_trim = time.monotonic()
        self._added = 0

      try:
        with db:
          if self._rows:
            db.executemany(f"INSERT INTO samples ({', '.join(SAMPLE_COLUMNS)}) VALUES ({', '.join('?' * len(SAMPLE_COLUMNS))})",
                           self._rows)
          for seq, values in self._sessions.items():
            if self._write_session(db, seq, self._merged(seq, values)):
              inserted.append(seq)
      except sqlite3.Error:
        for seq in inserted:  # rolled back, so insert them again next time
          del self._ids[seq]
        raise
    except (sqlite3.Error, OSError) as e:
      self._failed(e)
      return

    if self._failing:
      self._failing = False
      cloudlog.info("device_history: writing again")
    self._added += len(self._rows) + len(inserted)
    for seq, values in self._sessions.items():
      if values["end_reason"] is not None:  # finished; it won't be sent again
        self._ids.pop(seq, None)
        self._base.pop(seq, None)
    self._rows.clear()
    self._sessions.clear()

  def _failed(self, error: Exception):
    if not self._failing:  # one line per outage, not one per retry
      self._failing = True
      cloudlog.error(f"device_history: write failed, will retry: {error!r}")
    if _is_full(error):
      self._last_trim = None  # trim before the retry
    if _is_corrupt(error):
      self._set_aside_corrupt()

  def _set_aside_corrupt(self):
    self._corrupt_count += 1
    if self._db is not None:
      try:
        self._db.close()
      except sqlite3.Error:
        pass
    self._db = None
    self._reconciled = False
    self._ids.clear()
    self._base.clear()
    if self._corrupt_count > 1:
      self.disabled = True
      cloudlog.error("device_history: database damaged again, recording is off until restart")
      return
    try:
      os.replace(self.db_path, self.db_path + ".corrupt")
      for suffix in ("-wal", "-shm"):
        if os.path.exists(self.db_path + suffix):
          os.remove(self.db_path + suffix)
      cloudlog.error(f"device_history: database damaged, moved to {self.db_path}.corrupt and started a new one")
    except OSError:
      self.disabled = True
      cloudlog.exception("device_history: could not set the damaged database aside, recording is off until restart")

  def _connect(self) -> sqlite3.Connection:
    if self._db is None:
      os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
      db = sqlite3.connect(self.db_path, timeout=1.0)
      try:
        db.execute(f"PRAGMA max_page_count = {MAX_DB_PAGES}")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA journal_size_limit = 1048576")
        db.executescript(SCHEMA)
        with db:
          _add_missing_columns(db)
        if db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
          raise sqlite3.DatabaseError("database disk image is malformed (quick_check)")
      except sqlite3.Error:
        db.close()
        raise
      self._db = db
    return self._db

  def _reconcile(self, db: sqlite3.Connection):
    """Close sessions a previous run left open, or continue one if this run started right where it stopped."""
    stat_columns = [column for column, _, _ in SESSION_STATS]
    rest_columns = [column for column, _ in REST_COLUMNS]
    columns = ["id", "kind", "start_ts", "end_ts", "n", "v_at_1h", "v_at_3h", "v_at_6h", "start_flag", *stat_columns,
               *rest_columns]
    rows = [dict(zip(columns, row, strict=True)) for row in
            db.execute(f"SELECT {', '.join(columns)} FROM sessions WHERE end_reason IS NULL ORDER BY end_ts")]
    if not rows:
      return
    seq, first = next(iter(self._sessions.items()), (None, None))
    *stale, last = rows
    resume = first is not None and first["start_flag"] != "clean" and first["kind"] == last["kind"] and \
             0 <= first["start_ts"] - last["end_ts"] <= RESUME_GAP_S
    if not resume:
      stale.append(last)
    with db:
      db.executemany("UPDATE sessions SET end_reason = 'unknown' WHERE id = ?", [(row["id"],) for row in stale])

    # Record the merge only after the commit, so a failed write can't leave it half done
    if resume:
      self._ids[seq] = last["id"]
      at = {hours: last[f"v_at_{hours}h"] for hours in PARK_OFFSETS_H if last[f"v_at_{hours}h"] is not None}
      rest = {column: last[column] for column in rest_columns}
      self._base[seq] = {"start_ts": last["start_ts"], "start_flag": last["start_flag"], "n": last["n"], "v_at": at,
                         "stats": {column: last[column] for column in stat_columns}, "rest": rest}
      self._resumed.put({"seq": seq, "start_ts": last["start_ts"], "v_at": at, **rest})

  def _merged(self, seq: int, values: dict) -> dict:
    base = self._base.get(seq)
    if base is None:
      return values
    merged = {**values, "start_ts": base["start_ts"], "start_flag": base["start_flag"], "n": values["n"] + base["n"]}
    for column, kind, _ in SESSION_STATS:
      merged[column] = _merge_stat(kind, values[column], values["n"], base["stats"][column], base["n"])
    rest = base["rest"]
    if values["kind"] == "park":
      # until this run adopts the resumed window (or finds a charge of its own) it has none: keep the resumed one and
      # its marks. Once it has one, its marks are its own (adopt_rest): the resumed ones may be from another rest
      if values["rest_start_ts"] is None and not values["topups"]:
        merged.update({column: rest[column] for column in ("rest_start_ts", "rest_end_ts", "v_rest_end", "rest_from",
                                                           "rest_closed")})
        merged.update({f"v_at_{hours}h": value for hours, value in base["v_at"].items()})
      merged["topups"] = values["topups"] + (rest["topups"] or 0)
    return merged

  def _write_session(self, db: sqlite3.Connection, seq: int, values: dict) -> bool:
    """Insert or update one session row; True when it was inserted."""
    sid = self._ids.get(seq)
    if sid is None:
      columns = ", ".join(values)
      cursor = db.execute(f"INSERT INTO sessions ({columns}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
      self._ids[seq] = cursor.lastrowid
      return True
    assignments = ", ".join(f"{column} = ?" for column in values)
    db.execute(f"UPDATE sessions SET {assignments} WHERE id = ?", (*values.values(), sid))
    return False


def _trim(db: sqlite3.Connection):
  """Keep the newest rows of each table, by insertion order: the wall clock plays no part, so a wrong one can't delete
  good history. Open sessions are never trimmed."""
  db.execute("DELETE FROM samples WHERE rowid <= (SELECT MAX(rowid) FROM samples) - ?", (MAX_SAMPLE_ROWS,))
  db.execute("DELETE FROM sessions WHERE end_reason IS NOT NULL AND id <= (SELECT MAX(id) FROM sessions) - ?",
             (MAX_SESSION_ROWS,))


def _read_connection(db_path: str) -> sqlite3.Connection | None:
  if not os.path.isfile(db_path):
    return None
  # read-only, so the Galaxy can never create, change or lock-wait on the recorder's file
  db = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
  db.execute("PRAGMA query_only = ON")
  db.row_factory = sqlite3.Row
  return db


class HistoryUnreadable(Exception):
  """The database exists but can't be read (damaged, locked, no permission)."""


def read_history(days: float, db_path: str | None = None, now: float | None = None, include_samples: bool = True,
                 metric: str = "battery") -> dict:
  """Samples and sessions that ended within the last `days` days (open sessions included), oldest first, without rows
  stamped in the future (a clock that was ahead once). Samples carry only the columns of `metric` ("battery" or
  "thermal"); sessions carry everything. No database yet is an empty history; one that can't be read raises HistoryUnreadable."""
  columns = METRIC_SAMPLE_COLUMNS[metric]
  now = time.time() if now is None else now  # noqa: TID251
  since, until = now - days * 86400, now + FUTURE_SLACK_S
  try:
    db = _read_connection(db_path or default_db_path())
  except (sqlite3.Error, OSError) as e:
    raise HistoryUnreadable(str(e)) from e
  if db is None:
    return {"samples": [], "sessions": []}
  try:
    samples = []
    if include_samples:
      samples = db.execute(f"SELECT {', '.join(columns)} FROM samples WHERE ts_end >= ? AND ts_start <= ? ORDER BY ts_start",
                           (since, until)).fetchall()
    sessions = db.execute("SELECT * FROM sessions WHERE (end_ts >= ? OR end_reason IS NULL) AND start_ts <= ? ORDER BY start_ts",
                          (since, until)).fetchall()
  except (sqlite3.Error, OSError) as e:
    if "no such table" in str(e):  # the recorder is just creating the file
      return {"samples": [], "sessions": []}
    raise HistoryUnreadable(str(e)) from e
  finally:
    db.close()
  return {
    "samples": [{**dict(row), "onroad": bool(row["onroad"])} for row in samples],
    "sessions": [dict(row) for row in sessions],
  }
