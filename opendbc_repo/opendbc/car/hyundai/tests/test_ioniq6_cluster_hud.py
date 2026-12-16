"""Ioniq 6 cluster HUD under openpilot long, ported from 6.x (wat-ioniq a00487c08a).

The module tests below are the 6.x tests (SCC NEW_SIGNAL_3 is 7.0's SCC_ObjSta); the 0x1BA body, the builder hooks
and the controller wiring tests are new for 7.0.
"""
from types import SimpleNamespace

import numpy as np
import pytest

from opendbc.can import CANPacker
from opendbc.car import Bus, CanData, gen_empty_fingerprint, structs
from opendbc.car.structs import CarParams
from opendbc.car.hyundai.canfd_lead import select_lead
from opendbc.car.hyundai.carcontroller import CarController
from opendbc.car.hyundai.hyundaicanfd import CanBus, create_acc_control, create_adrv_messages, \
                                            create_ioniq6_blindspot_status, hkg_can_fd_checksum
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.ioniq6_bsm import BlindspotStatus, rear_body, stock_rear_body
from opendbc.car.hyundai.ioniq6_cluster_hud import RANGE_UNKNOWN_LEAD, AdjacentCarTracker, HudInputs, \
                                                   LeadDisplayFilter, adjacent_distance, adrv_0x1ea_values, \
                                                   corrected_rel_speed, lead_display_allowed, no_lane_sides, \
                                                   patch_adrv_0x1ea, scc_status_values, select_adjacent_track
from opendbc.car.hyundai.tests.test_ioniq6_bsm import long_params
from opendbc.car.hyundai.values import CAR, DBC, HyundaiFlags


@pytest.fixture
def ioniq_6():
  CP = CarParams.new_message()
  CP.carFingerprint = CAR.HYUNDAI_IONIQ_6
  CP.flags = int(HyundaiFlags.CANFD | HyundaiFlags.CANFD_LKA_STEER_MSG | HyundaiFlags.EV)
  packer = CANPacker(DBC[CP.carFingerprint][Bus.pt])
  return packer, CanBus(CP)


class TestSccStatusValues:
  def test_engaged_with_lead(self):
    values = scc_status_values(True, True, 22.0)
    assert values == {"DISTANCE_SETTING": 6, "NEW_SIGNAL_15": 22.0, "OBJ_STATUS": 6, "SCC_ObjSta": 2}

  # Most common stock OBJ_STATUS per speed band, engaged with a lead (1 at 14-16 m/s, where stock mostly sends 0).
  @pytest.mark.parametrize("v_ego, obj_status", [(0.0, 2), (11.9, 2), (12.0, 1), (15.9, 1), (16.0, 7), (19.9, 7),
                                                 (20.0, 6), (24.9, 6), (25.0, 5), (40.0, 5)])
  def test_engaged_lead_status_follows_stock_speed_bands(self, v_ego, obj_status):
    assert scc_status_values(True, True, v_ego)["OBJ_STATUS"] == obj_status

  @pytest.mark.parametrize("v_ego, obj_status", [(5.0, 2), (22.0, 6)])
  def test_gas_override_with_lead(self, v_ego, obj_status):
    values = scc_status_values(True, True, v_ego, gas_override=True)
    assert values["OBJ_STATUS"] == obj_status  # same speed bands as engaged
    assert values["SCC_ObjSta"] == 1

  def test_engaged_without_lead_sends_stock_no_lead_values(self):
    values = scc_status_values(True, False, 25.0)
    assert values["OBJ_STATUS"] == 0
    assert values["SCC_ObjSta"] == 0
    assert values["ACC_ObjDist"] == 204.6
    assert values["ACC_ObjRelSpd"] == 34.6
    assert values["ObjValid"] == 1

  def test_disengaged_with_lead_sends_stock_cruise_off_values(self):
    values = scc_status_values(False, True, 25.0)
    assert values == {"DISTANCE_SETTING": 0, "NEW_SIGNAL_15": 204.6, "OBJ_STATUS": 2, "SCC_ObjSta": 1}

  def test_disengaged_without_lead(self):
    values = scc_status_values(False, False, 25.0)
    assert values["DISTANCE_SETTING"] == 0
    assert values["NEW_SIGNAL_15"] == 204.6
    assert values["OBJ_STATUS"] == 0
    assert values["SCC_ObjSta"] == 0
    assert values["ObjValid"] == 1

  @pytest.mark.parametrize("v_ego, headway", [(-1.0, 0.0), (0.0, 0.0), (300.0, 204.6)])
  def test_headway_is_clipped(self, v_ego, headway):
    assert scc_status_values(True, True, v_ego)["NEW_SIGNAL_15"] == headway


class TestSccGap:
  @pytest.mark.parametrize("bars", [1, 2, 3])
  def test_engaged_sends_personality_bars(self, bars):
    assert scc_status_values(True, True, 20.0, distance_bars=bars)["DISTANCE_SETTING"] == bars

  @pytest.mark.parametrize("follow_distance, t_follow, headway", [
    (41.0, 1.45, 41.0),  # openpilot's target gap
    (3.0, 1.45, 6.0),  # lead pulling away fast: not under the stop distance
    (-12.0, 1.45, 6.0),
    (0.0, 1.45, 35.0),  # no tracked lead: vEgo x tFollow + 6 m
    (None, 1.45, 35.0),
    (0.0, 0.0, 20.0),  # disengaged: stock 1.0 s
    (None, None, 20.0),
  ])
  def test_engaged_gap(self, follow_distance, t_follow, headway):
    values = scc_status_values(True, True, 20.0, t_follow=t_follow, follow_distance=follow_distance)
    assert values["NEW_SIGNAL_15"] == pytest.approx(headway)

  @pytest.mark.parametrize("follow_distance, t_follow", [(300.0, 1.6), (0.0, 1.6)])
  def test_headway_is_clipped(self, follow_distance, t_follow):
    values = scc_status_values(True, True, 150.0, t_follow=t_follow, follow_distance=follow_distance)
    assert values["NEW_SIGNAL_15"] == 204.6

  @pytest.mark.parametrize("lead_visible", [True, False])
  def test_disengaged_unchanged(self, lead_visible):
    assert scc_status_values(False, lead_visible, 20.0, distance_bars=3, t_follow=1.5, follow_distance=40.0) == \
           scc_status_values(False, lead_visible, 20.0)

  def test_only_gap_fields_change(self):
    gap = scc_status_values(True, True, 20.0, distance_bars=2, t_follow=1.4)
    stock = scc_status_values(True, True, 20.0)
    assert {k: v for k, v in gap.items() if k not in ("DISTANCE_SETTING", "NEW_SIGNAL_15")} == \
           {k: v for k, v in stock.items() if k not in ("DISTANCE_SETTING", "NEW_SIGNAL_15")}


DRIVE_GEAR, OTHER_GEAR = True, False


