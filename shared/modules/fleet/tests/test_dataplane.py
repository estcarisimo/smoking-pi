"""The node's data plane: the remote and the replication on its InfluxDB
(created, left alone, repointed in place, torn down in order), what a
heartbeat says about them, revocation, a node without InfluxDB, and the
two tokens never showing anywhere."""

import io
import json
import logging
import random
from email.message import Message

import pytest
from fakenodeinflux import ADMIN_TOKEN, BUCKET_ID, ORG_ID, FakeInflux, FakeStore
from fakelead import LEAD, NODE, FakeLead, enrolled, now

from fleet import (agent, dataplane, forwarder, layout, nodeinflux, nodestate, protocol,
                   settings, statefile)
from fleet.forwarder import Nowhere, Route

STORE_ID = "a5e1e000-0000-4000-8000-0000000000b1"
STORE2_ID = "a5e1e000-0000-4000-8000-0000000000b2"
WRITE_TOKEN = "SENTINEL-WRITE-TOKEN-7f3e"
WRITE_TOKEN2 = "SENTINEL-WRITE-TOKEN-2222"
CERT = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
ENV = {"SMOKING_PI_VERSION": "2.56.0", "COMPOSE_PROFILES": "influxdb,mcp,fleet",
       "TSDB_TYPE": "influxdb", "INFLUX_TOKEN": ADMIN_TOKEN, "INFLUX_ORG": "smokeping",
       "INFLUX_BUCKET": "smokeping", "INFLUX_URL": "http://influxdb:8086"}


def store(store_id=STORE_ID, url=LEAD + "/fleet/store", org="f1fa537058857594",
          bucket="9270c06460e70461", token=WRITE_TOKEN, size=None):
    return protocol.StoreDescriptor(
        store_id=store_id, url=url, org_id=org, bucket_id=bucket,
        bucket_name=f"node-{NODE}", write_token=protocol.Secret(token), ca_pem=CERT,
        max_queue_bytes=size)


class Clock:
    def __init__(self, offset=61.0):
        self.t = now().timestamp() + offset

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


@pytest.fixture
def paths(tmp_path):
    return layout.node_paths(tmp_path / "state")


def joined(paths, descriptor=None):
    lead = FakeLead()
    lead.serve_all(LEAD)
    lead.serve_enroll(LEAD, store=descriptor)
    return enrolled(paths, lead)


def make(paths, lead, db, clock=None, env=ENV, up=None):
    cfg = settings.load({"FLEET_NODE_ID": NODE})
    return agent.Agent(cfg, paths, lead, clock=clock or Clock(), rng=random.Random(7),
                       env=env, influx_http=db, upstream=up or FakeStore(),
                       seed_sleep=lambda s: False)


def enrollment(paths):
    return statefile.read_object(paths.enrollment)


# -- settings --------------------------------------------------------------------


def test_data_settings_default_and_validate():
    d = settings.load_data(ENV)
    assert d.capable and d.queue_bytes == 256 << 20 and d.seed_bytes_per_second == 64 << 10
    assert repr(d.token) == "Secret('<redacted>')" and ADMIN_TOKEN not in repr(d)
    d = settings.load_data(dict(ENV, FLEET_SEED_KIBPS="8"))
    assert d.seed_bytes_per_second == 8192
    d = settings.load_data(dict(ENV, FLEET_SEED_KIBPS="lots"))
    assert d.seed_bytes_per_second == 64 << 10 and d.problems == (
        "FLEET_SEED_KIBPS: a whole number from 8 to 1048576",)
    ch = settings.load_data(dict(ENV, TSDB_TYPE="clickhouse", COMPOSE_PROFILES="clickhouse"))
    assert not ch.capable and "ClickHouse" in ch.why_not
    assert not settings.load_data(dict(ENV, INFLUX_TOKEN="")).capable


# -- the plane on its own --------------------------------------------------------------


def plane(db, **env):
    data = settings.load_data(dict(ENV, **env))
    return dataplane.DataPlane(data, nodeinflux.Influx(data.influx_url, data.token, data.org,
                                                   data.bucket, db), lambda: 1000.0)


def store_dict(s):
    d = protocol.redacted(s)
    d.pop("write_token")
    return d


