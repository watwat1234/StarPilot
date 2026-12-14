import ast
from pathlib import Path
import math
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from openpilot.starpilot.ui import clip, onroad_border, status_edge
from openpilot.starpilot.ui.appearance_preferences import OnroadAppearance
from openpilot.starpilot.ui.blindspot_border_fade import BLINDSPOT_RED, BLINDSPOT_RED_RGB
from openpilot.starpilot.ui.blindspot_border_shape import (
  DEFAULT_EXTRA_STROKE_RATIO,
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

    # Frame 3: blinker ONLY on left (halves=(None, None), blinker_halves=(SIGNAL_YELLOW, None)) ->
    # normal width (NO extra band!), feathered to center, far-edge yellow, untinted right half.
    edge.close()
    assert edge._software_effects is None
    edge._border_rotate = BorderAmbientRotate(period_s=0.0)
    blitted.clear()
    now = 2.0
    edge.draw(rect, 16, stroke, cruise, False, halves=(None, None), blinker_halves=(SIGNAL_YELLOW, None))
    found_blinker_center_fade = False
    found_blinker_far_yellow = False
    for idx, (phase_all, dist, outer, normal_cov, c_fade, s_weight) in enumerate(edge._software_half_shapes[0]):
      flat = blitted[idx].reshape(-1, 4)
      near_center = (normal_cov == 1.0) & (outer == 1.0) & (c_fade < 0.05)
      if np.any(near_center):
        found_blinker_center_fade = True
        base_rgb = edge.sweep.pixels[phase_all[near_center], :3]
        assert np.abs(flat[near_center, :3].astype(float) - base_rgb.astype(float)).max() < 15.0
      far_normal = (normal_cov == 1.0) & (outer == 1.0) & (c_fade == 1.0)
      if np.any(far_normal):
        found_blinker_far_yellow = True
        np.testing.assert_array_equal(flat[far_normal, :3], np.broadcast_to(SIGNAL_YELLOW_RGB, (int(np.sum(far_normal)), 3)))
      extra_band = (normal_cov == 0.0) & (outer == 1.0) & (s_weight > 0.9) & (dist + stroke + stroke * DEFAULT_EXTRA_STROKE_RATIO * s_weight > 0.5)
      if np.any(extra_band):
        assert np.all(flat[extra_band, 3] == 0)
    assert found_blinker_center_fade
    assert found_blinker_far_yellow
    # Right half stays untinted base green.
    right_offset = len(edge._software_half_shapes[0])
    for idx, (phase_all, _dist, outer, normal_cov, _c_fade, _s_weight) in enumerate(edge._software_half_shapes[1]):
      flat = blitted[right_offset + idx].reshape(-1, 4)
      solid = (normal_cov == 1.0) & (outer == 1.0)
      if np.any(solid):
        np.testing.assert_array_equal(flat[solid, :3], edge.sweep.pixels[phase_all[solid], :3])

    # Frame 3b: mid-fade partial bsm_alpha (0 < alpha < 1) -> intermediate extra-band alpha and zero red AA fringe at center.
    edge.close()
    edge._border_rotate = BorderAmbientRotate(period_s=0.0)
    now = 2.5
    edge.draw(rect, 16, stroke, cruise, False)
    blitted.clear()
    now = 2.65
    edge.draw(rect, 16, stroke, cruise, False, halves=(BLINDSPOT_RED, None))
    assert 0.0 < edge._bsm_fade.alphas[0] < 1.0
    found_mid_extra = False
    for idx, (_phase_all, dist, outer, normal_cov, c_fade, s_weight) in enumerate(edge._software_half_shapes[0]):
      flat = blitted[idx].reshape(-1, 4)
      extra_band = (normal_cov == 0.0) & (outer == 1.0) & (s_weight > 0.9) & (dist + stroke + stroke * DEFAULT_EXTRA_STROKE_RATIO * edge._bsm_fade.alphas[0] * s_weight > 0.5)
      if np.any(extra_band):
        found_mid_extra = True
        assert np.all((flat[extra_band, 3] > 0) & (flat[extra_band, 3] < 255))
      center_inner_outside = (normal_cov == 0.0) & (c_fade == 0.0)
      if np.any(center_inner_outside):
        assert np.all(flat[center_inner_outside, 3] == 0)
    assert found_mid_extra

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


def test_blinker_halves_and_resolve_half_effects_and_smoothstep_edge_cases():
  # show_blindspot_border=False reverts blinker cadence to 500ms even when blindspot signal is True.
  both = BorderSignals(left_blinker=True, right_blinker=False, left_blindspot=True, right_blindspot=False)
  assert blinker_halves(_state(both, blindspot_enabled=False), 0.3) == (SIGNAL_YELLOW, None)
  assert blinker_halves(_state(both, blindspot_enabled=False), 0.6) == (None, None)

  # Opposite-side blindspot + blinker still uses 250ms cadence (matches upstream half_colors).
  opp = BorderSignals(left_blinker=True, right_blinker=False, left_blindspot=False, right_blindspot=True)
  assert blinker_halves(_state(opp), 0.1) == (SIGNAL_YELLOW, None)
  assert blinker_halves(_state(opp), 0.3) == (None, None)

  # Dual blinkers active simultaneously.
  dual = BorderSignals(left_blinker=True, right_blinker=True, left_blindspot=False, right_blindspot=False)
  assert blinker_halves(_state(dual), 0.1) == (SIGNAL_YELLOW, SIGNAL_YELLOW)
  assert blinker_halves(_state(dual), 0.6) == (None, None)

  # resolve_half_effects edge cases: BLINDSPOT_RED alone, sig.a==0, out-of-range bsm_alphas, partial-alpha custom signal.
  left, right = resolve_half_effects((1.5, -0.2), (BLINDSPOT_RED, None), (None, None))
  assert left == (1.0, 0.0, SIGNAL_YELLOW_RGB)
  assert right == (0.0, 0.0, SIGNAL_YELLOW_RGB)

  zero_sig = rl.Color(255, 214, 0, 0)
  custom_sig = rl.Color(10, 20, 30, 128)
  left, right = resolve_half_effects((0.0, 0.0), (None, None), (zero_sig, custom_sig))
  assert left == (0.0, 0.0, SIGNAL_YELLOW_RGB)
  assert right[0] == 0.0 and abs(right[1] - 128 / 255.0) < 1e-6 and right[2] == (10, 20, 30)

  # smoothstep boundary clamping and midpoint.
  vals = smoothstep(0.25, 0.5, np.array([-1.0, 0.25, 0.375, 0.5, 2.0], dtype=np.float32))
  np.testing.assert_allclose(vals, [0.0, 0.0, 0.5, 1.0, 1.0], atol=1e-6)


def test_draw_solid_fallback_honors_blinker_halves_and_overlap():
  edge = StatusEdge(headless_context=True)
  edge.failed = True
  rect = rl.Rectangle(10, 10, 460, 220)
  cruise = rl.Color(*CRUISE, 255)
  solid_colors: list[tuple[int, int, int, int]] = []

  with patch.object(rl, 'cpu', None, create=True), \
       patch.object(rl, 'get_time', return_value=1.0), \
       patch.object(clip, 'begin_scissor_mode'), \
       patch.object(clip, 'end_scissor_mode'), \
       patch.object(edge, 'draw_solid', side_effect=lambda _r, _rn, _s, _st, c: solid_colors.append((c.r, c.g, c.b, c.a))):
    # Blinker only on left.
    edge.draw(rect, 16, 6, cruise, False, halves=(None, None), blinker_halves=(SIGNAL_YELLOW, None))
    assert solid_colors == [(*SIGNAL_YELLOW_RGB, 255), (*CRUISE, 255)]

    # Overlap (blindspot + blinker on left): yellow blends over red on left, right stays cruise.
    solid_colors.clear()
    edge.draw(rect, 16, 6, cruise, False, halves=(BLINDSPOT_RED, None), blinker_halves=(SIGNAL_YELLOW, None))
    assert solid_colors == [(*SIGNAL_YELLOW_RGB, 255), (*CRUISE, 255)]


def test_software_cache_invalidates_on_blinker_toggle_and_hits_when_steady():
  edge = StatusEdge()
  edge._border_rotate = BorderAmbientRotate(period_s=0.0)
  rect, stroke = onroad_border.compact_border({})
  cruise = rl.Color(*CRUISE, 255)
  cpu = SimpleNamespace(software=True, target_raylib=lambda: None, blit=lambda *_args: None)
  render_calls = 0
  orig_render = status_edge.render_software_half_tile

  def counting_render(*args, **kwargs):
    nonlocal render_calls
    render_calls += 1
    return orig_render(*args, **kwargs)

  with patch.object(rl, 'cpu', cpu, create=True), \
       patch.object(rl, 'get_time', return_value=1.0), \
       patch.object(status_edge, 'render_software_half_tile', side_effect=counting_render):
    edge.draw(rect, 16, stroke, cruise, False)
    assert render_calls == 0

    # Turn blinker on without close() -> must re-render.
    edge.draw(rect, 16, stroke, cruise, False, halves=(None, None), blinker_halves=(SIGNAL_YELLOW, None))
    assert render_calls > 0
    first_count = render_calls

    # Steady repeat frame with unchanged blinker_halves -> cache hit (no extra renders).
    edge.draw(rect, 16, stroke, cruise, False, halves=(None, None), blinker_halves=(SIGNAL_YELLOW, None))
    assert render_calls == first_count

    # Turn blinker off without close() -> reverts cleanly (no stale yellow).
    edge.draw(rect, 16, stroke, cruise, False, halves=(None, None), blinker_halves=(None, None))
    assert edge._software_effects is None


def test_gpu_path_edge_cases_missing_uniform_idle_reset_cache_and_pulse_suppression():
  edge = StatusEdge(headless_context=True)
  now = 0.0
  rect = rl.Rectangle(10, 10, 460, 220)
  cruise = rl.Color(*CRUISE, 255)
  events: list[tuple] = []
  tints: list[tuple[int, int, int, int]] = []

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
       patch.object(rl, 'rl_set_blend_factors'), \
       patch.object(rl, 'end_blend_mode'), \
       patch.object(rl, 'rl_draw_render_batch_active', side_effect=lambda: events.append(('flush',))), \
       patch.object(rl, 'set_shader_value', side_effect=record_uniform), \
       patch.object(rl, 'draw_texture_pro', side_effect=lambda _t, _s, _d, _o, _r, tint: tints.append((tint.r, tint.g, tint.b, tint.a))):
    # Verify half_effect_location == 4 after prepare().
    edge.draw(rect, 16, 6, cruise, False)
    assert edge.half_effect_location == 4

    # Symmetric both-sides blinker -> single uniform upload, second half hits cache; tint is rl.WHITE; pulse suppressed.
    events.clear()
    tints.clear()
    now = 0.2
    with patch.object(rl, 'begin_blend_mode', side_effect=lambda *_a: (_ for _ in ()).throw(AssertionError('pulse not suppressed'))):
      edge.draw(rect, 16, 6, cruise, False, boost=True, halves=(None, None), blinker_halves=(SIGNAL_YELLOW, SIGNAL_YELLOW))
    assert events == [('flush',), ('halfEffect', 0.0, 1.0)]
    assert all(t == (255, 255, 255, 255) for t in tints)

    # Steady repeat frame with same symmetric blinker -> zero flushes, zero uploads.
    events.clear()
    now = 0.25
    edge.draw(rect, 16, 6, cruise, False, halves=(None, None), blinker_halves=(SIGNAL_YELLOW, SIGNAL_YELLOW))
    assert events == []

    # Right-active -> idle reset without close() -> flushes and uploads (0, 0).
    events.clear()
    now = 0.3
    edge.draw(rect, 16, 6, cruise, False)
    assert events == [('flush',), ('halfEffect', 0.0, 0.0)]

    # Missing uniform location (-1) skips both flush and halfEffect upload.
    edge.half_effect_location = -1
    edge._uploaded_half_effect = None
    events.clear()
    now = 0.4
    edge.draw(rect, 16, 6, cruise, False, halves=(None, None), blinker_halves=(SIGNAL_YELLOW, None))
    assert events == []


def test_comma3_large_border_layout_and_software_thickening_not_clipped():
  edge = StatusEdge()
  edge._border_rotate = BorderAmbientRotate(period_s=0.0)
  rect = rl.Rectangle(20, 20, 2120, 1040)
  stroke = 20
  cruise = rl.Color(*CRUISE, 255)
  blitted: list[np.ndarray] = []
  cpu = SimpleNamespace(
    software=True,
    target_raylib=lambda: None,
    blit=lambda pixels, *_args: blitted.append(pixels.copy()),
  )

  with patch.object(rl, 'cpu', cpu, create=True), \
       patch.object(rl, 'get_time', return_value=1.0):
    edge.draw(rect, 10, stroke, cruise, False, halves=(BLINDSPOT_RED, None))

  # Every straight strip (top/bottom horizontal AND left/right vertical) must be >= stroke + extra + 1 == 31 px.
  expected_min = stroke + extra_stroke_px(stroke) + 1
  assert expected_min == 31
  for _src, dst in edge.tiles:
    assert min(dst.width, dst.height) >= expected_min

  # Software rendering produces opaque red pixels inside the +10 px extra inward band.
  found_large_extra = False
  for idx, (_phase_all, dist, outer, normal_cov, _c_fade, s_weight) in enumerate(edge._software_half_shapes[0]):
    flat = blitted[idx].reshape(-1, 4)
    extra_band = (normal_cov == 0.0) & (outer == 1.0) & (s_weight > 0.9) & (dist + stroke + stroke * DEFAULT_EXTRA_STROKE_RATIO * s_weight > 0.5)
    if np.any(extra_band):
      found_large_extra = True
      assert np.all(flat[extra_band, 3] > 200)
      np.testing.assert_array_equal(flat[extra_band, :3], np.broadcast_to(BLINDSPOT_RED_RGB, (int(np.sum(extra_band)), 3)))
  assert found_large_extra


def test_onroad_large_and_compact_pass_blinker_halves_to_status_edge():
  src = Path(status_edge.__file__).with_name('onroad.py').read_text()
  tree = ast.parse(src)
  calls_by_method: dict[str, list[set[str]]] = {}
  for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef) and node.name in ('_large', '_compact'):
      found: list[set[str]] = []
      for sub in ast.walk(node):
        if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and
            sub.func.attr == 'draw' and isinstance(sub.func.value, ast.Attribute) and
            sub.func.value.attr == 'status_edge'):
          found.append({kw.arg for kw in sub.keywords if kw.arg is not None})
      calls_by_method[node.name] = found
  assert set(calls_by_method) == {'_large', '_compact'}
  for method, calls in calls_by_method.items():
    assert len(calls) == 1, f'expected 1 status_edge.draw call in {method}'
    assert {'halves', 'blinker_halves'}.issubset(calls[0])
