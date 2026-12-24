"""GET /api/system/history: read-only view of the on-device battery and temperature history."""

from urllib.parse import parse_qs

from openpilot.common.hardware import HARDWARE
from openpilot.starpilot.power.offroad_preferences import effective, read_saved
from openpilot.starpilot.system.device_history import METRIC_SAMPLE_COLUMNS, HistoryUnreadable, read_history, thermal_limits

MAX_DAYS = 365
DEFAULT_DAYS = 30


def history_response(query: str, params, db_path=None, now=None, device_type=None) -> tuple[int, dict]:
  """(status, body). Query: days (1-365), metric (battery or thermal), samples (0 or 1, default 1).
  No database yet is an empty history; one that exists but can't be read is a 503."""
  try:
    fields = parse_qs(query, keep_blank_values=True, max_num_fields=8)
  except ValueError:
    return 400, {"error": "Invalid history query"}
  if set(fields) - {"days", "metric", "samples"} or any(len(values) != 1 for values in fields.values()):
    return 400, {"error": "Invalid history query"}
  days_text = fields.get("days", [str(DEFAULT_DAYS)])[0]
  metric = fields.get("metric", ["battery"])[0]
  samples = fields.get("samples", ["1"])[0]
  if not days_text.isascii() or not days_text.isdigit() or not 1 <= int(days_text) <= MAX_DAYS:
    return 400, {"error": "days must be a whole number from 1 to 365"}
  if metric not in METRIC_SAMPLE_COLUMNS or samples not in ("0", "1"):
    return 400, {"error": "Invalid history query"}
  days = int(days_text)
  try:
    history = read_history(days, db_path=db_path, now=now, include_samples=samples == "1", metric=metric)
  except HistoryUnreadable:
    return 503, {"error": "The history database could not be read"}
  try:
    cutoff = effective(read_saved(params)).cutoff_tenths / 10
  except Exception:  # an unreadable preference only costs the cutoff line
    cutoff = 11.8
  limits = thermal_limits(HARDWARE.get_device_type() if device_type is None else device_type)
  return 200, {"metric": metric, "days": days, **history, "cutoffV": cutoff, "thermalLimits": limits}
