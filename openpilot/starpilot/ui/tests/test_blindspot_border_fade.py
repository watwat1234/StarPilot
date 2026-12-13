import math
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from openpilot.starpilot.ui import clip, onroad_border
from openpilot.starpilot.ui.blindspot_border_fade import (
  BLINDSPOT_RED,
  BlindSpotBorderFade,
  blend_software_pixels,
  blend_tint,
)
from openpilot.starpilot.ui.border_ambient_rotate import BorderAmbientRotate
from openpilot.starpilot.ui.raylib import rl
from openpilot.starpilot.ui.status_edge import COMPACT_BOOST_FRAGMENT, CRUISE, EXPERIMENTAL, FRAGMENT, FRAGMENT_BODY, StatusEdge


def _rgba(color: rl.Color | None) -> tuple[int, int, int, int] | None:
  return None if color is None else (color.r, color.g, color.b, color.a)


def test_first_frame_snaps_to_target():
  fade = BlindSpotBorderFade()
  assert _rgba(fade.update((BLINDSPOT_RED, None), 1.0)[0]) == (201, 34, 49, 255)
  assert fade.update((BLINDSPOT_RED, None), 1.0)[1] is None

  fade_off = BlindSpotBorderFade()
  assert fade_off.update((None, None), 0.0) == (None, None)


def test_fade_in_and_out_wall_clock_parity_24fps_vs_60fps():
  def run(fps: int) -> tuple[list[int], list[int]]:
    fade = BlindSpotBorderFade()
    fade.update((None, None), 0.0)
    in_alphas: list[int] = []
    t = 0.0
    for _ in range(fps):  # 1.0 s of blindspot on
      t += 1.0 / fps
      left, right = fade.update((BLINDSPOT_RED, None), t)
      assert right is None
      assert left is not None
      in_alphas.append(left.a)
    out_alphas: list[int] = []
    for _ in range(fps):  # 1.0 s of blindspot off
      t += 1.0 / fps
      left, right = fade.update((None, None), t)
      assert right is None
      out_alphas.append(0 if left is None else left.a)
    return in_alphas, out_alphas

  in_24, out_24 = run(24)
  in_60, out_60 = run(60)

  # Non-decreasing fade-in and non-increasing fade-out across every frame, settling cleanly.
  assert all(a <= b for a, b in zip(in_24, in_24[1:], strict=False)) and in_24[0] > 0 and in_24[-1] == 255
  assert all(a <= b for a, b in zip(in_60, in_60[1:], strict=False)) and in_60[0] > 0 and in_60[-1] == 255
  assert all(a >= b for a, b in zip(out_24, out_24[1:], strict=False)) and out_24[0] < 255 and out_24[-1] == 0
  assert all(a >= b for a, b in zip(out_60, out_60[1:], strict=False)) and out_60[0] < 255 and out_60[-1] == 0

  # At shared wall-clock time t = 0.25 s (6/24 == 15/60), both frame rates match within 1 LSB.
  assert abs(in_24[6 - 1] - in_60[15 - 1]) <= 1
  assert abs(out_24[6 - 1] - out_60[15 - 1]) <= 1


def test_cutoff_snaps_to_none_and_snap_high_snaps_to_full_red():
  fade = BlindSpotBorderFade()
  fade.update((None, None), 0.0)
  # Advance ~0.85 s in 24 FPS steps (> 5.5 * tau -> > 0.996): should snap to full opaque red.
  t = 0.0
  left = None
  for _ in range(21):
    t += 1.0 / 24.0
    left, _ = fade.update((BLINDSPOT_RED, None), t)
  assert _rgba(left) == (201, 34, 49, 255)

  # Fade out for ~0.75 s (> 4.6 * tau -> < 0.01): should snap cleanly to None.
  for _ in range(18):
    t += 1.0 / 24.0
    left, _ = fade.update((None, None), t)
  assert left is None


def test_sub_cutoff_rapid_ticks_still_progress_fade_in_and_out():
  fade = BlindSpotBorderFade()
  fade.update((None, None), 0.0)
  # 200 rapid ticks of 0.5 ms each (= 0.10 s total): must not stall at 0.0.
  t = 0.0
  left = None
  for _ in range(200):
    t += 0.0005
    left, _ = fade.update((BLINDSPOT_RED, None), t)
  assert left is not None and 115 <= left.a <= 135

  # Snap to full red, then 200 rapid ticks of 0.5 ms fading out (= 0.10 s total): must not pin at 1.0.
  fade.reset()
  fade.update((BLINDSPOT_RED, None), 0.0)
  t = 0.0
  for _ in range(200):
    t += 0.0005
    left, _ = fade.update((None, None), t)
  assert left is not None and 120 <= left.a <= 140


