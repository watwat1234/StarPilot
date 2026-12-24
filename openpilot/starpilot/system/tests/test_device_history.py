import dataclasses
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import openpilot.starpilot.system.device_history as dh
from openpilot.starpilot.system.device_history import DeviceHistory, Thermal, read_history

WALL0 = 1_790_000_000.0
DT = 0.5


def make_monitor(db_path, wall_base=WALL0, clock_valid=lambda: True):
  return DeviceHistory(db_path=str(db_path), clock_valid=clock_valid, wall_time=lambda: wall_base + make_monitor.now)


make_monitor.now = 0.0


def feed(monitor, start, seconds, voltage_mv, ignition, draw_w=2.0, thermal=None):
  """Feed 2 Hz readings from start for seconds, then wait for the writer; returns the time after the last reading."""
  t = start
  for i in range(int(seconds / DT)):
    make_monitor.now = t
    monitor.update(t, voltage_mv, ignition, draw_w, thermal)
    t += DT
    if i % 1200 == 1199:  # the readings are fed far faster than real time: let the writer keep up, as it does on the device
      assert monitor.drain(timeout=5)
  assert monitor.drain(timeout=5)
  return t


def rows(db_path, table):
  db = sqlite3.connect(db_path)
  db.row_factory = sqlite3.Row
  try:
    return [dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
  finally:
    db.close()


@pytest.fixture
def db_path(tmp_path):
  return str(tmp_path / "device.db")


def test_bucket_aggregates_min_mean_max(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 300, 12400, False)
  t = feed(monitor, t, 1, 11000, False)
  feed(monitor, t, 300, 12400, False)

  samples = rows(db_path, "samples")
  assert len(samples) == 1
  sample = samples[0]
  assert sample["ts_start"] == pytest.approx(WALL0)
  assert sample["ts_end"] - sample["ts_start"] >= dh.SAMPLE_INTERVAL_S
  assert sample["v_min"] == pytest.approx(11.0)
  assert sample["v_max"] == pytest.approx(12.4)
  assert 12.39 < sample["v_mean"] < 12.4
  assert sample["onroad"] == 0
  assert sample["draw_w"] == pytest.approx(2.0)


def test_ignition_edge_cuts_bucket_and_session(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 300, 12500, False)
  feed(monitor, t, 60, 14100, True)

  samples = rows(db_path, "samples")
  assert [s["onroad"] for s in samples] == [0]  # the drive bucket is still open
  assert samples[0]["v_max"] == pytest.approx(12.5)

  park, drive = rows(db_path, "sessions")
  assert (park["kind"], park["start_flag"], park["end_reason"]) == ("park", "ign_off_at_boot", "ignition")
  assert (drive["kind"], drive["start_flag"], drive["end_reason"]) == ("drive", "clean", None)
  assert drive["v_start"] == pytest.approx(14.1)


def test_boot_with_ignition_on_is_flagged(db_path):
  monitor = make_monitor(db_path)
  feed(monitor, 0.0, 601, 13900, True)

  (drive,) = rows(db_path, "sessions")
  assert drive["start_flag"] == "ign_on_at_boot"


def test_park_records_voltage_at_offsets(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 60, 14000, True)
  t = feed(monitor, t, 2 * 3600, 12600, False)
  feed(monitor, t, 1.5 * 3600, 12300, False)

  park = rows(db_path, "sessions")[1]
  assert park["kind"] == "park"
  assert park["v_at_1h"] == pytest.approx(12.6, abs=0.01)
  assert park["v_at_3h"] == pytest.approx(12.3, abs=0.01)
  assert park["v_at_6h"] is None
  assert park["v_start"] == pytest.approx(12.6)
  assert park["v_min"] == pytest.approx(12.3)


def test_close_ends_session_and_stops_recording(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 120, 11700, False)
  monitor.close("low_voltage", now=t)
  feed(monitor, t, 900, 11600, False)

  (park,) = rows(db_path, "sessions")
  assert park["end_reason"] == "low_voltage"
  assert park["v_min"] == pytest.approx(11.7)
  assert len(rows(db_path, "samples")) == 1


def test_stop_writes_open_bucket_and_leaves_session_open(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 120, 12400, False)
  assert monitor.stop(now=t - DT, timeout=5)
  feed(monitor, t, 900, 12000, False)  # ignored after stop

  (sample,) = rows(db_path, "samples")
  assert sample["v_mean"] == pytest.approx(12.4)
  (park,) = rows(db_path, "sessions")
  assert park["end_reason"] is None  # the next run resumes it or closes it as unknown
  assert park["n"] == 240


def test_close_does_not_wait_for_the_writer(db_path, monkeypatch):
  gate = threading.Event()
  write = dh._Writer._write

  def slow_write(self, snapshot):
    gate.wait(5)
    write(self, snapshot)

  monkeypatch.setattr(dh._Writer, "_write", slow_write)
  monitor = make_monitor(db_path)
  t = 0.0
  for _ in range(240):
    make_monitor.now = t
    monitor.update(t, 12400, False, 2.0)
    t += DT
  started = time.monotonic()
  monitor.close("low_voltage", now=t)
  assert time.monotonic() - started < 0.5
  gate.set()
  assert monitor.stop(timeout=5)
  (park,) = rows(db_path, "sessions")
  assert park["end_reason"] == "low_voltage"


def test_resume_leaves_marks_in_the_off_gap_empty(db_path):
  first = make_monitor(db_path)
  t = feed(first, 0.0, 60, 14000, True)
  t = feed(first, t, 3000, 12500, False)  # parked 50 min
  first.stop(now=t - DT, timeout=5)

  # back 12 min later: the 1 h mark fell while the device was off
  second = make_monitor(db_path, wall_base=WALL0 + t - DT + 720)
  t = feed(second, 0.0, 601, 12300, False)  # the first flush finds the open session; drained, so the resume lands now
  feed(second, t, 2.5 * 3600, 12300, False)

  _, park = rows(db_path, "sessions")
  assert park["start_ts"] == pytest.approx(WALL0 + 60)
  assert park["rest_start_ts"] == pytest.approx(WALL0 + 60)
  assert park["rest_from"] == "ignition"
  assert park["v_at_1h"] is None
  assert park["v_at_3h"] == pytest.approx(12.3, abs=0.01)


def test_wall_clock_step_moves_later_rows(db_path):
  wall = {"base": WALL0}
  monitor = DeviceHistory(db_path=db_path, clock_valid=lambda: True, wall_time=lambda: wall["base"] + make_monitor.now)
  t = feed(monitor, 0.0, 601, 12400, False)
  wall["base"] += 3600  # NTP correction after the first flush
  feed(monitor, t, 601, 12400, False)

  first, second = rows(db_path, "samples")
  assert first["ts_start"] == pytest.approx(WALL0)
  assert second["ts_start"] == pytest.approx(WALL0 + 3600 + t - DT)  # the second bucket starts at the last reading fed


def test_invalid_clock_buffers_until_valid(db_path):
  valid = {"ok": False}
  monitor = make_monitor(db_path, clock_valid=lambda: valid["ok"])
  t = feed(monitor, 0.0, 1300, 12400, False)
  assert not os.path.exists(db_path)

  valid["ok"] = True
  feed(monitor, t, 1200, 12400, False)

  samples = rows(db_path, "samples")
  assert len(samples) == 4
  assert samples[0]["ts_start"] == pytest.approx(WALL0)
  assert samples[1]["ts_start"] == pytest.approx(samples[0]["ts_end"] + DT)


def test_restart_after_long_gap_closes_stale_session(db_path):
  first = make_monitor(db_path)
  feed(first, 0.0, 1800, 12400, False)  # dies without close()

  # after a reboot the monotonic clock starts over, so the wall base moves on
  second = make_monitor(db_path, wall_base=WALL0 + 1800 + 2 * 3600)
  feed(second, 0.0, 601, 14000, True)

  stale, drive = rows(db_path, "sessions")
  assert stale["end_reason"] == "unknown"
  assert stale["end_ts"] == pytest.approx(WALL0 + 1200.5)  # last flush before it died
  assert (drive["start_flag"], drive["end_reason"]) == ("ign_on_at_boot", None)


def test_restart_within_gap_resumes_session(db_path):
  first = make_monitor(db_path)
  feed(first, 0.0, 1201, 12500, False)  # last flush at 1200.5 covers all 2402 readings
  first_rows = rows(db_path, "sessions")

  second = make_monitor(db_path, wall_base=WALL0 + 1200.5 + 300)
  feed(second, 0.0, 601, 12300, False)  # flushes at 600 with 1201 readings

  (park,) = rows(db_path, "sessions")
  assert park["id"] == first_rows[0]["id"]
  assert park["start_ts"] == pytest.approx(WALL0)
  assert park["start_flag"] == "ign_off_at_boot"
  assert park["end_reason"] is None
  assert park["n"] == 2402 + 1201
  assert park["v_start"] == pytest.approx(12.5)
  assert park["v_min"] == pytest.approx(12.3)


@pytest.mark.parametrize("gap_s, sessions", [
  (0.0, 1), (dh.RESUME_GAP_S - 1, 1), (dh.RESUME_GAP_S + 1, 2), (-60.0, 2),  # the last: a clock that went back
])
def test_only_a_short_gap_resumes_a_session(db_path, gap_s, sessions):
  feed(make_monitor(db_path), 0.0, 1201, 12500, False)
  (first,) = rows(db_path, "sessions")
  feed(make_monitor(db_path, wall_base=first["end_ts"] + gap_s), 0.0, 601, 12300, False)
  parks = rows(db_path, "sessions")
  assert len(parks) == sessions
  assert parks[0]["end_reason"] == (None if sessions == 1 else "unknown")


def test_pending_buckets_are_bounded_while_the_clock_is_invalid(db_path, monkeypatch):
  monkeypatch.setattr(dh, "MAX_PENDING_BUCKETS", 5)
  monitor = make_monitor(db_path, clock_valid=lambda: False)
  t = feed(monitor, 0.0, 9 * 601, 12400, False)
  assert len(monitor._pending) == 5
  assert monitor._pending[-1].start > t - 3 * 601  # the newest are the ones kept


def test_update_does_not_wait_for_a_slow_write(db_path, monkeypatch):
  gate = threading.Event()
  write = dh._Writer._write

  def slow_write(self, snapshot):
    gate.wait(5)
    write(self, snapshot)

  monkeypatch.setattr(dh._Writer, "_write", slow_write)
  monitor = make_monitor(db_path)
  t = 0.0
  started = time.monotonic()
  for _ in range(int(2 * 601 / DT)):  # two bucket flushes while the writer is stuck
    make_monitor.now = t
    monitor.update(t, 12400, False, 2.0)
    t += DT
  assert time.monotonic() - started < 1.0
  assert not os.path.exists(db_path)

  gate.set()
  assert monitor.drain(timeout=5)
  assert len(rows(db_path, "samples")) == 2


def test_failed_write_is_retried(db_path, monkeypatch):
  fail = {"on": True}
  connect = dh._Writer._connect

  def flaky_connect(self):
    if fail["on"]:
      raise sqlite3.OperationalError("disk I/O error")
    return connect(self)

  monkeypatch.setattr(dh._Writer, "_connect", flaky_connect)
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 601, 12400, False)
  assert not os.path.exists(db_path)

  fail["on"] = False
  feed(monitor, t, 601, 12400, False)
  assert len(rows(db_path, "samples")) == 2
  (park,) = rows(db_path, "sessions")
  assert park["n"] == 2402  # every reading up to the second flush, including those from the failed one