class TestLeadDisplayAllowed:
  @pytest.mark.parametrize("v_ego, camera_prob", [(0.0, 1.0), (2.0, 0.9), (10.0, 0.0)])
  def test_never_outside_drive(self, v_ego, camera_prob):
    assert not lead_display_allowed(OTHER_GEAR, v_ego, camera_prob)

  @pytest.mark.parametrize("v_ego, camera_prob, allowed", [
    (2.0, 0.3, False),
    (2.0, 0.9, True),
    (10.0, 0.0, True),
    (2.99, 0.5, False),  # boundaries: under 3 m/s, more than 0.5 needed
    (2.99, 0.51, True),
    (3.0, 0.0, True),
  ])
  def test_slow_leads_need_the_camera(self, v_ego, camera_prob, allowed):
    assert lead_display_allowed(DRIVE_GEAR, v_ego, camera_prob) == allowed


def _run_filter(lead_filter, pattern):
  # pattern: (lead_visible, frames) runs at 50 Hz; returns the outputs, one per frame
  out = []
  for lead_visible, frames in pattern:
    for i in range(frames):
      out.append(lead_filter.update(lead_visible, 40.0 + i, -1.0) if lead_visible else
                 lead_filter.update(False, 0.0, 0.0))
  return out


class TestLeadDisplayFilter:
  def test_short_blip_never_shows(self):
    out = _run_filter(LeadDisplayFilter(), [(True, 15), (False, 10)])  # 0.3 s
    assert not any(visible for visible, _, _ in out)

  def test_shows_after_0_4_s(self):
    out = _run_filter(LeadDisplayFilter(), [(True, 25)])
    assert [visible for visible, _, _ in out] == [False] * 19 + [True] * 6
    assert out[19] == (True, 59.0, -1.0)
    assert out[-1] == (True, 64.0, -1.0)

  def test_hidden_frames_pass_the_inputs_through(self):
    assert LeadDisplayFilter().update(True, 30.0, 2.0) == (False, 30.0, 2.0)

  def test_0_9_s_gap_is_bridged_with_the_last_lead(self):
    out = _run_filter(LeadDisplayFilter(), [(True, 30), (False, 45), (True, 1)])
    assert all(visible for visible, _, _ in out[19:])
    assert set(out[30:75]) == {(True, 69.0, -1.0)}
    assert out[75] == (True, 40.0, -1.0)

  def test_1_1_s_gap_hides(self):
    out = _run_filter(LeadDisplayFilter(), [(True, 30), (False, 55)])
    assert [visible for visible, _, _ in out[30:]] == [True] * 49 + [False] * 6

  def test_shows_again_only_after_0_4_s(self):
    out = _run_filter(LeadDisplayFilter(), [(True, 30), (False, 50), (True, 25)])
    assert [visible for visible, _, _ in out[80:]] == [False] * 19 + [True] * 6

  def test_short_dropouts_do_not_keep_a_lead_hidden(self):
    out = _run_filter(LeadDisplayFilter(), [(True, 19), (False, 1)] * 3)
    assert out[-1][0]
    assert [visible for visible, _, _ in out].index(True) < 30

  def test_alternating_flicker_never_shows(self):
    out = _run_filter(LeadDisplayFilter(), [(True, 5), (False, 5)] * 20)
    assert not any(visible for visible, _, _ in out)

  def test_rare_blips_do_not_keep_a_lead_shown(self):
    out = _run_filter(LeadDisplayFilter(), [(True, 30)] + [(False, 44), (True, 1)] * 3)
    assert not out[-1][0]
    assert out[-1] == (False, 40.0, -1.0)  # the blip's own values pass through once hidden

  def test_fallback_frames_do_not_replace_the_held_range(self):
    # f6 seg 15: radar lead at ~91 m drops, the HUD flag stays on 1-2 frames (fallback 20 m), then nothing.
    lead_filter = LeadDisplayFilter()
    _run_filter(lead_filter, [(True, 30)])
    out = [lead_filter.update(True, 20.0, 0.0, range_known=False) for _ in range(2)]
    out += [lead_filter.update(False, 0.0, 0.0) for _ in range(49)]
    assert set(out) == {(True, 69.0, -1.0)}
    assert not lead_filter.update(False, 0.0, 0.0)[0]

  def test_a_lead_with_no_range_ever_still_shows_at_the_fallback(self):
    lead_filter = LeadDisplayFilter()
    out = [lead_filter.update(True, 20.0, 0.0, range_known=False) for _ in range(25)]
    assert out[-1] == (True, 20.0, 0.0)

  def test_a_measured_range_replaces_a_held_fallback(self):
    lead_filter = LeadDisplayFilter()
    for _ in range(25):
      lead_filter.update(True, 20.0, 0.0, range_known=False)
    assert lead_filter.update(True, 55.0, -2.0) == (True, 55.0, -2.0)
    assert lead_filter.update(True, 20.0, 0.0, range_known=False) == (True, 55.0, -2.0)

  def test_showing_on_a_fallback_frame_uses_the_range_measured_while_hidden(self):
    # f8 seg 22: a weak lead reaches the show count on the frame after the radar lead blinked off.
    lead_filter = LeadDisplayFilter()
    out = [lead_filter.update(True, 115.0 - i * 0.1, -4.5) for i in range(19)]
    out.append(lead_filter.update(True, 20.0, 0.0, range_known=False))
    assert not any(visible for visible, _, _ in out[:19])
    assert out[19] == (True, pytest.approx(113.2), -4.5)

  def test_a_range_measured_before_the_count_decays_to_zero_is_forgotten(self):
    lead_filter = LeadDisplayFilter()
    for _ in range(10):
      lead_filter.update(True, 60.0, -1.0)
    for _ in range(10):
      lead_filter.update(False, 0.0, 0.0)
    out = [lead_filter.update(True, 20.0, 0.0, range_known=False) for _ in range(20)]
    assert out[-1] == (True, 20.0, 0.0)

  def test_fallback_range_is_dropped_once_the_lead_rehides(self):
    lead_filter = LeadDisplayFilter()
    _run_filter(lead_filter, [(True, 30), (False, 50)])
    out = [lead_filter.update(True, 20.0, 0.0, range_known=False) for _ in range(20)]
    assert out[-1] == (True, 20.0, 0.0)  # a new lead, nothing measured held over from the old one

  def test_reset(self):
    lead_filter = LeadDisplayFilter()
    _run_filter(lead_filter, [(True, 30)])
    lead_filter.reset()
    assert lead_filter.update(False, 0.0, 0.0) == (False, 0.0, 0.0)


def test_adrv_0x1ea_values():
  assert adrv_0x1ea_values(True) == {"SET_ME_1C": 0x08, "NEW_SIGNAL_1": 1}
  assert adrv_0x1ea_values(False) == {"SET_ME_1C": 0x08, "NEW_SIGNAL_1": 0}


# Adjacent cars. Stock ADRV_0x1ea frames (route 000000d1--48888e416c) with their decoded distances.
STOCK_0X1EA = {
  "empty": ("ffc049080100000000000000000000ff000000000000000000000000000f0f00", {}),
  "left_ahead": ("5089170801c026001e010000000000ff000000000000000000000000000f0f00", {"left_ahead": 15.5}),
  "left_behind": ("38c28f080100000000000000000000ff00a0011e0100000000000000000f0f00", {"left_behind": 5.2}),
  "right_behind": ("8b256f080100000000000000000000ff00000000b8e1010100000000000f0f00", {"right_behind": 5.5}),
  "all": ("5ed8830801402b001ee9051e010000ff0000021e31e4010100000000000f0f00",
          {"left_ahead": 17.3, "right_ahead": 18.9, "left_behind": 6.4, "right_behind": 13.4}),
}


