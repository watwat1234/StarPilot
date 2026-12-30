"""Restore the wall clock at boot from the PMIC RTC.

The RTC keeps counting while the device is off but is never set to real time (AGNOS masks hwclock, and
timesyncd's clock file is on tmpfs). After a trusted sync (NTP or GPS) the offset UTC - RTC is saved; at boot
the clock is set to RTC + offset, so it is valid before any network or GPS fix.

The restored time is a seed, not truth: GPS, NTP and the car's clock override it, and nothing is learned from it.
After an RTC reset the seed is early by the time between the last save and the reset, which still beats the
build date the device boots with.
"""
import datetime
import json
import os
import time

from openpilot.common.hardware import PC
from openpilot.common.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog
from openpilot.common.time_helpers import min_date, MAX_DATE, system_time_valid

RTC_PATH = "/sys/class/rtc/rtc0/since_epoch"
# not 6.x's /data/starpilot/rtc_offset.json: 7.0 never updated it, so it can predate an RTC reset
OFFSET_PATH = os.path.join(Paths.comma_home(), "rtc_clock_offset.json") if PC else "/data/rtc_clock_offset.json"
NTP_SYNCED_PATH = "/run/systemd/timesync/synchronized"
RESAVE_DRIFT_S = 3  # whole-second RTC and clock reads plus GPS rounding move the offset by up to 2 s
RESAVE_AGE = 24 * 3600  # keep the saved RTC recent when the device stays up for days
CHECK_INTERVAL = 60.
CAR_CLOCK_INTERVAL = 10.  # a car clock read can block timed for over a second
GPS_MATCH_S = 10  # timed's set_time skips smaller changes


def read_rtc(path=RTC_PATH):
  try:
    with open(path) as f:
      return int(f.read().strip())
  except (OSError, ValueError):
    return None


def load_offset(path=OFFSET_PATH):
  try:
    with open(path) as f:
      saved = json.load(f)
    return {"rtc": int(saved["rtc"]), "utc": int(saved["utc"]), "source": str(saved.get("source", ""))}
  except FileNotFoundError:
    return None
  except Exception:  # timed must start whatever the file contains
    cloudlog.exception("rtc_clock.load_failed")
    return None


def save_offset(rtc, utc, source, path=OFFSET_PATH):
  saved = {"rtc": int(rtc), "utc": int(utc), "source": source}
  tmp = f"{path}.tmp"
  try:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "w") as f:
      json.dump(saved, f)
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp, path)
    return saved
  except OSError:
    cloudlog.exception("rtc_clock.save_failed")
    return None


def time_from_rtc(saved, rtc_now):
  """UTC time from the saved offset and the current RTC, as (naive datetime, None) or (None, reason)."""
  if saved is None:
    return None, "no saved offset"
  if rtc_now is None:
    return None, "no RTC"
  try:
    t = datetime.datetime.fromtimestamp(saved["utc"] + rtc_now - saved["rtc"], datetime.UTC).replace(tzinfo=None)
  except (OverflowError, ValueError, OSError):
    return None, "bad saved offset"
  if not (min_date() <= t <= MAX_DATE):
    return None, f"out of range ({t})"
  return t, None


def reanchor_after_reset(saved, rtc_now):
  """A reset RTC restarts at 0, so count from there: early by the time from the save to the reset, never late."""
  if saved is None or rtc_now is None or rtc_now >= saved["rtc"]:
    return saved
  cloudlog.warning(f"rtc_clock: RTC reset ({rtc_now} < {saved['rtc']}), restored time will be early")
  return {"rtc": 0, "utc": saved["utc"], "source": "reset"}


def ntp_synced(path=NTP_SYNCED_PATH):
  return os.path.exists(path)


