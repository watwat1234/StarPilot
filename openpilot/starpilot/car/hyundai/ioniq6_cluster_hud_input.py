"""openpilot-side inputs of the Ioniq 6 cluster HUD (opendbc/car/hyundai/ioniq6_cluster_hud.py).

6.x put these on CarState from card.py (starpilotPlan and radarState). 7.0 publishes the follow values in
starpilotLongitudinalPlan, and the lane widths come from modelV2 as signal_lane computes them.
"""
import math

import openpilot.cereal.messaging as messaging
from opendbc.car.hyundai.ioniq6_cluster_hud import NO_INPUTS, HudInputs
from openpilot.selfdrive.controls.lib.desire_helper import LANE_CHANGE_SPEED_MIN
from openpilot.starpilot.conditional_mode.signal_lane import model_widths


def _finite(value) -> float:
  value = float(value)
  return value if math.isfinite(value) else 0.0


class Ioniq6ClusterHudInputs:
  def __init__(self):
    self.sm = messaging.SubMaster(['radarState', 'modelV2', 'starpilotLongitudinalPlan'])
    self.lane_widths = None

  def _current(self, name: str) -> bool:
    return bool(self.sm.seen[name] and self.sm.alive[name] and self.sm.valid[name])

  def update(self) -> HudInputs:
    try:
      self.sm.update(0)
      t_follow = follow_distance = 0.0
      if self._current('starpilotLongitudinalPlan'):
        plan = self.sm['starpilotLongitudinalPlan']
        t_follow, follow_distance = _finite(plan.followSeconds), _finite(plan.desiredFollowDistance)

      lead_camera_prob = 1.0  # without a radar lead, any lead shown comes from the car's camera or the HUD flag
      if self._current('radarState') and self.sm['radarState'].leadOne.present:
        lead_camera_prob = _finite(self.sm['radarState'].leadOne.modelProb)

      # A lane width of 0 means no lane on that side; None (no gate) without a current model.
      if not self._current('modelV2'):
        self.lane_widths = None
      elif self.sm.updated['modelV2']:
        self.lane_widths = model_widths(self.sm['modelV2'])
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError, RuntimeError):
      # Malformed messages or a transport error after startup: the HUD falls back to its plain values.
      return NO_INPUTS
    return HudInputs(t_follow, follow_distance, lead_camera_prob, self.lane_widths, LANE_CHANGE_SPEED_MIN)
