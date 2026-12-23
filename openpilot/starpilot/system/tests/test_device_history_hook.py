"""The hook runs on hardwared's thread: it must never raise, never block and never touch the disk there."""
import ast
import inspect
import os
import threading
import time
from types import SimpleNamespace

import pytest

from openpilot.starpilot.system import device_history as dh
from openpilot.starpilot.system import device_history_hook as hook_module
from openpilot.starpilot.system.device_history_hook import DeviceHistoryHook


def device_state(**kw):
  values = {"cpuTempC": [40., 45.], "gpuTempC": [41.], "pmicTempC": [38.], "memoryTempC": 42., "intakeTempC": 0.,
            "exhaustTempC": 0., "fanSpeedPercentDesired": 30}
  values.update(kw)
  return SimpleNamespace(**values)


PERIPHERAL = SimpleNamespace(fanSpeedRpm=2500)


class Recorder:
  def __init__(self):
    self.calls = []

  def update(self, now, voltage, ignition, draw, thermal):
    self.calls.append(("update", now, voltage, ignition, draw, thermal))

  def close(self, reason, now=None):
    self.calls.append(("close", reason))

  def stop(self):
    self.calls.append(("stop",))


class Broken:
  def update(self, *a):
    raise RuntimeError("boom")

  close = stop = update


def feed(hook, voltage=12400, **kw):
  hook.update(voltage, False, 3.5, kw.pop("ds", device_state()), kw.pop("ps", PERIPHERAL), kw.pop("hot", False),
              kw.pop("overheated", False))


def test_passes_readings_and_builds_thermal():
  rec = Recorder()
  hook = DeviceHistoryHook(rec)
  feed(hook, hot=True)
  _, _, voltage, ignition, draw, thermal = rec.calls[0]
  assert (voltage, ignition, draw) == (12400, False, 3.5)
  assert (thermal.soc, thermal.cpu, thermal.gpu, thermal.mem) == (45., 45., 41., 42.)
  assert thermal.intake is None and thermal.exhaust is None  # no such sensors on this device
  assert (thermal.fan_pct, thermal.fan_rpm, thermal.hot, thermal.overheated) == (30, 2500, True, False)


def test_sensors_that_exist_are_passed_on():
  rec = Recorder()
  feed(DeviceHistoryHook(rec), ds=device_state(intakeTempC=31., exhaustTempC=36.))
  assert (rec.calls[0][5].intake, rec.calls[0][5].exhaust) == (31., 36.)


def test_missing_zone_lists_do_not_raise():
  rec = Recorder()
  hook = DeviceHistoryHook(rec)
  feed(hook, ds=device_state(cpuTempC=[], gpuTempC=[], pmicTempC=[]))
  assert rec.calls[0][5].soc == 42. and rec.calls[0][5].cpu is None


def test_no_voltage_records_nothing():
  rec = Recorder()
  hook = DeviceHistoryHook(rec)
  feed(hook, voltage=None)
  feed(hook, voltage=0)
  assert rec.calls == []


def test_close_and_stop_are_forwarded():
  rec = Recorder()
  hook = DeviceHistoryHook(rec)
  hook.close()
  hook.stop()
  assert rec.calls == [("close", "shutdown"), ("stop",)]


@pytest.mark.parametrize("method", ["update", "close", "stop"])
def test_an_error_never_reaches_hardwared_and_turns_history_off(method):
  hook = DeviceHistoryHook(Broken())
  getattr(hook, "update" if method == "update" else method)(*([12400, False, 1., device_state(), PERIPHERAL, False, False]
                                                            if method == "update" else []))
  assert hook._history is None
  feed(hook)  # off for the rest of the run, still silent
  hook.close()
  hook.stop()


def test_bad_inputs_never_raise():
  hook = DeviceHistoryHook(Recorder())
  hook.update(12400, False, 1., None, None, False, False)
  assert hook._history is None
  hook = DeviceHistoryHook(Recorder())
  hook.update("x", None, None, object(), object(), None, None)
  hook.close(None)


