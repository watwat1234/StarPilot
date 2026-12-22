import datetime
import json
from types import SimpleNamespace

import pytest

from openpilot.common.time_helpers import min_date
from openpilot.system import rtc_clock, timed
from openpilot.system.rtc_clock import RESAVE_AGE, RtcClock, load_offset, read_rtc, save_offset, time_from_rtc

# relative to min_date() (the host's systemd build date), so the tests don't age out
REAL_TIME = (min_date() + datetime.timedelta(days=30)).replace(microsecond=0)
REAL_UTC = int(REAL_TIME.replace(tzinfo=datetime.UTC).timestamp())
RTC = 1_000_000


def saved(rtc=RTC, utc=REAL_UTC):
  return {"rtc": rtc, "utc": utc, "source": "ntp"}


def test_time_from_rtc_adds_elapsed_rtc():
  t, reason = time_from_rtc(saved(), RTC + 3600)
  assert reason is None
  assert t == REAL_TIME + datetime.timedelta(hours=1)


@pytest.mark.parametrize("s, rtc_now, reason", [
  (saved(utc=REAL_UTC - 60 * 86400), RTC, "out of range"),
  (None, RTC, "no saved offset"),
  (saved(), None, "no RTC"),
  (saved(utc=10**20), RTC, "bad saved offset"),
])
def test_time_from_rtc_rejects(s, rtc_now, reason):
  t, why = time_from_rtc(s, rtc_now)
  assert t is None
  assert reason in why


def test_read_rtc(tmp_path):
  p = tmp_path / "since_epoch"
  p.write_text("1234\n")
  assert read_rtc(str(p)) == 1234
  p.write_text("junk")
  assert read_rtc(str(p)) is None
  assert read_rtc(str(tmp_path / "missing")) is None


def test_save_load_round_trip(tmp_path):
  path = tmp_path / "new_dir" / "rtc_offset.json"
  assert save_offset(RTC, REAL_UTC, "gps", str(path)) == {"rtc": RTC, "utc": REAL_UTC, "source": "gps"}
  assert load_offset(str(path)) == {"rtc": RTC, "utc": REAL_UTC, "source": "gps"}
  assert [f.name for f in path.parent.iterdir()] == ["rtc_offset.json"]


def test_load_missing_or_corrupt(tmp_path):
  path = tmp_path / "rtc_offset.json"
  assert load_offset(str(path)) is None
  path.write_text("{not json")
  assert load_offset(str(path)) is None
  for content in (json.dumps({"rtc": 1}), "[]", "null", '{"rtc": Infinity, "utc": 1}', "[" * 100_000):
    path.write_text(content)
    assert load_offset(str(path)) is None
  path.write_bytes(b"\xff\x00\xfe")
  assert load_offset(str(path)) is None


class Env:
  def __init__(self, tmp_path, monkeypatch, valid=False):
    self.rtc_path = tmp_path / "since_epoch"
    self.offset_path = tmp_path / "rtc_offset.json"
    self.ntp_path = tmp_path / "synchronized"
    self.now = float(REAL_UTC)
    self.mono = 1000.
    self.set_rtc(RTC)
    monkeypatch.setattr(rtc_clock, "system_time_valid", lambda: valid)
    monkeypatch.setattr(rtc_clock, "time", SimpleNamespace(time_ns=lambda: int(self.now * 1e9), monotonic=lambda: self.mono))

  def set_rtc(self, rtc):
    self.rtc_path.write_text(f"{rtc}\n")

  def clock(self):
    return RtcClock(str(self.rtc_path), str(self.offset_path), str(self.ntp_path))

  def saved(self):
    return load_offset(str(self.offset_path))