def test_default_cutoff_matches_power_monitoring():
  from openpilot.system.hardware.power_monitoring import VBATT_PAUSE_CHARGING
  assert dh.DEFAULT_CUTOFF_V == VBATT_PAUSE_CHARGING


def test_read_history(db_path):
  assert read_history(7, db_path=db_path) == {"samples": [], "sessions": []}

  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 1201, 12400, False)
  feed(monitor, t, 601, 14000, True)

  now = WALL0 + t + 601
  history = read_history(1, db_path=db_path, now=now)
  assert [s["onroad"] for s in history["samples"]] == [False, False, True]
  assert [s["kind"] for s in history["sessions"]] == ["park", "drive"]
  assert read_history(1, db_path=db_path, now=now + 3 * 86400)["samples"] == []
  assert [s["kind"] for s in read_history(1, db_path=db_path, now=now + 3 * 86400)["sessions"]] == ["drive"]


HOT = Thermal(soc=90.0, cpu=88.0, gpu=90.0, mem=80.0, intake=50.0, exhaust=60.0, fan_pct=30, fan_rpm=2500, hot=True, overheated=True)
WARM = Thermal(soc=70.0, cpu=68.0, gpu=70.0, mem=65.0, intake=40.0, exhaust=50.0, fan_pct=20, fan_rpm=1500)