def test_applying_a_store_creates_a_remote_to_the_forwarder_and_a_replication():
    db = FakeInflux()
    out = plane(db).apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    assert out.kind == "created"
    rem, rep = db.the_remote(), db.the_replication()
    assert rem["name"] == rep["name"] == "smoking-pi-fleet"
    assert rem["remoteURL"] == "http://fleet-agent:8186"
    assert rem["remoteOrgID"] == "f1fa537058857594" and rem["orgID"] == ORG_ID
    assert rem["remoteAPIToken"] == WRITE_TOKEN and rem["allowInsecureTLS"] is False
    assert rep["remoteID"] == rem["id"] and rep["localBucketID"] == BUCKET_ID
    assert rep["remoteBucketID"] == "9270c06460e70461"
    assert rep["maxQueueSizeBytes"] == 256 << 20 and rep["dropNonRetryableData"] is True


def test_the_descriptors_queue_size_wins_over_the_default():
    db = FakeInflux()
    plane(db).apply(store_dict(store(size=2 << 30)), protocol.Secret(WRITE_TOKEN))
    assert db.the_replication()["maxQueueSizeBytes"] == 2 << 30


def test_applying_again_changes_nothing_but_the_token_it_cannot_read_back():
    db = FakeInflux()
    p = plane(db)
    p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    rep_id = db.the_replication()["id"]
    db.calls.clear()
    out = p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    assert out.kind == "unchanged" and out.replication_id == rep_id
    assert not db.made("POST", "/api/v2/") and not db.made("DELETE", "/api/v2/")
    assert [c.path for c in db.made("PATCH", "/api/v2/")] == [
        "/api/v2/remotes/" + db.the_remote()["id"]]


def test_a_new_store_repoints_in_place_and_keeps_the_queue():
    db = FakeInflux()
    p = plane(db)
    p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    rep_id = db.the_replication()["id"]
    db.the_replication()["remainingBytesToBeSynced"] = 5000  # queued for the old store
    out = p.apply(store_dict(store(STORE2_ID, url="https://lead2.example/fleet/store",
                                   org="2" * 16, bucket="3" * 16)),
                  protocol.Secret(WRITE_TOKEN2))
    assert out.kind == "updated"
    assert not db.made("DELETE", "/api/v2/") and len(db.made("POST", "/api/v2/")) == 2
    rep, rem = db.the_replication(), db.the_remote()
    assert rep["id"] == rep_id and rep["remoteBucketID"] == "3" * 16
    assert rep["remainingBytesToBeSynced"] == 5000
    assert rem["remoteOrgID"] == "2" * 16 and rem["remoteAPIToken"] == WRITE_TOKEN2


def test_a_store_on_this_same_influxdb_sets_nothing_up():
    db = FakeInflux()
    p = plane(db)
    p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    out = p.apply(store_dict(store(org=ORG_ID)), protocol.Secret(WRITE_TOKEN))
    assert out.kind == "local" and not db.remotes and not db.replications


def test_teardown_deletes_the_replication_before_the_remote():
    db = FakeInflux()
    p = plane(db)
    p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    db.calls.clear()
    p.teardown()
    assert [c.path.split("/")[3] for c in db.made("DELETE", "/api/v2/")] == [
        "replications", "remotes"]
    assert not db.remotes and not db.replications
    p.teardown()  # nothing left: nothing to do, no error


def test_replication_state_maps_influxdbs_fields_and_infers_a_full_queue():
    db = FakeInflux()
    p = plane(db)
    p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    rep = db.the_replication()
    rep.update(remainingBytesToBeSynced=1234, latestResponseCode=401,
               latestErrorMessage="invalid response code 401,\nmust be 204: 401 Unauthorized")
    seen = p.look()
    st = p.state(STORE_ID, seen)
    assert (st.remaining_bytes, st.latest_response_code, st.max_queue_bytes) == (
        1234, 401, 256 << 20)
    assert st.latest_error == "invalid response code 401, must be 204: 401 Unauthorized"
    assert st.queue_full_seen is False and st.queue_full_last_at is None
    rep["remainingBytesToBeSynced"] = (256 << 20) - (1 << 20)  # within 2 %
    st = p.state(STORE_ID, p.look())
    assert st.queue_full_seen is True and st.queue_full_last_at == "1970-01-01T00:16:40Z"
    rep["remainingBytesToBeSynced"] = 0
    # Not acknowledged yet (the heartbeat failed): still reported.
    assert p.state(STORE_ID, p.look()).queue_full_seen is True
    p.acknowledged()
    st = p.state(STORE_ID, p.look())
    assert st.queue_full_seen is False  # reported and answered, then reset
    protocol.decode(protocol.ReplicationState, protocol.encode(st))  # valid on the wire


