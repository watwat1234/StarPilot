import math

import numpy as np
import pytest

from opendbc.car.hyundai.values import CAR as HYUNDAI_CAR
from openpilot.common.constants import CV
from openpilot.selfdrive.controls.lib.latcontrol_vehicle_tunes import (
  GENESIS_GV70_HIGHWAY_STABILIZER_SPEED_BP,
  GenesisG70HighwayCommandStabilizer,
  GenesisGV70HighwayCommandStabilizer,
  Ioniq6HighwayCommandStabilizer,
  get_genesis_highway_command_stabilizer,
)

HIGHWAY_SPEED = 72.0 * CV.MPH_TO_MS


def update_accel(stabilizer: Ioniq6HighwayCommandStabilizer, lateral_accel: float,
                 speed: float = HIGHWAY_SPEED, enabled: bool = True) -> float:
  return stabilizer.update(lateral_accel / speed ** 2, speed, enabled, 0.01) * speed ** 2


def center_wobble(i: int, offset: float = 0.0, amplitude: float = 0.12) -> float:
  return offset + amplitude * math.sin(2.0 * math.pi * 0.5 * i * 0.01)


def test_factory_selects_ioniq_6_and_keeps_genesis():
  assert isinstance(get_genesis_highway_command_stabilizer(HYUNDAI_CAR.HYUNDAI_IONIQ_6, True), Ioniq6HighwayCommandStabilizer)
  assert get_genesis_highway_command_stabilizer(HYUNDAI_CAR.HYUNDAI_IONIQ_6, False) is None
  assert get_genesis_highway_command_stabilizer(HYUNDAI_CAR.HYUNDAI_IONIQ_5, True) is None
  assert type(get_genesis_highway_command_stabilizer(HYUNDAI_CAR.GENESIS_G70_2020, True)) is GenesisG70HighwayCommandStabilizer
  assert type(get_genesis_highway_command_stabilizer(HYUNDAI_CAR.GENESIS_GV70_ELECTRIFIED_1ST_GEN, True)) is \
    GenesisGV70HighwayCommandStabilizer


def test_genesis_speed_bp_and_lane_centering_gate_unchanged():
  assert GENESIS_GV70_HIGHWAY_STABILIZER_SPEED_BP == pytest.approx([40.0 * CV.MPH_TO_MS, 50.0 * CV.MPH_TO_MS])
  for stabilizer in (GenesisG70HighwayCommandStabilizer(), GenesisGV70HighwayCommandStabilizer()):
    assert stabilizer.speed_bp == pytest.approx(GENESIS_GV70_HIGHWAY_STABILIZER_SPEED_BP)
    assert not stabilizer.allow_lane_centering
  assert Ioniq6HighwayCommandStabilizer.allow_lane_centering


def test_near_center_highway_wobble_is_damped_and_bounded():
  stabilizer = Ioniq6HighwayCommandStabilizer()
  raw, shaped = [], []
  for i in range(1200):
    accel = center_wobble(i)
    raw.append(accel)
    shaped.append(update_accel(stabilizer, accel))

  assert np.std(shaped[600:]) < 0.75 * np.std(raw[600:])
  assert np.max(np.abs(np.array(raw) - np.array(shaped))) <= 0.20 + 1e-6


@pytest.mark.parametrize('speed', [50.0 * CV.MPH_TO_MS, 60.0 * CV.MPH_TO_MS, 62.0 * CV.MPH_TO_MS])
def test_no_change_below_62_mph(speed):
  stabilizer = Ioniq6HighwayCommandStabilizer()
  for i in range(1200):
    accel = center_wobble(i)
    assert update_accel(stabilizer, accel, speed) == pytest.approx(accel)


def test_partial_effect_inside_speed_ramp():
  full, ramp = Ioniq6HighwayCommandStabilizer(), Ioniq6HighwayCommandStabilizer()
  full_delta, ramp_delta = [], []
  for i in range(1200):
    accel = center_wobble(i)
    full_delta.append(abs(update_accel(full, accel) - accel))
    ramp_delta.append(abs(update_accel(ramp, accel, 65.0 * CV.MPH_TO_MS) - accel))

  assert 0.0 < max(ramp_delta) < max(full_delta)


@pytest.mark.parametrize('offset', [0.65, -0.65, 1.2])
def test_no_change_in_curves(offset):
  stabilizer = Ioniq6HighwayCommandStabilizer()
  for i in range(1200):
    accel = center_wobble(i, offset, 0.1)
    assert update_accel(stabilizer, accel) == pytest.approx(accel)


def test_sustained_curve_is_unchanged():
  stabilizer = Ioniq6HighwayCommandStabilizer()
  curve = np.concatenate((np.linspace(0.0, 0.8, 150), np.full(300, 0.8), np.linspace(0.8, 0.0, 150)))
  for accel in curve:
    assert update_accel(stabilizer, float(accel)) == pytest.approx(accel)


def test_disabled_passes_through_and_resets():
  stabilizer = Ioniq6HighwayCommandStabilizer()
  for i in range(800):
    update_accel(stabilizer, center_wobble(i))
  assert stabilizer.blend > 0.5

  for i in range(800, 900):
    accel = center_wobble(i)
    assert update_accel(stabilizer, accel, enabled=False) == pytest.approx(accel)
  assert stabilizer.baseline is None
  assert stabilizer.blend == 0.0
  assert not stabilizer.reversals

  # Re-enabled: no correction until fresh reversals build up again.
  for i in range(900, 1000):
    accel = center_wobble(i)
    assert update_accel(stabilizer, accel) == pytest.approx(accel, abs=1e-3)