def test_time_jumps_tau_zero_and_non_finite_timestamps():
  fade = BlindSpotBorderFade()
  fade.update((None, None), 10.0)
  # dt == 0 at alpha == 0 keeps alpha == 0 (never flashes full red).
  assert fade.update((BLINDSPOT_RED, None), 10.0) == (None, None)
  # Normal step starts fading in; dt == 0 mid-fade holds alpha unchanged.
  mid, _ = fade.update((BLINDSPOT_RED, None), 10.15)
  assert mid is not None and 0 < mid.a < 255
  mid_hold, _ = fade.update((BLINDSPOT_RED, None), 10.15)
  assert _rgba(mid_hold) == _rgba(mid)
  # dt == max_dt (1.0 s) does NOT snap; it integrates smoothly.
  fade_boundary = BlindSpotBorderFade(max_dt=1.0, snap_high=0.9999)
  fade_boundary.update((None, None), 0.0)
  at_max, _ = fade_boundary.update((BLINDSPOT_RED, None), 1.0)
  assert at_max is not None and at_max.a == 254  # 1 - e^(-1/0.15) ~= 0.9987 -> clamped to 254
  # Negative dt snaps to target.
  assert fade.update((None, None), 9.0) == (None, None)
  # Large dt (> 1.0 s) snaps to target.
  assert _rgba(fade.update((BLINDSPOT_RED, None), 15.0)[0]) == (201, 34, 49, 255)
  # NaN snaps to target and resets _last_time so a close finite timestamp (dt = 0.1 s) ALSO snaps.
  assert fade.update((None, None), math.nan) == (None, None)
  assert _rgba(fade.update((BLINDSPOT_RED, None), 15.1)[0]) == (201, 34, 49, 255)
  # +inf and -inf snap cleanly.
  assert fade.update((None, None), math.inf) == (None, None)
  assert _rgba(fade.update((BLINDSPOT_RED, None), -math.inf)[0]) == (201, 34, 49, 255)

  # tau <= 0 snaps immediately on every frame.
  instant = BlindSpotBorderFade(tau=0.0)
  instant.update((None, None), 0.0)
  assert _rgba(instant.update((BLINDSPOT_RED, None), 0.01)[0]) == (201, 34, 49, 255)
  assert instant.update((None, None), 0.02) == (None, None)


def test_same_side_turn_signal_yellow_crisp_and_red_fades_out_over_yellow():
  yellow = onroad_border.SIGNAL_YELLOW
  fade = BlindSpotBorderFade()
  fade.update((None, None), 0.0)

  # Yellow alone is crisp (no fade-in, no fade-out).
  left, right = fade.update((yellow, None), 0.04)
  assert _rgba(left) == _rgba(yellow) and right is None
  assert fade.update((None, None), 0.08) == (None, None)

  # Yellow -> Red transition: blindspot fades in smoothly from alpha=0.
  left_y, _ = fade.update((yellow, None), 0.12)
  assert _rgba(left_y) == _rgba(yellow)
  left_r, _ = fade.update((BLINDSPOT_RED, None), 0.22)
  assert left_r is not None and (left_r.r, left_r.g, left_r.b) == (201, 34, 49) and 0 < left_r.a < 255

  # Snap to full blindspot red, then blindspot clears while yellow blinker is active.
  fade.reset()
  assert _rgba(fade.update((BLINDSPOT_RED, None), 1.0)[0]) == (201, 34, 49, 255)

  left, right = fade.update((yellow, None), 1.15)
  assert right is None and left is not None
  # Output must stay fully opaque (a == 255) so base border never bleeds through yellow.
  assert left.a == 255
  assert min(yellow.r, BLINDSPOT_RED.r) < left.r < max(yellow.r, BLINDSPOT_RED.r)
  assert min(yellow.g, BLINDSPOT_RED.g) < left.g < max(yellow.g, BLINDSPOT_RED.g)
  assert min(yellow.b, BLINDSPOT_RED.b) < left.b < max(yellow.b, BLINDSPOT_RED.b)

  # If yellow blinks off mid-fade, red continues fading out over base with translucent alpha.
  left_off, _ = fade.update((None, None), 1.20)
  assert left_off is not None and (left_off.r, left_off.g, left_off.b) == (201, 34, 49) and 0 < left_off.a < 255

  # Once settled with yellow on, returns exact crisp SIGNAL_YELLOW.
  t = 1.20
  for _ in range(25):
    t += 1.0 / 24.0
    left, _ = fade.update((yellow, None), t)
  assert _rgba(left) == _rgba(yellow)


