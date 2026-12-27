import math
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from openpilot.starpilot.ui.blindspot_border_fade import BLINDSPOT_RED
from openpilot.starpilot.ui.blindspot_border_shape import SIGNAL_YELLOW_RGB, render_software_half_tile
from openpilot.starpilot.ui.border_ambient_rotate import BorderAmbientRotate, DEFAULT_PERIOD_S, software_shift
from openpilot.starpilot.ui.status_edge import CRUISE, EXPERIMENTAL, FRAGMENT_BODY, LAP, OFF, OVERRIDE, SAMPLES, StatusEdge, rl


def test_first_frame_anchors_without_jump_and_advances_clockwise():
  rot = BorderAmbientRotate(period_s=20.0)
  assert rot.update(True, 100.0) == 0.0
  assert rot.update(True, 100.5) == pytest.approx(0.025)
  assert rot.update(True, 101.0) == pytest.approx(0.05)


def test_wall_clock_parity_between_24fps_and_60fps_across_full_lap():
  rot_24 = BorderAmbientRotate(period_s=20.0)
  rot_60 = BorderAmbientRotate(period_s=20.0)
  assert rot_24.update(True, 0.0) == 0.0
  assert rot_60.update(True, 0.0) == 0.0
  for sec in (5, 10, 15, 20, 25):
    for i in range((sec - 5) * 24 + 1, sec * 24 + 1):
      rot_24.update(True, i / 24.0)
    for i in range((sec - 5) * 60 + 1, sec * 60 + 1):
      rot_60.update(True, i / 60.0)
    expected = (sec / 20.0) % 1.0
    assert software_shift(rot_24.phase_offset, SAMPLES) == software_shift(expected, SAMPLES)
    assert software_shift(rot_60.phase_offset, SAMPLES) == software_shift(expected, SAMPLES)
    if sec % 20 != 0:
      assert rot_24.phase_offset == pytest.approx(expected, abs=1e-6)
      assert rot_60.phase_offset == pytest.approx(expected, abs=1e-6)


def test_wraps_cleanly_in_unit_interval():
  rot = BorderAmbientRotate(period_s=10.0)
  rot.update(True, 0.0)
  for i in range(1, 25):
    phase = rot.update(True, i * 0.5)
    assert 0.0 <= phase < 1.0
  assert rot.phase_offset == pytest.approx(0.2, abs=1e-6)


def test_freezes_when_inactive_and_resumes_without_jump():
  rot = BorderAmbientRotate(period_s=20.0)
  rot.update(True, 0.0)
  assert rot.update(True, 1.0) == pytest.approx(0.05)
  assert rot.update(False, 1.5) == pytest.approx(0.05)
  assert rot.update(False, 2.0) == pytest.approx(0.05)
  assert rot.update(False, 2.5) == pytest.approx(0.05)
  assert rot.update(True, 3.0) == pytest.approx(0.075)


def test_handles_negative_large_and_non_finite_timestamps():
  rot = BorderAmbientRotate(period_s=20.0, max_dt=1.0)
  rot.update(True, 10.0)
  assert rot.update(True, 11.0) == pytest.approx(0.05)  # dt == max_dt allowed
  assert rot.update(True, 10.5) == pytest.approx(0.05)  # negative dt ignored
  assert rot.update(True, 12.5) == pytest.approx(0.05)  # dt > max_dt ignored
  assert rot.update(True, 13.0) == pytest.approx(0.075)  # resumes from re-anchored time
  assert rot.update(True, math.nan) == pytest.approx(0.075)
  assert rot.update(True, 14.0) == pytest.approx(0.075)  # first finite after NaN re-anchors
  assert rot.update(True, 14.5) == pytest.approx(0.10)
  assert rot.update(True, math.inf) == pytest.approx(0.10)
  assert rot.update(True, 15.0) == pytest.approx(0.10)


def test_non_positive_period_and_reset():
  rot = BorderAmbientRotate(period_s=0.0)
  rot.update(True, 0.0)
  assert rot.update(True, 0.5) == 0.0
  rot_neg = BorderAmbientRotate(period_s=-5.0)
  rot_neg.update(True, 0.0)
  assert rot_neg.update(True, 0.5) == 0.0

  rot2 = BorderAmbientRotate(period_s=DEFAULT_PERIOD_S)
  rot2.update(True, 0.0)
  assert rot2.update(True, 1.0) > 0.0
  rot2.reset()
  assert rot2.phase_offset == 0.0
  assert rot2.update(True, 50.0) == 0.0


