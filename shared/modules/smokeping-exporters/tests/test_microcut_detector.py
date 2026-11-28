"""microcut_detector: one write per cycle, the same cpe_latency points.

No fping and no InfluxDB: the probe is a function argument, and the
WriteApi is a real SYNCHRONOUS one whose HTTP POST is captured.
"""

import pathlib
import sys

import pytest
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS
from influxdb_client.rest import ApiException
from urllib3.exceptions import NewConnectionError

MODULE_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE_DIR))

import microcut_detector as mc  # noqa: E402

STATE = {"ipv4": "192.0.2.1", "ipv6": "2001:db8::1"}
RESULTS = {
    "192.0.2.1": {"median": 2.1, "loss": 4.0, "min": 1.5, "max": 9.25, "jitter": 1.234,
                  "pings": [1.5, 2.1, 9.25], "total": 50, "lost": 2},
    # Everything lost: the shape probe() returns with no RTT at all.
    "2001:db8::1": {"median": 0.0, "loss": 100.0, "min": 0.0, "max": 0.0, "jitter": 0.0,
                    "pings": [], "total": 50, "lost": 50},
}


def legacy_point(ip, protocol, data, ts):
    """The point write_result() built before batching (origin/main 3e51278),
    with its time.time() made an argument."""
    pt = (
        Point("cpe_latency")
        .tag("target", ip)
        .tag("protocol", protocol)
        .tag("category", "cpe")
        .field("median", data["median"])
        .field("loss", data["loss"])
        .field("min", data["min"])
        .field("max", data["max"])
        .field("jitter", data["jitter"])
        .time(ts, WritePrecision.S)
    )
    for i, rtt in enumerate(data["pings"], 1):
        pt.field(f"ping{i}", rtt)
    return pt


class Capture:
    def __init__(self, down=False, refuse=False):
        client = InfluxDBClient(url="http://influx.invalid:8086", token="t", org="o")
        self.api = client.write_api(write_options=SYNCHRONOUS)
        self.api._post_write = self._post
        self.posts = []
        self.down = down
        self.refuse = refuse

    def _post(self, _async_req, bucket, org, body, precision, **kwargs):
        if self.down:
            raise NewConnectionError(None, "refused")
        if self.refuse:
            raise ApiException(status=400, reason="Bad Request")
        self.posts.append((precision, body.decode().split("\n")))

    def writer(self, **kw):
        return mc.CycleWriter(lambda pts: self.api.write(bucket="b", record=pts), **kw)


class Clock:
    """Each probe takes ten seconds, as a 10 s window does."""

    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def probe(self, ip, ipv6=False):
        self.t += 10
        return RESULTS[ip]


def test_one_request_per_cycle_with_the_old_points():
    cap = Capture()
    clock = Clock(1_700_000_000)
    assert mc.run_cycle(STATE, cap.writer(), clock.probe, clock) == 2
    assert len(cap.posts) == 1
    precision, lines = cap.posts[0]
    assert precision == "s"
    # Each point keeps the second its probe finished, as when each was
    # written on its own the moment it was measured.
    assert lines == [
        legacy_point("192.0.2.1", "ipv4", RESULTS["192.0.2.1"], 1_700_000_010)
        .to_line_protocol(),
        legacy_point("2001:db8::1", "ipv6", RESULTS["2001:db8::1"], 1_700_000_020)
        .to_line_protocol(),
    ]


def test_ipv4_only_is_one_point_one_request():
    cap = Capture()
    clock = Clock(1_700_000_000)
    assert mc.run_cycle({"ipv4": "192.0.2.1"}, cap.writer(), clock.probe, clock) == 1
    assert len(cap.posts) == 1 and len(cap.posts[0][1]) == 1


def test_no_result_no_request():
    cap = Capture()
    clock = Clock(1_700_000_000)
    assert mc.run_cycle(STATE, cap.writer(), lambda ip, ipv6=False: None, clock) == 0
    assert cap.posts == []


def test_a_failed_cycle_is_sent_with_the_next():
    cap = Capture(down=True)
    writer = cap.writer()
    clock = Clock(1_700_000_000)
    mc.run_cycle(STATE, writer, clock.probe, clock)
    assert cap.posts == [] and len(writer.held) == 2
    cap.down = False
    clock.t += 10                      # the idle part of a 30 s cycle
    mc.run_cycle(STATE, writer, clock.probe, clock)
    assert len(cap.posts) == 1
    assert len(cap.posts[0][1]) == 4   # the held two, then this cycle's two
    assert writer.held == []


def test_a_refused_batch_is_dropped_not_held():
    """Held, a batch InfluxDB refuses would sink every later good point
    with it until it aged out."""
    cap = Capture(refuse=True)
    writer = cap.writer()
    clock = Clock(1_700_000_000)
    mc.run_cycle(STATE, writer, clock.probe, clock)
    assert writer.held == []
    cap.refuse = False
    clock.t += 10
    mc.run_cycle(STATE, writer, clock.probe, clock)
    assert len(cap.posts) == 1 and len(cap.posts[0][1]) == 2


@pytest.mark.parametrize("status", [429, 500, 503])
def test_overload_and_server_errors_are_held(status):
    cap = Capture()
    cap.api._post_write = lambda *a, **k: (_ for _ in ()).throw(
        ApiException(status=status, reason="x"))
    writer = cap.writer()
    clock = Clock(1_700_000_000)
    mc.run_cycle(STATE, writer, clock.probe, clock)
    assert len(writer.held) == 2


def test_held_points_age_out_so_an_outage_holds_no_backlog():
    cap = Capture(down=True)
    writer = cap.writer()
    clock = Clock(1_700_000_000)
    for _ in range(30):                # 15 minutes of 30 s cycles, InfluxDB down
        mc.run_cycle(STATE, writer, clock.probe, clock)
        clock.t += 10
    # At most HOLD_SECONDS of points, i.e. what the batching writer retried.
    assert len(writer.held) <= 2 * (mc.HOLD_SECONDS // 30 + 1)
    assert min(ts for ts, _ in writer.held) >= clock.t - 10 - mc.HOLD_SECONDS


@pytest.mark.parametrize("missing", ["INFLUX_URL", "INFLUX_TOKEN", "INFLUX_ORG",
                                     "INFLUX_BUCKET"])
def test_main_refuses_without_settings(monkeypatch, missing):
    for name in ("INFLUX_URL", "INFLUX_TOKEN", "INFLUX_ORG", "INFLUX_BUCKET"):
        monkeypatch.setattr(mc, name, None if name == missing else "x")
    assert mc.main() == 1