def _packed_0x1ea(packer, can_bus):
  return next(msg for msg in create_adrv_messages(packer, can_bus, 0) if msg[0] == 0x1EA)


class TestPatchAdrv0x1ea:
  @pytest.mark.parametrize("case", STOCK_0X1EA)
  def test_matches_stock(self, ioniq_6, case):
    stock_hex, cars = STOCK_0X1EA[case]
    stock = bytes.fromhex(stock_hex)
    assert hkg_can_fd_checksum(0x1EA, None, bytearray(stock)) == int.from_bytes(stock[:2], "little")
    address, dat, bus = patch_adrv_0x1ea(_packed_0x1ea(*ioniq_6), True, cars)
    assert (address, bus) == (0x1EA, ioniq_6[1].ECAN)
    assert dat[3:] == stock[3:]  # byte 2 is the counter
    assert hkg_can_fd_checksum(address, None, bytearray(dat)) == int.from_bytes(dat[:2], "little")

  def test_inactive_writes_no_cars(self, ioniq_6):
    packed = _packed_0x1ea(*ioniq_6)
    dat = patch_adrv_0x1ea(packed, False, STOCK_0X1EA["all"][1])[1]
    expected = bytearray(packed[1])
    expected[3] = 0x08
    assert dat[2:] == bytes(expected[2:])
    assert hkg_can_fd_checksum(0x1EA, None, bytearray(dat)) == int.from_bytes(dat[:2], "little")

  def test_active_bit_is_cleared_when_inactive(self, ioniq_6):
    packer, can_bus = ioniq_6
    packed = next(msg for msg in create_adrv_messages(packer, can_bus, 0, adrv_0x1ea_extra=adrv_0x1ea_values(True))
                  if msg[0] == 0x1EA)
    assert packed[1][4] & 1
    assert patch_adrv_0x1ea(packed, False, {})[1][4] & 1 == 0

  def test_distance_saturates_at_the_field_width(self, ioniq_6):
    dat = patch_adrv_0x1ea(_packed_0x1ea(*ioniq_6), True, {"right_behind": 30.0})[1]
    assert (int.from_bytes(dat, "little") >> 163) & 0xFF == 0xFF
    assert dat[21] & 0xE0 == 0xE0 and dat[22] == 1 and dat[23] == 1


def _pt(track_id, d_rel, y_rel, v_rel):
  return SimpleNamespace(trackId=track_id, dRel=d_rel, yRel=y_rel, vRel=v_rel)


V_EGO = 25.0


def _run_tracker(tracker, frames, active=True, left_bit=False, right_bit=False, no_lane=None):
  # frames: one list of radar points per 20 Hz frame (a new list each frame, as card.py stores)
  # no_lane: passed to the tracker when given, else the default (no gate)
  kwargs = {} if no_lane is None else {"no_lane": no_lane}
  return [tracker.update(active, list(points), V_EGO, left_bit, right_bit, **kwargs) for points in frames]


class TestAdjacentSelection:
  def test_distance_conversion(self):
    assert adjacent_distance(3.0) == pytest.approx(1.25)
    assert adjacent_distance(8.0) == pytest.approx(7.125)
    assert adjacent_distance(20.0) == 20.0
    assert adjacent_distance(0.5) == 0.0

  @pytest.mark.parametrize("y_rel, side, found", [
    (3.0, 1, True), (-3.0, -1, True), (3.0, -1, False), (-3.0, 1, False),
    (1.0, 1, False), (5.0, 1, False), (-1.5, -1, False), (-4.5, -1, False),
  ])
  def test_lane_window(self, y_rel, side, found):
    assert (select_adjacent_track([_pt(1, 20.0, y_rel, 0.0)], V_EGO, side) is not None) == found

  def test_parked_cars_are_ignored(self):
    assert select_adjacent_track([_pt(1, 20.0, 3.0, -V_EGO + 1.0)], V_EGO, 1) is None
    assert select_adjacent_track([_pt(1, 20.0, 3.0, -V_EGO + 3.0)], V_EGO, 1) is not None

  def test_range(self):
    assert select_adjacent_track([_pt(1, 85.0, 3.0, 0.0)], V_EGO, 1) is None
    assert select_adjacent_track([_pt(1, -1.0, 3.0, 0.0)], V_EGO, 1) is None

  def test_nearest_wins_and_exclude(self):
    points = [_pt(1, 30.0, 3.0, 0.0), _pt(2, 12.0, 3.2, -1.0), _pt(3, 5.0, 0.0, 0.0)]
    assert select_adjacent_track(points, V_EGO, 1)[:3] == (12.0, -1.0, 2)
    assert select_adjacent_track(points, V_EGO, 1, exclude_id=2)[:3] == (30.0, 0.0, 1)
    assert select_adjacent_track(points, V_EGO, 1, excluded_ids={2})[:3] == (30.0, 0.0, 1)


def _approach(track_id, start, rel_speed, frames, y_rel=3.0):
  # a car in the left lane whose radar distance changes by rel_speed; the radar keeps it at 2.5 m once alongside
  return [[_pt(track_id, max(start + rel_speed * 0.05 * i, 2.5), y_rel, rel_speed)] for i in range(frames)]