def test_clean_error_keeps_one_line_of_at_most_512_characters():
    assert dataplane.clean_error("") is None
    assert dataplane.clean_error("a\x00b c") == "a b c"
    assert len(dataplane.clean_error("x" * 2000)) == 512


def test_influxdb_errors_are_literal_and_never_echo_a_body():
    db = FakeInflux(fail={("POST", "/api/v2/remotes"): 422})
    with pytest.raises(nodeinflux.InfluxError) as err:
        plane(db).apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    assert err.value.status == 422 and "no" not in err.value.reason.split()
    with pytest.raises(nodeinflux.InfluxError):
        plane(FakeInflux(down=True)).look()


# -- in the agent ----------------------------------------------------------------------


def test_an_enrolled_node_with_a_store_replicates_and_says_so(paths):
    lead = joined(paths, store())
    db = FakeInflux()
    a = make(paths, lead, db)
    a.step()
    e = enrollment(paths)
    assert e["store"]["applied"] is True and e["store"]["local"] is False
    assert isinstance(a._route, Route) and a._route.bucket_id == "9270c06460e70461"
    assert a._route.targets[0] == LEAD + "/fleet/store"
    assert a._route.tls.chain == paths.chain
    db.the_replication().update(remainingBytesToBeSynced=77, latestResponseCode=204)
    a.clock.advance(61)
    a.step()
    body = lead.to("/fleet/heartbeat")[-1].body
    assert body["store_id"] == STORE_ID
    assert body["replication"]["remaining_bytes"] == 77
    assert body["replication"]["latest_response_code"] == 204
    assert "replication" in body["inventory"]["capabilities"]
    rep = a.report()
    assert rep["data"]["applied"] is True and rep["data"]["replication"]["remaining_bytes"] == 77


def test_a_restart_finds_everything_in_place(paths):
    lead = joined(paths, store())
    db = FakeInflux()
    make(paths, lead, db).step()
    db.calls.clear()
    make(paths, lead, db).step()  # a new process: applied, so only looked at
    assert not db.made("POST", "/api/v2/remotes") and not db.made("POST",
                                                                  "/api/v2/replications")
    assert not db.made("DELETE", "/api/v2/")


def test_a_replication_lost_by_influxdb_is_set_up_again(paths):
    lead = joined(paths, store())
    db = FakeInflux()
    a = make(paths, lead, db)
    a.step()
    db.replications.clear()
    a.clock.advance(30)
    a.step()
    assert len(db.replications) == 1


def test_repoint_directive_updates_in_place_and_reports_done(paths):
    lead = joined(paths, store())
    db = FakeInflux()
    a = make(paths, lead, db)
    a.step()
    rep_id = db.the_replication()["id"]
    lead.directives.append([{"id": "rp1", "type": "repoint_store",
                             "store": protocol.encode(store(STORE2_ID, bucket="4" * 16,
                                                            token=WRITE_TOKEN2))}])
    a.clock.advance(61)
    a.step()
    assert db.the_replication()["id"] == rep_id
    assert db.the_replication()["remoteBucketID"] == "4" * 16
    assert enrollment(paths)["store"]["store_id"] == STORE2_ID
    assert enrollment(paths)["store"]["applied"] is True
    a.clock.advance(61)
    a.step()
    body = lead.to("/fleet/heartbeat")[-1].body
    assert body["directive_results"] == [{"id": "rp1", "status": "done"}]
    assert body["store_id"] == STORE2_ID