def test_thermal_bucket_aggregates(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 300, 12400, False, thermal=WARM)
  t = feed(monitor, t, 1, 12400, False, thermal=HOT)  # two readings
  feed(monitor, t, 300, 12400, False, thermal=WARM)

  (sample,) = rows(db_path, "samples")
  assert sample["soc_max"] == pytest.approx(90.0)
  assert 70.0 < sample["soc_mean"] < 70.1
  assert (sample["cpu_max"], sample["gpu_max"], sample["mem_max"]) == (88.0, 90.0, 80.0)
  assert sample["intake_max"] == pytest.approx(50.0)
  assert 40.0 < sample["intake_mean"] < 40.1
  assert 50.0 < sample["exhaust_mean"] < 50.1
  assert 20.0 < sample["fan_pct_mean"] < 20.1
  assert 1500 < sample["fan_rpm_mean"] < 1510
  assert sample["s_hot"] == pytest.approx(1.0)  # 0.5 s per reading
  assert sample["s_overheated"] == pytest.approx(1.0)


def test_hot_and_overheated_are_counted_apart(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 60, 12500, False, thermal=dataclasses.replace(WARM, hot=True, overheated=False))
  t = feed(monitor, t, 20, 12500, False, thermal=dataclasses.replace(WARM, hot=False, overheated=True))
  finish(monitor, t)
  (park,) = rows(db_path, "sessions")
  assert park["s_hot"] == pytest.approx(60, abs=1)
  assert park["s_overheated"] == pytest.approx(20, abs=1)


def test_missing_zones_stay_null(db_path):
  monitor = make_monitor(db_path)
  no_intake = Thermal(soc=60.0, cpu=60.0, gpu=55.0, mem=50.0)
  t = feed(monitor, 0.0, 600, 12400, False, thermal=no_intake)  # the whole first bucket but its closing reading
  t = feed(monitor, t, 600.5, 12400, False)  # no thermal at all: closes the first bucket, fills the second
  monitor.close("test", now=t)
  assert monitor.drain(timeout=5)

  with_zones, without = rows(db_path, "samples")
  assert with_zones["soc_max"] == pytest.approx(60.0)
  assert with_zones["s_hot"] == 0
  assert (with_zones["intake_mean"], with_zones["exhaust_mean"], with_zones["fan_pct_mean"]) == (None, None, None)
  assert all(without[column] is None for column in ("soc_mean", "soc_max", "intake_mean", "s_hot", "s_overheated"))
  (park,) = rows(db_path, "sessions")
  assert park["soc_max"] == pytest.approx(60.0)
  assert park["intake_at_start"] is None
  assert park["self_heat_mean"] is None
  assert park["v_mean"] == pytest.approx(12.4)


def test_park_records_self_heating_and_intake_at_start(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 60, 14000, True, thermal=WARM)
  first = Thermal(soc=75.0, intake=45.0)
  t = feed(monitor, t, 0.5, 12500, False, thermal=first)
  t = feed(monitor, t, 600, 12500, False, thermal=HOT)
  monitor.close("test", now=t)
  assert monitor.drain(timeout=5)

  drive, park = rows(db_path, "sessions")
  assert drive["intake_at_start"] == pytest.approx(40.0)
  assert drive["self_heat_mean"] == pytest.approx(30.0)
  assert park["intake_at_start"] == pytest.approx(45.0)
  assert park["soc_max"] == pytest.approx(90.0)
  assert park["intake_max"] == pytest.approx(50.0)
  assert 39.9 < park["self_heat_mean"] < 40.0  # one reading 30 over intake, the rest 40
  assert park["s_hot"] == pytest.approx(600.0)
  assert park["s_overheated"] == pytest.approx(600.0)
  assert park["fan_pct_mean"] == pytest.approx(30.0)


def test_resume_merges_thermal_columns(db_path):
  first = make_monitor(db_path)
  feed(first, 0.0, 1201, 12500, False, thermal=HOT)  # last flush at 1200.5 covers 2402 readings

  second = make_monitor(db_path, wall_base=WALL0 + 1200.5 + 300)
  feed(second, 0.0, 601, 12300, False, thermal=WARM)  # flushes at 600 with 1201 readings

  (park,) = rows(db_path, "sessions")
  assert park["n"] == 2402 + 1201
  assert park["intake_at_start"] == pytest.approx(50.0)  # from the first run
  assert park["soc_max"] == pytest.approx(90.0)
  assert park["soc_mean"] == pytest.approx((90.0 * 2402 + 70.0 * 1201) / 3603, abs=1e-3)
  assert park["intake_max"] == pytest.approx(50.0)
  assert park["s_hot"] == pytest.approx(1201.0)  # hot readings only from the first run
  assert park["s_overheated"] == pytest.approx(1201.0)


def test_read_history_selects_metric_columns(db_path):
  monitor = make_monitor(db_path)
  feed(monitor, 0.0, 601, 12400, False, thermal=WARM)

  now = WALL0 + 601
  battery = read_history(1, db_path=db_path, now=now)["samples"][0]
  assert set(battery) == set(dh.METRIC_SAMPLE_COLUMNS["battery"])
  thermal = read_history(1, db_path=db_path, now=now, metric="thermal")
  assert set(thermal["samples"][0]) == set(dh.METRIC_SAMPLE_COLUMNS["thermal"])
  assert thermal["samples"][0]["soc_mean"] == pytest.approx(70.0)
  assert thermal["sessions"][0]["soc_max"] == pytest.approx(70.0)
  with pytest.raises(KeyError):
    read_history(1, db_path=db_path, now=now, metric="nope")


