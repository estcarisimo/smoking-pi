"""netmeter on a probe with no store: its points go to the spool, and it
needs no InfluxDB setting to get there."""

import main
from common.spool import Spool


def test_with_no_store_the_points_go_to_the_spool(tmp_path):
    path = tmp_path / "spool" / "measurements.db"
    write = main.influx_writer({"MEASUREMENT_SINK": "spool", "SPOOL_PATH": str(path)})
    interval = {"t": 1765000000, "seconds": 60.0,
                "services": {"smokeping": {"kind": "host", "rx": 1000, "tx": 2000}},
                "internet": {"rx": 5000, "tx": 6000}}
    import meter
    write(meter.points(interval))
    body = b"\n".join(b.body for b in Spool(str(path)).peek(1 << 20)).decode()
    assert body.splitlines() == [p.to_line_protocol() for p in meter.points(interval)]


def test_without_the_sink_nothing_changes():
    assert main.influx_writer({}) is None  # no InfluxDB settings: the state file only