def test_influxdb_away_fails_the_directive_and_retries_later_never_crashing(paths):
    lead = joined(paths, store())
    db = FakeInflux()
    a = make(paths, lead, db)
    a.step()  # InfluxDB answered once since the start: the normal retry
    enrollment_now = enrollment(paths)
    nodestate.write_enrollment(paths, dict(enrollment_now, store=dict(
        enrollment_now["store"], applied=False)))
    a.verified = False
    db.down = True
    a.clock.advance(61)
    a.tick()
    assert enrollment(paths)["store"]["applied"] is False
    assert isinstance(a._route, Nowhere)
    assert "did not answer" in a.report()["data"]["error"]
    assert lead.to("/fleet/heartbeat")  # the heartbeat went anyway
    db.down = False
    a.clock.advance(60)
    a.step()
    assert enrollment(paths)["store"]["applied"] is False  # not before the retry time
    a.clock.advance(agent.DATA_RETRY_SECONDS)
    a.step()
    assert enrollment(paths)["store"]["applied"] is True and isinstance(a._route, Route)


def test_influxdb_not_up_yet_at_the_start_is_tried_again_within_seconds(paths):
    """After an upgrade or a restore the agent starts before the node's
    InfluxDB answers: 5 s, 10 s, 20 s... (capped at the normal 5 min), only
    until it first answers."""
    lead = joined(paths, store())
    db = FakeInflux(down=True)
    a = make(paths, lead, db)
    waits = []
    for _ in range(9):
        a.clock.advance(a.data_retry_at - a.clock() if a.data_retry_at > a.clock() else 0)
        before = a.clock()
        sleep = a.step()
        waits.append(round(a.data_retry_at - before))
        # The loop wakes for the try, the heartbeat or the minute's tick,
        # whichever comes first: exactly, not merely "no later than".
        assert sleep == pytest.approx(
            max(1.0, min(60.0, a.data_retry_at - before, a.next_attempt - before)), abs=0.01)
        if waits[-1] < 60 and a.next_attempt - before > waits[-1]:
            assert sleep == pytest.approx(waits[-1], abs=0.01)
    assert waits == [5, 10, 20, 40, 80, 160, 300, 300, 300]
    assert enrollment(paths)["store"]["applied"] is False
    db.down = False
    a.clock.advance(a.data_retry_at - a.clock())
    a.step()
    assert enrollment(paths)["store"]["applied"] is True and isinstance(a._route, Route)
    # Answered once: from now on a failure waits the normal interval.
    db.down = True
    a.verified = False
    enrollment_now = enrollment(paths)
    nodestate.write_enrollment(paths, dict(enrollment_now, store=dict(
        enrollment_now["store"], applied=False)))
    a.clock.advance(61)
    now = a.clock()
    a.step()
    assert a.data_retry_at - now == agent.DATA_RETRY_SECONDS


def test_a_past_retry_time_never_shortens_the_tick(paths):
    """InfluxDB has not answered yet, its retry time is past, and data_step
    returns before trying (the lead refuses this node's writes): the agent
    ticks every minute as before, not every second."""
    lead = joined(paths, store())
    db = FakeInflux(down=True)
    a = make(paths, lead, db)
    a.step()
    assert not a.influx_answered and a.data_retry_at > a.clock()
    a.refused = "unavailable"
    a.failures = 1  # not the "heartbeat at once to learn why" turn
    a.clock.advance(30)
    assert a.data_retry_at < a.clock()
    assert a.step() == pytest.approx(min(60.0, a.next_attempt - a.clock()), abs=0.01)
    assert a.step() > 1.0


def test_an_influxdb_that_answers_with_an_error_waits_the_normal_interval(paths):
    lead = joined(paths, store())
    db = FakeInflux()
    a = make(paths, lead, db)
    now = a.clock()
    a._data_failed("setting up the replication", agent.InfluxError("refused", 500), now)
    assert a.influx_answered and a.data_retry_at - now == agent.DATA_RETRY_SECONDS


def test_no_store_yet_means_writes_stay_queued(paths):
    lead = joined(paths)
    a = make(paths, lead, FakeInflux())
    a.step()
    assert isinstance(a._route, Nowhere) and "no store" in a._route.why
    body = lead.to("/fleet/heartbeat")[-1].body
    assert "store_id" not in body and "replication" not in body