@pytest.mark.parametrize("device_type", ["mici", "tizi"])
def test_thermal_limits_match_hardwared(device_type):
  # hardwared and fan_controller pick their thresholds at import, from the device type: check them in a fresh
  # interpreter with the type patched, instead of reloading them in this one
  code = f"""
from unittest import mock
import openpilot.common.hardware as hw
with mock.patch.object(hw.HARDWARE, "get_device_type", return_value="{device_type}"):
  from openpilot.system.hardware import hardwared, fan_controller
bands = hardwared.THERMAL_BANDS
fan = fan_controller.FanController(int(1. / 0.5))
print(hardwared.OFFROAD_DANGER_TEMP, bands[hardwared.ThermalStatus.ok].max_temp,
      max(fan.update(110.0, False, False) for _ in range(200)))
"""
  out = subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True).stdout.split()
  limits = dh.thermal_limits(device_type)
  assert [float(x) for x in out] == [limits["dangerC"], limits["overheatedC"], limits["parkedFanCapPct"]]


def test_boot_session_is_handed_over_at_once(db_path):
  monitor = make_monitor(db_path)
  feed(monitor, 0.0, 1, 12500, False)  # well before the first bucket closes
  (park,) = rows(db_path, "sessions")
  assert park["start_flag"] == "ign_off_at_boot"
  assert rows(db_path, "samples") == []


def test_resume_keeps_a_mark_that_fell_in_this_run(db_path):
  first = make_monitor(db_path)
  t = feed(first, 0.0, 60, 14000, True)
  t = feed(first, t, 3000, 12500, False)  # parked 50 min, then a reboot
  first.stop(now=t - DT, timeout=5)

  # back 5 min later: the 1 h mark falls 5 min into this run, before its first bucket closes
  second = make_monitor(db_path, wall_base=WALL0 + t - DT + 300)
  t = feed(second, 0.0, DT, 12300, False)  # one reading hands the session over; drained, so the resume lands next
  feed(second, t, 601, 12300, False)

  _, park = rows(db_path, "sessions")
  assert park["start_ts"] == pytest.approx(WALL0 + 60)
  assert park["v_at_1h"] == pytest.approx(12.3, abs=0.01)


def finish(monitor, t):
  monitor.close("test", now=t)
  assert monitor.drain(timeout=5)


def test_boot_during_a_charge_rests_from_its_end(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 600, 14400, False)  # booted parked, the DC-DC topping up the 12V
  rest = t
  t = feed(monitor, t, 2 * 3600, 12800, False)
  finish(monitor, t)

  (park,) = rows(db_path, "sessions")
  assert park["start_flag"] == "ign_off_at_boot"
  assert (park["rest_from"], park["topups"], park["rest_closed"]) == ("charge", 1, 0)
  assert park["rest_start_ts"] == pytest.approx(WALL0 + rest)  # the first reading below CHARGE_V
  assert park["rest_end_ts"] == pytest.approx(WALL0 + t - DT)
  assert park["v_at_1h"] == pytest.approx(12.8, abs=0.01)
  assert park["v_at_3h"] is None
  assert park["v_rest_end"] == pytest.approx(12.8, abs=0.01)


def test_boot_at_rest_has_no_rest_start(db_path):
  monitor = make_monitor(db_path)
  finish(monitor, feed(monitor, 0.0, 2 * 3600, 12500, False))

  (park,) = rows(db_path, "sessions")
  assert (park["rest_start_ts"], park["rest_end_ts"], park["rest_from"], park["topups"]) == (None, None, None, 0)
  assert park["v_at_1h"] is None  # the battery may have rested for hours before the boot


def test_surface_charge_after_switch_off_is_not_a_charge(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 60, 14000, True)
  park_start = t
  t = feed(monitor, t, 45, 13800, False)  # above CHARGE_V, but for less than CHARGE_MIN_S
  t = feed(monitor, t, 1.5 * 3600, 12600, False)
  finish(monitor, t)

  _, park = rows(db_path, "sessions")
  assert (park["rest_from"], park["topups"]) == ("ignition", 0)
  assert park["rest_start_ts"] == pytest.approx(WALL0 + park_start)
  assert park["v_at_1h"] == pytest.approx(12.6, abs=0.01)


def test_charge_before_the_first_mark_restarts_the_window(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 60, 14000, True)
  t = feed(monitor, t, 40 * 60, 12600, False)
  t = feed(monitor, t, 20 * 60, 14400, False)
  rest = t
  t = feed(monitor, t, 2 * 3600, 12700, False)
  finish(monitor, t)

  _, park = rows(db_path, "sessions")
  assert (park["rest_from"], park["topups"], park["rest_closed"]) == ("charge", 1, 0)
  assert park["rest_start_ts"] == pytest.approx(WALL0 + rest)
  assert park["v_at_1h"] == pytest.approx(12.7, abs=0.01)
  assert park["v_at_3h"] is None


def test_charge_after_a_mark_closes_the_window(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 60, 14000, True)
  park_start = t
  t = feed(monitor, t, 2 * 3600, 12600, False)
  last_rest = t - DT
  t = feed(monitor, t, 10 * 60, 14400, False)
  t = feed(monitor, t, 5 * 3600, 12700, False)
  finish(monitor, t)

  _, park = rows(db_path, "sessions")
  assert (park["rest_from"], park["topups"], park["rest_closed"]) == ("ignition", 1, 1)
  assert park["rest_start_ts"] == pytest.approx(WALL0 + park_start)
  assert park["v_at_1h"] == pytest.approx(12.6, abs=0.01)
  assert (park["v_at_3h"], park["v_at_6h"]) == (None, None)  # would be timed across the charge
  # the window ends at the last reading before the charge, not partway into its first minute
  assert park["rest_end_ts"] == pytest.approx(WALL0 + last_rest)
  assert park["v_rest_end"] == pytest.approx(12.6, abs=0.01)