class RtcClock:
  def __init__(self, rtc_path=RTC_PATH, offset_path=OFFSET_PATH, ntp_path=NTP_SYNCED_PATH):
    self.rtc_path = rtc_path
    self.offset_path = offset_path
    self.ntp_path = ntp_path
    self.saved = load_offset(offset_path)
    self.saved_this_boot = False
    self.last_check = -CHECK_INTERVAL
    self.restored = False
    self.car_clock_agreed = False
    self.next_car_clock_check = 0.
    self.correction_logged = False
    self.gps_trusted = False
    self.gps_error_s = 0  # GPS - system clock at the last gps_set

  @property
  def trusted(self):
    """NTP or GPS set the clock. False on a restored or car clock, also after timed restarts on one."""
    return self.gps_trusted or ntp_synced(self.ntp_path)

  @property
  def unconfirmed(self):
    """Running on a restored time that GPS, NTP or the car's clock has not backed up or replaced yet."""
    return self.restored and not self.car_clock_agreed and not self.trusted

  def restore(self, set_time):
    if system_time_valid():
      cloudlog.info("rtc_clock: clock already valid, not restoring")
      return
    rtc = read_rtc(self.rtc_path)
    anchor = reanchor_after_reset(self.saved, rtc)
    t, reason = time_from_rtc(anchor, rtc)
    if t is None:
      cloudlog.warning(f"rtc_clock: not restoring: {reason}")
      return
    offset, source = anchor["utc"] - anchor["rtc"], anchor["source"]
    if source == "reset":
      # move the anchor to now, or the next boot (or another reset) would go backwards
      self.saved = save_offset(rtc, rtc + offset, source, self.offset_path) or anchor
    cloudlog.warning(f"rtc_clock: restoring time to {t} (rtc {rtc}, offset {offset}, from {source})")
    set_time(t)
    self.restored = True

  def car_clock_due(self):
    """Whether to check a restored clock against the car's now. Rate limited.

    Not after a timed restart: GPS may have set the clock before it, and the car's clock can be wrong.
    """
    if not self.restored or self.car_clock_agreed or self.trusted or time.monotonic() < self.next_car_clock_check:
      return False
    self.next_car_clock_check = time.monotonic() + CAR_CLOCK_INTERVAL
    return True

  def keep_over_car_clock(self, car_utc, max_drift):
    """Whether to keep the system time: the RTC is the finer clock unless the car's clock shows it is wrong."""
    if self.trusted and system_time_valid():  # NTP can sync during the car clock read
      return True
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    self.car_clock_agreed = abs(car_utc - now) <= max_drift
    return self.car_clock_agreed

  def gps_set(self, gps_time):
    """Call after timed's set_time(gps_time). Trusts GPS only if the clock now matches it (date -s can fail).

    set_time leaves errors under 10 s (e.g. from a restore), so the save uses GPS time, not the system clock.
    """
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    error = gps_time - now
    self.gps_trusted = abs(error) < datetime.timedelta(seconds=GPS_MATCH_S)
    if self.gps_trusted:
      self.gps_error_s = round(error.total_seconds())

  def update(self):
    """Save the offset when the clock is trusted: on the first trusted cycle of the boot, then when it drifts.

    Trusted means NTP synced or GPS set the clock this boot; never the car clock or the restore itself.
    """
    # at most once a minute, also after a failed save (no log spam)
    if time.monotonic() - self.last_check < CHECK_INTERVAL:
      return
    source = "ntp" if ntp_synced(self.ntp_path) else "gps" if self.gps_trusted else None
    if source is None:
      return
    self.last_check = time.monotonic()
    rtc = read_rtc(self.rtc_path)
    if rtc is None:
      return
    utc = time.time_ns() // 1_000_000_000 + (self.gps_error_s if source == "gps" else 0)
    if self.saved_this_boot and self.saved is not None:
      drift = abs((utc - rtc) - (self.saved["utc"] - self.saved["rtc"]))
      if drift < RESAVE_DRIFT_S and rtc - self.saved["rtc"] < RESAVE_AGE:
        return
    saved = save_offset(rtc, utc, source, self.offset_path)
    if saved is not None:
      cloudlog.info(f"rtc_clock: saved offset {utc - rtc} from {source}")
      self.saved = saved
      self.saved_this_boot = True

  def log_gps_correction(self, gps_time):
    """Once per restored boot, log how far the restored clock was from GPS (drift data)."""
    if not self.restored or self.correction_logged:
      return
    self.correction_logged = True
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    cloudlog.warning(f"rtc_clock: first GPS time after restore, GPS - system = {(gps_time - now).total_seconds():.1f} s")