class TestAdjacentCarTracker:
  def test_blip_never_shows(self):
    out = _run_tracker(AdjacentCarTracker(), [[_pt(1, 20.0, 3.0, 0.0)]] * 7 + [[]] * 10)
    assert not any(out)

  def test_shows_after_0_4_s_on_its_side(self):
    out = _run_tracker(AdjacentCarTracker(), [[_pt(1, 20.0, -3.0, 0.0)]] * 10)
    assert out[:7] == [{}] * 7
    assert out[7:] == [{"right_ahead": 20.0}] * 3

  def test_0_9_s_gap_is_bridged_and_1_s_hides(self):
    out = _run_tracker(AdjacentCarTracker(), [[_pt(1, 20.0, 3.0, 0.0)]] * 10 + [[]] * 20)
    assert out[10:29] == [{"left_ahead": 20.0}] * 19
    assert out[29] == {}

  def test_stale_points_count_as_none(self):
    tracker = AdjacentCarTracker()
    points = [_pt(1, 20.0, 3.0, 0.0)]
    out = [tracker.update(True, points, V_EGO, False, False) for _ in range(40)]
    assert out[9] == {"left_ahead": 20.0}
    assert out[-1] == {}  # the same list for 0.5 s, then 1 s of hold

  def test_blindspot_bit_never_creates_a_car(self):
    out = _run_tracker(AdjacentCarTracker(), [[]] * 100, left_bit=True, right_bit=True)
    assert not any(out)

  def test_pass_ahead_coast_behind_then_dropped_when_the_bit_clears(self):
    tracker = AdjacentCarTracker()
    # passing at 5 m/s from 15 m ahead; the radar hangs at 2.5 m alongside while the drawn car keeps moving back
    out = _run_tracker(tracker, _approach(1, 15.0, -5.0, 80), left_bit=True)
    slots = [next(iter(cars)) if cars else None for cars in out]
    first_behind = slots.index("left_behind")
    assert slots[:7] == [None] * 7
    assert slots[7:first_behind] == ["left_ahead"] * (first_behind - 7)
    assert slots[first_behind:] == ["left_behind"] * (80 - first_behind)
    ahead = [cars["left_ahead"] for cars in out[7:first_behind]]
    behind = [cars["left_behind"] for cars in out[first_behind:]]
    assert ahead == sorted(ahead, reverse=True) and min(ahead) >= 0.0
    assert behind == sorted(behind) and behind[-1] > 2.0
    # the bit clears: kept for 1 s, then dropped
    out = _run_tracker(tracker, [[]] * 25)
    assert all("left_behind" in cars for cars in out[:19])
    assert out[-1] == {}

  def test_behind_needs_the_bit_within_1_5_s(self):
    tracker = AdjacentCarTracker()
    _run_tracker(tracker, _approach(1, 15.0, -5.0, 60))
    out = _run_tracker(tracker, [[]] * 60)
    assert any("left_behind" in cars for cars in out)
    assert out[-1] == {}

  def test_behind_is_capped_and_ends_past_the_cap(self):
    tracker = AdjacentCarTracker()
    _run_tracker(tracker, _approach(1, 15.0, -5.0, 60))
    out = _run_tracker(tracker, [[]] * 120, left_bit=True)
    behind = [cars["left_behind"] for cars in out if "left_behind" in cars]
    assert max(behind) <= 19.4
    assert out[-1] == {}

  def test_coast_ends_at_the_time_limit(self):
    tracker = AdjacentCarTracker()
    # a slow pass (0.6 m/s) with the bit on throughout: still behind at 10 s, gone after
    out = _run_tracker(tracker, _approach(1, 6.0, -0.6, 160), left_bit=True)
    out += _run_tracker(tracker, [[]] * 140, left_bit=True)
    coast_start = next(i for i, cars in enumerate(out) if cars and cars["left_ahead"] < 3.0)
    assert "left_behind" in out[coast_start + 199]
    assert out[coast_start + 201] == {}

  def test_slow_pass_without_the_bit_is_not_drawn_behind(self):
    tracker = AdjacentCarTracker()
    # the radar loses the car alongside; it reaches the behind slot 5 s into the coast, long after the 1.5 s grace
    out = _run_tracker(tracker, _approach(1, 6.0, -0.6, 110)) + _run_tracker(tracker, [[]] * 90)
    assert any(cars.get("left_ahead", 3.0) < 1.0 for cars in out)
    assert not any("left_behind" in cars for cars in out)

  def test_a_new_car_ahead_shows_while_the_passed_car_is_behind(self):
    tracker = AdjacentCarTracker()
    _run_tracker(tracker, _approach(1, 15.0, -5.0, 60))
    _run_tracker(tracker, [[]] * 15, left_bit=True)
    out = _run_tracker(tracker, [[_pt(2, 30.0, 3.0, -1.0)]] * 10, left_bit=True)
    assert out[-1]["left_ahead"] == 30.0 and "left_behind" in out[-1]

  def test_the_passed_car_seen_ahead_again_ends_the_coast(self):
    tracker = AdjacentCarTracker()
    _run_tracker(tracker, _approach(1, 15.0, -5.0, 60))
    out = _run_tracker(tracker, [[_pt(1, 10.0, 3.0, 2.0)]] * 10, left_bit=True)
    assert "left_behind" not in out[-1]
    assert out[-1] == {"left_ahead": adjacent_distance(10.0)}

  def test_a_car_is_never_in_both_slots(self):
    tracker = AdjacentCarTracker()
    out = _run_tracker(tracker, _approach(1, 15.0, -5.0, 60) + [[_pt(1, 2.5, 3.0, -5.0)]] * 40, left_bit=True)
    assert not any("left_ahead" in cars and "left_behind" in cars for cars in out)

  def test_oncoming_traffic_is_ignored(self):
    out = _run_tracker(AdjacentCarTracker(), [[_pt(1, 60.0 - 3.75 * i, 3.0, -50.0)] for i in range(16)])
    assert not any(out)

  def test_passed_car_reacquired_under_a_new_id_is_not_drawn_twice(self):
    tracker = AdjacentCarTracker()
    out = _run_tracker(tracker, _approach(1, 15.0, -5.0, 60), left_bit=True)
    assert "left_behind" in out[-1]
    out = _run_tracker(tracker, [[]] + [[_pt(7, 2.5, 3.0, -5.0)]] * 20, left_bit=True)
    assert all("left_behind" in cars and "left_ahead" not in cars for cars in out)

  def test_car_held_alongside_without_the_bit_is_not_passed_again(self):
    # the radar holds a passed car at 2.5 m for 30 s and the bit never comes on: one pass, behind only within the
    # 1.5 s start grace, then drawn alongside ahead
    out = _run_tracker(AdjacentCarTracker(), _approach(1, 15.0, -5.0, 600))
    behind = [i for i, cars in enumerate(out) if "left_behind" in cars]
    assert 0 < len(behind) <= 30 and behind[-1] - behind[0] == len(behind) - 1
    assert not any("left_behind" in cars for cars in out[behind[-1] + 1:])
    assert out[-1] == {"left_ahead": adjacent_distance(2.5)}

  def test_car_held_alongside_with_the_bit_is_passed_again(self):
    out = _run_tracker(AdjacentCarTracker(), _approach(1, 15.0, -5.0, 600), left_bit=True)
    assert sum("left_behind" in cars for cars in out) > 300
    assert not any("left_ahead" in cars and "left_behind" in cars for cars in out)

  def test_stale_points_stay_stale_across_a_re_engage(self):
    tracker = AdjacentCarTracker()
    points = [_pt(1, 20.0, 3.0, 0.0)]
    for _ in range(20):
      tracker.update(True, points, V_EGO, False, False)
    tracker.update(False, points, V_EGO, False, False)
    out = [tracker.update(True, points, V_EGO, False, False) for _ in range(20)]
    assert not any(out)

  def test_reset_when_inactive(self):
    tracker = AdjacentCarTracker()
    _run_tracker(tracker, [[_pt(1, 20.0, 3.0, 0.0)]] * 10)
    assert _run_tracker(tracker, [[_pt(1, 20.0, 3.0, 0.0)]], active=False) == [{}]
    out = _run_tracker(tracker, [[_pt(1, 20.0, 3.0, 0.0)]] * 8)
    assert out[:7] == [{}] * 7


def _radial(track_id, ground_speed, start, frames, y_rel=3.0, end=0.5):
  # a track in the left lane at a constant ground speed, with vRel read along the line of sight as the radar does
  # (alongside, a stationary or oncoming object reads as closing slowly); gone once it is under `end` m
  out = []
  for i in range(frames):
    d = start + (ground_speed - V_EGO) * 0.05 * i
    out.append([_pt(track_id, d, y_rel, (ground_speed - V_EGO) * d / np.hypot(d, y_rel))] if d > end else [])
  return out


