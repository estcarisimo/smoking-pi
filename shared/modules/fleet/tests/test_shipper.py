"""The shipper (fleet/shipper.py): a probe with no store sends its spool
through the forwarder to the lead's existing store route, and forgets a row
only once the lead stored it. Joint tests run the real lead service (WSGI,
no socket) with a fake InfluxDB behind it; the others fake the forwarder."""

import gzip
from dataclasses import dataclass

import pytest
from common.spool import Spool, SpoolWriteApi
from test_data_joint import fleet  # noqa: F401 -- the joint fixture

from fleet import dataplane, protocol, shipper
from fleet.forwarder import Nowhere, Reply, Route
from fleet.shipper import Shipper, SpoolVerifier
from fleet.transport import Tls


@dataclass
class P:
    """A stand-in for influxdb_client's Point: what the spool reads of it."""

    line: str
    write_precision: str = "s"

    def to_line_protocol(self) -> str:
        return self.line


def spool_with(path, *points):
    api = SpoolWriteApi(Spool(str(path)))
    for p in points:
        api.write(bucket="b", record=p)
    return api.spool


def drain(sh, turns=50):
    waits = []
    for _ in range(turns):
        if not sh.spool().peek(1):
            return waits
        waits.append(sh.step())
    raise AssertionError("the spool did not drain")


# -- through the real lead ------------------------------------------------------


def joint(fleet, tmp_path):  # noqa: F811 -- the fixture
    _paths, _service, fake, store, fw, refused = fleet
    token = tmp_path / "store.token"
    token.write_text(store.write_token.reveal())
    return fake, store, fw, refused, token


def test_the_lead_stores_the_spool_through_its_existing_route(fleet, tmp_path):  # noqa: F811
    fake, store, fw, refused, token = joint(fleet, tmp_path)
    spool_with(tmp_path / "s.db", P("latency,target=a loss=0 1765000000"),
               P("latency,target=b loss=0.1 1765000000"),
               P("wifi_link,interface=wlan0 signal_dbm=-60i 1765000000123456789", "ns"))
    sh = Shipper(str(tmp_path / "s.db"), fw, token)
    drain(sh)
    assert not refused and sh.stats().batches == 0
    # One request per precision run, each what the replication sends: the
    # store's bucket and org, the precision, the store token, gzip.
    sent = fake.writes[-2:]
    assert sent[0]["target"].endswith("&precision=s")
    assert sent[1]["target"].endswith("&precision=ns")
    assert f"bucket={store.bucket_id}" in sent[0]["target"]
    assert sent[0]["headers"]["Authorization"] == "Token " + store.write_token.reveal()
    assert gzip.decompress(sent[0]["body"]) == (b"latency,target=a loss=0 1765000000\n"
                                                b"latency,target=b loss=0.1 1765000000")
    assert sh.facts()["acked_lines"] == 3 and sh.facts()["held_since"] is None


def test_a_refused_token_waits_for_a_new_one_never_a_dead_letter(fleet, tmp_path):  # noqa: F811
    _fake, _store, fw, _refused, token = joint(fleet, tmp_path)
    token.write_text("W" * 40)  # rotated or revoked on the lead's InfluxDB
    spool_with(tmp_path / "s.db", P("m x=1 1765000000"))
    sh = Shipper(str(tmp_path / "s.db"), fw, token)
    first, second = sh.step(), sh.step()
    st = sh.stats()
    assert (st.batches, st.dead_batches) == (1, 0)
    assert first >= 60 and second >= first  # the forwarder's Retry-After, then doubling
    assert "token" in sh.facts()["waiting_because"]
    assert fw.stats.as_dict()["upstream_refused"] == 401  # refused, so nothing stored


def test_a_revoked_node_keeps_its_spool(fleet, tmp_path):  # noqa: F811
    from leadkit import NODE, cfg

    from fleet import admin
    paths, *_ = fleet
    fake, _store, fw, refused, token = joint(fleet, tmp_path)
    admin.revoke(paths, NODE, cfg())
    spool_with(tmp_path / "s.db", P("m x=1 1765000000"))
    sh = Shipper(str(tmp_path / "s.db"), fw, token)
    assert sh.step() >= 60
    assert refused == ["revoked"] and sh.stats().batches == 1


# -- each answer's fate (a fake forwarder) ------------------------------------------


