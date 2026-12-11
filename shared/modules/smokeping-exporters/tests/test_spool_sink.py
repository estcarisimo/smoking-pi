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
