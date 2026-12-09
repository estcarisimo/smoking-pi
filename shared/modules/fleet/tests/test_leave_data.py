"""Leaving with a replication: wait for the queue (fleet.drain), then the
replication, the remote, the credentials, in that order; ``--force``
skips the wait; local measurements are never touched. And a seed run
from a ``start_seed`` directive, end to end in the agent."""

import io
import json

import pytest
from fakenodeinflux import ADMIN_TOKEN, FakeInflux
from fakelead import LEAD, NODE, FakeLead, enrolled
from test_dataplane import ENV, WRITE_TOKEN, make, store

from fleet import drain, layout, leave, nodeinflux, protocol
from fleet import statefile as sf


@pytest.fixture
def paths(tmp_path):
    return layout.node_paths(tmp_path / "state")


@pytest.fixture(autouse=True)
def node_env(monkeypatch):
    monkeypatch.setenv("FLEET_NODE_ID", NODE)
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)


def replicating(paths):
    """A node joined with a store, its replication set up by the agent."""
    lead = FakeLead()
    lead.serve_all(LEAD)
    lead.serve_enroll(LEAD, store=store())
    enrolled(paths, lead)
    db = FakeInflux()
    make(paths, lead, db).step()
    assert db.replications
    lead.calls.clear()
    return lead, db


def run_leave(paths, lead, db, *args):
    out, err = io.StringIO(), io.StringIO()
    code = leave.main(list(args), stdout=out, stderr=err, transport=lead, paths=paths,
                      influx_http=db)
    return code, json.loads(out.getvalue()), err.getvalue()


def test_a_drained_queue_leaves_in_order_and_keeps_the_measurements(paths):
    lead, db = replicating(paths)
    db.calls.clear()
    code, result, err = run_leave(paths, lead, db, "--drained")
    assert code == 0 and result == {"left": True, "told_lead": True}
    (call,) = lead.to("/fleet/leave")
    assert call.body["drained"] is True and call.body["remaining_bytes"] == 0
    assert [c.path.split("/")[3] for c in db.made("DELETE", "/api/v2/")] == [
        "replications", "remotes"]
    assert not db.made("DELETE", "/api/v2/buckets") and not db.made("POST",
                                                                    "/api/v2/delete")
    assert not paths.enrollment.exists() and not paths.store_token.exists()


def test_data_still_queued_refuses_without_force(paths):
    lead, db = replicating(paths)
    db.the_replication()["remainingBytesToBeSynced"] = 3 << 20
    code, result, err = run_leave(paths, lead, db)  # the agent was not running
    assert code == 1 and result["left"] is False
    assert "3.0 MiB" in err and "--force" in err
    assert db.replications and paths.enrollment.exists() and not lead.to("/fleet/leave")
    # What the command's wait saw counts the same way.
    code, _, _ = run_leave(paths, lead, db, "--remaining", "4096")
    assert code == 1 and db.replications


def test_force_leaves_with_the_queue_and_says_what_was_dropped(paths):
    lead, db = replicating(paths)
    code, result, err = run_leave(paths, lead, db, "--force", "--remaining", "4096")
    assert code == 0 and result["told_lead"] is True
    body = lead.to("/fleet/leave")[0].body
    assert body["drained"] is False and body["remaining_bytes"] == 4096
    assert not db.replications and not db.remotes
    assert "dropped from the queue" in err and "stay in this node's own data" in err


def test_influxdb_away_keeps_everything_unless_forced(paths):
    lead, db = replicating(paths)
    db.down = True
    code, _, err = run_leave(paths, lead, db, "--drained")
    assert code == 1 and paths.enrollment.exists() and "Nothing was removed" in err
    code, result, err = run_leave(paths, lead, db, "--drained", "--force")
    assert code == 0 and result["left"] is True and "smoking-pi-fleet" in err


def test_a_revoked_node_leaving_removes_any_replication_left(paths):
    lead, db = replicating(paths)

    e = sf.read_object(paths.enrollment)
    sf.write_object(paths.enrollment, dict(e, revoked={"at": "x", "reason": "operator"}))
    code, result, _ = run_leave(paths, lead, db)
    assert code == 0 and not db.replications and not db.remotes


def test_leaving_says_nothing_secret(paths):
    lead, db = replicating(paths)
    code, result, err = run_leave(paths, lead, db, "--force", "--remaining", "10")
    assert WRITE_TOKEN not in err + json.dumps(result) and ADMIN_TOKEN not in err


# -- drain ------------------------------------------------------------------------------


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def ix(db):
    return nodeinflux.Influx("http://influxdb:8086", protocol.Secret(ADMIN_TOKEN), "smokeping",
                         "smokeping", db)