def test_short_dip_does_not_end_a_charge(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 300, 14400, False)
  t = feed(monitor, t, 30, 13000, False)  # below CHARGE_V for less than REST_CONFIRM_S
  t = feed(monitor, t, 300, 14400, False)
  rest = t
  t = feed(monitor, t, 1.5 * 3600, 12800, False)
  finish(monitor, t)

  (park,) = rows(db_path, "sessions")
  assert (park["rest_from"], park["topups"]) == ("charge", 1)
  assert park["rest_start_ts"] == pytest.approx(WALL0 + rest)


def test_resume_keeps_the_rest_window_and_adds_topups(db_path):
  first = make_monitor(db_path)
  t = feed(first, 0.0, 300, 14400, False)
  t = feed(first, t, 30 * 60, 12700, False)  # resting from 300 s, then a reboot
  first.stop(now=t - DT, timeout=5)

  second = make_monitor(db_path, wall_base=WALL0 + t - DT + 300)
  t = feed(second, 0.0, DT, 12700, False)  # one reading hands the session over; drained, so the resume lands next
  t = feed(second, t, 1.5 * 3600, 12700, False)
  t = feed(second, t, 10 * 60, 14400, False)  # a second charge, after the 1 h mark
  t = feed(second, t, 10 * 60, 12700, False)
  finish(second, t)

  (park,) = rows(db_path, "sessions")
  assert park["start_ts"] == pytest.approx(WALL0)
  assert (park["rest_from"], park["topups"], park["rest_closed"]) == ("charge", 2, 1)
  assert park["rest_start_ts"] == pytest.approx(WALL0 + 300)
  assert park["v_at_1h"] == pytest.approx(12.7, abs=0.01)
  assert park["v_at_3h"] is None


def resume_with_an_invalid_clock(db_path, t, gap_s, *spans):
  """A restart gap_s after the first run stopped at t, feeding (seconds, mV) spans before the clock becomes valid."""
  valid = {"ok": False}
  wall_base = WALL0 + t - DT + gap_s
  second = make_monitor(db_path, wall_base=wall_base, clock_valid=lambda: valid["ok"])
  t = 0.0
  for seconds, mv in spans:
    t = feed(second, t, seconds, mv, False)
  valid["ok"] = True
  t = feed(second, t, DT, spans[-1][1], False)  # the first valid reading hands the session over; the resume lands next
  return second, wall_base, t


def test_charge_before_the_resume_closes_a_window_with_a_mark(db_path):
  first = make_monitor(db_path)
  t = feed(first, 0.0, 60, 14000, True)
  park_start = t
  t = feed(first, t, 1.5 * 3600, 12600, False)  # the 1 h mark is taken, then a reboot
  first.stop(now=t - DT, timeout=5)
  first_rest_end = t - DT

  # boots during a charge, and the clock is only valid after this run has a 1 h mark of its own
  second, _, t = resume_with_an_invalid_clock(db_path, t, 300, (10 * 60, 14400), (70 * 60, 12900))
  finish(second, feed(second, t, 3 * 3600, 12900, False))

  _, park = rows(db_path, "sessions")
  assert (park["rest_from"], park["topups"], park["rest_closed"]) == ("ignition", 1, 1)
  assert park["rest_start_ts"] == pytest.approx(WALL0 + park_start)
  assert park["rest_end_ts"] == pytest.approx(WALL0 + first_rest_end)
  assert park["v_rest_end"] == pytest.approx(12.6, abs=0.01)
  assert park["v_at_1h"] == pytest.approx(12.6, abs=0.01)  # from the first rest, not this run's
  assert (park["v_at_3h"], park["v_at_6h"]) == (None, None)


def test_charge_before_the_resume_replaces_a_window_without_a_mark(db_path):
  first = make_monitor(db_path)
  t = feed(first, 0.0, 60, 14000, True)
  t = feed(first, t, 30 * 60, 12600, False)  # no mark yet, then a reboot
  first.stop(now=t - DT, timeout=5)

  second, wall_base, t = resume_with_an_invalid_clock(db_path, t, 300, (10 * 60, 14400), (5 * 60, 12900))
  finish(second, feed(second, t, 1.5 * 3600, 12900, False))

  _, park = rows(db_path, "sessions")
  assert park["start_ts"] == pytest.approx(WALL0 + 60)
  assert (park["rest_from"], park["topups"], park["rest_closed"]) == ("charge", 1, 0)
  assert park["rest_start_ts"] == pytest.approx(wall_base + 10 * 60)
  assert park["v_at_1h"] == pytest.approx(12.9, abs=0.01)


# ---- hardening added for 7.0 ----

def six_x_database(path):
  """A database as 6.x left it at the same path: the battery-only first schema, one finished park, rows still in the WAL."""
  db = sqlite3.connect(path)
  db.execute("PRAGMA journal_mode=WAL")
  db.executescript(dh.SCHEMA)
  with db:
    db.execute("INSERT INTO samples VALUES (?, ?, 12.1, 12.2, 12.3, 0, 1.5)", (WALL0 - 1200, WALL0 - 600))
    db.execute("INSERT INTO sessions (kind, start_ts, end_ts, v_min, n, start_flag, end_reason) VALUES (?, ?, ?, ?, ?, ?, ?)",
               ("park", WALL0 - 1200, WALL0 - 600, 12.1, 1200, "clean", "ignition"))
  return db


def test_database_left_by_6x_is_extended_in_place(db_path):
  db = six_x_database(db_path)  # kept open: its rows are only in the WAL
  monitor = make_monitor(db_path)
  feed(monitor, 0.0, 601, 12400, False, thermal=WARM)
  db.close()

  samples = rows(db_path, "samples")
  assert len(samples) == 2
  assert samples[0]["v_mean"] == pytest.approx(12.2)
  assert samples[0]["soc_mean"] is None
  assert samples[1]["soc_mean"] == pytest.approx(70.0)
  old_park, park = rows(db_path, "sessions")
  assert (old_park["end_reason"], old_park["n"], old_park["soc_max"]) == ("ignition", 1200, None)
  assert (old_park["rest_start_ts"], old_park["rest_from"], old_park["topups"]) == (WALL0 - 1200, "ignition", 0)
  assert park["soc_max"] == pytest.approx(70.0)


