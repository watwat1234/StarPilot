import math
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from openpilot.starpilot.ui.blindspot_border_fade import BLINDSPOT_RED
from openpilot.starpilot.ui.border_ambient_rotate import BorderAmbientRotate, DEFAULT_PERIOD_S, software_shift
from openpilot.starpilot.ui.status_edge import CRUISE, EXPERIMENTAL, FRAGMENT_BODY, OFF, OVERRIDE, SAMPLES, StatusEdge, rl


def test_first_frame_anchors_without_jump_and_advances_clockwise():
  rot = BorderAmbientRotate(period_s=20.0)
  assert rot.update(True, 100.0) == 0.0
  assert rot.update(True, 100.5) == pytest.approx(0.025)
  assert rot.update(True, 101.0) == pytest.approx(0.05)


def test_wall_clock_parity_between_24fps_and_60fps():
  rot_24 = BorderAmbientRotate(period_s=20.0)
  rot_60 = BorderAmbientRotate(period_s=20.0)
  assert rot_24.update(True, 0.0) == 0.0
  assert rot_60.update(True, 0.0) == 0.0
  for i in range(1, 5 * 24 + 1):
    rot_24.update(True, i / 24.0)
  for i in range(1, 5 * 60 + 1):
    rot_60.update(True, i / 60.0)
  assert rot_24.phase_offset == pytest.approx(0.25, abs=1e-6)
  assert rot_60.phase_offset == pytest.approx(0.25, abs=1e-6)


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
  # Inactive for several frames (e.g., Sweep, warning, OFF, OVERRIDE)
  assert rot.update(False, 1.5) == pytest.approx(0.05)
  assert rot.update(False, 2.0) == pytest.approx(0.05)
  assert rot.update(False, 2.5) == pytest.approx(0.05)
  # Resume active: advances only by the new frame's dt (0.5s -> +0.025)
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
  assert software_shift(0.5, 0) == 0


def test_gpu_shader_uploads_phase_offset_and_skips_when_frozen():
  assert 'uniform float phaseOffset;' in FRAGMENT_BODY
  assert 'fract(phase-phaseOffset+0.5/1024.0)' in FRAGMENT_BODY

  edge = StatusEdge()
  edge.shader = object()
  edge.texture = SimpleNamespace(id=1)
  edge.location = 1
  edge.pulse_location = 2
  edge.pulse_value = np.zeros(1, dtype=np.float32)
  edge.phase_location = 3
  edge.phase_value = np.zeros(1, dtype=np.float32)

  now = 0.0
  rect = rl.Rectangle(10, 10, 460, 220)
  cruise = rl.Color(*CRUISE, 255)
  experimental = rl.Color(*EXPERIMENTAL, 255)
  off = rl.Color(*OFF, 255)
  override = rl.Color(*OVERRIDE, 255)
  uploaded_phases: list[float] = []

  def record_uniform(_shader, location, value, _dtype):
    if location == 3:
      uploaded_phases.append(float(value[0]))

  with patch.object(rl, 'cpu', None, create=True), \
       patch.object(rl, 'get_time', side_effect=lambda: now), \
       patch.object(rl, 'update_texture'), \
       patch.object(rl, 'begin_shader_mode'), \
       patch.object(rl, 'end_shader_mode'), \
       patch.object(rl, 'set_shader_value', side_effect=record_uniform), \
       patch.object(rl, 'draw_texture_pro'):
    # First frame anchors at 0.0 and uploads initial 0.0
    edge.draw(rect, 16, 6, cruise, False)
    assert uploaded_phases == [0.0]

    # Static Cruise advances phaseOffset and uploads
    now = 0.5
    edge.draw(rect, 16, 6, cruise, False)
    assert len(uploaded_phases) == 2
    assert uploaded_phases[-1] == pytest.approx(0.025)

    # Mode change triggers Sweep -> phaseOffset freezes and does not re-upload
    now = 1.0
    edge.draw(rect, 16, 6, experimental, False)
    assert edge.sweep.started is not None
    assert len(uploaded_phases) == 2

    now = 1.5
    edge.draw(rect, 16, 6, experimental, False)
    assert edge.sweep.started is not None
    assert len(uploaded_phases) == 2

    # Warning, OFF, and OVERRIDE also keep phaseOffset frozen without uploading
    now = 2.0
    edge.draw(rect, 16, 6, experimental, True)
    now = 2.5
    edge.draw(rect, 16, 6, off, False)
    now = 3.0
    edge.draw(rect, 16, 6, override, False)
    assert len(uploaded_phases) == 2

    # Return to static Cruise (after settling sweep) resumes rotation cleanly
    edge.sweep.started = None
    edge.sweep.role = CRUISE
    edge.solid_role = None
    now = 3.5
    edge.draw(rect, 16, 6, cruise, False)
    assert len(uploaded_phases) == 3
    assert uploaded_phases[-1] == pytest.approx(0.05)


def test_software_path_rotates_pixels_clockwise_and_layers_with_blindspot_fade():
  edge = StatusEdge()
  now = 0.0
  rect = rl.Rectangle(10, 10, 460, 220)
  cruise = rl.Color(*CRUISE, 255)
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
    first_tiles = [p.copy() for p in blitted]
    blitted.clear()

    # Tiny dt that does not change integer shift -> cache hit (same tile buffers)
    cached_ref = edge._software_draw_tiles
    now = 0.001
    edge.draw(rect, 16, 6, cruise, False)
    assert edge._software_draw_tiles is cached_ref
    blitted.clear()

    # Advance 5.0 s in 1.0 s steps (quarter lap = 256 samples clockwise)
    for step in range(1, 6):
      now = float(step)
      edge.draw(rect, 16, 6, cruise, False)
    quarter_tiles = [p.copy() for p in blitted[-len(first_tiles):]]
    assert any(not np.array_equal(a, b) for a, b in zip(first_tiles, quarter_tiles, strict=True))

    # Verify exact clockwise roll on solid pixels of first tile
    dest, solid_idx, _partial_idx, solid_phase, _partial_phase, _cov, pixels = edge._software_tiles[0]
    expected_rgb = np.roll(edge.sweep.pixels, 256, axis=0)[solid_phase, :3]
    np.testing.assert_array_equal(pixels.reshape(-1, 4)[solid_idx, :3], expected_rgb)

    # Layer blindspot fade-in over rotated border without crashing and with blended pixels
    blitted.clear()
    now = 5.1
    edge.draw(rect, 16, 6, cruise, False, halves=(BLINDSPOT_RED, None))
    assert len(blitted) == len(edge._software_halves[0]) + len(edge._software_halves[1])


def test_close_resets_rotation_state_and_uploaded_phase():
  edge = StatusEdge()
  edge._border_rotate.update(True, 0.0)
  assert edge._border_rotate.update(True, 1.0) == pytest.approx(0.05)
  edge._uploaded_phase = 0.05

  with patch.object(rl, 'is_window_ready', return_value=False):
    edge.close()

  assert edge._border_rotate.phase_offset == 0.0
  assert edge._uploaded_phase is None