def test_revoked_deletes_the_replication_then_the_remote_and_keeps_the_data(paths):
    lead = joined(paths, store())
    db = FakeInflux()
    a = make(paths, lead, db)
    a.step()
    lead.directives.append([{"id": "r1", "type": "revoked", "reason": "operator"}])
    db.calls.clear()
    a.clock.advance(61)
    a.step()
    assert [c.path.split("/")[3] for c in db.made("DELETE", "/api/v2/")] == [
        "replications", "remotes"]
    assert not db.made("DELETE", "/api/v2/buckets")  # measurements untouched
    assert isinstance(a._route, Nowhere) and "revoked" in a._route.why
    assert enrollment(paths)["data_stopped"]
    db.calls.clear()
    a.clock.advance(3600)
    a.step()
    assert not db.made("DELETE", "/api/v2/")  # done once


def test_revoked_while_influxdb_is_away_stops_the_replication_once_it_answers(paths):
    lead = joined(paths, store())
    db = FakeInflux()
    a = make(paths, lead, db)
    a.step()
    db.down = True
    lead.directives.append([{"id": "r1", "type": "revoked", "reason": "operator"}])
    a.clock.advance(61)
    a.step()
    assert db.replications
    db.down = False
    a.clock.advance(agent.DATA_RETRY_SECONDS + 1)
    a.step()
    assert not db.replications and not db.remotes


def test_a_lead_that_measures_sets_up_nothing_for_its_own_store(paths):
    lead = joined(paths, store(org=ORG_ID))
    db = FakeInflux()
    a = make(paths, lead, db)
    a.step()
    assert not db.remotes and enrollment(paths)["store"]["local"] is True
    assert isinstance(a._route, Nowhere) and "own InfluxDB" in a._route.why
    a.clock.advance(61)
    a.step()
    assert "store_id" not in lead.to("/fleet/heartbeat")[-1].body


def test_a_clickhouse_node_has_no_data_plane_and_says_so(paths):
    lead = joined(paths, store())
    env = dict(ENV, TSDB_TYPE="clickhouse", COMPOSE_PROFILES="clickhouse,fleet")
    db = FakeInflux()
    a = make(paths, lead, db, env=env)
    lead.directives.append([{"id": "s1", "type": "start_seed", "since": "2026-10-01T00:00:00Z",
                             "until": "2026-11-01T00:00:00Z", "max_bytes_per_second": 4096}])
    a.step()
    a.clock.advance(61)
    a.step()
    assert db.calls == []
    body = lead.to("/fleet/heartbeat")[-1].body
    assert "replication" not in body["inventory"]["capabilities"]
    assert body["directive_results"] == [{"id": "s1", "status": "ignored"}]
    assert a.report()["data"]["capable"] is False


def test_neither_token_reaches_the_status_the_log_or_a_heartbeat(paths, caplog, tmp_path):
    lead = joined(paths, store())
    db = FakeInflux()
    with caplog.at_level(logging.DEBUG):
        a = make(paths, lead, db)
        a.tick()
        db.the_replication()["latestErrorMessage"] = "Post failed"
        lead.directives.append([{"id": "rp1", "type": "repoint_store",
                                 "store": protocol.encode(store(STORE2_ID, token=WRITE_TOKEN2))}])
        a.clock.advance(61)
        report, _ = a.tick()
        a.clock.advance(61)
        a.tick()
    text = json.dumps(report) + caplog.text + json.dumps(enrollment(paths))
    text += "".join(json.dumps(c.body) for c in lead.calls)
    for secret in (WRITE_TOKEN, WRITE_TOKEN2, ADMIN_TOKEN):
        assert secret not in text
    # Formatted the way a handler would, every record of this run.
    fmt = logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    for record in caplog.records:
        assert all(s not in fmt.format(record) for s in (WRITE_TOKEN, ADMIN_TOKEN))
    assert repr(a.data).count("<redacted>") == 1