class FakeForwarder:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent: list[tuple[str, bytes]] = []
        self.where = Route(targets=("https://lead",), tls=Tls(root=None), org_id="o",
                           bucket_id="b")

    def route(self):
        return self.where

    def handle(self, method, target, headers, read):
        body = gzip.decompress(read(int(headers["Content-Length"])))
        self.sent.append((target, body))
        reply = self.replies.pop(0)
        return reply(body) if callable(reply) else reply


def shipper_for(tmp_path, fw, *points):
    spool_with(tmp_path / "s.db", *points)
    token = tmp_path / "token"
    token.write_text("T")
    return Shipper(str(tmp_path / "s.db"), fw, token)


def refuse_bad(body):
    """The lead's InfluxDB: 400 for any request holding a line with x=oops."""
    return Reply(400, upstream_status=400) if b"oops" in body else Reply(204)


def test_a_refused_batch_is_halved_and_only_the_bad_line_kept_apart(tmp_path):
    fw = FakeForwarder(*[refuse_bad] * 20)
    sh = shipper_for(tmp_path, fw)
    sh.spool().append({"s": ["m x=1 1765000000", "m x=oops 1765003600"]})
    sh.spool().append({"s": ["m x=3 1765000002", "m x=4 1765000003"]})
    drain(sh)
    st = sh.stats()
    assert (st.batches, st.dead_batches, st.dead_lines, st.dead_hours) == (0, 1, 1, 1)
    assert st.oldest_dead_point == 1765003600
    # whole batch, then halves: [1, oops] refused -> [1] ok, [oops] alone; [3, 4] ok
    assert [b for _t, b in fw.sent] == [
        b"m x=1 1765000000\nm x=oops 1765003600\nm x=3 1765000002\nm x=4 1765000003",
        b"m x=1 1765000000\nm x=oops 1765003600", b"m x=1 1765000000",
        b"m x=oops 1765003600", b"m x=3 1765000002\nm x=4 1765000003"]
    assert sh.facts()["acked_lines"] == 3 and sh.facts()["dead_lines"] == 1


def test_one_bad_line_among_many_costs_a_few_requests(tmp_path):
    fw = FakeForwarder(*[refuse_bad] * 64)
    sh = shipper_for(tmp_path, fw)
    lines = [f"m x={i} {1765000000 + i}" for i in range(1024)]
    lines[700] = "m x=oops 1765000700"
    sh.spool().append({"s": lines})
    drain(sh)
    assert sh.stats().dead_lines == 1 and len(fw.sent) <= 2 * 10 + 1


def test_a_store_that_refuses_everything_is_tried_again_before_dead_letters(tmp_path):
    """Every line refused (a proxy, a broken lead): held twice with a
    growing wait, then kept apart, and the wait is not reset, so the next
    batch waits too: a batch per BACKOFF_MAX at most, never the spool in
    minutes."""
    fw = FakeForwarder(*[Reply(400, upstream_status=400)] * 40)
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"), P("m x=2 1765000001"))
    waits = [sh.step() for _ in range(3)]
    assert waits[0] > 0 and waits[1] > waits[0] and waits[2] >= waits[1]
    st = sh.stats()
    assert (st.batches, st.dead_lines) == (0, 2)
    sh.spool().append({"s": ["m x=3 1765000002"]})
    assert sh.step() > waits[2]  # held, the wait still growing
    assert sh.stats().batches == 1


def test_a_hold_keeps_the_rows_and_honors_retry_after(tmp_path):
    fw = FakeForwarder(Reply(429, headers=(("Retry-After", "120"),), body=b"busy"))
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"))
    assert sh.step() == 120
    assert sh.stats().batches == 1 and sh.facts()["held_since"] is not None


def test_a_network_failure_backs_off_doubling_to_a_ceiling(tmp_path):
    fw = FakeForwarder(*[Reply(0, abort=True)] * 12)
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"))
    waits = [sh.step() for _ in range(12)]
    assert waits[:4] == [5.0, 10.0, 20.0, 40.0] and waits[-1] == shipper.BACKOFF_MAX
    assert sh.stats().batches == 1


def test_with_no_route_nothing_is_sent_and_nothing_lost(tmp_path):
    fw = FakeForwarder()
    fw.where = Nowhere("this node was revoked from its fleet")
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"))
    assert sh.step() == shipper.NOWHERE_SECONDS
    assert fw.sent == [] and sh.stats().batches == 1
    assert sh.facts()["waiting_because"] == "this node was revoked from its fleet"


