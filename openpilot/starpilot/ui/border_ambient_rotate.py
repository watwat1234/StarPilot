"""Slow clockwise ambient rotation for static onroad status borders."""

from __future__ import annotations

import math

DEFAULT_PERIOD_S = 20.0
DEFAULT_MAX_DT_S = 1.0


def software_shift(phase_offset: float, samples: int) -> int:
  if samples <= 0 or not math.isfinite(phase_offset):
    return 0
  return round(phase_offset * samples) % samples


class BorderAmbientRotate:
  def __init__(self, *, period_s: float = DEFAULT_PERIOD_S, max_dt: float = DEFAULT_MAX_DT_S):
    self._period_s = period_s
    self._max_dt = max_dt
    self._phase_offset: float = 0.0
    self._last_time: float | None = None

  @property
  def phase_offset(self) -> float:
    return self._phase_offset

  def reset(self) -> None:
    self._phase_offset = 0.0
    self._last_time = None

  def update(self, active: bool, time_s: float) -> float:
    if not math.isfinite(time_s):
      self._last_time = None
      return self._phase_offset
    if self._last_time is None:
      self._last_time = time_s
      return self._phase_offset
    dt = time_s - self._last_time
    self._last_time = time_s
    if active and self._period_s > 0.0 and 0.0 < dt <= self._max_dt:
      self._phase_offset = (self._phase_offset + dt / self._period_s) % 1.0
    return self._phase_offset
