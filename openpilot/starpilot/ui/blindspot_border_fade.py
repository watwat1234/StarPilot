"""Smooth fade-in and fade-out for onroad blindspot half-borders."""

from __future__ import annotations

import math

import numpy as np

from openpilot.starpilot.ui.raylib import rl

BLINDSPOT_RED_RGB = (201, 34, 49)
BLINDSPOT_RED = rl.Color(*BLINDSPOT_RED_RGB, 255)
DEFAULT_TAU_S = 0.15
DEFAULT_CUTOFF = 0.01
DEFAULT_SNAP_HIGH = 0.995
DEFAULT_MAX_DT_S = 1.0


def is_blindspot_red(tint: rl.Color | None) -> bool:
  return tint is not None and (tint.r, tint.g, tint.b) == BLINDSPOT_RED_RGB


def blend_tint(base: rl.Color, tint: rl.Color | None) -> rl.Color:
  if tint is None or tint.a <= 0:
    return base
  if tint.a >= 255:
    return tint
  alpha = tint.a / 255.0
  return rl.Color(
    round(base.r + (tint.r - base.r) * alpha),
    round(base.g + (tint.g - base.g) * alpha),
    round(base.b + (tint.b - base.b) * alpha),
    base.a,
  )


def blend_software_pixels(flat: np.ndarray, solid_idx: np.ndarray, partial_idx: np.ndarray,
                          solid_phase: np.ndarray, partial_phase: np.ndarray, coverage: np.ndarray,
                          sweep_pixels: np.ndarray, tint: rl.Color) -> None:
  if tint.a >= 255:
    flat[solid_idx, :3] = tint.r, tint.g, tint.b
    flat[partial_idx, :3] = np.rint(np.array((tint.r, tint.g, tint.b)) * coverage)
    return
  alpha = tint.a / 255.0
  tint_rgb = np.array((tint.r, tint.g, tint.b), dtype=np.float32)
  base_solid = sweep_pixels[solid_phase, :3]
  flat[solid_idx, :3] = np.rint(base_solid + (tint_rgb - base_solid) * alpha)
  base_partial = sweep_pixels[partial_phase, :3]
  flat[partial_idx, :3] = np.rint((base_partial + (tint_rgb - base_partial) * alpha) * coverage)


class BlindSpotBorderFade:
  def __init__(self, *, tau: float = DEFAULT_TAU_S, cutoff: float = DEFAULT_CUTOFF,
               snap_high: float = DEFAULT_SNAP_HIGH, max_dt: float = DEFAULT_MAX_DT_S):
    self._tau = tau
    self._cutoff = cutoff
    self._snap_high = snap_high
    self._max_dt = max_dt
    self._alphas: list[float] = [0.0, 0.0]
    self._last_time: float | None = None

  @property
  def alphas(self) -> tuple[float, float]:
    return self._alphas[0], self._alphas[1]

  def reset(self) -> None:
    self._alphas = [0.0, 0.0]
    self._last_time = None

  def update(self, halves: tuple[rl.Color | None, rl.Color | None], time_s: float) -> tuple[rl.Color | None, rl.Color | None]:
    if not math.isfinite(time_s):
      self._last_time = None
      snap = True
      step = 1.0
    elif self._last_time is None:
      self._last_time = time_s
      snap = True
      step = 1.0
    else:
      dt = time_s - self._last_time
      self._last_time = time_s
      if dt < 0.0 or dt > self._max_dt:
        snap = True
        step = 1.0
      else:
        snap = False
        step = 1.0 - math.exp(-dt / self._tau) if self._tau > 0.0 else 1.0

    result: list[rl.Color | None] = [None, None]
    for side in (0, 1):
      raw = halves[side]
      target = 1.0 if is_blindspot_red(raw) else 0.0
      if snap:
        alpha = target
      else:
        alpha = self._alphas[side] + (target - self._alphas[side]) * step
        if target == 0.0 and alpha <= self._cutoff:
          alpha = 0.0
        elif target == 1.0 and alpha >= self._snap_high:
          alpha = 1.0
      self._alphas[side] = alpha
      result[side] = self._apply(raw, alpha)
    return result[0], result[1]

  @staticmethod
  def _apply(raw: rl.Color | None, alpha: float) -> rl.Color | None:
    if alpha <= 0.0:
      return None if is_blindspot_red(raw) else raw
    if alpha >= 1.0:
      return raw if is_blindspot_red(raw) else BLINDSPOT_RED
    if raw is not None and not is_blindspot_red(raw):
      # Red fading out over another opaque border (e.g. crisp yellow blinker):
      # keep output opaque so the underlying base border does not bleed through.
      return rl.Color(
        round(raw.r + (BLINDSPOT_RED_RGB[0] - raw.r) * alpha),
        round(raw.g + (BLINDSPOT_RED_RGB[1] - raw.g) * alpha),
        round(raw.b + (BLINDSPOT_RED_RGB[2] - raw.b) * alpha),
        raw.a,
      )
    return rl.Color(*BLINDSPOT_RED_RGB, max(1, min(254, round(255 * alpha))))