class TestAdjacentRadialSpeed:
  # highway drives de/e0 (2026-10-23): barrier posts and oncoming cars read as moving alongside and blinked behind
  def test_correction_recovers_the_closing_speed_alongside(self):
    pt = _pt(1, 4.2, 2.7, -V_EGO * 4.2 / np.hypot(4.2, 2.7))
    assert corrected_rel_speed(pt) == pytest.approx(-V_EGO)
    assert corrected_rel_speed(_pt(1, 0.5, 3.0, -1.0)) == pytest.approx(-2.0)  # capped
    assert corrected_rel_speed(_pt(1, 50.0, 3.0, -1.0)) == pytest.approx(-1.0, abs=0.01)

  @pytest.mark.parametrize("ground_speed", [0.0, -20.0], ids=["stationary", "oncoming"])
  def test_never_drawn(self, ground_speed):
    out = _run_tracker(AdjacentCarTracker(), _radial(1, ground_speed, 30.0, 80) + [[]] * 40)
    assert not any(out)

  def test_a_track_seen_not_moving_stays_excluded_alongside(self):
    # seen stationary at 20 m, then (as a radar artifact) reads ~6 m/s over ground once close, also corrected: not drawn
    frames = [[_pt(1, 20.0, 3.0, -V_EGO)]] * 5 + [[_pt(1, 6.0, 3.0, -V_EGO + 8.0)]] * 20
    assert not any(_run_tracker(AdjacentCarTracker(), frames))

  def test_the_latch_ends_when_the_track_reads_moving_where_the_angle_is_small(self):
    tracker = AdjacentCarTracker()
    _run_tracker(tracker, [[_pt(1, 20.0, 3.0, -V_EGO)]] * 5)
    out = _run_tracker(tracker, [[_pt(1, 12.0, 3.0, -1.0)]] * 10)
    assert out[7] == {"left_ahead": 12.0}

  def test_a_latched_track_unseen_for_2_s_is_forgotten(self):
    tracker = AdjacentCarTracker()
    _run_tracker(tracker, [[_pt(1, 20.0, 3.0, -V_EGO)]] * 5)
    _run_tracker(tracker, [[]] * 39)
    assert 1 in tracker.not_moving
    _run_tracker(tracker, [[]])
    assert 1 not in tracker.not_moving

  def test_no_latch_in_stop_and_go(self):
    # we creep at 1 m/s next to a stopped car, then it pulls away alongside: drawn
    tracker = AdjacentCarTracker()
    for _ in range(10):
      tracker.update(True, [_pt(1, 6.0, 3.0, -1.0)], 1.0, False, False)
    out = [tracker.update(True, [_pt(1, 6.0, 3.0, 3.0)], 1.0, False, False) for _ in range(10)]
    assert "left_ahead" in out[-1]

  @pytest.mark.parametrize("bit, drawn", [(False, False), (True, True)])
  def test_a_fast_pass_reaches_the_behind_slot_only_with_the_bit(self, bit, drawn):
    # passing a car 15 m/s slower: drawn ahead, then behind only with the blind-spot bit
    out = _run_tracker(AdjacentCarTracker(), _radial(1, V_EGO - 15.0, 40.0, 60, end=2.5) + [[]] * 30, left_bit=bit)
    assert any("left_ahead" in cars for cars in out)
    assert any("left_behind" in cars for cars in out) == drawn

  def test_a_normal_pass_without_the_bit_keeps_the_start_grace(self):
    out = _run_tracker(AdjacentCarTracker(), _radial(1, V_EGO - 5.0, 15.0, 60, end=2.5) + [[]] * 30)
    assert any("left_behind" in cars for cars in out)


MIN_LC = 8.94  # MinimumLaneChangeSpeed 20 mph


