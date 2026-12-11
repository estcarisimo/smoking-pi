"""Exporters told MEASUREMENT_SINK=spool: real influxdb_client Points land
in the spool as the lines InfluxDB would have received, and a full spool is
a failed write, not a silent drop."""

import pathlib
import sys

from influxdb_client import Point, WritePrecision

MODULE_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE_DIR))

import rrd2influx  # noqa: E402
import uplink_traffic  # noqa: E402
from common import spool  # noqa: E402
from common.spool import Spool, SpoolWriteApi  # noqa: E402

INFLUX_ENV = {"INFLUX_URL": "http://127.0.0.1:1", "INFLUX_TOKEN": "t",
              "INFLUX_ORG": "o", "INFLUX_BUCKET": "smokeping"}


def test_an_exporter_told_spool_writes_the_spool(tmp_path, monkeypatch):
    path = tmp_path / "measurements.db"
    for key, value in {**INFLUX_ENV, "MEASUREMENT_SINK": "spool",
                       "SPOOL_PATH": str(path)}.items():
        monkeypatch.setenv(key, value)
    point = uplink_traffic.point_for({"interface": "wlan0", "rx": 10, "tx": 20,
                                      "seconds": 300.0, "t": 1_765_000_000})

    # The InfluxDB address is a closed port: a write that went there would raise.
    uplink_traffic.influx_writer()([point])

    (batch,) = Spool(str(path)).peek(1 << 20)
    assert batch.body.decode() == point.to_line_protocol()
    assert (batch.precision, batch.first_ts) == ("s", 1_765_000_000)


def test_a_full_spool_leaves_rrd2influx_state_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(rrd2influx.time, "sleep", lambda s: None)
    api = SpoolWriteApi(Spool(str(tmp_path / "m.db"), max_bytes=0))
    point = (Point("latency").tag("target", "a").field("median", 0.01)
             .time(1_765_000_000, WritePrecision.S))
    state = {"a.rrd": 1_764_999_700}

    up, written = rrd2influx.flush(api, "smokeping", [("a.rrd", [point], 1_765_000_000)],
                                   state)

    # Not taken: the same window is read from the RRD again next cycle.
    assert (up, written) == (False, 0)
    assert state == {"a.rrd": 1_764_999_700}
    assert api.spool.stats().refused_writes == rrd2influx.WRITE_RETRIES


def spool_api(tmp_path):
    return spool.write_api(None, env={"MEASUREMENT_SINK": "spool",
                                      "SPOOL_PATH": str(tmp_path / "s.db")})


def no_influx():
    raise AssertionError("a probe with no store asked InfluxDB")


def test_a_public_address_change_across_a_restart_is_marked(tmp_path):
    import public_ip

    api = spool_api(tmp_path)
    before = public_ip.Public(family="ipv4", ip="198.51.100.7", asn=64500)
    tracker = public_ip.ChangeTracker(spool.recall(api, "public_ip", no_influx) or {})
    tracker.written(before)
    spool.remember(api, "public_ip", tracker.last)

    again = spool_api(tmp_path)
    after = public_ip.ChangeTracker(spool.recall(again, "public_ip", no_influx) or {})
    moved = public_ip.Public(family="ipv4", ip="203.0.113.9", asn=64501)
    assert after.previous_for(moved) == before.key()


def test_a_resolver_change_across_a_restart_is_marked(tmp_path):
    import resolver_identity as ri

    api = spool_api(tmp_path)
    tracker = ri.ChangeTracker(spool.recall(api, "resolver_identity", no_influx) or {})
    first = ri.Resolver(path="router", via="192.0.2.53", egress=["192.0.2.10"],
                        owners=[(15169, "GOOGLE")])
    tracker.written(first, False)
    spool.remember(api, "resolver_identity", tracker.last)

    again = ri.ChangeTracker(spool.recall(spool_api(tmp_path), "resolver_identity",
                                          no_influx) or {})
    moved = ri.Resolver(path="router", via="192.0.2.53", egress=["192.0.2.11"],
                        owners=[(13335, "CLOUDFLARENET")])
    assert again.previous_for(moved) == "AS15169 GOOGLE"
    assert again.previous_for(first) is None


def test_an_uplink_change_across_a_restart_is_marked(tmp_path):
    import wifi_link

    api = spool_api(tmp_path)
    tracker = wifi_link.UplinkTracker((spool.recall(api, "wifi_link", no_influx)
                                       or {}).get("interface"))
    tracker.written(wifi_link.Uplink("eth0", "wired", 4), 1000.0)
    spool.remember(api, "wifi_link", {"interface": tracker.last})

    kept = spool.recall(spool_api(tmp_path), "wifi_link", no_influx)
    again = wifi_link.UplinkTracker(kept["interface"])
    point = again.due(wifi_link.Uplink("wlan0", "wireless", 4), 2000.0)
    assert 'previous="eth0"' in point.to_line_protocol()
