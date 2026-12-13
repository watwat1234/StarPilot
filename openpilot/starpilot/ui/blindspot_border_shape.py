"""Center-feathered blindspot/blinker half-borders with thicker far-edge blindspot."""

from __future__ import annotations

import math

import numpy as np

from openpilot.starpilot.ui.blindspot_border_fade import BLINDSPOT_RED_RGB, is_blindspot_red
from openpilot.starpilot.ui.onroad_state import AlertSize, OnroadState
from openpilot.starpilot.ui.raylib import rl

DEFAULT_EXTRA_STROKE_RATIO = 0.5
DEFAULT_CENTER_FADE_END = 0.25
DEFAULT_SIDE_THICK_START = 0.25
SIGNAL_YELLOW_RGB = (255, 214, 0)
SIGNAL_YELLOW = rl.Color(*SIGNAL_YELLOW_RGB, 255)


def smoothstep(edge0: float, edge1: float, x: np.ndarray) -> np.ndarray:
  t = np.clip((x - edge0) / (edge1 - edge0), 0.0, 1.0)
  return t * t * (3.0 - 2.0 * t)


def extra_stroke_px(stroke: float, ratio: float = DEFAULT_EXTRA_STROKE_RATIO) -> int:
  if stroke <= 0.0 or ratio <= 0.0:
    return 0
  return math.ceil(stroke * ratio)


def blinker_halves(state: OnroadState, time_s: float) -> tuple[rl.Color | None, rl.Color | None]:
  """Return active turn-signal half colors independently of blindspot precedence."""
  signals = state.border_signals
  if (not state.camera_available or state.alert.size == AlertSize.FULL or state.alert.critical or
      signals is None or not math.isfinite(time_s)):
    return None, None
  appearance = state.appearance
  if not appearance.show_signal_border:
    return None, None
  blindspot_present = appearance.show_blindspot_border and (signals.left_blindspot or signals.right_blindspot)
  interval_ms = 250 if blindspot_present else 500
  blinker_on = (int(time_s * 1000) % (interval_ms * 2)) < interval_ms
  if not blinker_on:
    return None, None
  return (
    SIGNAL_YELLOW if signals.left_blinker else None,
    SIGNAL_YELLOW if signals.right_blinker else None,
  )


def resolve_half_effects(
  bsm_alphas: tuple[float, float],
  raw_halves: tuple[rl.Color | None, rl.Color | None],
  signal_halves: tuple[rl.Color | None, rl.Color | None],
) -> tuple[tuple[float, float, tuple[int, int, int]], tuple[float, float, tuple[int, int, int]]]:
  """Resolve per-side (bsm_alpha, blinker_alpha, blinker_rgb) for GPU and software rendering."""
  effects: list[tuple[float, float, tuple[int, int, int]]] = []
  for side in (0, 1):
    bsm_alpha = max(0.0, min(1.0, float(bsm_alphas[side])))
    sig = signal_halves[side]
    raw = raw_halves[side]
    if sig is not None and sig.a > 0:
      blinker_alpha = max(0.0, min(1.0, sig.a / 255.0))
      blinker_rgb = (sig.r, sig.g, sig.b)
    elif raw is not None and not is_blindspot_red(raw) and raw.a > 0:
      blinker_alpha = max(0.0, min(1.0, raw.a / 255.0))
      blinker_rgb = (raw.r, raw.g, raw.b)
    else:
      blinker_alpha = 0.0
      blinker_rgb = SIGNAL_YELLOW_RGB
    effects.append((bsm_alpha, blinker_alpha, blinker_rgb))
  return effects[0], effects[1]


def tile_shape_weights(px: np.ndarray, distance: np.ndarray, stroke: float) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
  """Precompute flattened per-pixel geometry weights for software half-border shaping."""
  abs_px = np.broadcast_to(np.abs(px), distance.shape).ravel().astype(np.float32)
  dist = distance.ravel().astype(np.float32)
  outer = np.clip(0.5 - dist, 0.0, 1.0).astype(np.float32)
  normal_cov = np.clip(0.5 + dist + stroke, 0.0, 1.0).astype(np.float32)
  center_fade = smoothstep(0.0, DEFAULT_CENTER_FADE_END, abs_px).astype(np.float32)
  side_weight = smoothstep(DEFAULT_SIDE_THICK_START, 0.5, abs_px).astype(np.float32)
  return dist, outer, normal_cov, center_fade, side_weight


def render_software_half_tile(
  flat: np.ndarray,
  phase_all: np.ndarray,
  dist: np.ndarray,
  outer: np.ndarray,
  normal_cov: np.ndarray,
  center_fade: np.ndarray,
  side_weight: np.ndarray,
  stroke: float,
  sweep_pixels: np.ndarray,
  bsm_alpha: float,
  blinker_alpha: float,
  blinker_rgb: tuple[int, int, int],
) -> None:
  """Render one software half-border tile with center fade, thicker far-edge red, and overlap."""
  base_rgb = sweep_pixels[phase_all, :3].astype(np.float32)
  red = np.array(BLINDSPOT_RED_RGB, dtype=np.float32)
  normal_rgb = base_rgb
  bsm_w = bsm_alpha * center_fade
  if bsm_alpha > 0.0:
    normal_rgb = normal_rgb + (red - normal_rgb) * bsm_w[:, None]
  if blinker_alpha > 0.0:
    blk = np.array(blinker_rgb, dtype=np.float32)
    blk_w = blinker_alpha * center_fade
    normal_rgb = normal_rgb + (blk - normal_rgb) * blk_w[:, None]

  if bsm_alpha > 0.0:
    extra = stroke * DEFAULT_EXTRA_STROKE_RATIO * bsm_alpha * side_weight
    thick_cov = np.clip(0.5 + dist + stroke + extra, 0.0, 1.0)
    extra_band = np.maximum(thick_cov - normal_cov, 0.0) * bsm_w
    alpha = np.clip(normal_cov + extra_band, 0.0, 1.0)
    red_share = extra_band / np.maximum(alpha, 1e-4)
    rgb = normal_rgb + (red - normal_rgb) * red_share[:, None]
  else:
    rgb = normal_rgb
    alpha = normal_cov

  alpha_u8 = np.rint(255.0 * alpha)
  flat[:, :3] = np.rint(rgb * (outer * (alpha_u8 / 255.0))[:, None])
  flat[:, 3] = alpha_u8