def test_the_forwarder_uses_the_route_the_agent_gives_it(paths):
    lead = joined(paths, store())
    up = FakeStore()
    a = make(paths, lead, FakeInflux(), up=up)
    a.step()
    h = Message()
    h["Content-Length"] = "3"
    reply = a.forwarder.handle("POST", "/api/v2/write?precision=s", h, io.BytesIO(b"x 1").read)
    assert reply.status == 204
    assert up.sent[0].request_line[1] == (
        "/fleet/store/api/v2/write?org=f1fa537058857594&bucket=9270c06460e70461&precision=s")
    assert forwarder.WRITE_PATH in up.sent[0].request_line[1]


def test_a_lead_refusing_the_writes_keeps_them_queued_and_heartbeats_at_once(paths):
    lead = joined(paths, store())
    up = FakeStore(status=403, headers={"X-Fleet-Refused": "revoked",
                                        "Content-Type": "application/json"})
    db = FakeInflux()
    a = make(paths, lead, db, up=up)
    a.step()
    beats = len(lead.to("/fleet/heartbeat"))
    h = Message()
    h["Content-Length"] = "3"
    reply = a.forwarder.handle("POST", "/api/v2/write", h, io.BytesIO(b"x 1").read)
    # Not the 403: InfluxDB would retry it several times a second, forever.
    assert reply.status == 429 and b"revoked" in reply.body
    assert isinstance(a._route, Nowhere) and a.refused == "revoked"
    # The very next turn asks the lead, which says revoked: replication gone.
    lead.answer("POST", LEAD + "/fleet/heartbeat", 403,
                protocol.encode(protocol.error("revoked", error_id="0123456789abcdef")[1]))
    a.clock.advance(1)
    a.step()
    assert len(lead.to("/fleet/heartbeat")) == beats + 1
    assert not db.replications and not db.remotes


def test_other_lead_refusals_pass_through_as_they_came():
    fw = forwarder.Forwarder(lambda: Route(("https://l/fleet/store",), None, "a" * 16,
                                           "b" * 16),
                             FakeStore(status=503, headers={"X-Fleet-Refused": "unavailable",
                                                            "Retry-After": "30"}),
                             on_refused=lambda code: pytest.fail("not a stop"))
    h = Message()
    h["Content-Length"] = "1"
    reply = fw.handle("POST", "/api/v2/write", h, io.BytesIO(b"x").read)
    assert reply.status == 429 and ("Retry-After", "30") in reply.headers


def test_refused_but_heartbeat_fine_resumes_writes(paths):
    lead = joined(paths, store())
    a = make(paths, lead, FakeInflux(), up=FakeStore(
        status=401, headers={"X-Fleet-Refused": "unauthenticated"}))
    a.step()
    h = Message()
    h["Content-Length"] = "1"
    a.forwarder.handle("POST", "/api/v2/write", h, io.BytesIO(b"x").read)
    a.clock.advance(1)
    a.step()
    assert a.refused is None and isinstance(a._route, Route)


@pytest.mark.parametrize("code,status", [("bad_request", 400), ("too_large", 413)])
def test_a_write_the_lead_will_never_take_stays_queued_without_stopping(code, status):
    fw = forwarder.Forwarder(lambda: Route(("https://l/fleet/store",), None, "a" * 16,
                                           "b" * 16),
                             FakeStore(status=status, headers={"X-Fleet-Refused": code}),
                             on_refused=lambda c: pytest.fail("not a stop"))
    h = Message()
    h["Content-Length"] = "1"
    reply = fw.handle("POST", "/api/v2/write", h, io.BytesIO(b"x").read)
    assert reply.status == 429 and code.encode() in reply.body


def test_an_existing_replication_without_drop_is_updated_in_place(paths):
    db = FakeInflux()
    p = plane(db)
    p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    rep = db.the_replication()
    rep["dropNonRetryableData"] = False  # made by an earlier build
    assert p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN)).kind == "updated"
    assert db.the_replication()["dropNonRetryableData"] is True
    assert db.the_replication()["id"] == rep["id"]


