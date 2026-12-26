"""The only part of device history that runs on hardwared's thread.

Everything here is in-memory work and is wrapped so that nothing can reach hardwared: any error turns the history off
for the rest of the run and is logged once. The recorder (device_history.py) does its disk writes on its own thread.
"""
import time

from openpilot.common.swaglog import cloudlog


class DeviceHistoryHook:
  def __init__(self, history=None):
    self._history = None
    try:
      if history is None:
        from openpilot.starpilot.system.device_history import DeviceHistory
        history = DeviceHistory()
      self._history = history
    except Exception:
      cloudlog.exception("device_history disabled: could not start")

  def update(self, voltage_mv, ignition, power_draw_w, device_state, peripheral_state, hot, overheated):
    """Called once per hardwared loop (2 Hz) after deviceState is sent. Never raises, never blocks."""
    history = self._history
    if history is None:
      return
    try:
      if not voltage_mv:  # no panda: nothing is recorded
        return
      from openpilot.starpilot.system.device_history import Thermal
      cpu = max(device_state.cpuTempC, default=None)
      gpu = max(device_state.gpuTempC, default=None)
      pmic = max(device_state.pmicTempC, default=None)
      mem = device_state.memoryTempC
      soc = max(t for t in (cpu, gpu, pmic, mem) if t is not None)
      thermal = Thermal(
        soc=soc, cpu=cpu, gpu=gpu, mem=mem,
        intake=device_state.intakeTempC or None,   # 0 means the device has no such sensor
        exhaust=device_state.exhaustTempC or None,
        fan_pct=device_state.fanSpeedPercentDesired,
        fan_rpm=peripheral_state.fanSpeedRpm,
        hot=bool(hot), overheated=bool(overheated),
      )
      history.update(time.monotonic(), voltage_mv, ignition, power_draw_w, thermal)
    except Exception:
      self._disable("update")

  def close(self, reason="shutdown"):
    """hardwared decided to shut the device down: end the open session. Doesn't wait for the writer."""
    history = self._history
    if history is None:
      return
    try:
      history.close(reason, time.monotonic())
    except Exception:
      self._disable("close")

  def stop(self):
    """After hardwared's loop exits: hand off what is left and wait (at most a couple of seconds) for the writer."""
    history = self._history
    if history is None:
      return
    try:
      history.stop()
    except Exception:
      self._disable("stop")

  def _disable(self, where):
    self._history = None
    try:
      cloudlog.exception(f"device_history disabled: {where} failed")
    except Exception:
      pass