def test_software_shift_boundaries():
  assert software_shift(0.0, SAMPLES) == 0
  assert software_shift(0.25, SAMPLES) == 256
  assert software_shift(0.5, SAMPLES) == 512
  assert software_shift(1.0, SAMPLES) == 0
  assert software_shift(1.0 - 1e-6, SAMPLES) == 0
  assert software_shift(math.nan, SAMPLES) == 0
  assert software_shift(math.inf, SAMPLES) == 0
  assert software_shift(0.5, 0) == 0
  assert software_shift(0.5, -1) == 0


def test_prepare_queries_phase_offset_and_negative_location_skips_upload():
  edge = StatusEdge(headless_context=True)
  queried: list[str] = []

  def fake_get_loc(_shader, name):
    queried.append(name)
    return {'geometry': 1, 'curvePulse': 2, 'phaseOffset': 3, 'halfEffect': 4}[name]

  with patch.object(rl, 'cpu', None, create=True), \
       patch.object(rl, 'load_shader_from_memory', return_value=object()), \
       patch.object(rl, 'get_shader_location', side_effect=fake_get_loc), \
       patch.object(rl, 'gen_image_color', return_value=object()), \
       patch.object(rl, 'load_texture_from_image', return_value=SimpleNamespace(id=1)), \
       patch.object(rl, 'unload_image'), \
       patch.object(rl, 'set_texture_filter'), \
       patch.object(rl, 'set_texture_wrap'):
    edge.prepare()

  assert 'phaseOffset' in queried
  assert edge.phase_location == 3

  # When phase_location < 0, draw() must skip set_shader_value for phaseOffset.
  edge.phase_location = -1
  uploaded_locations: list[int] = []
  now = 0.0
  rect = rl.Rectangle(10, 10, 460, 220)
  cruise = rl.Color(*CRUISE, 255)
  with patch.object(rl, 'cpu', None, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now), \
       patch.object(rl, 'update_texture'), \
       patch.object(rl, 'begin_shader_mode'), \
       patch.object(rl, 'end_shader_mode'), \
       patch.object(rl, 'rl_draw_render_batch_active'), \
       patch.object(rl, 'set_shader_value', side_effect=lambda _s, loc, _v, _t: uploaded_locations.append(loc)), \
       patch.object(rl, 'draw_texture_pro'):
    edge.draw(rect, 16, 6, cruise, False)
    now = 0.5
    edge.draw(rect, 16, 6, cruise, False)
  assert 3 not in uploaded_locations  # phaseOffset skipped


def test_gpu_shader_uploads_phase_offset_freezes_during_sweep_and_reuploads_after_close():
  assert 'uniform float phaseOffset;' in FRAGMENT_BODY
  assert 'fract(phase-phaseOffset+0.5/1024.0)' in FRAGMENT_BODY

  edge = StatusEdge(headless_context=True)
  now = 0.0
  rect = rl.Rectangle(10, 10, 460, 220)
  cruise = rl.Color(*CRUISE, 255)
  experimental = rl.Color(*EXPERIMENTAL, 255)
  off = rl.Color(*OFF, 255)
  override = rl.Color(*OVERRIDE, 255)
  uploaded_phases: list[float] = []

  def fake_get_loc(_shader, name):
    return {'geometry': 1, 'curvePulse': 2, 'phaseOffset': 3, 'halfEffect': 4}[name]

  def record_uniform(_shader, location, value, _dtype):
    if location == 3:
      uploaded_phases.append(float(value[0]))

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
       patch.object(rl, 'rl_draw_render_batch_active'), \
       patch.object(rl, 'set_shader_value', side_effect=record_uniform), \
       patch.object(rl, 'draw_texture_pro'):
    # First frame prepares shader, anchors at 0.0, and uploads initial 0.0
    edge.draw(rect, 16, 6, cruise, False)
    assert uploaded_phases == [0.0]

    # Static Cruise (with blindspot halves active) still advances phaseOffset and uploads
    now = 0.6
    edge.draw(rect, 16, 6, cruise, False, halves=(BLINDSPOT_RED, None))
    assert len(uploaded_phases) == 2
    assert uploaded_phases[-1] == pytest.approx(0.6 / DEFAULT_PERIOD_S)

    # Mode change triggers Sweep -> phaseOffset freezes and does not re-upload
    now = 1.2
    edge.draw(rect, 16, 6, experimental, False)
    assert edge.sweep.started == 1.2
    assert len(uploaded_phases) == 2

    # Advance through Sweep naturally until Sweep settles (3 * LAP ~= 3.075 s)
    for step in range(1, 10):
      now = 1.2 + step * 0.6
      edge.draw(rect, 16, 6, experimental, False)
      if edge.sweep.started is None:
        break
    assert edge.sweep.started is None
    # On the exact settling frame, rotation resumes by one step (0.6 s -> +0.6 / DEFAULT_PERIOD_S)
    assert len(uploaded_phases) == 3
    assert uploaded_phases[-1] == pytest.approx(1.2 / DEFAULT_PERIOD_S)

    # Warning, OFF, and OVERRIDE keep phaseOffset frozen without uploading
    now += 0.5
    edge.draw(rect, 16, 6, experimental, True)
    now += 0.5
    edge.draw(rect, 16, 6, off, False)
    now += 0.5
    edge.draw(rect, 16, 6, override, False)
    assert len(uploaded_phases) == 3

    # close() resets rotation and uploaded_phase; next draw() re-prepares and uploads 0.0
    edge.close()
    assert edge._border_rotate.phase_offset == 0.0
    assert edge._uploaded_phase is None
    now += 0.5
    edge.draw(rect, 16, 6, cruise, False)
    assert len(uploaded_phases) == 4
    assert uploaded_phases[-1] == 0.0