def test_left_and_right_sides_fade_independently():
  fade = BlindSpotBorderFade()
  fade.update((BLINDSPOT_RED, None), 0.0)
  # Left clears while right activates.
  left, right = fade.update((None, BLINDSPOT_RED), 0.10)
  assert left is not None and right is not None
  assert 0 < left.a < 255 and 0 < right.a < 255
  assert left.a > right.a


def test_fragment_shader_blends_tint_alpha_and_preserves_coverage():
  for source in (FRAGMENT_BODY, FRAGMENT, COMPACT_BOOST_FRAGMENT):
    assert "uniform vec2 halfEffect;" in source
    assert "mix(base, bsmRed, halfEffect.x * centerFade)" in source
    assert "finalColor=vec4(rgb*bezelEdge,outAlpha);" in source


def test_blend_tint_helper_exact_values():
  base = rl.Color(22, 127, 64, 255)
  assert _rgba(blend_tint(base, None)) == _rgba(base)
  assert _rgba(blend_tint(base, rl.Color(201, 34, 49, 0))) == _rgba(base)
  assert _rgba(blend_tint(base, BLINDSPOT_RED)) == _rgba(BLINDSPOT_RED)
  half_red = rl.Color(201, 34, 49, 128)
  a = 128 / 255.0
  assert _rgba(blend_tint(base, half_red)) == (
    round(22 + (201 - 22) * a),
    round(127 + (34 - 127) * a),
    round(64 + (49 - 64) * a),
    255,
  )


def test_blend_software_pixels_solid_and_partial_coverage():
  sweep = np.array([[20, 120, 60, 255], [40, 200, 80, 255]], dtype=np.uint8)
  solid_idx = np.array([0])
  partial_idx = np.array([1])
  solid_phase = np.array([0])
  partial_phase = np.array([1])
  coverage = np.array([[0.5]], dtype=np.float32)

  # Translucent tint (a = 128): blends over sweep RGB, then premultiplies partial by coverage.
  flat = np.zeros((2, 4), dtype=np.uint8)
  blend_software_pixels(flat, solid_idx, partial_idx, solid_phase, partial_phase, coverage, sweep, rl.Color(200, 40, 50, 128))
  a = 128 / 255.0
  expected_solid = np.rint(np.array([20, 120, 60]) + (np.array([200, 40, 50]) - np.array([20, 120, 60])) * a)
  expected_partial = np.rint((np.array([40, 200, 80]) + (np.array([200, 40, 50]) - np.array([40, 200, 80])) * a) * 0.5)
  np.testing.assert_array_equal(flat[0, :3], expected_solid.astype(np.uint8))
  np.testing.assert_array_equal(flat[1, :3], expected_partial.astype(np.uint8))

  # Zero-alpha tint: preserves base sweep RGB and coverage premultiplication.
  flat.fill(0)
  blend_software_pixels(flat, solid_idx, partial_idx, solid_phase, partial_phase, coverage, sweep, rl.Color(200, 40, 50, 0))
  np.testing.assert_array_equal(flat[0, :3], [20, 120, 60])
  np.testing.assert_array_equal(flat[1, :3], [20, 100, 40])

  # Opaque tint (a = 255): overwrites solid RGB and scales partial RGB by coverage.
  flat.fill(0)
  blend_software_pixels(flat, solid_idx, partial_idx, solid_phase, partial_phase, coverage, sweep, rl.Color(200, 40, 50, 255))
  np.testing.assert_array_equal(flat[0, :3], [200, 40, 50])
  np.testing.assert_array_equal(flat[1, :3], [100, 20, 25])