class TestAdjacentNoLane:
  # drive f6 (2026-10-25): in the left-most lane, barrier reflections at our speed 35-80 m ahead in the left window
  @pytest.mark.parametrize("widths, v_ego, speed, expected", [
    (None, 25.0, MIN_LC, (False, False)),
    ((0.0, 0.0), 25.0, None, (False, False)),
    ((0.0, 0.0), MIN_LC + 0.9, MIN_LC, (False, False)),
    ((0.0, 0.0), MIN_LC + 1.0, MIN_LC, (True, True)),
    ((0.0, 3.5), 25.0, MIN_LC, (True, False)),
    ((3.5, 0.0), 25.0, MIN_LC, (False, True)),
    ((3.5, 3.5), 25.0, MIN_LC, (False, False)),
  ])
  def test_no_lane_sides(self, widths, v_ego, speed, expected):
    assert no_lane_sides(widths, v_ego, speed) == expected

  def test_a_car_on_a_side_with_no_lane_never_shows(self):
    out = _run_tracker(AdjacentCarTracker(), [[_pt(1, 50.0, 3.0, 0.0)]] * 40, no_lane=(True, False))
    assert not any(out)

  def test_a_shown_car_hides_while_its_side_has_no_lane(self):
    tracker = AdjacentCarTracker()
    _run_tracker(tracker, [[_pt(1, 50.0, 3.0, 0.0)]] * 10)
    assert _run_tracker(tracker, [[_pt(1, 50.0, 3.0, 0.0)]] * 5, no_lane=(True, False)) == [{}] * 5
    assert _run_tracker(tracker, [[_pt(1, 50.0, 3.0, 0.0)]]) == [{"left_ahead": 50.0}]

  def test_the_behind_slot_is_not_masked(self):
    # a passed car coasting behind with the bit on stays drawn when its side loses its lane (only the ahead slot is
    # masked; behind needs the blind-spot bit)
    tracker = AdjacentCarTracker()
    out = _run_tracker(tracker, _approach(1, 15.0, -5.0, 80), left_bit=True)
    assert "left_behind" in out[-1]
    out = _run_tracker(tracker, _approach(1, 2.5, 0.0, 10), left_bit=True, no_lane=(True, False))
    assert all("left_behind" in cars for cars in out)

  @pytest.mark.parametrize("no_lane, expected", [
    ((True, False), {"right_ahead": 20.0}), ((False, True), {"left_ahead": 50.0}),
  ])
  def test_the_other_side_is_unaffected(self, no_lane, expected):
    frames = [[_pt(1, 50.0, 3.0, 0.0), _pt(2, 20.0, -3.0, 0.0)]] * 10
    assert _run_tracker(AdjacentCarTracker(), frames, no_lane=no_lane)[-1] == expected

  @pytest.mark.parametrize("frames", [
    [[_pt(1, 20.0, 3.0, 0.0)]] * 10 + [[]] * 20,
    _approach(1, 15.0, -5.0, 80),
    _radial(1, V_EGO - 15.0, 40.0, 60, end=2.5) + [[]] * 30,
  ])
  def test_gate_off_matches_the_default(self, frames):
    off = _run_tracker(AdjacentCarTracker(), frames, left_bit=True, no_lane=(False, False))
    assert off == _run_tracker(AdjacentCarTracker(), frames, left_bit=True)

  def test_a_latched_track_stays_latched_through_a_gated_stretch(self):
    tracker = AdjacentCarTracker()
    _run_tracker(tracker, [[_pt(1, 20.0, 3.0, -V_EGO)]] * 5)
    _run_tracker(tracker, [[_pt(1, 6.0, 3.0, -V_EGO + 8.0)]] * 20, no_lane=(True, False))
    assert 1 in tracker.not_moving
    assert not any(_run_tracker(tracker, [[_pt(1, 6.0, 3.0, -V_EGO + 8.0)]] * 20))

  def test_a_coast_still_ends_when_the_car_reappears_ahead(self):
    # code review: with the side's points dropped, the coast never saw the car pull back ahead and kept it behind
    tracker = AdjacentCarTracker()
    _run_tracker(tracker, _approach(1, 15.0, -5.0, 80), left_bit=True)
    out = _run_tracker(tracker, [[_pt(1, 10.0, 3.0, 1.0)]] * 40, left_bit=True, no_lane=(True, False))
    assert not any(out)

  def test_one_gated_frame_does_not_pass_a_held_car_again(self):
    # code review: a passed car held alongside (no bit) stays drawn ahead; one gated frame used to forget it was
    # passed, so the next frame passed it again into the behind slot without the bit
    frames = _approach(1, 15.0, -5.0, 80) + [[_pt(1, 2.5, 3.0, -5.0)]] * 120
    tracker = AdjacentCarTracker()
    out = [tracker.update(True, list(points), V_EGO, False, False, (i == 150, False)) for i, points in enumerate(frames)]
    assert not any("left_behind" in cars for cars in out[100:])

  def test_the_gate_never_adds_a_slot(self):
    # code review: gating the tracker's input drew behind cars the ungated run didn't. Random tracks, bits and gate
    # stretches on both sides: every frame's slots are a subset of the ungated run's, the same distances
    rng = np.random.default_rng(0)
    for _ in range(50):
      frames, gates, d = [], [], {1: rng.uniform(5, 40), 2: rng.uniform(5, 40)}
      v = {1: rng.uniform(-6, 3), 2: rng.uniform(-6, 3)}
      gate = (False, False)
      for _ in range(300):
        for i in d:
          d[i] = max(d[i] + v[i] * 0.05, 2.5)
          if rng.random() < 0.02:
            v[i] = rng.uniform(-6, 3)
        frames.append([_pt(1, d[1], 3.0, v[1]), _pt(2, d[2], -3.0, v[2])] if rng.random() > 0.05 else [])
        if rng.random() < 0.05:
          gate = (bool(rng.random() < 0.5), bool(rng.random() < 0.5))
        gates.append(gate)
      bits = rng.random((300, 2)) < 0.5
      gated, ungated = AdjacentCarTracker(), AdjacentCarTracker()
      for points, gate, (lb, rb) in zip(frames, gates, bits, strict=True):
        a = gated.update(True, points, V_EGO, lb, rb, gate)
        b = ungated.update(True, points, V_EGO, lb, rb)
        assert a.items() <= b.items()


# ---- 7.0: stock-like 0x1BA body, builder hooks and controller wiring ----

# Stock 0x1BA bytes 3-8 (route 000000d1--48888e416c); bytes 9-23 are zero apart from the side lamps in byte 16.
STOCK_REAR_DRIVE = bytes.fromhex("030000008803")
STOCK_REAR_PARK = bytes.fromhex("020000008802")


class TestStockRearBody:
  @pytest.mark.parametrize("left, right, drive, stock_head, byte16", [
    (0, 0, True, STOCK_REAR_DRIVE, 0x00),
    (1, 0, True, bytes.fromhex("430000008803"), 0x01),
    (0, 1, True, bytes.fromhex("030100008803"), 0x04),
    (2, 0, True, bytes.fromhex("830000008803"), 0x02),
    (0, 0, False, STOCK_REAR_PARK, 0x00),
  ])
  def test_matches_stock_payload(self, left, right, drive, stock_head, byte16):
    body = stock_rear_body(left, right, drive)
    assert len(body) == 24
    assert body[:3] == bytes(3)
    assert body[3:9] == stock_head
    assert body[16] == byte16
    assert body[9:16] == bytes(7)
    assert body[17:] == bytes(7)

  @pytest.mark.parametrize("left_sound, right_sound, byte4", [(True, False, 0x04), (False, True, 0x10),
                                                              (True, True, 0x14)])
  def test_sound_fields(self, ioniq_6, left_sound, right_sound, byte4):
    packer, _ = ioniq_6
    body = stock_rear_body(2, 2, True, left_sound, right_sound)
    assert body[4] == 0x02 | byte4
    sigs = packer.dbc.name_to_msg["ADAS_CMD_50_50ms"].sigs
    assert sigs["BCW_LtSndWrngSta"].get_raw_value(body) == int(left_sound)
    assert sigs["BCW_RtSndWrngSta"].get_raw_value(body) == int(right_sound)

  @pytest.mark.parametrize("left, right", [(3, 0), (0, -1)])
  def test_rejects_invalid_states(self, left, right):
    with pytest.raises(ValueError):
      stock_rear_body(left, right, True)

  def test_status_frames_carry_the_body_with_counter_and_crc(self):
    body = stock_rear_body(1, 2, True, False, True)
    rear, front = create_ioniq6_blindspot_status(7, BlindspotStatus(1, 2), rear=body)
    default = create_ioniq6_blindspot_status(7, BlindspotStatus(1, 2))
    assert (rear.address, rear.src) == (0x1BA, 1)
    assert rear.dat[2] == 7 and rear.dat[3:] == body[3:]
    assert int.from_bytes(rear.dat[:2], "little") == hkg_can_fd_checksum(0x1BA, None, bytearray(rear.dat))
    assert front == default[1]
    assert default[0].dat[3:] == rear_body(BlindspotStatus(1, 2))[3:]


def _bodies(msgs):
  # the packer's counter (byte 2) and the CRC (bytes 0-1) move with every call
  return [(m.address, m.dat[3:], m.src) for m in (CanData(*msg) for msg in msgs)]