def test_a_full_queue_during_an_outage_reaches_the_lead_once_it_answers(paths):
    lead = joined(paths, store())
    db = FakeInflux()
    a = make(paths, lead, db)
    a.step()
    lead.down.add(LEAD)  # the outage that fills the queue
    db.the_replication()["remainingBytesToBeSynced"] = 256 << 20
    for _ in range(3):
        a.clock.advance(600)
        a.step()
    db.the_replication()["remainingBytesToBeSynced"] = 1000  # draining already
    lead.down.clear()
    a.clock.advance(3600)
    a.step()
    body = lead.to("/fleet/heartbeat")[-1].body
    assert body["replication"]["queue_full_seen"] is True
    assert body["replication"]["queue_full_last_at"]
    a.clock.advance(61)
    a.step()
    assert lead.to("/fleet/heartbeat")[-1].body["replication"]["queue_full_seen"] is False


def test_a_token_the_leads_influxdb_refuses_gets_replaced_and_writes_resume(paths):
    lead = joined(paths, store())
    db = FakeInflux()
    up = FakeStore(status=401)
    a = make(paths, lead, db, up=up)
    a.step()
    rep_id = db.the_replication()["id"]
    h = Message()
    h["Content-Length"] = "1"
    assert a.forwarder.handle("POST", "/api/v2/write", h, io.BytesIO(b"x").read).status == 429
    a.clock.advance(61)
    a.step()
    # No store reported: the lead (#476) answers with a fresh token.
    assert "store_id" not in lead.to("/fleet/heartbeat")[-1].body
    assert a.report()["data"]["token_refused"] == 401
    lead.directives.append([{"id": "rp9", "type": "repoint_store",
                             "store": protocol.encode(store(token=WRITE_TOKEN2))}])
    a.clock.advance(61)
    a.step()
    assert a.token_refused is None and db.the_replication()["id"] == rep_id
    assert db.the_remote()["remoteAPIToken"] == WRITE_TOKEN2
    up.status = 204
    assert a.forwarder.handle("POST", "/api/v2/write", h, io.BytesIO(b"x").read).status == 204
    a.clock.advance(61)
    a.step()
    assert lead.to("/fleet/heartbeat")[-1].body["store_id"] == STORE_ID


# -- the shapes real InfluxDB 2.9 answers (the staging Pi, 2026-11-28 UTC) -------------


class _Fixed:
    """Answers every GET of ``path`` with ``body`` (bytes), the rest as FakeInflux."""

    def __init__(self, db, path, body):
        self.db, self.path, self.body = db, path, body

    def open(self, method, url, headers, data):
        from fakenodeinflux import Resp
        if method == "GET" and url.split("?")[0].endswith(self.path):
            return Resp(200, self.body)
        return self.db.open(method, url, headers, data)


@pytest.mark.parametrize("path,key", [("/api/v2/remotes", "remotes"),
                                      ("/api/v2/replications", "replications")])
def test_an_empty_list_answered_as_null_is_an_empty_list(path, key):
    # GET /api/v2/remotes?orgID=... -> 200 {"remotes": null} on a fresh node:
    # every node's first join failed on it, forever.
    data = settings.load_data(ENV)
    ix = nodeinflux.Influx(data.influx_url, data.token, data.org, data.bucket,
                           _Fixed(FakeInflux(), path, json.dumps({key: None}).encode()))
    assert ix._list(path, key, {}) == []
    assert (ix.find_remote() if key == "remotes" else ix.find_replication()) is None


@pytest.mark.parametrize("body", [b"{}", b'{"remotes": "x"}', b"[]", b'{"remotes": {}}'])
def test_a_list_answer_without_its_list_is_still_an_error(body):
    data = settings.load_data(ENV)
    ix = nodeinflux.Influx(data.influx_url, data.token, data.org, data.bucket,
                           _Fixed(FakeInflux(), "/api/v2/remotes", body))
    with pytest.raises(nodeinflux.InfluxError):
        ix.find_remote()


def test_items_without_a_string_id_are_skipped():
    body = json.dumps({"remotes": [{"name": "smoking-pi-fleet"},
                                   {"name": "smoking-pi-fleet", "id": 7}]}).encode()
    data = settings.load_data(ENV)
    ix = nodeinflux.Influx(data.influx_url, data.token, data.org, data.bucket,
                           _Fixed(FakeInflux(), "/api/v2/remotes", body))
    assert ix.find_remote() is None