def test_6x_can_read_what_7_wrote(db_path):
  """Going back to 6.x: it only adds missing columns and inserts named ones, so 7.0 must add none of its own."""
  feed(make_monitor(db_path), 0.0, 601, 12400, False, thermal=WARM)
  db = sqlite3.connect(db_path)
  columns = {table: {row[1] for row in db.execute(f"PRAGMA table_info({table})")} for table in ("samples", "sessions")}
  db.close()
  expected_sessions = {"id", "kind", "start_ts", "end_ts", "n", "v_at_1h", "v_at_3h", "v_at_6h", "start_flag", "end_reason",
                       *(c for c, _, _ in dh.SESSION_STATS), *(c for c, _ in dh.REST_COLUMNS)}
  assert columns["sessions"] == expected_sessions
  assert columns["samples"] == {"ts_start", "ts_end", "onroad", *(c for c, _, _ in dh.BUCKET_STATS)}


def test_default_paths(monkeypatch):
  assert dh.default_db_path().endswith(os.path.join("device_history", "device.db"))
  assert not dh.default_db_path().startswith("/tmp")
  monkeypatch.setattr(dh, "PC", False)
  monkeypatch.delenv("OPENPILOT_PREFIX", raising=False)
  assert dh.default_db_path() == "/data/media/0/device_history/device.db"
  monkeypatch.setenv("OPENPILOT_PREFIX", "test7")
  assert dh.default_db_path() == "/data/media/0/device_historytest7/device.db"


def test_retention_keeps_the_newest_rows_by_count(db_path, monkeypatch):
  monkeypatch.setattr(dh, "MAX_SAMPLE_ROWS", 2)
  monkeypatch.setattr(dh, "MAX_SESSION_ROWS", 2)
  monkeypatch.setattr(dh, "TRIM_INTERVAL_S", 0)
  monitor = make_monitor(db_path)
  t = 0.0
  for i in range(6):  # alternating drive and park: five finished sessions and an open one
    t = feed(monitor, t, 601, 12400 + i, i % 2 == 1)

  samples = rows(db_path, "samples")
  assert len(samples) <= 4  # the trim runs before each insert: the cap, plus the newest hand-over
  assert samples[-1]["v_mean"] == pytest.approx(12.405 - 0.001, abs=0.01)
  sessions = rows(db_path, "sessions")
  finished = [s for s in sessions if s["end_reason"] is not None]
  assert len(finished) <= 4
  assert sessions[-1]["end_reason"] is None  # the open session is never trimmed


def test_retention_follows_the_rows_added_not_only_the_time(db_path, monkeypatch):
  monkeypatch.setattr(dh, "MAX_SAMPLE_ROWS", 4)
  monkeypatch.setattr(dh, "MAX_SESSION_ROWS", 4)
  monkeypatch.setattr(dh, "TRIM_ROWS", 6)
  monitor = make_monitor(db_path)
  t = 0.0
  for i in range(60):  # an ignition edge every 61 s: an hour, far less than TRIM_INTERVAL_S
    t = feed(monitor, t, 61, 12400, i % 2 == 1)
    # the cap, plus the rows that trigger a trim, plus one hand-over
    assert len(rows(db_path, "samples")) <= 4 + 6 + 3
    assert len(rows(db_path, "sessions")) <= 4 + 6 + 3


def test_a_full_database_trims_and_goes_on(db_path, monkeypatch):
  monkeypatch.setattr(dh, "MAX_DB_PAGES", 12)
  monkeypatch.setattr(dh, "MAX_SAMPLE_ROWS", 20)  # room for these, but not for the 400 fed below
  failed = []
  real = dh._Writer._failed
  monkeypatch.setattr(dh._Writer, "_failed", lambda self, error: (failed.append(str(error)), real(self, error))[1])
  monitor = make_monitor(db_path)
  t = 0.0
  for _ in range(400):
    t = feed(monitor, t, 601, 12400, False, thermal=WARM)
  assert failed and all("full" in error for error in failed)  # the size cap was hit
  samples = rows(db_path, "samples")
  assert samples[-1]["ts_end"] >= WALL0 + t - 3 * 601  # and it still records
  assert all(b["ts_start"] == pytest.approx(a["ts_end"], abs=1) for a, b in zip(samples, samples[1:], strict=False))  # no hole
  assert os.path.getsize(db_path) <= 12 * 4096


def test_a_wrong_clock_cannot_delete_history(db_path, monkeypatch):
  monkeypatch.setattr(dh, "TRIM_INTERVAL_S", 0)
  first = make_monitor(db_path)
  feed(first, 0.0, 3 * 601, 12400, False)
  before = rows(db_path, "samples")
  assert len(before) == 3

  # the next boot's clock is ten years ahead, then ten years behind: nothing is deleted either way
  for base in (WALL0 + 10 * 365 * 86400, WALL0 - 10 * 365 * 86400):
    second = make_monitor(db_path, wall_base=base)
    make_monitor.now = 0.0
    feed(second, 0.0, 2 * 601, 12400, True)
  after = rows(db_path, "samples")
  assert all(row in after for row in before)


def test_clock_valid_at_boot_but_wrong_then_corrected(db_path):
  wall = {"base": WALL0 - 5 * 365 * 86400}  # an old but valid-looking clock
  monitor = DeviceHistory(db_path=db_path, clock_valid=lambda: True, wall_time=lambda: wall["base"] + make_monitor.now)
  t = feed(monitor, 0.0, 601, 12400, False)
  wall["base"] = WALL0  # corrected after the first bucket
  feed(monitor, t, 601, 12400, False)

  first, second = rows(db_path, "samples")
  assert first["ts_start"] == pytest.approx(WALL0 - 5 * 365 * 86400)  # not rewritten
  assert second["ts_start"] == pytest.approx(WALL0 + t - DT)
  assert len(rows(db_path, "samples")) == 2


