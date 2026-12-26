"""GET /api/system/history: validation, read-only behavior, the session requirement, and the real HTTP route."""

import http.client
import json
import threading
from types import SimpleNamespace
from unittest import mock

import pytest

from openpilot.starpilot.galaxy import device_history_api as api
from openpilot.starpilot.galaxy.access import GalaxyAccessOwner
from openpilot.starpilot.galaxy.server import make_server
from openpilot.starpilot.system import device_history as dh

NOW = 1_790_000_000.


@pytest.fixture
def db_path(tmp_path):
  path = str(tmp_path / "device_history" / "device.db")
  history = dh.DeviceHistory(path, clock_valid=lambda: True, wall_time=lambda: NOW - 3600 + t[0])
  t = [0.]
  thermal = dh.Thermal(soc=55., cpu=55., gpu=50., mem=48., intake=30., exhaust=33., fan_pct=30., fan_rpm=2000.)
  for i in range(3600 * 2):  # one hour of 2 Hz readings
    t[0] = i * 0.5
    history.update(t[0], 12400, False, 3., thermal)
  history.stop()
  assert history.drain(5)
  return path


class Params:
  def __init__(self, path=None):
    self.path = path

  def get_param_path(self, key):
    return self.path or "/nonexistent/OffroadPowerPreferences"


def respond(query, db_path, **kw):
  return api.history_response(query, Params(), db_path=db_path, now=NOW, device_type="tici", **kw)


def test_battery_history(db_path):
  status, body = respond("days=7", db_path)
  assert status == 200
  assert body["metric"] == "battery" and body["days"] == 7
  assert body["samples"] and body["sessions"]
  assert set(body["samples"][0]) == set(dh.METRIC_SAMPLE_COLUMNS["battery"])
  assert body["cutoffV"] == 11.8
  assert body["thermalLimits"]["parkedFanCapPct"] == 30


def test_thermal_metric_and_sample_free_summary(db_path):
  status, body = respond("days=7&metric=thermal", db_path)
  assert status == 200
  assert set(body["samples"][0]) == set(dh.METRIC_SAMPLE_COLUMNS["thermal"])
  status, body = respond("days=7&samples=0", db_path)
  assert status == 200 and body["samples"] == [] and body["sessions"]


def test_missing_database_is_an_empty_history(tmp_path):
  status, body = respond("", str(tmp_path / "none" / "device.db"))
  assert status == 200 and body["samples"] == [] and body["sessions"] == [] and body["days"] == api.DEFAULT_DAYS


def test_garbage_database_is_an_error_not_an_empty_history(tmp_path):
  path = tmp_path / "device.db"
  path.write_bytes(b"garbage" * 1000)
  status, body = respond("days=3", str(path))
  assert status == 503 and body["error"] and "samples" not in body


@pytest.mark.parametrize("query", [
  "days=0", "days=366", "days=-1", "days=1.5", "days=abc", "days=", "days=1&days=2", "metric=power", "metric=",
  "samples=2", "samples=yes", "extra=1", "days=%00", "days=\u0661", "a=1&b=2&c=3&d=4&e=5&f=6&g=7&h=8&i=9",
])
def test_bad_queries_are_rejected(db_path, query):
  assert respond(query, db_path)[0] == 400


def test_cutoff_follows_the_saved_preference(tmp_path, db_path):
  pref = tmp_path / "pref"
  pref.write_bytes(json.dumps({"version": 1, "enabled": True, "delayHours": 5, "cutoffTenths": 122}).encode())
  status, body = api.history_response("days=1", Params(str(pref)), db_path=db_path, now=NOW, device_type="tici")
  assert body["cutoffV"] == 12.2
  pref.write_bytes(b"not json")
  assert api.history_response("days=1", Params(str(pref)), db_path=db_path, now=NOW, device_type="tici")[1]["cutoffV"] == 11.8


def test_unreadable_preference_costs_only_the_cutoff(db_path):
  class Broken:
    def get_param_path(self, key):
      raise RuntimeError("x")
  status, body = api.history_response("days=1", Broken(), db_path=db_path, now=NOW, device_type="tici")
  assert status == 200 and body["cutoffV"] == 11.8


def test_the_api_cannot_write(db_path):
  before = open(db_path, "rb").read()
  respond("days=30", db_path)
  assert open(db_path, "rb").read() == before


def test_http_route_needs_a_session_and_reads_only(tmp_path, db_path):
  owner = GalaxyAccessOwner(tmp_path / "access")
  assert owner.configure("test-password", lambda: True)
  monitor = SimpleNamespace(sample=dict)
  server = make_server(port=0, monitor=monitor, owner=owner)
  worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
  worker.start()
  try:
    def request(path, *, method="GET", headers=None, body=None):
      connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
      try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read(), dict(response.getheaders())
      finally:
        connection.close()

    assert request("/api/system/history")[0] == 401
    origin = f"http://127.0.0.1:{server.server_port}"
    status, _, headers = request("/api/auth/login", method="POST", headers={"Content-Type": "application/json", "Origin": origin},
                                 body='{"password":"test-password"}')
    assert status == 200
    auth = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
    with mock.patch.object(dh, "default_db_path", lambda: db_path), mock.patch.object(dh.time, "time", lambda: NOW):
      status, body, headers = request("/api/system/history?days=7", headers=auth)
      assert status == 200 and json.loads(body)["samples"]
      assert headers["Cache-Control"] == "no-store"
      assert request("/api/system/history?days=0", headers=auth)[0] == 400
      assert request("/api/system/history", method="POST", headers={**auth, "Origin": origin}, body="{}")[0] in (404, 405)
      assert request("/api/system/history", headers={**auth, "Host": "other.example"})[0] == 403
  finally:
    server.shutdown()
    server.server_close()
    worker.join(2)