class TestBuilderHooks:
  def test_acc_control_without_extra_values_is_unchanged(self, ioniq_6):
    packer, can_bus = ioniq_6
    hud = SimpleNamespace(leadDistanceBars=3)
    args = (packer, can_bus, True, 0.5, 0.6, False, False, 30, hud)
    base = _bodies([create_acc_control(*args)])
    assert _bodies([create_acc_control(*args, extra_values=None)]) == base
    assert _bodies([create_acc_control(*args, extra_values={})]) == base

  def test_acc_control_extra_values_change_only_their_fields(self, ioniq_6):
    packer, can_bus = ioniq_6
    hud = SimpleNamespace(leadDistanceBars=3)
    kwargs = {"direct_accel": True, "jerk_upper": 2.0, "jerk_lower": 4.0, "lead_visible": True, "lead_distance": 30.0,
              "lead_rel_speed": -1.0}
    args = (packer, can_bus, True, 0.5, 0.6, False, False, 30, hud)
    extra = scc_status_values(True, True, 22.0, distance_bars=2, t_follow=1.5, follow_distance=40.0)
    base, hud_frame = CanData(*create_acc_control(*args, **kwargs)), CanData(*create_acc_control(*args, **kwargs, extra_values=extra))
    sigs = packer.dbc.name_to_msg["SCC_CONTROL"].sigs
    for name, sig in sigs.items():
      if name in extra:
        assert sig.get_raw_value(hud_frame.dat) == round((extra[name] - sig.offset) / sig.factor), name
      elif name not in ("CHECKSUM", "COUNTER"):
        assert sig.get_raw_value(hud_frame.dat) == sig.get_raw_value(base.dat), name

  def test_adrv_without_extras_is_unchanged(self, ioniq_6):
    packer, can_bus = ioniq_6
    for frame in (0, 5, 20, 100):
      assert _bodies(create_adrv_messages(packer, can_bus, frame, adrv_0x1ea_extra=None, adrv_0x1ea_patch=None)) == \
             _bodies(create_adrv_messages(packer, can_bus, frame))

  def test_adrv_extras_touch_only_0x1ea(self, ioniq_6):
    packer, can_bus = ioniq_6
    base = create_adrv_messages(packer, can_bus, 0)
    patched = create_adrv_messages(packer, can_bus, 0, adrv_0x1ea_extra=adrv_0x1ea_values(True),
                                   adrv_0x1ea_patch=lambda msg: patch_adrv_0x1ea(msg, True, {"left_ahead": 20.0}))
    assert [b for b in _bodies(patched) if b[0] != 0x1EA] == [b for b in _bodies(base) if b[0] != 0x1EA]
    dat = next(CanData(*m) for m in patched if m[0] == 0x1EA).dat
    assert dat[3] == 0x08 and dat[4] & 1 and dat[8] == 0x1E


def test_range_unknown_marker_matches_select_lead():
  # the lead filter keeps a measured range over this fallback; it must stay select_lead's range-unknown pair
  lead = select_lead(None, None, hud_visible=True, observed_ns=10, epoch_floor_ns=0)
  assert lead.visible and (lead.distance, lead.relative_speed) == RANGE_UNKNOWN_LEAD


class _Inputs:
  def __init__(self, inputs):
    self.inputs = inputs

  def update(self):
    return self.inputs


DRIVE = structs.CarState.GearShifter.drive
REVERSE = structs.CarState.GearShifter.reverse


def _run_controller(frames, *, cp=None, left=False, right=False, left_blinker=False, right_blinker=False,
                    lead_visible=True, enabled=True, override=False, v_ego=25.0, gear=DRIVE, points=None,
                    inputs=None, distance_bars=3, left_lamp=None, right_lamp=None, schedule=None):
  # The exact Ioniq 6 long profile; corner and blinker frames are fed every 10 ms so the BSM sources stay fresh.
  # The car's blinker lamps follow CC's blinkers unless given. schedule(i) returns per-frame overrides of left, right,
  # left_blinker, right_blinker, left_lamp and right_lamp.
  base = dict(left=left, right=right, left_blinker=left_blinker, right_blinker=right_blinker, left_lamp=left_lamp,
              right_lamp=right_lamp)
  cp = cp or long_params()
  ci = CarInterface(cp)
  controller = CarController(DBC[cp.carFingerprint], cp)
  if inputs is not None:
    controller.ioniq6_hud_inputs = _Inputs(inputs)
  packer = CANPacker(DBC[cp.carFingerprint][Bus.pt])
  control = structs.CarControl()
  control.enabled = control.longActive = enabled
  control.cruiseControl.override = override
  control.hudControl.leadVisible = lead_visible
  control.hudControl.leadDistanceBars = distance_bars
  out = []
  for i in range(frames):
    s = {**base, **(schedule(i) if schedule is not None else {})}
    left_lamp = s["left_blinker"] if s["left_lamp"] is None else s["left_lamp"]
    right_lamp = s["right_blinker"] if s["right_lamp"] is None else s["right_lamp"]
    control.leftBlinker, control.rightBlinker = s["left_blinker"], s["right_blinker"]
    side = (0x10 if s["left"] else 0) | (0x08 if s["right"] else 0)
    t = 10_000_000_000 + i * 10_000_000
    ci.update([(t, [packer.make_can_msg("BLINDSPOTS_FRONT_CORNER_2", 1, {"SIDE_DETECT_STATE": side}),
                    packer.make_can_msg("BLINKERS", 1, {"LEFT_LAMP": int(left_lamp),
                                                        "RIGHT_LAMP": int(right_lamp)})])])
    ci.CS.out.vEgo = ci.CS.out.vEgoRaw = v_ego
    ci.CS.out.gearShifter = gear
    ci.CS.out.cruiseState.available = True
    if points is not None:
      ci.CS.adjacent_radar_points = list(points)
    _, sends = controller.update(control.as_reader(), ci.CS, t)
    out.append(sends)
  return out


def _frames(out, address):
  return [CanData(*m) for sends in out for m in sends if m[0] == address]


def _sig(name, msg, dat):
  return CANPacker(DBC[CAR.HYUNDAI_IONIQ_6][Bus.pt]).dbc.name_to_msg[msg].sigs[name].get_raw_value(dat)


def _scc(out):
  return [m.dat for m in _frames(out, 0x1A0)]


def _lead_shown(dat):
  return _sig("SCC_ObjSta", "SCC_CONTROL", dat) != 0