def test_a_fresh_node_sets_up_its_replication_on_influxdb_29s_answers(paths):
    # The fake answers null for empty lists by default, as 2.9 does.
    lead = joined(paths, store())
    db = FakeInflux()
    assert json.loads(db.open("GET", "http://influxdb:8086/api/v2/remotes?orgID=x&name="
                              "smoking-pi-fleet", {"Authorization": "Token " + ADMIN_TOKEN},
                              None).read()) == {"remotes": None}
    a = make(paths, lead, db)
    a.step()
    assert enrollment(paths)["store"]["applied"] is True and len(db.replications) == 1
    assert a.report()["data"]["error"] is None


def test_a_replication_that_has_sent_nothing_has_no_response_fields():
    rep = nodeinflux.Replication.from_api({
        "id": "11b3836d751da000", "name": "smoking-pi-fleet", "remoteID": "r",
        "localBucketID": "l", "remoteBucketID": "b", "maxQueueSizeBytes": 67108860,
        "currentQueueSizeBytes": 0, "remainingBytesToBeSynced": 0,
        "dropNonRetryableData": True})
    assert rep.latest_response_code == 0 and rep.latest_error is None
    assert rep.remaining_known and rep.remaining_bytes == 0
    unknown = nodeinflux.Replication.from_api({"id": "x", "remainingBytesToBeSynced": None})
    assert not unknown.remaining_known and unknown.max_queue_bytes == 0


# -- a queue that does not move (the stalled probe, 2026-11-30 21:15 UTC on) -------


def test_queued_data_that_does_not_move_for_ten_minutes_is_a_stall(caplog):
    db = FakeInflux()
    t = [1000.0]
    data = settings.load_data(dict(ENV))
    p = dataplane.DataPlane(data, nodeinflux.Influx(data.influx_url, data.token, data.org,
                                                    data.bucket, db), lambda: t[0])
    p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    rep = db.the_replication()
    rep.update(remainingBytesToBeSynced=686164, latestResponseCode=0,
               latestErrorMessage='Post "http://fleet-agent:8186/api/v2/write": EOF')
    p.look()
    for grown in (690000, 700000, 712105):  # it only grows, a minute at a time
        t[0] += 200
        rep["remainingBytesToBeSynced"] = grown
        p.look()
    assert t[0] - 1000 == 600 and p.stalled_since() == 1000.0
    st = p.state(STORE_ID, p.look())
    assert st.stalled_since == "1970-01-01T00:16:40Z"
    protocol.decode(protocol.ReplicationState, protocol.encode(st))
    assert sum("has not delivered anything" in r.getMessage() for r in caplog.records) == 1
    # It moves (smaller than the look before): no longer a stall.
    t[0] += 60
    rep["remainingBytesToBeSynced"] = 300000
    p.look()
    assert p.stalled_since() is None
    assert p.state(STORE_ID, p.look()).stalled_since is None


def test_an_empty_queue_or_one_that_drains_is_never_a_stall():
    db = FakeInflux()
    t = [1000.0]
    data = settings.load_data(dict(ENV))
    p = dataplane.DataPlane(data, nodeinflux.Influx(data.influx_url, data.token, data.org,
                                                    data.bucket, db), lambda: t[0])
    p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    rep = db.the_replication()
    for remaining in (0, 0, 4000, 0, 3000, 2000, 0):
        rep["remainingBytesToBeSynced"] = remaining
        p.look()
        t[0] += 300
        assert p.stalled_since() is None


def test_no_stall_is_reported_from_a_look_that_is_not_recent():
    db = FakeInflux()
    t = [1000.0]
    data = settings.load_data(dict(ENV))
    p = dataplane.DataPlane(data, nodeinflux.Influx(data.influx_url, data.token, data.org,
                                                    data.bucket, db), lambda: t[0])
    p.apply(store_dict(store()), protocol.Secret(WRITE_TOKEN))
    db.the_replication()["remainingBytesToBeSynced"] = 5000
    p.look()
    t[0] += 120
    p.look()
    # Then InfluxDB does not answer the agent: its last values grow old, and
    # nothing is said from them.
    t[0] = 1900.0
    assert p.stalled_since() is None
    # It answers again, the queue as it was: now the stall is seen.
    p.look()
    assert p.stalled_since() == 1000.0