def test_restore_sets_time(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  save_offset(RTC, REAL_UTC, "ntp", str(env.offset_path))
  env.set_rtc(RTC + 600)
  calls = []
  c = env.clock()
  c.restore(calls.append)
  assert calls == [REAL_TIME + datetime.timedelta(minutes=10)]
  assert c.restored


def test_restore_survives_absurd_offset(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  save_offset(RTC, 10**20, "ntp", str(env.offset_path))
  calls = []
  env.clock().restore(calls.append)
  assert calls == []


def test_restore_skips_valid_clock(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch, valid=True)
  save_offset(RTC, REAL_UTC, "ntp", str(env.offset_path))
  calls = []
  env.clock().restore(calls.append)
  assert calls == []


def test_restore_uses_an_old_save(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  save_offset(RTC, REAL_UTC, "ntp", str(env.offset_path))
  env.set_rtc(RTC + 200 * 86400)
  calls = []
  env.clock().restore(calls.append)
  assert calls == [REAL_TIME + datetime.timedelta(days=200)]


def test_rtc_reset_restores_an_early_time_that_never_goes_backwards(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  save_offset(RTC, REAL_UTC, "ntp", str(env.offset_path))
  calls = []
  # the third boot is past the saved RTC, where the reset alone no longer shows; the last follows a second reset
  for rtc in (5, 3600, RTC + 60, 7):
    env.set_rtc(rtc)
    env.clock().restore(calls.append)
  assert calls == [REAL_TIME + datetime.timedelta(seconds=s) for s in (5, 3600, RTC + 60, RTC + 67)]
  assert env.saved() == {"rtc": 7, "utc": REAL_UTC + RTC + 67, "source": "reset"}

  env.ntp_path.write_text("")
  env.clock().update()
  assert env.saved() == {"rtc": 7, "utc": REAL_UTC, "source": "ntp"}


def test_unreadable_rtc_keeps_the_save(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  save_offset(RTC, REAL_UTC, "ntp", str(env.offset_path))
  env.rtc_path.unlink()
  calls = []
  env.clock().restore(calls.append)
  assert calls == []
  assert env.saved() == saved()


def test_update_survives_no_rtc_and_a_failed_save(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  env.ntp_path.write_text("")
  env.rtc_path.unlink()
  c = env.clock()
  c.update()
  assert env.saved() is None

  env.set_rtc(RTC)
  env.mono += 60
  def full(src, dst):
    raise OSError(28, "No space left on device")
  with monkeypatch.context() as m:
    m.setattr(rtc_clock.os, "replace", full)
    c.update()
    assert env.saved() is None
  env.mono += 60
  c.update()
  assert env.saved()["rtc"] == RTC


def test_reset_restores_even_if_the_anchor_cannot_be_saved(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  save_offset(RTC, REAL_UTC, "ntp", str(env.offset_path))
  env.set_rtc(5)
  monkeypatch.setattr(rtc_clock, "save_offset", lambda *a: None)
  calls = []
  env.clock().restore(calls.append)
  assert calls == [REAL_TIME + datetime.timedelta(seconds=5)]


def test_does_not_read_the_6x_file():
  assert rtc_clock.OFFSET_PATH.endswith("rtc_clock_offset.json")


def test_update_saves_only_when_trusted(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  c = env.clock()
  c.update()
  assert env.saved() is None

  env.ntp_path.write_text("")
  c.update()
  assert env.saved() == {"rtc": RTC, "utc": REAL_UTC, "source": "ntp"}


def test_update_saves_first_trusted_cycle_even_if_unchanged(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  save_offset(RTC - 500, REAL_UTC - 500, "ntp", str(env.offset_path))  # same offset, older RTC
  env.ntp_path.write_text("")
  env.clock().update()
  assert env.saved()["rtc"] == RTC


def test_gps_trusted_only_if_clock_matches(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  monkeypatch.setattr(rtc_clock, "datetime", SimpleNamespace(datetime=_fixed_now(REAL_TIME), UTC=datetime.UTC,
                                                             timedelta=datetime.timedelta))
  c = env.clock()
  c.gps_set(REAL_TIME + datetime.timedelta(minutes=5))  # set_time failed
  c.update()
  assert env.saved() is None

  # clock 5 s behind GPS: set_time leaves it, so the save uses GPS time
  env.mono += 60
  c.gps_set(REAL_TIME + datetime.timedelta(seconds=5))
  c.update()
  assert env.saved() == {"rtc": RTC, "utc": REAL_UTC + 5, "source": "gps"}


def test_update_resaves_on_drift_or_age_only(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  env.ntp_path.write_text("")
  c = env.clock()
  c.update()

  # 2 s of drift (read and rounding noise, seen on the Bolt): kept
  env.mono += 60
  env.now += 101
  env.set_rtc(RTC + 99)
  c.update()
  assert env.saved()["rtc"] == RTC

  # rate limited: 5 s of drift but within a minute
  env.mono += 1
  env.now += 5
  c.update()
  assert env.saved()["rtc"] == RTC

  # 5 s of drift after a minute: saved
  env.mono += 60
  c.update()
  assert env.saved() == {"rtc": RTC + 99, "utc": REAL_UTC + 106, "source": "ntp"}

  # no drift but a day of RTC: saved
  env.mono += 60
  env.now += RESAVE_AGE
  env.set_rtc(RTC + 99 + RESAVE_AGE)
  c.update()
  assert env.saved()["rtc"] == RTC + 99 + RESAVE_AGE


def test_log_gps_correction_only_after_restore(tmp_path, monkeypatch):
  env = Env(tmp_path, monkeypatch)
  logs = []
  monkeypatch.setattr(rtc_clock.cloudlog, "warning", logs.append)
  c = env.clock()
  c.log_gps_correction(REAL_TIME)
  assert logs == []
  c.restored = True
  c.log_gps_correction(REAL_TIME)
  c.log_gps_correction(REAL_TIME)
  assert len(logs) == 1


def _fixed_now(now):
  class FixedDatetime(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
      return now.replace(tzinfo=tz)
  return FixedDatetime


class LoopDone(Exception):
  pass


class Loop:
  """Runs timed.main() on a simulated system clock, RTC, GPS, NTP and car clock."""
  OFFSET = datetime.timedelta(hours=-6)

  def __init__(self, tmp_path, monkeypatch, save=True):
    self.rtc_path = tmp_path / "since_epoch"
    self.offset_path = tmp_path / "rtc_clock_offset.json"
    self.ntp_path = tmp_path / "synchronized"
    self.true = REAL_TIME + datetime.timedelta(days=3)
    self.sys = min_date() - datetime.timedelta(days=1)
    self.mono = 1000.
    self.rtc_path.write_text(f"{RTC + 3 * 86400}\n")
    if save:
      save_offset(RTC, REAL_UTC, "ntp", str(self.offset_path))
    self.car_error = None  # None: no car clock on CAN
    self.gps = False
    self.date_fails = False
    self.on_step = self.on_car_read = lambda: None
    self.set_calls, self.car_reads, self.learned, self.published = [], [], [], []

    sim = self
    class SimDatetime(datetime.datetime):
      @classmethod
      def now(cls, tz=None):
        return sim.sys.replace(tzinfo=tz)
    clock = SimpleNamespace(datetime=SimDatetime, UTC=datetime.UTC, timedelta=datetime.timedelta)
    sim_time = SimpleNamespace(monotonic=lambda: self.mono, sleep=self.advance,
                               time_ns=lambda: int(self.sys.replace(tzinfo=datetime.UTC).timestamp()) * 1_000_000_000)

    class FakeSubMaster:
      def __init__(self, services):
        self.service = services[0]
        self.updated, self.logMonoTime = {self.service: False}, {self.service: 0}

      def update(self, timeout):
        sim.step()
        self.updated[self.service] = sim.gps
        self.logMonoTime[self.service] = sim.mono * 1e9

      def __getitem__(self, service):
        ms = int(sim.true.replace(tzinfo=datetime.UTC).timestamp() * 1000) if sim.gps else 0
        return SimpleNamespace(unixTimestampMillis=ms, hasFix=sim.gps, latitude=0., longitude=0.)

    def valid():
      return min_date() < self.sys < timed.MAX_DATE

    def read_car_clock(sock):
      self.car_reads.append(self.mono)
      self.on_car_read()
      return None if self.car_error is None else self.true + self.car_error + self.OFFSET

    for module in (timed, rtc_clock):
      monkeypatch.setattr(module, "datetime", clock)
      monkeypatch.setattr(module, "time", sim_time)
      monkeypatch.setattr(module, "system_time_valid", valid)
    monkeypatch.setattr(timed, "PC", True)
    monkeypatch.setattr(timed, "Params", lambda: None)
    monkeypatch.setattr(timed, "get_gps_location_service", lambda params: "gps")
    monkeypatch.setattr(timed, "messaging", SimpleNamespace(PubMaster=lambda s: SimpleNamespace(send=self.publish),
                                                            SubMaster=FakeSubMaster, sub_sock=lambda *a, **kw: None))
    monkeypatch.setattr(timed, "clock_message", lambda: SimpleNamespace(valid=valid()))
    monkeypatch.setattr(timed, "read_car_clock", read_car_clock)
    monkeypatch.setattr(timed, "load_utc_offset", lambda: self.OFFSET)
    monkeypatch.setattr(timed, "learn_utc_offset", lambda local, utc: self.learned.append(self.mono))
    monkeypatch.setattr(timed, "set_time", self.set_time)
    monkeypatch.setattr(timed, "RtcClock", lambda: RtcClock(str(self.rtc_path), str(self.offset_path), str(self.ntp_path)))

  def advance(self, seconds):
    self.mono += seconds
    self.true += datetime.timedelta(seconds=seconds)
    self.sys += datetime.timedelta(seconds=seconds)

  def set_time(self, t):
    if abs(self.sys - t) >= datetime.timedelta(seconds=10):
      self.set_calls.append(t)
      if not self.date_fails:
        self.sys = t

  def publish(self, service, msg):
    assert service == "clocks"
    self.published.append((msg.valid, self.sys - datetime.timedelta(seconds=self.mono)))

  def valid_clock_jump(self):
    """Largest difference between valid logged clocks; Galaxy's drive analysis rejects a drive over 5 s."""
    offsets = [offset for ok, offset in self.published if ok]
    return max(offsets) - min(offsets)

  def ntp_sync(self):
    self.ntp_path.write_text("")
    self.sys = self.true

  def step(self):
    if self.steps == 0:
      raise LoopDone
    self.steps -= 1
    self.advance(1.)
    self.on_step()

  def run(self, steps):
    self.steps = steps
    with pytest.raises(LoopDone):
      timed.main()

  @property
  def error(self):
    return abs(self.sys - self.true)

  def saved(self):
    return load_offset(str(self.offset_path))


def test_loop_restores_without_saving_or_learning(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.run(200)
  assert loop.error < datetime.timedelta(seconds=2)
  assert loop.saved() == saved()
  # the car clock is tried, at most every 10 s
  assert 15 <= len(loop.car_reads) <= 20
  assert min(b - a for a, b in zip(loop.car_reads, loop.car_reads[1:], strict=False)) >= rtc_clock.CAR_CLOCK_INTERVAL


def test_loop_car_clock_overrides_an_early_restore(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.true += datetime.timedelta(days=2)
  loop.car_error = datetime.timedelta(0)
  loop.run(200)
  assert loop.error < datetime.timedelta(seconds=2)
  assert len(loop.set_calls) == 2  # restore, then car clock once
  assert len(loop.car_reads) == 2  # the second read confirms it
  assert loop.saved() == saved()
  assert loop.learned == []


def test_loop_restore_beats_a_coarse_car_clock(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.car_error = datetime.timedelta(seconds=90)
  loop.run(200)
  assert loop.error < datetime.timedelta(seconds=2)
  assert len(loop.set_calls) == len(loop.car_reads) == 1
  assert loop.learned == []


def test_loop_car_clock_still_works_without_a_restore(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch, save=False)
  loop.car_error = datetime.timedelta(0)
  loop.run(200)
  assert loop.error < datetime.timedelta(seconds=2)
  assert len(loop.set_calls) == 1
  assert loop.saved() is None
  assert loop.learned == []


def test_loop_gps_overrides_restore_then_saves_and_learns(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.true += datetime.timedelta(days=2)
  loop.gps = True
  loop.car_error = datetime.timedelta(0)
  loop.run(5)
  assert loop.error < datetime.timedelta(seconds=2)
  assert loop.saved()["source"] == "gps"
  assert loop.learned


def test_loop_ntp_ends_the_seed_then_saves_and_learns(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.ntp_path.write_text("")
  loop.car_error = datetime.timedelta(days=1)  # must not override NTP
  loop.run(100)
  assert loop.error < datetime.timedelta(seconds=2)
  assert len(loop.set_calls) == 1
  assert loop.saved()["source"] == "ntp"
  assert len(loop.car_reads) == 1  # the learning read only
  assert loop.learned


def test_loop_restarted_on_a_seed_does_not_save_or_learn(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.car_error = datetime.timedelta(0)
  loop.run(5)
  loop.run(200)
  assert loop.saved() == saved()
  assert loop.learned == []


def test_loop_restarted_on_an_early_seed_still_uses_the_car_clock(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.true += datetime.timedelta(days=2)
  loop.run(5)
  loop.car_error = datetime.timedelta(0)
  loop.run(20)
  assert loop.error < datetime.timedelta(seconds=2)
  assert loop.saved() == saved()
  assert loop.learned == []


def test_loop_car_clock_corrects_a_late_seed(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.true -= datetime.timedelta(hours=1)
  loop.car_error = datetime.timedelta(0)
  loop.run(20)
  assert loop.error < datetime.timedelta(seconds=2)


def test_loop_ntp_during_a_car_clock_read_wins(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.car_error = datetime.timedelta(hours=1)  # stale UTC offset
  loop.on_car_read = loop.ntp_sync
  loop.run(5)
  assert loop.error < datetime.timedelta(seconds=2)


def test_loop_ntp_later_corrects_the_seed(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.true += datetime.timedelta(days=2)
  def ntp_at_30():
    if loop.mono == 1030.:
      loop.ntp_sync()
  loop.on_step = ntp_at_30
  loop.run(29)
  assert loop.saved() == saved()
  loop.run(100)
  assert loop.error < datetime.timedelta(seconds=2)
  assert loop.saved()["source"] == "ntp"
  assert abs(loop.saved()["utc"] - loop.true.replace(tzinfo=datetime.UTC).timestamp()) < 200


def test_loop_gps_after_the_car_clock_resumes_learning(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch, save=False)
  loop.car_error = datetime.timedelta(seconds=60)
  loop.on_step = lambda: setattr(loop, "gps", loop.mono >= 1050.)
  loop.run(100)
  assert loop.error < datetime.timedelta(seconds=2)
  assert loop.learned and loop.learned[0] >= 1050.


def test_loop_failed_date_command_is_never_trusted(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.date_fails = loop.gps = True
  loop.run(100)
  assert loop.saved() == saved()
  assert loop.learned == []


def test_loop_logs_the_seed_error_at_the_first_gps_time(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.true += datetime.timedelta(seconds=100)
  loop.gps = True
  logs = []
  monkeypatch.setattr(rtc_clock.cloudlog, "warning", logs.append)
  loop.run(5)
  assert [line for line in logs if "GPS - system" in line] and "100" in logs[-1]


@pytest.mark.parametrize("source", ["gps", "ntp", "car"])
def test_loop_logs_the_seed_as_invalid_until_corrected(tmp_path, monkeypatch, source):
  loop = Loop(tmp_path, monkeypatch)
  loop.true += datetime.timedelta(days=2)
  def correct_at_50():
    if loop.mono < 1050.:
      return
    if source == "gps":
      loop.gps = True
    elif source == "car":
      loop.car_error = datetime.timedelta(0)
    elif not loop.ntp_path.exists():
      loop.ntp_sync()
  loop.on_step = correct_at_50
  loop.run(100)
  assert not any(ok for ok, _ in loop.published[:49])
  assert loop.published[-1][0]
  assert loop.valid_clock_jump() < datetime.timedelta(seconds=5)


def test_loop_logs_the_seed_as_invalid_without_any_other_clock(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.run(100)
  assert not any(ok for ok, _ in loop.published)


def test_loop_logs_valid_once_the_car_clock_agrees(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch)
  loop.car_error = datetime.timedelta(seconds=90)
  loop.run(20)
  assert [ok for ok, _ in loop.published] == [False] + [True] * 19


def test_loop_without_a_restore_logs_validity_as_before(tmp_path, monkeypatch):
  loop = Loop(tmp_path, monkeypatch, save=False)
  loop.car_error = datetime.timedelta(0)
  loop.run(20)
  assert [ok for ok, _ in loop.published] == [False] + [True] * 19
