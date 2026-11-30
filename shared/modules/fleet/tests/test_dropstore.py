"""Dropping the store and staying in the fleet (fleet.dropstore): what a
node that becomes its fleet's lead does with its replication to the former
lead. The queue is respected like ``fleet leave``; the key, certificate,
root and lead list stay; measurements are never touched."""

import io
import json

import pytest
from fakenodeinflux import ADMIN_TOKEN, FakeInflux
from test_dataplane import ENV, WRITE_TOKEN, make
from test_leave_data import replicating

from fleet import dropstore, layout
from fleet import statefile as sf
from fakelead import NODE


@pytest.fixture
def paths(tmp_path):
    return layout.node_paths(tmp_path / "state")


@pytest.fixture(autouse=True)
def node_env(monkeypatch):
    monkeypatch.setenv("FLEET_NODE_ID", NODE)
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)


def run(paths, db, *args):
    out, err = io.StringIO(), io.StringIO()
    code = dropstore.main(list(args), stdout=out, stderr=err, paths=paths, influx_http=db)
    return code, json.loads(out.getvalue()), err.getvalue()


def test_a_drained_store_is_dropped_and_the_enrollment_stays(paths):
    lead, db = replicating(paths)
    sf.write_object(paths.enrollment, dict(sf.read_object(paths.enrollment),
                                           seed_requested={"since": "x"}))
    paths.seed.write_text("{}")
    code, result, err = run(paths, db, "--drained")
    assert code == 0 and result == {"dropped": True}
    assert not db.replications and not db.remotes
    e = sf.read_object(paths.enrollment)
    assert "store" not in e and "seed_requested" not in e and e["node_id"] == NODE
    assert e["lead_endpoints"]
    for kept in (paths.key, paths.chain, paths.root_cert):
        assert kept.exists()
    assert not paths.store_token.exists() and not paths.seed.exists()
    assert not db.made("DELETE", "/api/v2/buckets") and not db.made("POST", "/api/v2/delete")
    assert not lead.calls  # the lead is not asked anything
    assert WRITE_TOKEN not in err and ADMIN_TOKEN not in err


def test_data_still_queued_changes_nothing_without_force(paths):
    _lead, db = replicating(paths)
    db.the_replication()["remainingBytesToBeSynced"] = 3 << 20
    code, result, err = run(paths, db)
    assert code == 1 and result == {"dropped": False} and "3.0 MiB" in err
    assert db.replications and "store" in sf.read_object(paths.enrollment)
    code, _result, err = run(paths, db, "--force")
    assert code == 0 and not db.replications and "dropped from its queue" in err


def test_influxdb_away_changes_nothing(paths):
    _lead, db = replicating(paths)
    db.down = True
    code, result, err = run(paths, db, "--drained")
    assert code == 1 and "store" in sf.read_object(paths.enrollment)
    assert "Nothing was changed" in err


def test_a_node_not_enrolled_is_refused(paths):
    code, result, err = run(paths, FakeInflux())
    assert code == 1 and result == {"dropped": False} and "not enrolled" in err


def test_the_agent_sets_up_no_replication_afterwards(paths):
    lead, db = replicating(paths)
    run(paths, db, "--drained")
    make(paths, lead, db).step()
    assert not db.replications and not db.remotes