def test_status_edge_gpu_shader_path_halves_and_pulse_settle():
  edge = StatusEdge(headless_context=True)
  edge.shader = object()
  edge.texture = SimpleNamespace(id=1)
  edge.location = 1
  edge.pulse_location = 2
  edge.pulse_value = np.zeros(1, dtype=np.float32)
  rect, stroke = onroad_border.compact_border({})
  base = rl.Color(*CRUISE, 255)
  now = 0.0

  with patch.object(rl, 'cpu', None, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now), \
       patch.object(rl, 'update_texture'), \
       patch.object(rl, 'begin_shader_mode'), \
       patch.object(rl, 'end_shader_mode'), \
       patch.object(rl, 'set_shader_value'), \
       patch.object(rl, 'rl_draw_render_batch_active'), \
       patch.object(rl, 'rl_set_blend_factors'), \
       patch.object(rl, 'begin_blend_mode') as begin_blend, \
       patch.object(rl, 'end_blend_mode'), \
       patch.object(rl, 'draw_texture_pro') as draw_tex:
    # Establish base state at t = 0.0.
    edge.draw(rect, 16, stroke, base, False, curvature=0.01, longitudinal_active=True, halves=(None, None))

    # Activate left blindspot at t = 0.15 -> half_tiles drawn with faded left tint + rl.WHITE right; pulse suppressed.
    now = 0.15
    draw_tex.reset_mock()
    begin_blend.reset_mock()
    edge.draw(rect, 16, stroke, base, False, curvature=0.01, longitudinal_active=True, halves=(BLINDSPOT_RED, None))
    assert begin_blend.call_count == 0
    left_count = len(edge.half_tiles[0])
    right_count = len(edge.half_tiles[1])
    assert draw_tex.call_count == left_count + right_count
    left_tint = draw_tex.call_args_list[0].args[-1]
    right_tint = draw_tex.call_args_list[left_count].args[-1]
    assert (left_tint.r, left_tint.g, left_tint.b) == (201, 34, 49) and 0 < left_tint.a < 255
    assert _rgba(right_tint) == _rgba(rl.WHITE)

    # Clear blindspot and settle -> returns to single-pass self.tiles and pulse glow resumes.
    for _ in range(30):
      now += 1.0 / 24.0
      draw_tex.reset_mock()
      begin_blend.reset_mock()
      edge.draw(rect, 16, stroke, base, False, curvature=0.01, longitudinal_active=True, halves=(None, None))
    # Advance to t = 1.5 s (1.5 % (2/3) = 1/6 < 0.5, elapsed < 19/6) so curve pulse is non-zero.
    now = 1.5
    draw_tex.reset_mock()
    begin_blend.reset_mock()
    edge.draw(rect, 16, stroke, base, False, curvature=0.01, longitudinal_active=True, halves=(None, None))
    assert begin_blend.call_count == 1
    assert draw_tex.call_count == len(edge.tiles) + len(edge.glow_tiles)


def test_status_edge_solid_fallback_fades_settles_and_close_resets():
  edge = StatusEdge()
  edge.failed = True
  rect, stroke = onroad_border.compact_border({})
  base = rl.Color(22, 127, 64, 255)
  now = 0.0

  with patch.object(rl, 'cpu', None, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now), \
       patch.object(rl, 'is_window_ready', return_value=True), \
       patch.object(clip, 'begin_scissor_mode') as begin, \
       patch.object(clip, 'end_scissor_mode') as end, \
       patch.object(edge, 'draw_solid') as draw:
    # Frame 0: no blindspot -> single-pass draw_solid (no scissor).
    edge.draw(rect, 16, stroke, base, False, halves=(None, None))
    assert begin.call_count == 0 and end.call_count == 0
    assert _rgba(draw.call_args.args[-1]) == _rgba(base)

    # Frame 1: dual-side blindspot turns on -> scissored halves with blended colors.
    now = 0.15
    draw.reset_mock()
    begin.reset_mock()
    end.reset_mock()
    edge.draw(rect, 16, stroke, base, False, halves=(BLINDSPOT_RED, BLINDSPOT_RED))
    assert begin.call_count == 2 and end.call_count == 2
    left_col, right_col = [call.args[-1] for call in draw.call_args_list]
    assert 22 < left_col.r < 201 and left_col.a == 255
    assert _rgba(left_col) == _rgba(right_col)

    # Clear blindspot and advance until settled -> back to single-pass draw_solid.
    for _ in range(30):
      now += 1.0 / 24.0
      draw.reset_mock()
      begin.reset_mock()
      end.reset_mock()
      edge.draw(rect, 16, stroke, base, False, halves=(None, None))
    assert begin.call_count == 0 and end.call_count == 0
    assert _rgba(draw.call_args.args[-1]) == _rgba(base)

    # close() resets fade state even when window is not ready -> next draw snaps immediately.
    with patch.object(rl, 'is_window_ready', return_value=False):
      edge.close()
    now += 0.05
    draw.reset_mock()
    edge.draw(rect, 16, stroke, base, False, halves=(None, BLINDSPOT_RED))
    assert [_rgba(call.args[-1]) for call in draw.call_args_list] == [_rgba(base), _rgba(BLINDSPOT_RED)]