def test_readers_ignore_rows_from_the_future(db_path):
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 1201, 12400, False)
  now = WALL0 + t
  assert len(read_history(1, db_path=db_path, now=now)["samples"]) == 2
  # a reader whose clock is far behind the one that stamped the rows sees none of them
  early = read_history(1, db_path=db_path, now=WALL0 - 30 * 86400)
  assert early["samples"] == []
  assert early["sessions"] == []


def test_reader_is_read_only_and_survives_a_bad_file(db_path, tmp_path):
  feed(make_monitor(db_path), 0.0, 601, 12400, False)
  db = dh._read_connection(db_path)
  for statement in ("DELETE FROM samples", "INSERT INTO samples (ts_start, ts_end, onroad) VALUES (1, 2, 0)", "CREATE TABLE x (a)"):
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
      db.execute(statement)
  assert db.execute("PRAGMA query_only").fetchone()[0] == 1
  db.close()
  bad = tmp_path / "bad.db"
  bad.write_bytes(b"this is not a database" * 100)
  with pytest.raises(dh.HistoryUnreadable):
    read_history(7, db_path=str(bad))
  assert read_history(7, db_path=str(tmp_path / "missing" / "x.db")) == {"samples": [], "sessions": []}


def test_a_database_without_tables_yet_is_an_empty_history(db_path):
  Path(db_path).touch()  # the recorder's first connect creates the file before the tables
  assert read_history(7, db_path=db_path) == {"samples": [], "sessions": []}


def test_reader_does_not_wait_for_a_locked_writer(db_path):
  feed(make_monitor(db_path), 0.0, 601, 12400, False)
  blocker = sqlite3.connect(db_path)
  blocker.execute("BEGIN IMMEDIATE")  # holds the write lock; WAL readers still read
  started = time.monotonic()
  history = read_history(7, db_path=db_path, now=WALL0 + 700)
  blocker.rollback()
  blocker.close()
  assert time.monotonic() - started < 1.5
  assert len(history["samples"]) == 1


def test_locked_database_retries_and_logs_once(db_path, monkeypatch):
  logged = []
  monkeypatch.setattr(dh.cloudlog, "error", lambda msg, *a, **k: logged.append(msg))
  monkeypatch.setattr(dh.cloudlog, "info", lambda *a, **k: None)
  real_connect = sqlite3.connect
  monkeypatch.setattr(dh.sqlite3, "connect", lambda path, timeout=1.0, **kw: real_connect(path, timeout=0.01, **kw))
  feed(make_monitor(db_path), 0.0, 1, 12400, False)  # creates the file, in WAL mode
  blocker = real_connect(db_path, timeout=0.01)
  blocker.execute("BEGIN IMMEDIATE")  # holds the write lock
  monitor = make_monitor(db_path, wall_base=WALL0 + 3600)
  t = feed(monitor, 0.0, 3 * 601, 12400, True)  # three hand-overs against a locked file
  assert len([m for m in logged if "write failed" in m]) == 1
  blocker.rollback()
  blocker.close()

  feed(monitor, t, 601, 12400, True)
  assert len(rows(db_path, "samples")) == 4  # nothing lost
  drive = rows(db_path, "sessions")[-1]
  assert drive["kind"] == "drive"
  assert drive["n"] >= 4 * 1200  # every reading up to the last hand-over, including those from the failed ones


def test_full_disk_keeps_data_and_recovers(db_path, monkeypatch):
  real = dh._Writer._write_session
  state = {"full": True}

  def write_session(self, db, seq, values):
    if state["full"]:
      raise sqlite3.OperationalError("database or disk is full")
    return real(self, db, seq, values)

  monkeypatch.setattr(dh._Writer, "_write_session", write_session)
  monitor = make_monitor(db_path)
  t = feed(monitor, 0.0, 601, 12400, False)
  assert rows(db_path, "samples") == []
  state["full"] = False
  feed(monitor, t, 601, 12400, False)
  assert len(rows(db_path, "samples")) == 2


def test_database_size_is_capped(db_path, monkeypatch):
  monkeypatch.setattr(dh, "MAX_DB_PAGES", 6)
  monitor = make_monitor(db_path)
  t = 0.0
  for _ in range(150):
    t = feed(monitor, t, 601, 12400, False, thermal=WARM)
  assert os.path.getsize(db_path) <= 6 * 4096
  assert len(rows(db_path, "samples")) < 150  # the cap bit: the rest stays in memory, nothing raised


def test_max_page_count_is_applied(db_path):
  writer = dh._Writer(db_path)
  db = writer._connect()
  assert db.execute("PRAGMA max_page_count").fetchone()[0] == dh.MAX_DB_PAGES
  db.close()


def snapshot(seq=1):
  session = dh._Session("park", 0.0, 0.0, "clean", seq=seq)
  session.add(0.5, {"v": 12.4, "v_smooth": 12.4, "draw_w": 1.0, **dh._NO_THERMAL})
  bucket = dh._Bucket(0.0, 0.5, False)
  bucket.add(0.5, {"v": 12.4, "v_smooth": 12.4, "draw_w": 1.0, **dh._NO_THERMAL})
  return dh._Snapshot(rows=[bucket.row(WALL0)], sessions=[(seq, session.values(WALL0))], wall_now=WALL0 + 1)


def test_corrupt_database_is_set_aside_once(db_path):
  Path(db_path).write_bytes(b"not a sqlite file " * 500)
  writer = dh._Writer(db_path)  # driven from this thread: sqlite connections stay on the thread that made them
  writer._write(snapshot())  # finds the damage, sets the file aside
  assert Path(db_path + ".corrupt").read_bytes().startswith(b"not a sqlite file")
  assert not writer.disabled
  writer._write(snapshot())  # the retry starts a new database with the data that was kept
  assert len(rows(db_path, "samples")) == 2  # the kept bucket and the new one
  assert len(rows(db_path, "sessions")) == 1