def test_software_path_rotates_solid_and_aa_pixels_freezes_and_layers_blindspot():
  edge = StatusEdge()
  now = 0.0
  rect = rl.Rectangle(10, 10, 460, 220)
  cruise = rl.Color(*CRUISE, 255)
  experimental = rl.Color(*EXPERIMENTAL, 255)
  off = rl.Color(*OFF, 255)
  override = rl.Color(*OVERRIDE, 255)
  blitted: list[np.ndarray] = []

  cpu = SimpleNamespace(
    software=True,
    target_raylib=lambda: None,
    blit=lambda pixels, *_args: blitted.append(pixels.copy()),
  )

  with patch.object(rl, 'cpu', cpu, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now):
    # Frame 0: shift == 0
    edge.draw(rect, 16, 6, cruise, False)
    assert edge._software_shift == 0
    first_tiles = [p.copy() for p in blitted]
    blitted.clear()

    # Tiny dt that does not change integer shift -> cache hit
    cached_ref = edge._software_draw_tiles
    now = 0.001
    edge.draw(rect, 16, 6, cruise, False)
    assert edge._software_draw_tiles is cached_ref
    blitted.clear()

    # Advance 15.0 s in 1.0 s steps (quarter lap at 60 s = 256 samples clockwise)
    for step in range(1, 16):
      now = float(step)
      edge.draw(rect, 16, 6, cruise, False)
    assert edge._software_shift == 256
    quarter_tiles = [p.copy() for p in blitted[-len(first_tiles):]]
    assert any(not np.array_equal(a, b) for a, b in zip(first_tiles, quarter_tiles, strict=True))

    # Verify exact clockwise roll on BOTH solid and partial-coverage AA pixels across all tiles
    rolled_256 = np.roll(edge.sweep.pixels, 256, axis=0)
    checked_partial = False
    for _dest, solid_idx, partial_idx, solid_phase, partial_phase, coverage, pixels in edge._software_tiles:
      flat = pixels.reshape(-1, 4)
      if solid_idx.size:
        np.testing.assert_array_equal(flat[solid_idx, :3], rolled_256[solid_phase, :3])
      if partial_idx.size:
        checked_partial = True
        np.testing.assert_array_equal(flat[partial_idx, :3], np.rint(rolled_256[partial_phase, :3] * coverage))
    assert checked_partial

    # Layer blindspot fade-in over rotated border (15.3 s -> shift == 261) and verify actual pixels
    blitted.clear()
    now = 15.3
    edge.draw(rect, 16, 6, cruise, False, halves=(BLINDSPOT_RED, None))
    assert edge._software_shift == 261
    assert len(blitted) == len(edge._software_halves[0]) + len(edge._software_halves[1])
    rolled_261 = np.roll(edge.sweep.pixels, 261, axis=0)
    left_tint_rgba = edge._software_tint[0]
    assert left_tint_rgba is not None and 0 < left_tint_rgba[3] < 255
    left_tint = rl.Color(*left_tint_rgba)

    # Left half matches render_software_half_tile over rolled_261
    phase_all, dist, outer, normal_cov, c_fade, s_weight = edge._software_half_shapes[0][0]
    expected_left = blitted[0].copy()
    render_software_half_tile(expected_left.reshape(-1, 4), phase_all, dist, outer, normal_cov, c_fade, s_weight,
                              6, rolled_261, edge._bsm_fade.alphas[0], 0.0, SIGNAL_YELLOW_RGB)
    np.testing.assert_array_equal(blitted[0], expected_left)

    # Right half (untinted) matches unblended rolled_261
    right_idx = len(edge._software_halves[0])
    _dest, r_solid, r_partial, r_solid_p, r_partial_p, r_cov, _pixels = edge._software_halves[1][0]
    right_flat = blitted[right_idx].reshape(-1, 4)
    np.testing.assert_array_equal(right_flat[r_solid, :3], rolled_261[r_solid_p, :3])
    if r_partial.size:
      np.testing.assert_array_equal(right_flat[r_partial, :3], np.rint(rolled_261[r_partial_p, :3] * r_cov))

    # Freeze during Sweep, warning, OFF, and OVERRIDE on software path
    now = 15.7
    edge.draw(rect, 16, 6, experimental, False)
    assert edge.sweep.started == 15.7
    frozen_shift = edge._software_shift
    now = 16.2
    edge.draw(rect, 16, 6, experimental, False)
    assert edge._software_shift == frozen_shift

    # Let Sweep settle naturally over 3 * LAP
    for step in range(1, 10):
      now = 16.2 + step * 0.6
      edge.draw(rect, 16, 6, experimental, False)
      if edge.sweep.started is None:
        break
    assert edge.sweep.started is None
    assert edge._software_shift > frozen_shift

    # Warning, OFF, OVERRIDE freeze _software_shift and reuse cache on steady frame
    settled_shift = edge._software_shift
    now += 0.5
    edge.draw(rect, 16, 6, experimental, True)
    assert edge._software_shift == settled_shift
    cached_warn = edge._software_draw_tiles
    now += 0.5
    edge.draw(rect, 16, 6, experimental, True)
    assert edge._software_shift == settled_shift
    assert edge._software_draw_tiles is cached_warn

    now += 0.5
    edge.draw(rect, 16, 6, off, False)
    assert edge._software_shift == settled_shift
    now += 0.5
    edge.draw(rect, 16, 6, override, False)
    assert edge._software_shift == settled_shift

    # close() resets _software_shift to None and next software draw restarts at shift 0
    edge.close()
    assert edge._border_rotate.phase_offset == 0.0
    assert edge._uploaded_phase is None
    assert edge._software_shift is None
    now += 0.5
    edge.draw(rect, 16, 6, cruise, False)
    assert edge._software_shift == 0


