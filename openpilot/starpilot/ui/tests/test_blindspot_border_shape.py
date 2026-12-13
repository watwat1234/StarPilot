from dataclasses import replace
import math
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from openpilot.starpilot.ui import onroad_border
from openpilot.starpilot.ui.appearance_preferences import OnroadAppearance
from openpilot.starpilot.ui.blindspot_border_fade import BLINDSPOT_RED, BLINDSPOT_RED_RGB
from openpilot.starpilot.ui.blindspot_border_shape import (
  DEFAULT_CENTER_FADE_END,
  DEFAULT_EXTRA_STROKE_RATIO,
  DEFAULT_SIDE_THICK_START,
  SIGNAL_YELLOW,
  SIGNAL_YELLOW_RGB,
  blinker_halves,
  extra_stroke_px,
  resolve_half_effects,
  smoothstep,
)
from openpilot.starpilot.ui.border_ambient_rotate import BorderAmbientRotate
from openpilot.starpilot.ui.onroad_state import AlertSize, BorderSignals, OnroadAlert, OnroadState, SpeedLimitObservation
from openpilot.starpilot.ui.status_edge import CRUISE, FRAGMENT_BODY, StatusEdge, rl


def _state(signals: BorderSignals | None, *, signal_enabled=True, blindspot_enabled=True,
           camera_available=True, alert: OnroadAlert | None = None) -> OnroadState:
  return OnroadState(
    True,
    camera_available,
    20.0,
    80.0,
    SpeedLimitObservation(),
    appearance=OnroadAppearance(show_signal_border=signal_enabled, show_blindspot_border=blindspot_enabled),
    alert=alert or OnroadAlert(),
    border_signals=signals,
  )


def test_blinker_halves_independent_of_blindspot_and_uses_250ms_rate_when_blindspot_present():
  both = BorderSignals(left_blinker=True, right_blinker=False, left_blindspot=True, right_blindspot=False)
  st = _state(both)
  # Upstream half_colors still returns BLINDSPOT_RED; blinker_halves returns SIGNAL_YELLOW on 250ms cadence.
  assert onroad_border.half_colors(st, 0.1) == (onroad_border.BLINDSPOT_RED, None)
  assert blinker_halves(st, 0.1) == (SIGNAL_YELLOW, None)
  assert blinker_halves(st, 0.3) == (None, None)
  assert blinker_halves(st, 0.6) == (SIGNAL_YELLOW, None)

  # Without blindspot, blinker uses 500ms cadence.
  blinker_only = _state(BorderSignals(left_blinker=False, right_blinker=True, left_blindspot=False, right_blindspot=False))
  assert blinker_halves(blinker_only, 0.3) == (None, SIGNAL_YELLOW)
  assert blinker_halves(blinker_only, 0.6) == (None, None)

  # Gating: disabled setting, missing camera, full/critical alert, non-finite time, None signals.
  assert blinker_halves(_state(both, signal_enabled=False), 0.1) == (None, None)
  assert blinker_halves(_state(both, camera_available=False), 0.1) == (None, None)
  assert blinker_halves(_state(both, alert=OnroadAlert(size=AlertSize.FULL)), 0.1) == (None, None)
  assert blinker_halves(_state(both, alert=OnroadAlert(size=AlertSize.SMALL, critical=True)), 0.1) == (None, None)
  assert blinker_halves(_state(both), math.nan) == (None, None)
  assert blinker_halves(_state(None), 0.1) == (None, None)


def test_extra_stroke_px_scales_proportionally_and_handles_non_positive():
  assert extra_stroke_px(6) == 3   # comma 4 compact stroke=6 -> +3 px
  assert extra_stroke_px(20) == 10  # comma 3 large stroke=20 -> +10 px
  assert extra_stroke_px(0) == 0
  assert extra_stroke_px(-4) == 0
  assert extra_stroke_px(10, ratio=0.0) == 0


def test_resolve_half_effects_overlap_and_direct_halves_fallback():
  # Overlap: blindspot + blinker on left, nothing on right.
  left, right = resolve_half_effects((0.75, 0.0), (BLINDSPOT_RED, None), (SIGNAL_YELLOW, None))
  assert left == (0.75, 1.0, SIGNAL_YELLOW_RGB)
  assert right == (0.0, 0.0, SIGNAL_YELLOW_RGB)

  # Direct StatusEdge.draw(..., halves=(SIGNAL_YELLOW, None)) without blinker_halves still gets blinker effect.
  left, right = resolve_half_effects((0.0, 0.0), (SIGNAL_YELLOW, None), (None, None))
  assert left == (0.0, 1.0, SIGNAL_YELLOW_RGB)
  assert right == (0.0, 0.0, SIGNAL_YELLOW_RGB)


