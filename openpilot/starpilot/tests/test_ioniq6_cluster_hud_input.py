"""Ioniq 6 cluster HUD inputs: the openpilot transport and its optional wiring into the car controller."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from opendbc.car import gen_empty_fingerprint
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.ioniq6_cluster_hud import NO_INPUTS, HudInputs
from opendbc.car.hyundai.tests.test_ioniq6_bsm import long_params
from opendbc.car.hyundai.values import CAR
from openpilot.selfdrive.controls.lib.desire_helper import LANE_CHANGE_SPEED_MIN
from openpilot.starpilot.car.hyundai import ioniq6_cluster_hud_input as hud_input
from openpilot.starpilot.controller_extensions import configure_controller
from openpilot.starpilot.longitudinal import radar_lead_context

WIDTHS = (3.5, 0.0)


class Messages(dict):
  def __init__(self):
    super().__init__(
      starpilotLongitudinalPlan=SimpleNamespace(followSeconds=1.45, desiredFollowDistance=30.0),
      radarState=SimpleNamespace(leadOne=SimpleNamespace(present=True, modelProb=0.7)),
      modelV2=SimpleNamespace(laneLines=[], roadEdges=[]),
    )
    self.seen = dict.fromkeys(self, True)
    self.alive = dict.fromkeys(self, True)
    self.valid = dict.fromkeys(self, True)
    self.updated = dict.fromkeys(self, True)
    self.error = None

  def update(self, timeout):
    if self.error is not None:
      raise self.error


class TestIoniq6ClusterHudInputs(unittest.TestCase):
  def setUp(self):
    self.messages = Messages()
    with patch.object(hud_input.messaging, 'SubMaster', return_value=self.messages) as constructor:
      self.inputs = hud_input.Ioniq6ClusterHudInputs()
    constructor.assert_called_once_with(['radarState', 'modelV2', 'starpilotLongitudinalPlan'])
    widths = patch.object(hud_input, 'model_widths', return_value=WIDTHS)
    self.model_widths = widths.start()
    self.addCleanup(widths.stop)

  def test_current_services(self):
    self.assertEqual(self.inputs.update(), HudInputs(1.45, 30.0, 0.7, WIDTHS, LANE_CHANGE_SPEED_MIN))
    self.model_widths.assert_called_once_with(self.messages['modelV2'])

  def test_each_stale_service_falls_back_alone(self):
    for name, flag in (('starpilotLongitudinalPlan', 'seen'), ('radarState', 'alive'), ('modelV2', 'valid')):
      with self.subTest(service=name, flag=flag):
        self.messages = Messages()
        getattr(self.messages, flag)[name] = False
        self.inputs.sm = self.messages
        result = self.inputs.update()
        self.assertEqual((result.t_follow, result.follow_distance) == (0.0, 0.0), name == 'starpilotLongitudinalPlan')
        self.assertEqual(result.lead_camera_prob == 1.0, name == 'radarState')
        self.assertEqual(result.lane_widths is None, name == 'modelV2')

  def test_radar_without_a_lead_does_not_filter(self):
    self.messages['radarState'].leadOne.present = False
    self.assertEqual(self.inputs.update().lead_camera_prob, 1.0)

  def test_lane_widths_hold_between_model_frames(self):
    self.inputs.update()
    self.messages.updated['modelV2'] = False
    self.model_widths.return_value = None
    self.assertEqual(self.inputs.update().lane_widths, WIDTHS)
    self.messages.alive['modelV2'] = False
    self.assertIsNone(self.inputs.update().lane_widths)

  def test_non_finite_values_read_as_zero(self):
    self.messages['starpilotLongitudinalPlan'] = SimpleNamespace(followSeconds=float('nan'),
                                                                 desiredFollowDistance=float('inf'))
    self.messages['radarState'].leadOne.modelProb = float('-inf')
    result = self.inputs.update()
    self.assertEqual((result.t_follow, result.follow_distance, result.lead_camera_prob), (0.0, 0.0, 0.0))

  def test_malformed_message_gives_no_inputs(self):
    self.messages['starpilotLongitudinalPlan'] = SimpleNamespace()
    self.assertIs(self.inputs.update(), NO_INPUTS)

  def test_transport_error_after_startup_gives_no_inputs(self):
    for error in (OSError('gone'), RuntimeError('gone')):
      with self.subTest(error=type(error).__name__):
        self.messages.error = error
        self.assertIs(self.inputs.update(), NO_INPUTS)


class TestConfigureController(unittest.TestCase):
  def configure(self, cp, hud):
    ci = CarInterface(cp)
    with patch.object(radar_lead_context.messaging, 'SubMaster', side_effect=OSError('unavailable')), \
         patch.object(hud_input, 'Ioniq6ClusterHudInputs', **hud) as constructor, \
         patch('openpilot.starpilot.controller_extensions.cloudlog.exception') as diagnostic:
      configure_controller(ci, None)
    return ci.CC, constructor, diagnostic

  def test_ioniq6_long_attaches_the_inputs(self):
    sentinel = object()
    controller, constructor, _ = self.configure(long_params(), {'return_value': sentinel})
    constructor.assert_called_once_with()
    self.assertIs(controller.ioniq6_hud_inputs, sentinel)

  def test_transport_failure_leaves_the_hud_on_plain_values(self):
    controller, _, diagnostic = self.configure(long_params(), {'side_effect': OSError('unavailable')})
    self.assertIsNone(controller.ioniq6_hud_inputs)
    diagnostic.assert_any_call('Optional Ioniq 6 cluster HUD input transport unavailable')

  def test_other_cars_never_subscribe(self):
    stock = long_params()
    stock.openpilotLongitudinalControl = False
    ev6 = CarInterface.get_params(CAR.KIA_EV6, gen_empty_fingerprint(), [], True, False, False)
    for name, cp in (('ioniq6_stock_long', stock), ('ev6_op_long', ev6)):
      with self.subTest(car=name):
        controller, constructor, _ = self.configure(cp, {'side_effect': AssertionError('must not subscribe')})
        constructor.assert_not_called()
        self.assertIsNone(controller.ioniq6_hud_inputs)


if __name__ == '__main__':
  unittest.main()
