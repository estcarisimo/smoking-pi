"""A probe with no store (MEASUREMENT_SINK=spool): the settings, and drain,
leave and dropstore defined on the spool, with no InfluxDB on the node."""

import io
import json

import pytest
from common.spool import Spool, SpoolWriteApi
from fakelead import NODE, enrolled

from fleet import drain, dropstore, layout, leave, settings


class P:
    write_precision = "s"

    def __init__(self, line):
        self.line = line

    def to_line_protocol(self):
        return self.line


@pytest.fixture
def paths(tmp_path):
    return layout.node_paths(tmp_path / "state")


@pytest.fixture
def spool(tmp_path, monkeypatch):
    path = tmp_path / "s.db"
    monkeypatch.setenv("FLEET_NODE_ID", NODE)
    monkeypatch.setenv("MEASUREMENT_SINK", "spool")
    monkeypatch.setenv("SPOOL_PATH", str(path))
    return Spool(str(path))


def put(s, n=1):
    api = SpoolWriteApi(s)
    for i in range(n):
        api.write(bucket="b", record=P(f"m x={i} {1765000000 + i}"))


def run(mod, *args, **kw):
    out, err = io.StringIO(), io.StringIO()
    code = mod.main(list(args), stdout=out, stderr=err, **kw)
    return code, json.loads(out.getvalue()), err.getvalue()


def test_spool_mode_needs_no_influxdb_settings(tmp_path):
    data = settings.load_data({"MEASUREMENT_SINK": "spool", "COMPOSE_PROFILES": "fleet"})
    assert data.capable and data.spool and data.spool_path == "/spool/measurements.db"
    assert not settings.load_data({"COMPOSE_PROFILES": "fleet"}).spool


def test_an_unknown_sink_is_not_capable_and_says_why():
    data = settings.load_data({"MEASUREMENT_SINK": "kafka"})
    assert not data.capable and "MEASUREMENT_SINK" in data.why_not


def test_drain_waits_for_the_spool(spool):
    put(spool)
    code, result, err = run(drain, "--timeout", "0", sleep=lambda s: None)
    assert code == 1 and result["drained"] is False and result["spool"] is True
    assert result["remaining_bytes"] > 0 and "spool still to send" in err
    spool.ack([b.id for b in spool.peek(1 << 20)])
    code, result, _ = run(drain, "--timeout", "0", sleep=lambda s: None)
    assert code == 0 and result == {"drained": True, "remaining_bytes": 0,
                                    "replication": False, "spool": True}


def test_drain_ignores_dead_letters(spool):
    put(spool)
    spool.dead_letter([spool.peek(1)[0].id], 400)
    code, result, _ = run(drain, "--timeout", "0", sleep=lambda s: None)
    assert code == 0 and result["drained"] is True


def test_leave_refuses_with_rows_unsent_and_keeps_them_with_force(paths, spool):
    lead = enrolled(paths)
    put(spool, 3)
    code, result, err = run(leave, transport=lead, paths=paths)
    assert code == 1 and result == {"left": False, "told_lead": False}
    assert "spool" in err and lead.to("/fleet/leave") == []
    code, result, err = run(leave, "--force", transport=lead, paths=paths)
    assert code == 0 and result["left"] is True
    (call,) = lead.to("/fleet/leave")
    assert call.body["drained"] is False and call.body["remaining_bytes"] > 0
    assert spool.stats().batches == 3  # never deleted
    assert "stay in this node's spool" in err


def test_leave_with_an_empty_spool_is_drained(paths, spool):
    lead = enrolled(paths)
    code, result, _ = run(leave, transport=lead, paths=paths)
    assert code == 0 and result["told_lead"] is True
    assert lead.to("/fleet/leave")[0].body["drained"] is True


def test_dropstore_refuses_a_probe_with_no_store(paths, spool):
    enrolled(paths)
    before = paths.enrollment.read_bytes()
    code, result, err = run(dropstore, paths=paths)
    assert code == 1 and result == {"dropped": False} and "cannot become a lead" in err
    assert paths.enrollment.read_bytes() == before


def test_leave_force_with_an_unreadable_spool_never_says_drained(paths, tmp_path, monkeypatch):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"\x07" * 8192)
    monkeypatch.setenv("FLEET_NODE_ID", NODE)
    monkeypatch.setenv("MEASUREMENT_SINK", "spool")
    monkeypatch.setenv("SPOOL_PATH", str(bad))
    lead = enrolled(paths)
    code, _result, err = run(leave, transport=lead, paths=paths)
    assert code == 1 and "cannot be read" in err and lead.to("/fleet/leave") == []
    code, result, _err = run(leave, "--force", transport=lead, paths=paths)
    assert code == 0 and result["left"] is True
    assert lead.to("/fleet/leave")[0].body["drained"] is False