def test_gpu_shader_uploads_per_half_effect_flushes_batch_and_resets_on_close():
  assert 'uniform vec2 halfEffect;' in FRAGMENT_BODY
  assert 'smoothstep(0.0, 0.25, abs(p.x))' in FRAGMENT_BODY
  assert 'smoothstep(0.25, 0.5, abs(p.x))' in FRAGMENT_BODY

  edge = StatusEdge(headless_context=True)
  now = 0.0
  rect = rl.Rectangle(10, 10, 460, 220)
  cruise = rl.Color(*CRUISE, 255)
  events: list[tuple] = []

  def fake_get_loc(_shader, name):
    return {'geometry': 1, 'curvePulse': 2, 'phaseOffset': 3, 'halfEffect': 4}[name]

  def record_uniform(_shader, location, value, _dtype):
    if location == 4:
      events.append(('halfEffect', round(float(value[0]), 4), round(float(value[1]), 4)))

  with patch.object(rl, 'cpu', None, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now), \
       patch.object(rl, 'load_shader_from_memory', return_value=object()), \
       patch.object(rl, 'get_shader_location', side_effect=fake_get_loc), \
       patch.object(rl, 'gen_image_color', return_value=object()), \
       patch.object(rl, 'load_texture_from_image', return_value=SimpleNamespace(id=1)), \
       patch.object(rl, 'unload_image'), \
       patch.object(rl, 'unload_texture'), \
       patch.object(rl, 'unload_shader'), \
       patch.object(rl, 'set_texture_filter'), \
       patch.object(rl, 'set_texture_wrap'), \
       patch.object(rl, 'update_texture'), \
       patch.object(rl, 'begin_shader_mode'), \
       patch.object(rl, 'end_shader_mode'), \
       patch.object(rl, 'rl_draw_render_batch_active', side_effect=lambda: events.append(('flush',))), \
       patch.object(rl, 'set_shader_value', side_effect=record_uniform), \
       patch.object(rl, 'draw_texture_pro', side_effect=lambda *_a: events.append(('draw',))):
    # Frame 0: no halves -> uploads (0, 0) once.
    edge.draw(rect, 16, 6, cruise, False)
    assert ('halfEffect', 0.0, 0.0) in events
    events.clear()

    # Frame 1: left blindspot + left blinker overlap, right side idle.
    now = 0.15
    edge.draw(rect, 16, 6, cruise, False, halves=(BLINDSPOT_RED, None), blinker_halves=(SIGNAL_YELLOW, None))
    # Must flush before left halfEffect upload, draw left tiles, flush before right (0, 0), draw right tiles.
    eff_indices = [i for i, e in enumerate(events) if e[0] == 'halfEffect']
    assert len(eff_indices) == 2
    left_eff = events[eff_indices[0]]
    right_eff = events[eff_indices[1]]
    assert 0.0 < left_eff[1] < 1.0 and left_eff[2] == 1.0
    assert right_eff == ('halfEffect', 0.0, 0.0)
    assert events[eff_indices[0] - 1] == ('flush',)
    assert events[eff_indices[1] - 1] == ('flush',)
    assert any(e == ('draw',) for e in events[eff_indices[0]:eff_indices[1]])

    # close() resets uploaded halfEffect so next draw re-uploads (0, 0).
    edge.close()
    assert edge._uploaded_half_effect is None
    events.clear()
    now = 0.30
    edge.draw(rect, 16, 6, cruise, False)
    assert ('halfEffect', 0.0, 0.0) in events