def test_drain_waits_for_zero_and_shows_progress(paths):
    _, db = replicating(paths)
    rep = db.the_replication()
    left = iter([5 << 20, 5 << 20, 2 << 20, 0])

    real = db._route

    def route(method, path, query, data):
        if path == "/api/v2/replications" and method == "GET":
            rep["remainingBytesToBeSynced"] = next(left)
        return real(method, path, query, data)

    db._route = route
    clock = Clock()
    out, err = io.StringIO(), io.StringIO()
    code = drain.main(["--timeout", "60"], stdout=out, stderr=err, influx=ix(db),
                      sleep=clock.sleep, clock=clock)
    assert code == 0 and json.loads(out.getvalue()) == {
        "drained": True, "remaining_bytes": 0, "replication": True}
    lines = err.getvalue().splitlines()
    assert lines[0].startswith("  5.0 MiB still to send") and len(lines) == 3
    assert "reached the store" in lines[-1]


def test_drain_gives_up_at_the_timeout(paths):
    _, db = replicating(paths)
    db.the_replication().update(remainingBytesToBeSynced=1000, latestResponseCode=0,
                                latestErrorMessage="Post: EOF")
    clock = Clock()
    out, err = io.StringIO(), io.StringIO()
    code = drain.main(["--timeout", "10"], stdout=out, stderr=err, influx=ix(db),
                      sleep=clock.sleep, clock=clock)
    assert code == 1 and json.loads(out.getvalue())["remaining_bytes"] == 1000
    assert "cannot be reached" in err.getvalue() and clock.t <= 12


def test_drain_with_no_replication_is_immediately_done():
    out = io.StringIO()
    assert drain.main([], stdout=out, stderr=io.StringIO(), influx=ix(FakeInflux())) == 0
    assert json.loads(out.getvalue())["replication"] is False


# -- a seed, from the directive ---------------------------------------------------------


def test_a_start_seed_directive_runs_and_is_reported_in_heartbeats(paths):
    lead, db = replicating(paths)
    a = make(paths, lead, db)
    a.step()
    lead.directives.append([{"id": "s1", "type": "start_seed",
                             "since": "2026-11-01T00:00:00Z", "until": "2026-11-01T02:00:00Z",
                             "max_bytes_per_second": 4096}])
    a.clock.advance(61)
    a.step()
    a.seeder.step()
    a.seeder.step()
    a.seeder.step()
    a.clock.advance(61)
    a.step()
    body = lead.to("/fleet/heartbeat")[-1].body
    assert body["directive_results"] == [{"id": "s1", "status": "done"}]
    assert body["seed"]["state"] == "done" and body["seed"]["cursor"] == "2026-11-01T02:00:00Z"
    assert len(db.queries) == 2
    assert a.report()["data"]["seed"]["rate"] == 4096


def test_told_the_lead_but_influxdb_away_says_where_things_stand(paths):
    lead, db = replicating(paths)
    real = db.open
    calls = {"n": 0}

    def flaky(method, url, headers, body):
        # Answers the queue check, then goes away before the deletion.
        if method == "DELETE" or calls["n"] > 3:
            raise ConnectionRefusedError()
        calls["n"] += 1
        return real(method, url, headers, body)

    db.open = flaky
    code, result, err = run_leave(paths, lead, db, "--drained")
    assert code == 1 and result == {"left": False, "told_lead": True}
    assert "already has this node as left" in err and "fleet leave' again" in err
    assert paths.enrollment.exists()


def test_an_unreported_queue_size_is_unknown_not_empty(paths):
    lead, db = replicating(paths)
    del db.the_replication()["remainingBytesToBeSynced"]
    code, result, err = run_leave(paths, lead, db)
    assert code == 1 and "does not say how much is queued" in err and db.replications
    clock = Clock()
    out = io.StringIO()
    code = drain.main(["--timeout", "4"], stdout=out, stderr=io.StringIO(), influx=ix(db),
                      sleep=clock.sleep, clock=clock)
    assert code == 1 and json.loads(out.getvalue())["drained"] is False


def test_drain_says_none_yet_for_a_replication_that_has_sent_nothing(paths):
    _, db = replicating(paths)
    db.the_replication()["remainingBytesToBeSynced"] = 10
    clock = Clock()
    err = io.StringIO()
    drain.main(["--timeout", "0"], stdout=io.StringIO(), stderr=err, influx=ix(db),
               sleep=clock.sleep, clock=clock)
    assert "last answer: none yet" in err.getvalue()