class TestControllerWiring:
  def test_scc_hud_fields_engaged_with_a_lead(self):
    scc = _scc(_run_controller(50, inputs=HudInputs(t_follow=1.5)))
    dat = scc[-1]
    assert _sig("DISTANCE_SETTING", "SCC_CONTROL", dat) == 3
    assert _sig("OBJ_STATUS", "SCC_CONTROL", dat) == 5  # vEgo 25 m/s
    assert _sig("SCC_ObjSta", "SCC_CONTROL", dat) == 2
    assert _sig("NEW_SIGNAL_15", "SCC_CONTROL", dat) == 435  # 25 m/s x 1.5 s + 6 m
    assert _sig("ACC_ObjDist", "SCC_CONTROL", dat) == 200  # select_lead's range-unknown 20 m

  def test_scc_gap_uses_the_follow_distance(self):
    dat = _scc(_run_controller(10, inputs=HudInputs(t_follow=1.5, follow_distance=48.0)))[-1]
    assert _sig("NEW_SIGNAL_15", "SCC_CONTROL", dat) == 480

  def test_scc_no_inputs_falls_back_to_the_stock_headway(self):
    dat = _scc(_run_controller(10))[-1]
    assert _sig("NEW_SIGNAL_15", "SCC_CONTROL", dat) == 250

  def test_lead_filter_holds_a_new_lead_back_for_0_4_s(self):
    assert [_lead_shown(dat) for dat in _scc(_run_controller(50))] == [False] * 19 + [True] * 6

  def test_lead_hidden_outside_drive(self):
    assert not any(_lead_shown(dat) for dat in _scc(_run_controller(100, gear=REVERSE)))

  def test_slow_radar_only_lead_never_shows(self):
    scc = _scc(_run_controller(100, v_ego=2.0, inputs=HudInputs(lead_camera_prob=0.3)))
    assert not any(_lead_shown(dat) for dat in scc)

  def test_scc_accel_and_jerk_fields_unchanged(self):
    # the HUD changes only status fields; compare against the same frames with scc_status_values disabled
    with_hud = _scc(_run_controller(50, inputs=HudInputs(t_follow=1.5)))
    import opendbc.car.hyundai.ioniq6_cluster_hud as hud_module
    original = hud_module.scc_status_values
    hud_module.scc_status_values = lambda *args, **kwargs: {}
    try:
      without = _scc(_run_controller(50, inputs=HudInputs(t_follow=1.5)))
    finally:
      hud_module.scc_status_values = original
    for a, b in zip(with_hud, without, strict=True):
      for name in ("ACCMode", "MainMode_ACC", "StopReq", "aReqValue", "aReqRaw", "VSetDis", "JerkLowerLimit",
                   "JerkUpperLimit"):
        assert _sig(name, "SCC_CONTROL", a) == _sig(name, "SCC_CONTROL", b), name

  def test_adrv_0x1ea_active_in_drive(self):
    frames = _frames(_run_controller(20), 0x1EA)
    assert len(frames) == 4
    assert all(m.dat[3] == 0x08 and m.dat[4] & 1 for m in frames)
    assert all(hkg_can_fd_checksum(0x1EA, None, bytearray(m.dat)) == int.from_bytes(m.dat[:2], "little")
               for m in frames)

  def test_adjacent_car_shows_after_0_4_s(self):
    frames = _frames(_run_controller(60, points=[SimpleNamespace(trackId=1, dRel=20.0, yRel=3.0, vRel=0.0)]), 0x1EA)
    assert [m.dat[8] for m in frames] == [0] * 7 + [0x1E] * 5

  def test_no_adjacent_cars_outside_drive(self):
    frames = _frames(_run_controller(60, gear=REVERSE, points=[SimpleNamespace(trackId=1, dRel=20.0, yRel=3.0,
                                                                                vRel=0.0)]), 0x1EA)
    assert all(m.dat[4] & 1 == 0 and not any(m.dat[5:15]) for m in frames)

  def test_no_lane_side_is_not_drawn(self):
    points = [SimpleNamespace(trackId=1, dRel=50.0, yRel=3.0, vRel=0.0),
              SimpleNamespace(trackId=2, dRel=20.0, yRel=-3.0, vRel=0.0)]
    inputs = HudInputs(lane_widths=(0.0, 3.5), min_lane_change_speed=8.94)
    dat = _frames(_run_controller(60, points=points, inputs=inputs), 0x1EA)[-1].dat
    assert (dat[8] == 0x1E, dat[11] == 0x1E) == (False, True)

  @pytest.mark.parametrize("left, right, left_blinker, right_blinker, state", [
    (False, False, False, False, (0, 0)),
    (True, False, False, False, (1, 0)),
    (False, True, False, False, (0, 1)),
    (True, False, True, False, (2, 0)),
    (True, False, False, True, (1, 0)),
    (True, True, True, True, (2, 2)),  # 6.x rule: each side escalates on its own blinker
  ])
  def test_rear_body_follows_the_6x_rule(self, left, right, left_blinker, right_blinker, state):
    rear = _frames(_run_controller(5, left=left, right=right, left_blinker=left_blinker,
                                   right_blinker=right_blinker, v_ego=1.0), 0x1BA)
    assert len(rear) == 1
    assert rear[0].dat[3:] == stock_rear_body(*state, True, state[0] == 2, state[1] == 2)[3:]

  def test_escalation_needs_the_cars_lamp(self):
    # Panda safety allows level 2 only with the held lamp, so CC's blinker alone does not escalate.
    rear = _frames(_run_controller(5, left=True, left_blinker=True, left_lamp=False, v_ego=1.0), 0x1BA)
    assert rear[0].dat[3:] == stock_rear_body(1, 0, True)[3:]

  def test_rear_body_in_park(self):
    rear = _frames(_run_controller(5, left=True, gear=structs.CarState.GearShifter.park, v_ego=0.0), 0x1BA)
    assert rear[0].dat[3:] == stock_rear_body(1, 0, False)[3:]

  def test_chime_once_per_blinker(self):
    out = _run_controller(400, left=True, left_blinker=True)
    sounds = [bool(m.dat[4] & 0x04) for m in _frames(out, 0x1BA)]
    assert sounds[:36] == [True] * 36
    assert not any(sounds[36:])

  @staticmethod
  def _left_bsm(out):
    # (BCW_LtIndSta level, BCW_LtSndWrngSta) of each 0x1BA frame
    return [((m.dat[3] >> 6) & 3, bool(m.dat[4] & 0x04)) for m in _frames(out, 0x1BA)]

  @pytest.mark.parametrize("change", [{"left": False}, {"left_lamp": False}], ids=["corner_clears", "lamp_goes_dark"])
  def test_chime_stops_when_the_side_drops_mid_signal(self, change):
    # Panda safety allows the sound field only at level 2, so a drop inside the 1.8 s chime must silence it.
    out = _run_controller(300, left=True, left_blinker=True, schedule=lambda i: change if i >= 50 else {})
    states = self._left_bsm(out)
    first = next(k for k, (_, sound) in enumerate(states) if sound)
    assert any(level != 2 for level, _ in states[first:first + 36])  # the drop lands inside the chime
    assert all(level == 2 for level, sound in states if sound)

  def test_chime_rearms_after_the_blinker_goes_off(self):
    out = _run_controller(550, left=True, schedule=lambda i: {"left_blinker": not 250 <= i < 300})
    sounds = [sound for _, sound in self._left_bsm(out)]
    starts = [k for k, sound in enumerate(sounds) if sound and (k == 0 or not sounds[k - 1])]
    assert len(starts) == 2
    assert sounds.count(True) == 72

  def test_other_cars_never_call_the_hud(self, monkeypatch):
    import opendbc.car.hyundai.ioniq6_cluster_hud as hud_module

    def fail(*args, **kwargs):
      raise AssertionError("HUD code ran for another car")
    for name in ("scc_status_values", "adrv_0x1ea_values", "patch_adrv_0x1ea", "lead_display_allowed",
                 "no_lane_sides"):
      monkeypatch.setattr(hud_module, name, fail)
    fingerprint = gen_empty_fingerprint()
    cp = CarInterface.get_params(CAR.KIA_EV6, fingerprint, [], True, False, False)
    assert cp.openpilotLongitudinalControl
    controller = CarController(DBC[cp.carFingerprint], cp)
    assert controller.ioniq6_lead_filter is None and controller.ioniq6_adjacent_cars is None
    _run_controller(50, cp=cp, points=[SimpleNamespace(trackId=1, dRel=20.0, yRel=3.0, vRel=0.0)])