def test_software_path_center_fade_far_edge_thickening_and_red_behind_yellow_overlap():
  edge = StatusEdge()
  edge._border_rotate = BorderAmbientRotate(period_s=0.0)
  rect, stroke = onroad_border.compact_border({})
  cruise = rl.Color(*CRUISE, 255)
  now = 0.0
  blitted: list[np.ndarray] = []

  cpu = SimpleNamespace(
    software=True,
    target_raylib=lambda: None,
    blit=lambda pixels, *_args: blitted.append(pixels.copy()),
  )

  with patch.object(rl, 'cpu', cpu, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now):
    # Frame 0: base border (no halves)
    edge.draw(rect, 16, stroke, cruise, False)

    # Frame 1 (snap on close/re-init): left blindspot ONLY at full alpha=1.0
    edge.close()
    edge._border_rotate = BorderAmbientRotate(period_s=0.0)
    blitted.clear()
    now = 1.0
    edge.draw(rect, 16, stroke, cruise, False, halves=(BLINDSPOT_RED, None))

    # Left half has a top strip touching center (x=0.5) and a far-left vertical strip.
    left_tiles = edge._software_halves[0]
    left_shapes = edge._software_half_shapes[0]
    found_center_fade = False
    found_extra_thick_red = False
    for idx, ((_dest, _s, _p, _sp, _pp, _cov, _px), (phase_all, dist, outer, normal_cov, c_fade, s_weight)) in enumerate(
      zip(left_tiles, left_shapes, strict=True)
    ):
      flat = blitted[idx].reshape(-1, 4)
      # Center-fade check: pixels near x=0.5 (c_fade < 0.05) stay close to base green, not red.
      near_center = (normal_cov == 1.0) & (outer == 1.0) & (c_fade < 0.05)
      if np.any(near_center):
        found_center_fade = True
        base_rgb = edge.sweep.pixels[phase_all[near_center], :3]
        assert np.abs(flat[near_center, :3].astype(float) - base_rgb.astype(float)).max() < 15.0

      # Far-edge thickening check: pixels strictly inside the extra inner band (normal_cov == 0,
      # dist + stroke + extra > 0) have opaque red alpha > 0.
      extra_band = (normal_cov == 0.0) & (outer == 1.0) & (s_weight > 0.9) & (dist + stroke + stroke * DEFAULT_EXTRA_STROKE_RATIO * s_weight > 0.5)
      if np.any(extra_band):
        found_extra_thick_red = True
        assert np.all(flat[extra_band, 3] > 200)
        np.testing.assert_array_equal(flat[extra_band, :3], np.broadcast_to(BLINDSPOT_RED_RGB, (int(np.sum(extra_band)), 3)))

    assert found_center_fade
    assert found_extra_thick_red

    # Frame 2: same-side OVERLAP (left blindspot + left blinker) ->
    # normal strip at far edge is yellow (feathered to center), extra inner band behind it is red!
    blitted.clear()
    now = 1.1
    edge.draw(rect, 16, stroke, cruise, False, halves=(BLINDSPOT_RED, None), blinker_halves=(SIGNAL_YELLOW, None))
    found_yellow_normal = False
    found_red_behind_yellow = False
    for idx, (_phase_all, dist, outer, normal_cov, c_fade, s_weight) in enumerate(left_shapes):
      flat = blitted[idx].reshape(-1, 4)
      far_normal = (normal_cov == 1.0) & (outer == 1.0) & (c_fade == 1.0)
      if np.any(far_normal):
        found_yellow_normal = True
        np.testing.assert_array_equal(flat[far_normal, :3], np.broadcast_to(SIGNAL_YELLOW_RGB, (int(np.sum(far_normal)), 3)))
      extra_band = (normal_cov == 0.0) & (outer == 1.0) & (s_weight > 0.9) & (dist + stroke + stroke * DEFAULT_EXTRA_STROKE_RATIO * s_weight > 0.5)
      if np.any(extra_band):
        found_red_behind_yellow = True
        assert np.all(flat[extra_band, 3] > 200)
        np.testing.assert_array_equal(flat[extra_band, :3], np.broadcast_to(BLINDSPOT_RED_RGB, (int(np.sum(extra_band)), 3)))

    assert found_yellow_normal
    assert found_red_behind_yellow

    # Frame 3: blinker ONLY on left (reset so bsm_alpha == 0) -> normal width (NO extra band!), feathered to center.
    edge.close()
    edge._border_rotate = BorderAmbientRotate(period_s=0.0)
    blitted.clear()
    now = 2.0
    edge.draw(rect, 16, stroke, cruise, False, halves=(SIGNAL_YELLOW, None), blinker_halves=(SIGNAL_YELLOW, None))
    for idx, (_phase_all, dist, outer, normal_cov, c_fade, s_weight) in enumerate(edge._software_half_shapes[0]):
      flat = blitted[idx].reshape(-1, 4)
      extra_band = (normal_cov == 0.0) & (outer == 1.0) & (s_weight > 0.9) & (dist + stroke + stroke * DEFAULT_EXTRA_STROKE_RATIO * s_weight > 0.5)
      if np.any(extra_band):
        assert np.all(flat[extra_band, 3] == 0)

    # Frame 4: switching from left blindspot to right-only blindspot clears stale extra-band pixels on left!
    edge.close()
    edge._border_rotate = BorderAmbientRotate(period_s=0.0)
    now = 3.0
    edge.draw(rect, 16, stroke, cruise, False, halves=(BLINDSPOT_RED, None))
    # Clear left, activate right, advance until left settles to 0
    for _ in range(40):
      now += 0.05
      blitted.clear()
      edge.draw(rect, 16, stroke, cruise, False, halves=(None, BLINDSPOT_RED))
    assert edge._bsm_fade.alphas[0] == 0.0
    for idx, (_phase_all, _dist, _outer, normal_cov, _c_fade, _s_weight) in enumerate(edge._software_half_shapes[0]):
      flat = blitted[idx].reshape(-1, 4)
      assert np.all(flat[normal_cov == 0.0, 3] == 0)