def test_second_corruption_in_one_run_turns_recording_off(db_path):
  writer = dh._Writer(db_path)
  writer._write(snapshot(1))
  assert len(rows(db_path, "samples")) == 1
  for _ in range(2):
    writer._db.close()
    writer._db = None
    for suffix in ("", "-wal", "-shm"):
      if os.path.exists(db_path + suffix):
        os.remove(db_path + suffix)
    Path(db_path).write_bytes(b"garbage " * 1000)
    writer._write(snapshot(1))  # damage found: first time set aside, second time recording stops
    writer._write(snapshot(1))
  assert writer.disabled
  assert not writer.submit(snapshot(1))  # and it takes nothing more, so the caller's memory stays bounded


def test_corrupt_page_found_by_quick_check(db_path):
  writer = dh._Writer(db_path)
  writer._write(snapshot())
  writer._db.close()
  writer._db = None
  data = bytearray(Path(db_path).read_bytes())
  for suffix in ("-wal", "-shm"):
    if os.path.exists(db_path + suffix):
      os.remove(db_path + suffix)
  data = bytearray(Path(db_path).read_bytes())
  data[4096:] = b'\xff' * (len(data) - 4096)  # every table page after the schema page is destroyed
  Path(db_path).write_bytes(bytes(data))
  writer._write(snapshot())
  writer._write(snapshot())
  assert os.path.exists(db_path + ".corrupt")
  assert len(rows(db_path, "samples")) >= 1  # and a fresh database took over


def test_unwritable_directory_disables_nothing_and_never_raises(tmp_path):
  blocked = tmp_path / "file"
  blocked.write_text("x")
  monitor = make_monitor(blocked / "sub" / "device.db")  # the parent is a file: makedirs fails
  feed(monitor, 0.0, 1300, 12400, False, thermal=WARM)
  monitor.close("test", now=1300.0)
  assert monitor.stop(timeout=5)


def test_writer_backlog_is_bounded(db_path, monkeypatch):
  gate = threading.Event()
  monkeypatch.setattr(dh._Writer, "_write", lambda self, snapshot: gate.wait(5))
  monitor = make_monitor(db_path)
  t = 0.0
  for _ in range(dh.MAX_QUEUE * 4):  # far more hand-overs than the queue holds, with the writer stuck
    for _ in range(int(dh.SAMPLE_INTERVAL_S / DT) + 1):
      make_monitor.now = t
      monitor.update(t, 12400, False, 2.0, WARM)
      t += DT
  assert monitor._writer._queue.qsize() <= dh.MAX_QUEUE
  assert len(monitor._pending) <= dh.MAX_PENDING_BUCKETS
  gate.set()


def test_pending_sessions_are_bounded(db_path, monkeypatch):
  monkeypatch.setattr(dh._Writer, "submit", lambda self, snapshot: False)  # the writer takes nothing
  monitor = make_monitor(db_path)
  t = 0.0
  for i in range(dh.MAX_PENDING_SESSIONS * 2):
    t += 61  # each edge past the one-minute limit would otherwise be a hand-over
    monitor.update(t, 12400, i % 2 == 0, 2.0)
  assert len(monitor._ended) <= dh.MAX_PENDING_SESSIONS


def test_ignition_flapping_writes_at_most_once_a_minute(db_path):
  monitor = make_monitor(db_path)
  submitted = []
  real = dh._Writer.submit
  monitor._writer.submit = lambda snapshot: (submitted.append(snapshot), real(monitor._writer, snapshot))[1]
  t = 0.0
  for i in range(200):  # an edge on every reading, for 100 s
    make_monitor.now = t
    monitor.update(t, 12400, i % 2 == 0, 2.0)
    t += DT
  assert len(submitted) <= 3  # the boot reading, then at most one per minute
  assert monitor.drain(timeout=5)
  # the sessions that were held back are in the memory of the next hand-over, not lost
  monitor.close("test", now=t)
  assert monitor.drain(timeout=5)
  assert len(rows(db_path, "sessions")) >= 100


def test_update_never_blocks_on_a_stuck_writer(db_path, monkeypatch):
  monkeypatch.setattr(dh._Writer, "_write", lambda self, snapshot: threading.Event().wait(30))
  monitor = make_monitor(db_path)
  started = time.monotonic()
  t = 0.0
  for i in range(int(3 * 3600 / DT) // 20):
    monitor.update(t, 12400, (i // 400) % 2 == 0, 2.0, WARM)
    t += DT * 20
  assert time.monotonic() - started < 3.0


def test_clock_check_does_not_touch_the_disk_per_call(monkeypatch):
  calls = []
  monkeypatch.setattr(dh, "min_date", lambda: (calls.append(1), dh.datetime.datetime(2025, 3, 1))[1])
  valid = dh._make_clock_valid()
  for _ in range(100):
    valid()
  assert len(calls) == 1


def test_reboot_in_the_middle_of_a_park_resumes_one_session(db_path):
  first = make_monitor(db_path)
  t = feed(first, 0.0, 60, 14000, True)
  t = feed(first, t, 3600, 12600, False)
  first.stop(now=t - DT, timeout=5)  # hardwared stops; the manager powers off and back on within the gap

  second = make_monitor(db_path, wall_base=WALL0 + t - DT + 120)
  t2 = feed(second, 0.0, 601, 12500, False, thermal=WARM)
  feed(second, t2, 3600, 12500, False, thermal=WARM)
  second.close("ignition_on_after_resume", now=7000.0)
  assert second.drain(timeout=5)

  drive, park = rows(db_path, "sessions")
  assert drive["kind"] == "drive"
  assert park["start_ts"] == pytest.approx(WALL0 + 60)
  assert park["start_flag"] == "clean"
  assert park["end_reason"] is not None
  assert len(rows(db_path, "sessions")) == 2


def test_hard_kill_leaves_an_open_session_that_the_next_run_closes(db_path):
  first = make_monitor(db_path)
  feed(first, 0.0, 1201, 12500, False)  # no stop(): power loss
  second = make_monitor(db_path, wall_base=WALL0 + 1200.5 + 3 * 3600)
  feed(second, 0.0, 601, 12500, True)
  old, new = rows(db_path, "sessions")
  assert old["end_reason"] == "unknown"
  assert new["end_reason"] is None
