"""Own chime and automatic volume for the green light and lead departing alerts."""

from openpilot.cereal import log
from openpilot.common.hardware import HARDWARE
from openpilot.starpilot.audio.departure_alert import ALERT_TYPES

AudibleAlert = log.SelfdriveState.AudibleAlert

# Internal sound key, not an AudibleAlert. Positive because the native mixer carries alerts as unsigned.
DEPARTURE_SOUND = 1000

# These alerts only fire at standstill, where a quiet cabin keeps automatic volume low.
# 2.5x was tuned by ear on a curve that starts at 30 dB. The comma four curve now starts
# at 22 dB, which already doubles the volume, so the same loudness needs 2.5 * 20 ** -0.24.
AUTO_GAIN = 2.5 if HARDWARE.get_device_type() in ("tici", "tizi") else 1.22


def departure_sound(alert: int, alert_type: str) -> int:
  """Swap the general prompt for the departure chime when a departure alert is showing."""
  return DEPARTURE_SOUND if alert == AudibleAlert.prompt and alert_type in ALERT_TYPES else alert


def departure_auto_volume(alert: int, ambient: float, minimum: float) -> float:
  """Automatic volume for an alert. Saved volume choices are applied afterwards and are not boosted."""
  return min(max(ambient * AUTO_GAIN, minimum), 1.0) if alert == DEPARTURE_SOUND else ambient
