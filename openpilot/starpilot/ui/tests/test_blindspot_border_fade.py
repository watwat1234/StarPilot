import math
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from openpilot.starpilot.ui import clip, onroad_border
from openpilot.starpilot.ui.blindspot_border_fade import (
  BLINDSPOT_RED,
  BlindSpotBorderFade,
  blend_tint,
)
from openpilot.starpilot.ui.raylib import rl
from openpilot.starpilot.ui.status_edge import FRAGMENT_BODY, StatusEdge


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

  # Strictly monotonic fade-in and fade-out, settling cleanly to 255 and 0.
  assert in_24[0] < in_24[3] < 255 and in_24[-1] == 255
  assert in_60[0] < in_60[8] < 255 and in_60[-1] == 255
  assert out_24[0] > out_24[3] > 0 and out_24[-1] == 0
  assert out_60[0] > out_60[8] > 0 and out_60[-1] == 0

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


def test_time_jumps_and_non_finite_timestamps_snap_cleanly():
  fade = BlindSpotBorderFade()
  fade.update((None, None), 10.0)
  # dt == 0 keeps current alpha without error.
  assert fade.update((BLINDSPOT_RED, None), 10.0) == (None, None)
  # Normal step starts fading in.
  mid, _ = fade.update((BLINDSPOT_RED, None), 10.15)
  assert mid is not None and 0 < mid.a < 255
  # Negative dt snaps to target.
  assert fade.update((None, None), 9.0) == (None, None)
  # Large dt (> 1.0 s) snaps to target.
  assert _rgba(fade.update((BLINDSPOT_RED, None), 15.0)[0]) == (201, 34, 49, 255)
  # NaN / inf snaps to target and resets _last_time so next finite frame also snaps.
  assert fade.update((None, None), math.nan) == (None, None)
  assert _rgba(fade.update((BLINDSPOT_RED, None), 20.0)[0]) == (201, 34, 49, 255)
  assert fade.update((None, None), math.inf) == (None, None)


def test_same_side_turn_signal_yellow_crisp_and_red_fades_out_over_yellow():
  yellow = onroad_border.SIGNAL_YELLOW
  fade = BlindSpotBorderFade()
  fade.update((None, None), 0.0)

  # Yellow alone is crisp (no fade-in, no fade-out).
  left, right = fade.update((yellow, None), 0.04)
  assert _rgba(left) == _rgba(yellow) and right is None
  assert fade.update((None, None), 0.08) == (None, None)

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
  # After 0.10 s with tau = 0.15 s: left ~= e^(-0.1/0.15) ~= 0.513, right ~= 1 - 0.513 ~= 0.487.
  assert left.a > right.a


def test_fragment_shader_blends_tint_alpha_and_preserves_coverage():
  assert "mix(base, fragColor.rgb, fragColor.a)" in FRAGMENT_BODY
  assert "finalColor=vec4(rgb*bezelEdge,coverage);" in FRAGMENT_BODY


def test_blend_tint_helper():
  base = rl.Color(22, 127, 64, 255)
  assert _rgba(blend_tint(base, None)) == _rgba(base)
  assert _rgba(blend_tint(base, BLINDSPOT_RED)) == _rgba(BLINDSPOT_RED)
  half_red = rl.Color(201, 34, 49, 128)
  blended = blend_tint(base, half_red)
  assert blended.a == 255
  assert 22 < blended.r < 201 and 34 < blended.g < 127 and 49 < blended.b < 64


def test_status_edge_solid_fallback_fades_and_settles_to_single_pass():
  edge = StatusEdge()
  edge.failed = True
  rect, stroke = onroad_border.compact_border({})
  base = rl.Color(22, 127, 64, 255)
  now = 0.0

  with patch.object(rl, 'cpu', None, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now), \
       patch.object(rl, 'is_window_ready', return_value=True), \
       patch.object(clip, 'begin_scissor_mode') as begin, \
       patch.object(clip, 'end_scissor_mode'), \
       patch.object(edge, 'draw_solid') as draw:
    # Frame 0: no blindspot -> single-pass draw_solid (no scissor).
    edge.draw(rect, 16, stroke, base, False, halves=(None, None))
    assert begin.call_count == 0
    assert _rgba(draw.call_args.args[-1]) == _rgba(base)

    # Frame 1: blindspot turns on -> scissored halves with blended left color.
    now = 0.15
    draw.reset_mock()
    begin.reset_mock()
    edge.draw(rect, 16, stroke, base, False, halves=(BLINDSPOT_RED, None))
    assert begin.call_count == 2
    left_col, right_col = [call.args[-1] for call in draw.call_args_list]
    assert 22 < left_col.r < 201 and left_col.a == 255
    assert _rgba(right_col) == _rgba(base)

    # Clear blindspot and advance until settled -> back to single-pass draw_solid.
    for _ in range(30):
      now += 1.0 / 24.0
      draw.reset_mock()
      begin.reset_mock()
      edge.draw(rect, 16, stroke, base, False, halves=(None, None))
    assert begin.call_count == 0
    assert _rgba(draw.call_args.args[-1]) == _rgba(base)


def test_status_edge_software_path_blends_alpha_and_invalidates_cache():
  edge = StatusEdge()
  rect, stroke = onroad_border.compact_border({})
  base = rl.Color(22, 127, 64, 255)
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

    # Frame 1: start blindspot fade-in on left side.
    now = 0.10
    blits.clear()
    edge.draw(rect, 16, stroke, base, False, halves=(BLINDSPOT_RED, None))
    tint_key_1 = edge._software_tint
    assert tint_key_1[0] is not None and len(tint_key_1[0]) == 4 and 0 < tint_key_1[0][3] < 255
    assert tint_key_1[1] is None
    frame1_left_rgb = blits[0][:, :, :3].copy()

    # Frame 2: advance fade -> alpha changes -> cache key changes and pixels become redder.
    now = 0.25
    blits.clear()
    edge.draw(rect, 16, stroke, base, False, halves=(BLINDSPOT_RED, None))
    tint_key_2 = edge._software_tint
    assert tint_key_2[0][3] > tint_key_1[0][3]
    frame2_left_rgb = blits[0][:, :, :3].copy()
    assert not np.array_equal(frame1_left_rgb, frame2_left_rgb)
    # Non-transparent border pixels moved closer to BLINDSPOT_RED (201, 34, 49) as fade progressed.
    mask = blits[0][:, :, 3] == 255
    target = np.array((201, 34, 49), dtype=np.float32)
    dist1 = np.abs(frame1_left_rgb[mask].astype(np.float32) - target).mean()
    dist2 = np.abs(frame2_left_rgb[mask].astype(np.float32) - target).mean()
    assert dist2 < dist1

    # Fade back out until settled -> tint key returns to (None, None) and single-pass tiles are used.
    for _ in range(30):
      now += 1.0 / 24.0
      edge.draw(rect, 16, stroke, base, False, halves=(None, None))
    assert edge._software_tint == (None, None)
    assert len(edge._software_draw_tiles) == len(edge._software_tiles)

    # close() resets fade state so next draw snaps immediately.
    edge.close()
    now = 5.0
    edge.draw(rect, 16, stroke, base, False, halves=(BLINDSPOT_RED, None))
    assert edge._software_tint == ((201, 34, 49, 255), None)