def test_status_edge_software_path_blends_cache_warning_and_close():
  edge = StatusEdge()
  edge._border_rotate = BorderAmbientRotate(period_s=0.0)
  rect, stroke = onroad_border.compact_border({})
  base = rl.Color(*CRUISE, 255)
  exp = rl.Color(*EXPERIMENTAL, 255)
  now = 0.0
  blits = []
  fake_cpu = SimpleNamespace(
    software=True,
    target_raylib=lambda: None,
    blit=lambda pixels, *args: blits.append(pixels.copy()),
  )

  with patch.object(rl, 'cpu', fake_cpu, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now):
    # Frame 0: establish base border.
    edge.draw(rect, 16, stroke, base, False, halves=(None, None))
    assert edge._software_tint == (None, None)
    base_blits = [b.copy() for b in blits]

    # Frame 1: start blindspot fade-in on left side.
    now = 0.10
    blits.clear()
    edge.draw(rect, 16, stroke, base, False, halves=(BLINDSPOT_RED, None))
    tint_key_1 = edge._software_tint
    assert tint_key_1[0] is not None and len(tint_key_1[0]) == 4 and 0 < tint_key_1[0][3] < 255
    assert tint_key_1[1] is None
    frame1_left_rgb = blits[0][:, :, :3].copy()
    right_tile_idx = len(edge._software_halves[0])
    frame1_right_rgb = blits[right_tile_idx][:, :, :3].copy()

    # Frame 2: advance fade -> alpha changes -> cache key changes and pixels move closer to red.
    now = 0.25
    blits.clear()
    edge.draw(rect, 16, stroke, base, False, halves=(BLINDSPOT_RED, None))
    tint_key_2 = edge._software_tint
    assert tint_key_2[0][3] > tint_key_1[0][3]
    frame2_left_rgb = blits[0][:, :, :3].copy()
    assert not np.array_equal(frame1_left_rgb, frame2_left_rgb)
    # Right half remains untinted base green.
    np.testing.assert_array_equal(blits[right_tile_idx][:, :, :3], frame1_right_rgb)
    mask = blits[0][:, :, 3] == 255
    target = np.array((201, 34, 49), dtype=np.float32)
    assert np.abs(frame2_left_rgb[mask].astype(np.float32) - target).mean() < np.abs(frame1_left_rgb[mask].astype(np.float32) - target).mean()

    # Warning interruption with halves=(None, None) and concurrent Sweep role change still updates fade cleanly.
    now = 0.35
    edge.draw(rect, 16, stroke, exp, True, halves=(None, None))
    tint_warn = edge._software_tint
    assert tint_warn[0] is not None and tint_warn[0][3] < tint_key_2[0][3]

    # Steady frame (same time & halves, no sweep change) reuses cached _software_draw_tiles without rebuilding.
    cached_list = edge._software_draw_tiles
    edge.draw(rect, 16, stroke, exp, True, halves=(None, None))
    assert edge._software_draw_tiles is cached_list

    # Fade back out on base CRUISE until settled -> tint key returns to (None, None) and base pixels restore.
    for _ in range(30):
      now += 1.0 / 24.0
      blits.clear()
      edge.draw(rect, 16, stroke, base, False, halves=(None, None))
    assert edge._software_tint == (None, None)
    assert len(edge._software_draw_tiles) == len(edge._software_tiles)
    # Settle sweep back to static CRUISE so pixels match base_blits.
    now += 4.0
    blits.clear()
    edge.draw(rect, 16, stroke, base, False, halves=(None, None))
    np.testing.assert_array_equal(blits[0], base_blits[0])

    # close() resets fade state so next draw snaps immediately to opaque red pixels.
    edge.close()
    now = 5.0
    blits.clear()
    edge.draw(rect, 16, stroke, base, False, halves=(BLINDSPOT_RED, None))
    assert edge._software_tint == ((201, 34, 49, 255), None)
    # Verify opaque red was actually painted on solid pixels of the left half.
    left_solid = edge._software_halves[0][0][1]
    np.testing.assert_array_equal(blits[0].reshape(-1, 4)[left_solid, :3][0], [201, 34, 49])