def test_a_resend_after_a_lost_answer_is_the_same_points(tmp_path):
    """The lead stored it but the answer was lost: sent again whole, with
    its timestamps, so InfluxDB stores each point once."""
    fw = FakeForwarder(Reply(0, abort=True), Reply(204))
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"))
    drain(sh)
    assert fw.sent[0] == fw.sent[1]


# -- verified through, and the heartbeat's queue --------------------------------------


NOW = 1765000000 + 10 * 3600  # an hour's start plus ten hours


def verifier(tmp_path, *points):
    s = spool_with(tmp_path / "s.db", *points)
    v = SpoolVerifier(s.stats, clock=lambda: NOW)
    store_id = "0b0e7b3e-0000-4000-8000-000000000001"
    since = "2025-12-06T00:00:00Z"
    d = protocol.Reconcile(id="r1", store_id=store_id, since=since,
                           max_bytes_per_second=65536)
    assert v.configure(d, store_id)
    return s, v, store_id


def iso(ts):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def test_verified_through_is_settled_hours_when_nothing_waits(tmp_path):
    _s, v, store_id = verifier(tmp_path)
    r = v.report(store_id)
    assert r.verified_through == iso((NOW - shipper.SETTLE_SECONDS) // 3600 * 3600)
    assert (r.holes, r.digests) == (0, ())


def test_verified_through_stops_at_the_oldest_point_not_yet_stored(tmp_path):
    old = NOW - 5 * 3600 + 120
    _s, v, store_id = verifier(tmp_path, P(f"m x=1 {old}"))
    assert v.report(store_id).verified_through == iso(old // 3600 * 3600)


def test_a_dead_letter_is_a_hole_for_good(tmp_path):
    old = NOW - 7 * 3600
    s, v, store_id = verifier(tmp_path, P(f"m x=1 {old}"))
    s.dead_letter([s.peek(1)[0].id], 400)
    r = v.report(store_id)
    assert r.verified_through == iso(old // 3600 * 3600)
    assert (r.holes, r.unrepairable, r.oldest_hole) == (1, 1, iso(old // 3600 * 3600))


def test_another_store_is_not_answered(tmp_path):
    _s, v, _store_id = verifier(tmp_path)
    assert v.report("0b0e7b3e-0000-4000-8000-000000000002") is None


def test_the_heartbeat_queue_is_the_spool(tmp_path):
    fw = FakeForwarder(Reply(0, abort=True))
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"))
    now = [1765000000.0]
    sh.clock = lambda: now[0]
    state = sh.replication_state("0b0e7b3e-0000-4000-8000-000000000001")
    assert state.remaining_bytes == len(b"m x=1 1765000000")
    assert state.latest_response_code == 0 and state.stalled_since is None
    sh.step()
    state = sh.replication_state("0b0e7b3e-0000-4000-8000-000000000001")
    assert state.stalled_since is None and "reached" in state.latest_error  # a short hold
    now[0] += dataplane.STALL_SECONDS
    state = sh.replication_state("0b0e7b3e-0000-4000-8000-000000000001")
    assert state.stalled_since is not None
    assert state.max_queue_bytes == Spool(str(tmp_path / "s.db")).max_bytes
    protocol.encode(state)  # valid on the wire


@pytest.mark.parametrize("answer", [204])
def test_an_empty_spool_reports_a_clean_queue(tmp_path, answer):
    sh = shipper_for(tmp_path, FakeForwarder())
    state = sh.replication_state("0b0e7b3e-0000-4000-8000-000000000001")
    assert (state.remaining_bytes, state.latest_response_code) == (0, answer)


# -- the agent in spool mode ------------------------------------------------------


def test_an_agent_with_a_spool_ships_and_reports_the_spool_as_its_queue(tmp_path):
    from fakelead import NODE, enrolled
    from test_agent import Clock, _results, enrollment, make

    from fleet import layout
    paths = layout.node_paths(tmp_path / "state")
    lead = enrolled(paths)
    spool_with(tmp_path / "s.db", P("m x=1 1765000000"))
    store = {"store_id": "11111111-2222-4333-8444-555555555555",
             "url": "https://store.example", "org_id": "0" * 16, "bucket_id": "1" * 16,
             "bucket_name": f"node-{NODE}", "write_token": "WRITEtokenWRITEtoken",
             "ca_pem": lead.ca.root_pem}
    lead.directives.append([{"id": "s", "type": "repoint_store", "store": store},
                            {"id": "t", "type": "start_seed", "since": "2026-01-01T00:00:00Z",
                             "until": "2026-02-01T00:00:00Z", "max_bytes_per_second": 4096}])
    clock = Clock()
    a = make(paths, lead, clock, env={"SMOKING_PI_VERSION": "2.68.0",
                                      "COMPOSE_PROFILES": "fleet",
                                      "MEASUREMENT_SINK": "spool",
                                      "SPOOL_PATH": str(tmp_path / "s.db")})
    assert a.plane is None and a.seeder is None and a.shipper is not None
    a.step()
    first = lead.to("/fleet/heartbeat")[0].body
    assert set(first["inventory"]["capabilities"]) >= {"replication", "reconcile"}
    assert "seed" not in first["inventory"]["capabilities"]
    # No InfluxDB here, so no alerter of its own: the lead alerts for it.
    assert "alerts_by_lead" in first["inventory"]["capabilities"]
    assert enrollment(paths)["store"]["applied"] is True
    clock.advance(61)
    a.step()
    second = lead.to("/fleet/heartbeat")[-1]
    assert _results(second) == {"s": "done", "t": "ignored"}
    body = second.body
    assert body["store_id"] == store["store_id"]
    assert body["replication"]["remaining_bytes"] == len(b"m x=1 1765000000")
    assert a.data_report()["spool"]["pending_lines"] == 1


def test_an_unset_sink_builds_no_shipper(tmp_path):
    from fakelead import enrolled
    from test_agent import make

    from fleet import layout
    paths = layout.node_paths(tmp_path / "state")
    from leadkit import STORE_ENV
    a = make(paths, enrolled(paths), env={"SMOKING_PI_VERSION": "2.68.0",
                                          "COMPOSE_PROFILES": "influxdb,fleet",
                                          "INFLUX_TOKEN": "T" * 20, **STORE_ENV})
    assert a.shipper is None and a.plane is not None and a.seeder is not None
    assert "seed" in a.inventory().capabilities
    assert "alerts_by_lead" not in a.inventory().capabilities  # it alerts for itself


# -- a leftover spool on a host that keeps a store -------------------------------------


def leftover_for(tmp_path, fw, *points):
    if points:
        spool_with(tmp_path / "s.db", *points)
    token = tmp_path / "token"
    token.write_text("T")
    return Shipper(str(tmp_path / "s.db"), fw, token, leftover=True)


def test_a_leftover_shipper_with_no_spool_file_never_makes_one(tmp_path):
    """Every Pro host with the fleet profile runs this, and almost none has
    a spool: a look must cost one stat and leave no file behind."""
    fw = FakeForwarder()
    sh = leftover_for(tmp_path, fw)
    assert sh.step() == shipper.LEFTOVER_IDLE_SECONDS
    assert not (tmp_path / "s.db").exists() and fw.sent == []
    assert sh.facts()["waiting_because"] is None


def test_a_leftover_spool_is_sent_to_the_lead_and_then_idles(tmp_path):
    fw = FakeForwarder(*[Reply(204)] * 4)
    sh = leftover_for(tmp_path, fw, P("m x=1 1765000000"), P("m x=2 1765000001"))
    waits = drain(sh)
    assert [b for _t, b in fw.sent] == [b"m x=1 1765000000\nm x=2 1765000001"]
    assert sh.stats().batches == 0 and waits == [0.0]
    # Empty: it stops looking every few seconds.
    assert sh.step() == shipper.LEFTOVER_IDLE_SECONDS
    facts = sh.facts()
    assert facts["leftover"] is True and facts["acked_lines"] == 2


def test_a_leftover_spool_that_cannot_be_sent_keeps_every_row(tmp_path):
    fw = FakeForwarder(*[Reply(0, abort=True)] * 3)
    sh = leftover_for(tmp_path, fw, P("m x=1 1765000000"))
    assert [sh.step() for _ in range(3)] == [5.0, 10.0, 20.0]
    assert sh.stats().batches == 1 and sh.facts()["held_since"] is not None


def test_a_spool_mode_shipper_says_nothing_about_being_leftover(tmp_path):
    sh = shipper_for(tmp_path, FakeForwarder(), P("m x=1 1765000000"))
    assert "leftover" not in sh.facts()


def agent_with_a_store(tmp_path, env=None):
    from fakelead import enrolled
    from leadkit import STORE_ENV
    from test_agent import make

    from fleet import layout
    paths = layout.node_paths(tmp_path / "state")
    return make(paths, enrolled(paths),
                env={"SMOKING_PI_VERSION": "2.68.0", "COMPOSE_PROFILES": "influxdb,fleet",
                     "INFLUX_TOKEN": "T" * 20, "SPOOL_PATH": str(tmp_path / "s.db"),
                     **STORE_ENV, **(env or {})})


def test_an_agent_with_a_store_ships_what_a_no_store_stint_left(tmp_path):
    """`role probe --store --leave-unsent`: the rows are still there, and
    the agent sends them beside the replication instead of waiting for the
    host to go without a store again."""
    a = agent_with_a_store(tmp_path)
    assert a.shipper is None and a.leftover is not None and a.plane is not None
    # Nothing left over: the status says nothing about a spool, as before.
    assert "spool" not in a.data_report()
    spool_with(tmp_path / "s.db", P("m x=1 1765000000"))
    spool = a.data_report()["spool"]
    assert spool["leftover"] is True and spool["pending_lines"] == 1
    # This host's queue stays the replication's: a leftover spool must not
    # be read as the queue (in spool mode `replication` is built from it).
    assert a.data_report().get("replication") is None
    fw = FakeForwarder(Reply(204))
    a.leftover.forwarder = fw
    a.leftover.token_path.write_text("T")
    drain(a.leftover)
    assert "spool" not in a.data_report() and fw.sent


def test_a_dead_letter_alone_is_still_reported_on_a_host_with_a_store(tmp_path):
    """Nothing is pending, but the lead lacks those hours for good: the
    status must keep saying so, here as on a probe with no store."""
    a = agent_with_a_store(tmp_path)
    s = spool_with(tmp_path / "s.db", P("m x=1 1765000000"))
    s.settle([s.peek(1)[0].id], "s", [(b"m x=1 1765000000", 400)])
    spool = a.data_report()["spool"]
    assert (spool["leftover"], spool["pending_rows"], spool["dead_lines"]) == (True, 0, 1)


def test_an_unreadable_leftover_spool_is_said_not_passed_over(tmp_path):
    (tmp_path / "s.db").write_bytes(b"\x07" * 8192)
    a = agent_with_a_store(tmp_path)
    assert "cannot be read" in a.data_report()["spool"]["error"]


def test_a_refusal_for_want_of_room_is_told_until_a_heartbeat_is_answered(tmp_path):
    sh = shipper_for(tmp_path, FakeForwarder())
    sid = "0b0e7b3e-0000-4000-8000-000000000001"
    assert sh.replication_state(sid).queue_full_seen is False
    s = Spool(str(tmp_path / "s.db"))
    with s._conn() as db:
        db.execute("INSERT INTO meta VALUES ('refused_writes', 1)"
                   " ON CONFLICT(key) DO UPDATE SET value = 1")
    assert sh.replication_state(sid).queue_full_seen is True
    assert sh.replication_state(sid).queue_full_seen is True  # the lead has not heard
    sh.acknowledged()
    assert sh.replication_state(sid).queue_full_seen is False


def test_a_row_too_large_for_the_route_goes_in_parts_not_to_the_dead_letters(tmp_path):
    """413 is good data, too big: split by lines, acknowledged once every
    part is stored."""
    big = 413
    def answer(body):
        return Reply(big) if body.count(b"\n") >= 3 else Reply(204)
    fw = FakeForwarder(*[answer] * 10)
    sh = shipper_for(tmp_path, fw)
    sh.spool().append({"s": ["m x=1 1765000000", "m x=2 1765000001",
                             "m x=3 1765000002", "m x=4 1765000003"]})
    drain(sh)
    st = sh.stats()
    assert (st.batches, st.dead_batches) == (0, 0)
    assert [b for _t, b in fw.sent[1:]] == [b"m x=1 1765000000\nm x=2 1765000001",
                                            b"m x=3 1765000002\nm x=4 1765000003"]


def test_a_single_line_still_too_large_is_the_only_413_dead_letter(tmp_path):
    fw = FakeForwarder(*[Reply(413)] * 4)
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"))
    drain(sh)
    assert sh.stats().dead_batches == 1


def test_a_part_held_keeps_the_whole_row(tmp_path):
    fw = FakeForwarder(Reply(413), Reply(204), Reply(0, abort=True))
    sh = shipper_for(tmp_path, fw)
    sh.spool().append({"s": ["m x=1 1765000000", "m x=2 1765000001"]})
    assert sh.step() == shipper.BACKOFF_MIN
    assert sh.stats().batches == 1 and sh.stats().dead_batches == 0


def test_an_unreadable_spool_never_stops_the_heartbeat_or_the_status(tmp_path):
    bad = tmp_path / "s.db"
    bad.write_bytes(b"\x07" * 8192)  # not a database
    token = tmp_path / "token"
    token.write_text("T")
    sh = Shipper(str(bad), FakeForwarder(), token)
    state = sh.replication_state("0b0e7b3e-0000-4000-8000-000000000001")
    assert "cannot be read" in state.latest_error
    protocol.encode(state)
    assert "cannot be read" in sh.facts()["error"]
    v = SpoolVerifier(sh.stats, clock=lambda: NOW)
    v.scope = ("0b0e7b3e-0000-4000-8000-000000000001", 1765000000)
    assert v.report("0b0e7b3e-0000-4000-8000-000000000001") is None
    assert v.facts()["error"] == "the spool cannot be read"


def test_nowhere_to_send_is_not_a_stall_and_grows_no_backoff(tmp_path):
    fw = FakeForwarder()
    fw.where = Nowhere("this node is not in a fleet")
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"))
    now = [1765000000.0]
    sh.clock = lambda: now[0]
    for _ in range(5):
        assert sh.step() == shipper.NOWHERE_SECONDS
        now[0] += 3600
    assert sh.backoff == 0 and sh.held_since is None
    assert sh.replication_state("0b0e7b3e-0000-4000-8000-000000000001").stalled_since is None


def test_a_missing_token_file_waits_without_sending(tmp_path):
    fw = FakeForwarder()
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"))
    sh.token_path.unlink()
    assert sh.step() == shipper.NOWHERE_SECONDS and fw.sent == []
    assert "token" in sh.facts()["waiting_because"]


@pytest.mark.parametrize("status", [401, 403])
def test_a_bare_auth_refusal_is_held_not_dead(tmp_path, status):
    """A 401/403 with no upstream status (a proxy in front of the lead)."""
    fw = FakeForwarder(*[Reply(status)] * 3)
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"))
    waits = [sh.step() for _ in range(3)]
    assert waits == [5.0, 10.0, 20.0]
    assert (sh.stats().batches, sh.stats().dead_batches) == (1, 0)


def test_wake_cuts_the_wait_short(tmp_path):
    import threading
    fw = FakeForwarder()
    fw.where = Nowhere("no store yet")
    sh = shipper_for(tmp_path, fw, P("m x=1 1765000000"))
    t = threading.Thread(target=sh.run, daemon=True)
    t.start()
    import time as _t
    _t.sleep(0.2)
    fw.where = Route(targets=("https://lead",), tls=Tls(root=None), org_id="o", bucket_id="b")
    fw.replies = [Reply(204)] * 2
    sh.wake()
    for _ in range(50):
        if fw.sent:
            break
        _t.sleep(0.05)
    sh.stop()
    t.join(2)
    assert fw.sent, "the shipper did not wake"


def test_every_storing_node_after_the_upgrade_creates_nothing_says_nothing_logs_nothing(
        tmp_path, caplog):
    """What every existing fleet node runs once upgraded: the base compose
    file gives its agent an empty `spool` volume, root-owned (Docker's), and
    the agent, running as nobody, starts a leftover shipper over it. No file
    is created, `fleet status` says nothing, no line is logged per look, and
    an unwritable /spool does not stop the agent."""
    import logging
    import os
    folder = tmp_path / "spool"
    folder.mkdir()
    os.chmod(folder, 0o555)          # as nobody sees a root-owned 0755 folder
    try:
        a = agent_with_a_store(tmp_path, env={"SPOOL_PATH": str(folder / "measurements.db")})
        assert a.leftover is not None and a.plane is not None
        caplog.set_level(logging.DEBUG)
        assert [a.leftover.step() for _ in range(5)] == [shipper.LEFTOVER_IDLE_SECONDS] * 5
        assert list(folder.iterdir()) == []
        assert "spool" not in a.data_report()
        assert [r for r in caplog.records if r.name.startswith("fleet")
                and r.levelno >= logging.INFO] == []
    finally:
        os.chmod(folder, 0o755)