def test_failure_to_start_leaves_a_silent_hook(monkeypatch):
  def boom(*a, **k):
    raise OSError("no disk")
  monkeypatch.setattr(dh, "DeviceHistory", boom)
  hook = DeviceHistoryHook()
  assert hook._history is None
  feed(hook)
  hook.close()
  hook.stop()


def test_real_recorder_end_to_end(tmp_path):
  clock = [1_790_000_000.]
  history = dh.DeviceHistory(str(tmp_path / "device.db"), clock_valid=lambda: True, wall_time=lambda: clock[0])
  hook = DeviceHistoryHook(history)
  for _ in range(100):
    feed(hook)
  hook.close()
  hook.stop()
  assert history.drain(5)
  assert os.path.exists(tmp_path / "device.db")


def test_a_stuck_writer_never_blocks_update(tmp_path, monkeypatch):
  gate = threading.Event()
  entered = threading.Event()

  def stuck(snapshot):
    entered.set()
    gate.wait(30)
  ticks = [0.]

  def fake_monotonic():  # half a second per loop, so buckets close and are handed to the writer
    ticks[0] += 0.5
    return ticks[0]
  monkeypatch.setattr(hook_module, "time", SimpleNamespace(monotonic=fake_monotonic))
  history = dh.DeviceHistory(str(tmp_path / "device.db"), clock_valid=lambda: True)
  history._writer._write = stuck  # the disk hangs
  hook = DeviceHistoryHook(history)
  started = time.perf_counter()
  for _ in range(20000):
    feed(hook)
  elapsed = time.perf_counter() - started
  assert entered.wait(5), "the test never reached the writer"
  gate.set()
  assert elapsed < 5.0
  assert hook._history is not None


def test_no_disk_calls_in_the_hook_module():
  """The module itself has no file, socket or sleep calls; the only blocking-capable call is the recorder's stop(),
  which hardwared makes once after its loop ends."""
  tree = ast.parse(inspect.getsource(hook_module))
  names = {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(tree) if isinstance(n, (ast.Attribute, ast.Name))}
  assert not names & {"open", "sleep", "connect", "execute", "makedirs", "remove", "replace", "write", "join", "wait"}


def test_real_cereal_messages():
  """The hook reads the same capnp builders hardwared passes it."""
  from openpilot.cereal import messaging
  msg = messaging.new_message("deviceState")
  ds = msg.deviceState
  ds.cpuTempC = [50., 52.]
  ds.gpuTempC = [48.]
  ds.pmicTempC = [40.]
  ds.memoryTempC = 49.
  ds.fanSpeedPercentDesired = 40
  ps = messaging.new_message("peripheralState").peripheralState
  ps.fanSpeedRpm = 3000
  rec = Recorder()
  DeviceHistoryHook(rec).update(12500, True, 2., ds, ps, False, False)
  thermal = rec.calls[0][5]
  assert (thermal.soc, thermal.fan_pct, thermal.fan_rpm, thermal.intake) == (52., 40, 3000, None)


def test_hardwared_wiring():
  """The three call sites in hardwared: update after deviceState is sent, close before DoShutdown, stop after the loop.
  Nothing else in hardwared may touch device history."""
  from pathlib import Path
  source = Path(__file__).parents[3] / "system" / "hardware" / "hardwared.py"
  text = source.read_text()
  function = next(n for n in ast.parse(text).body if isinstance(n, ast.FunctionDef) and n.name == "hardware_thread")
  loop = next(n for n in function.body if isinstance(n, ast.While))
  loop_src = [ast.unparse(n) for n in loop.body]
  send = next(i for i, s in enumerate(loop_src) if s == "pm.send('deviceState', msg)")
  assert loop_src[send + 1].startswith("device_history.update(")
  shutdown = next(n for n in loop.body if isinstance(n, ast.If) and "DoShutdown" in ast.unparse(n))
  assert [ast.unparse(n) for n in shutdown.body][1:3] == ["device_history.close()", "params.put_bool('DoShutdown', True, block=True)"]
  assert ast.unparse(function.body[function.body.index(loop) + 1]) == "device_history.stop()"
  assert text.count("device_history.") == 3  # update, close, stop