def test_disable_border_animations_freezes_ambient_rotation():
  rect = rl.Rectangle(10, 10, 460, 220)
  cruise = rl.Color(*CRUISE, 255)
  disabled = {'disableBorderAnimations': True}

  # Software path
  edge_sw = StatusEdge()
  now = 0.0
  cpu = SimpleNamespace(software=True, target_raylib=lambda: None, blit=lambda *_args: None)
  with patch.object(rl, 'cpu', cpu, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now):
    edge_sw.draw(rect, 16, 6, cruise, False, customization=disabled)
    now = 0.8
    edge_sw.draw(rect, 16, 6, cruise, False, customization=disabled)
    assert edge_sw._border_rotate.phase_offset == 0.0
    assert edge_sw._software_shift == 0

  # GPU path
  edge_gl = StatusEdge(headless_context=True)
  now = 0.0
  with patch.object(rl, 'cpu', None, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now), \
       patch.object(rl, 'load_shader_from_memory', return_value=object()), \
       patch.object(rl, 'get_shader_location', return_value=3), \
       patch.object(rl, 'gen_image_color', return_value=object()), \
       patch.object(rl, 'load_texture_from_image', return_value=SimpleNamespace(id=1)), \
       patch.object(rl, 'unload_image'), \
       patch.object(rl, 'set_texture_filter'), \
       patch.object(rl, 'set_texture_wrap'), \
       patch.object(rl, 'update_texture'), \
       patch.object(rl, 'begin_shader_mode'), \
       patch.object(rl, 'end_shader_mode'), \
       patch.object(rl, 'rl_draw_render_batch_active'), \
       patch.object(rl, 'set_shader_value'), \
       patch.object(rl, 'draw_texture_pro'):
    edge_gl.draw(rect, 16, 6, cruise, False, customization=disabled)
    now = 0.8
    edge_gl.draw(rect, 16, 6, cruise, False, customization=disabled)
    assert edge_gl._border_rotate.phase_offset == 0.0
    assert edge_gl._uploaded_phase == 0.0
