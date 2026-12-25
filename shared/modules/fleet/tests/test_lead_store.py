"""The lead's store (fleet/store.py) and the store route (service.store_write).

The lead talks to a fake InfluxDB (tests/fakeinflux.py) that enforces what
the Fleet spike measured on InfluxDB 2.9; writes are shaped like InfluxDB
replication's (``POST /api/v2/write?bucket=<id>&org=<id>``, gzip body,
``Authorization: Token``, user agent ``influxdb-oss-replication``)."""

import gzip
import json
import logging
import sqlite3
import threading

import pytest
from fakeinflux import ADMIN_TOKEN, ORG_ID, FakeInflux

from fleet import admin, lead, protocol, settings, status
from fleet import store as store_mod
from fleet.influx import Influx
from fleet.registry import Registry
from leadkit import (INSTANCE, LEAD_URL, NODE, NODE2, Clock, attach_store, call, cfg,
                     enroll, enroll_body, heartbeat_body, make_lead, new_join, store_write)

LINES = (b"latency,host=www.google.com,category=topsites median=0.0123,loss=0,"
         b"ping1=0.0121,pings=10i,step=300i 1795799595000000000\n"
         b"wifi_link,interface=wlan0 rssi=-61i,tx_bitrate=144.4 1795799595000000000\n")


@pytest.fixture
def lead_store(tmp_path):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    fake = FakeInflux()
    attach_store(service, fake, clock=clock)
    return clock, paths, service, fake


def beat(service, node_id=NODE, instance=INSTANCE, store_id=None, capable=True,
         results=(), **extra):
    body = heartbeat_body(node_id, instance,
                          capabilities=["influxdb", "replication", "seed"] if capable
                          else ["influxdb"])
    body["store_id"] = store_id
    if results:
        body["directive_results"] = [dict(r) for r in results]
    body.update(extra)
    status_code, out = call(service, "POST", "/fleet/heartbeat", body,
                            cert_pem=service._test_cert[node_id])
    assert status_code == 200, out
    return [d for d in out.get("directives", [])]


def join_node(service, paths, node_id=NODE, instance=INSTANCE, **kw):
    """Enroll with a token minted on the service's own clock."""
    secret, _record = service.registry.add_token(900)
    join = protocol.JoinString(fleet_id=service.fleet.fleet_id, lead_urls=(LEAD_URL,),
                               token=protocol.Secret(secret),
                               root_sha256=service.ca.root_sha256)
    _key, body = enroll_body(join, node_id=node_id, instance=instance, **kw)
    code, out = call(service, "POST", "/fleet/enroll", body)
    assert code == 200, out
    resp = protocol.decode(protocol.EnrollResponse, out)
    if not hasattr(service, "_test_cert"):
        service._test_cert = {}
    service._test_cert[node_id] = resp.cert_chain[0]
    return resp


def write(service, node_id, token, *, query=None, body=None, **kw):
    row = service.registry.node_store(node_id)
    query = query if query is not None else f"bucket={row['bucket_id']}&org={ORG_ID}"
    data = gzip.compress(LINES) if body is None else body
    return store_write(service, service._test_cert[node_id], data, query, token=token, **kw)


# -- enrollment --------------------------------------------------------------------


def test_enrollment_delivers_a_bucket_and_a_write_only_token_for_it(lead_store):
    _clock, paths, service, fake = lead_store
    resp = join_node(service, paths)
    store = resp.store
    assert store is not None
    assert store.url == LEAD_URL + "/fleet/store"
    assert store.bucket_name == f"node-{NODE}"
    assert store.org_id == ORG_ID
    assert store.ca_pem.strip() == protocol.decode(
        protocol.RootResponse, call(service, "GET", "/fleet/root")[1]).root_pem.strip()
    assert store.max_queue_bytes == 256 << 20
    assert store.store_id == service.registry.store_id()
    bucket = fake.buckets[store.bucket_id]
    assert bucket == {"name": f"node-{NODE}", "retention": 0}  # kept forever by default
    # One token, write-only, for that bucket alone; the lead keeps its id.
    (auth_id, auth), = fake.auths.items()
    assert auth["bucket"] == store.bucket_id
    assert auth["token"] == store.write_token.reveal()
    row = service.registry.node_store(NODE)
    assert row["auth_id"] == auth_id and row["token_via"] == "enroll"


def test_the_token_is_nowhere_but_the_answer(lead_store, caplog):
    clock, paths, service, fake = lead_store
    with caplog.at_level(logging.DEBUG):
        resp = join_node(service, paths)
        token = resp.store.write_token.reveal()
        beat(service)
        clock.advance(store_mod.REISSUE_SECONDS)
        directives = beat(service)
        repointed = directives[0]["store"]["write_token"]
        lead.housekeeping({"role": "lead", "state": "serving"}, paths, service.ca,
                          service.fleet.lead_id, ["lead.example"], service.registry,
                          _stopped(), store=service.store)
    for secret in (token, repointed, ADMIN_TOKEN):
        assert secret not in caplog.text
        assert secret not in status.path(paths.root).read_text()
        assert secret.encode() not in paths.registry.read_bytes()
        wal = paths.registry.with_name("registry.db-wal")
        assert not wal.exists() or secret.encode() not in wal.read_bytes()
        assert secret not in json.dumps(admin.nodes(paths, cfg(), service.store))
        assert secret not in json.dumps(protocol.redacted(resp))
        assert secret not in repr(service.store.cfg)
    assert "write_token" in json.dumps(protocol.redacted(resp))


def _stopped():
    e = threading.Event()
    e.set()
    return e


def test_the_lead_itself_gets_no_bucket_its_data_is_local(tmp_path):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    fake = FakeInflux()
    attach_store(service, fake, lead_node_id=NODE, clock=clock)
    resp = join_node(service, paths)
    assert resp.store is None
    assert beat(service) == []
    assert not any(b["name"].startswith("node-") for b in fake.buckets.values())
    lead_cfg = settings.load({"FLEET_LEAD_URLS": LEAD_URL, "FLEET_NODE_ID": NODE,
                              "FLEET_LEAD_MODE": "node"})
    views = admin.nodes(paths, lead_cfg, service.store)
    assert views[0]["node_id"] == NODE and views[0]["is_lead"]
    assert views[0]["data"] == {"location": "local", "state": "local",
                                "bucket_name": "smokeping", "bucket_id": "aaaaaaaaaaaaaaaa",
                                "token_issued_at": None, "closed_at": None}
    assert len(views) == 1


def test_a_lead_not_yet_joined_to_its_own_fleet_is_listed_too(lead_store, monkeypatch):
    _clock, paths, service, _fake = lead_store
    # The release the lead runs (compose sets it on fleet-lead): production
    # 2026-12, its row's Version was empty in Fleet – Nodes and "?" here.
    monkeypatch.setenv("SMOKING_PI_VERSION", "v2.63.1")
    service.store.lead_node_id = NODE2
    lead_cfg = settings.load({"FLEET_LEAD_URLS": LEAD_URL, "FLEET_NODE_ID": NODE2,
                              "FLEET_NODE_NAME": "Lead Pi"})
    join_node(service, paths)
    views = admin.nodes(paths, lead_cfg, service.store)
    assert [v["node_id"] for v in views] == [NODE2, NODE]
    assert views[0]["state"] is None and views[0]["node_name"] == "Lead Pi"
    assert views[0]["data"]["state"] == "local"
    assert views[1]["data"]["state"] == "token_sent" and not views[1]["is_lead"]
    text = admin.nodes_text(views, 0)
    # STATE as the Fleet views say it (directory.state_text), not "not joined".
    row = next(line for line in text.splitlines() if "Lead Pi" in line)
    assert "this lead" in row and "local bucket" in row and "not joined" not in text
    assert "Lead Pi (this lead)" not in text
    assert views[0]["version"] == "2.63.1" and "2.63.1" in row and " ? " not in row
    # Its names are this host's own settings: `fleet label` says so, by id,
    # by its first characters or by its name, and changes nothing.
    for ref in (NODE2, NODE2[:8], "Lead Pi"):
        with pytest.raises(admin.Refusal, match="config set FLEET_NODE_NAME"):
            admin.label(paths, ref, "Casa", None, False, lead_cfg)
    assert admin.nodes(paths, lead_cfg, service.store)[0]["node_name"] == "Lead Pi"
    # Another node is labeled as before.
    assert "win over" in admin.label(paths, NODE, "Cocina", None, False, lead_cfg)


def test_a_lead_joined_to_its_own_fleet_reads_active_this_lead(lead_store, monkeypatch):
    _clock, paths, service, _fake = lead_store
    service.store.lead_node_id = NODE
    lead_cfg = settings.load({"FLEET_LEAD_URLS": LEAD_URL, "FLEET_NODE_ID": NODE})
    join_node(service, paths)
    beat(service)
    views = admin.nodes(paths, lead_cfg, service.store)
    text = admin.nodes_text(views, 0)
    assert "active (this lead)" in text
    # On a source checkout (no release set), what its own agent reports.
    assert views[0]["version"] == "2.56.0"
    # With a release set on fleet-lead, that release: the agent's report is
    # stale while the agent is stopped or not yet restarted after an upgrade.
    monkeypatch.setenv("SMOKING_PI_VERSION", "2.64.0")
    assert admin.nodes(paths, lead_cfg, service.store)[0]["version"] == "2.64.0"
    # Joined, it is in the registry: a label works on it like on any node.
    assert "win over" in admin.label(paths, NODE[:8], "Cocina", None, False, lead_cfg)


def test_clickhouse_lead_has_no_store_and_says_so(tmp_path):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    fake = FakeInflux()
    s = attach_store(service, fake, env={"TSDB_TYPE": "clickhouse"}, clock=clock)
    assert s.state == "off" and "ClickHouse" in s.detail
    resp = join_node(service, paths)
    assert resp.store is None
    assert beat(service) == []
    assert fake.calls == []
    code, headers, out, _ = store_write(service, service._test_cert[NODE], b"x",
                                        "bucket=x&org=y", token="t" * 20)
    assert code == 503 and headers["X-Fleet-Refused"] == "unavailable"
    assert json.loads(out)["code"] == "unavailable"
    assert lead.lead_facts(paths, None, None, s)["store"]["state"] == "off"


def test_unconfigured_store_from_the_environment(monkeypatch, tmp_path):
    clock = Clock()
    paths, _service = make_lead(tmp_path / "lead", clock=clock)
    service, *_ = lead.build(cfg(), paths)
    assert service.store.state == "unconfigured"
    s = store_mod.load_config({"FLEET_STORE_RETENTION_DAYS": "x",
                               "FLEET_STORE_SEED_DAYS": "-1", "INFLUX_URL": "ftp://h"})
    assert s.retention_days == 0 and s.seed_days == 30
    assert sorted(p.split(":")[0] for p in s.problems) == [
        "FLEET_STORE_RETENTION_DAYS", "FLEET_STORE_SEED_DAYS", "INFLUX_URL"]


def test_influxdb_down_at_enrollment_enrolls_without_a_store_and_a_heartbeat_catches_up(
        lead_store):
    clock, paths, service, fake = lead_store
    fake.down = True
    resp = join_node(service, paths)
    assert resp.store is None and service.registry.node(NODE)["state"] == "active"
    assert service.store.state == "unreachable"
    assert beat(service) == []  # not asked again within RETRY_SECONDS
    fake.down = False
    clock.advance(store_mod.RETRY_SECONDS)
    directives = beat(service)
    assert [d["type"] for d in directives] == ["repoint_store"]
    assert directives[0]["store"]["bucket_name"] == f"node-{NODE}"


# -- heartbeats: lazy store, re-issue, seed ----------------------------------------


def test_a_node_enrolled_before_the_store_existed_gets_one_lazily(lead_store):
    clock, paths, service, fake = lead_store
    store = service.store
    service.store = None
    join_node(service, paths)
    assert fake.auths == {}
    service.store = store
    # An agent that cannot replicate yet: the bucket, no token.
    assert beat(service, capable=False) == []
    assert service.registry.node_store(NODE)["bucket_name"] == f"node-{NODE}"
    assert fake.auths == {}
    # One that can: a fresh token in a repoint_store directive.
    directives = beat(service)
    assert [d["type"] for d in directives] == ["repoint_store"]
    store_obj = protocol.decode(protocol.StoreDescriptor, directives[0]["store"])
    assert store_obj.write_token.reveal() in fake.tokens()
    assert service.registry.node_store(NODE)["repoint_directive"] == directives[0]["id"]


def test_a_node_reporting_no_store_gets_a_fresh_token_at_most_every_15_minutes(lead_store):
    clock, paths, service, fake = lead_store
    first = join_node(service, paths).store.write_token.reveal()
    assert beat(service) == []  # just delivered at enrollment
    clock.advance(store_mod.REISSUE_SECONDS - 1)
    assert beat(service) == []
    clock.advance(1)
    directives = beat(service)
    assert [d["type"] for d in directives] == ["repoint_store"]
    second = directives[0]["store"]["write_token"]
    assert second != first
    # The token it replaces is deleted: only the new one writes.
    assert fake.tokens() == {second}
    # The node reports the result; it is recorded.
    beat(service, results=[{"id": directives[0]["id"], "status": "failed"}])
    assert service.registry.node_store(NODE)["repoint_result"] == "failed"


def test_seed_is_asked_once_when_the_node_replicates_to_a_new_bucket(lead_store):
    clock, paths, service, fake = lead_store
    join_node(service, paths)
    sid = service.registry.store_id()
    directives = beat(service, store_id=sid)
    assert [d["type"] for d in directives] == ["start_seed"]
    seed = protocol.decode(protocol.StartSeed, directives[0])
    now = int(clock())
    assert protocol.parse_time(seed.until).timestamp() == now
    assert protocol.parse_time(seed.since).timestamp() == pytest.approx(
        now - 30 * 86400, abs=5)
    assert seed.max_bytes_per_second == store_mod.SEED_BYTES_PER_SECOND
    # Never twice; progress and results recorded for the views.
    progress = {"state": "running", "since": seed.since, "until": seed.until,
                "cursor": seed.since, "bytes_sent": 4096}
    replication = {"store_id": sid, "remaining_bytes": 12, "latest_response_code": 204,
                   "queue_full_seen": False, "max_queue_bytes": 256 << 20}
    assert beat(service, store_id=sid, seed=progress, replication=replication,
                results=[{"id": seed.id, "status": "done"}]) == []
    assert beat(service, store_id=sid) == []
    view = admin.nodes(paths, cfg(), service.store)[0]
    # No serving lead's status to read (this test has none running): the
    # command does not claim more than it knows.
    assert view["data"]["state"] == "unchecked"
    import json as _json
    import time as _time
    paths.status.write_text(_json.dumps({"at": _time.time(), "lead": {"store": {
        "directory": {"state": "ok", "no_new_data": []}}}}))
    view = admin.nodes(paths, cfg(), service.store)[0]
    assert view["data"]["state"] == "replicating"
    assert view["seed"]["state"] == "running" and view["seed"]["bytes_sent"] == 4096
    assert view["seed"]["reported_at"]  # kept although the last heartbeat had none
    assert view["replication"]["latest_response_code"] == 204
    assert view["seed_requested"]["result"] == "done"


def test_no_seed_when_seed_days_is_zero(tmp_path):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    attach_store(service, FakeInflux(), env={"FLEET_STORE_SEED_DAYS": "0"}, clock=clock)
    join_node(service, paths)
    assert beat(service, store_id=service.registry.store_id()) == []


# -- revoke, leave, join again, delete data ---------------------------------------


def test_revoke_deletes_the_token_keeps_the_data_and_refuses_writes(lead_store):
    clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    assert write(service, NODE, token)[0] == 204
    said = admin.revoke(paths, NODE, cfg())
    # The admin command builds its own store from the environment (none in
    # the tests): the token is queued and the serving lead deletes it.
    assert "data stays" in said
    assert service.registry.token_deletions()
    service.store.flush_deletions()
    assert fake.auths == {} and service.registry.token_deletions() == []
    assert f"node-{NODE}" in {b["name"] for b in fake.buckets.values()}
    code, headers, out, stream = write(service, NODE, token)
    assert code == 403 and headers["X-Fleet-Refused"] == "revoked"
    assert json.loads(out)["code"] == "revoked"
    assert stream.tell() == 0  # refused before a byte of the body was read
    assert protocol.agent_action("revoked") == "stop"
    view = admin.nodes(paths, cfg(), service.store)[0]
    assert view["data"]["state"] == "closed" and view["data"]["closed_at"]


def test_leave_closes_the_data_plane_and_a_rejoin_seeds_the_gap(lead_store):
    clock, paths, service, fake = lead_store
    resp = join_node(service, paths)
    sid = service.registry.store_id()
    beat(service, store_id=sid)  # the first seed
    clock.advance(86400)
    left_at = int(clock())
    code, _ = call(service, "POST", "/fleet/leave",
                   {"protocol": 1, "protocol_min": 1, "node_id": NODE, "instance_id": INSTANCE,
                    "drained": True, "remaining_bytes": 0},
                   cert_pem=service._test_cert[NODE])
    assert code == 200 and fake.auths == {}
    code, *_ = write(service, NODE, resp.store.write_token.reveal())
    assert code == 403
    # Joining again 5 days later: the same bucket, a new token, and a seed
    # of the gap only (from an hour before it left).
    clock.advance(5 * 86400)
    again = join_node(service, paths)
    assert again.store.bucket_id == resp.store.bucket_id
    assert fake.tokens() == {again.store.write_token.reveal()}
    seed = beat(service, store_id=sid)[0]
    assert seed["type"] == "start_seed"
    assert protocol.parse_time(seed["since"]).timestamp() == left_at - 3600
    assert write(service, NODE, again.store.write_token.reveal())[0] == 204


def test_delete_data_needs_a_revoked_node_and_its_id(lead_store, monkeypatch):
    clock, paths, service, fake = lead_store
    join_node(service, paths)
    bucket_id = service.registry.node_store(NODE)["bucket_id"]
    monkeypatch.setattr(admin, "make_store", lambda *_a, **_k: service.store)
    with pytest.raises(admin.Refusal, match="active"):
        admin.delete_data(paths, cfg(), NODE, None)
    admin.revoke(paths, NODE, cfg())
    about = admin.delete_data(paths, cfg(), "Kitchen Pi", None)
    assert about == {"node_id": NODE, "node_name": "Kitchen Pi",
                     "bucket_name": f"node-{NODE}", "bucket_id": bucket_id, "deleted": False,
                     "frozen": False, "keeps_history": None}  # no heartbeat yet
    assert bucket_id in fake.buckets
    with pytest.raises(admin.Refusal, match="not this node's id"):
        admin.delete_data(paths, cfg(), NODE, NODE2)
    assert bucket_id in fake.buckets
    assert admin.delete_data(paths, cfg(), NODE, NODE)["deleted"]
    assert bucket_id not in fake.buckets and service.registry.node_store(NODE) is None
    with pytest.raises(admin.Refusal, match="no data"):
        admin.delete_data(paths, cfg(), NODE, NODE)


# -- buckets: idempotent, race-safe, retention -------------------------------------


def test_bucket_creation_is_idempotent_and_survives_a_concurrent_creator(lead_store):
    _clock, paths, service, fake = lead_store
    join_node(service, paths)
    first = service.registry.node_store(NODE)["bucket_id"]
    assert service.store.ensure_bucket(NODE)["bucket_id"] == first
    assert sum(1 for b in fake.buckets.values() if b["name"] == f"node-{NODE}") == 1
    # Another process creates node2's bucket between the lookup and the create.
    influx = Influx(fake.send)

    def race(f, body):
        f.buckets[f.new_id()] = {"name": body["name"], "retention": 0}

    fake.before_bucket_create = race
    bucket, created = influx.ensure_bucket(ORG_ID, f"node-{NODE2}", 86400)
    assert not created and fake.buckets[bucket.id]["name"] == f"node-{NODE2}"
    assert sum(1 for b in fake.buckets.values() if b["name"] == f"node-{NODE2}") == 1


def test_concurrent_token_issues_leave_one_live_token(lead_store):
    _clock, paths, service, fake = lead_store
    join_node(service, paths)
    threads = [threading.Thread(target=service.store.issue, args=(NODE, "repoint"))
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    service.store.flush_deletions()
    current = service.registry.node_store(NODE)["auth_id"]
    assert list(fake.auths) == [current]


def test_a_revoke_landing_during_issue_wins(lead_store):
    _clock, paths, service, fake = lead_store
    join_node(service, paths)
    real = fake.send

    def send(method, path, body):
        answer = real(method, path, body)
        if method == "POST" and path == "/api/v2/authorizations":
            service.registry.set_state(NODE, "revoked", "operator")
        return answer

    service.store.influx = Influx(send)
    assert service.store.issue(NODE, "repoint") is None
    service.store.close(NODE)
    assert fake.auths == {}


def test_by_default_a_new_node_bucket_keeps_everything(lead_store):
    # The maintainer's decision (2026-11-29): nothing on the lead expires
    # unless its operator sets a number of days.
    _clock, paths, service, fake = lead_store
    assert store_mod.load_config({}).retention_days == 0
    join_node(service, paths)
    bucket_id = service.registry.node_store(NODE)["bucket_id"]
    assert fake.buckets[bucket_id]["retention"] == 0
    assert service.store.apply_retention() == 0  # already infinite: no PATCH
    assert fake.patches == []


def test_retention_follows_the_setting(lead_store):
    _clock, paths, service, fake = lead_store
    attach_store(service, fake, env={"FLEET_STORE_RETENTION_DAYS": "30"})
    service.store.check(force=True)
    join_node(service, paths)
    bucket_id = service.registry.node_store(NODE)["bucket_id"]
    assert fake.buckets[bucket_id]["retention"] == 30 * 86400
    # Back to 0 on an EXISTING bucket: said explicitly (everySeconds 0), so
    # an InfluxDB that reads an empty list as "no change" still keeps it all.
    attach_store(service, fake, env={"FLEET_STORE_RETENTION_DAYS": "0"})
    assert service.store.ready()
    assert service.store.apply_retention() == 1
    assert fake.patches[-1] == {"retentionRules": [{"type": "expire", "everySeconds": 0}]}
    assert fake.buckets[bucket_id]["retention"] == 0
    assert service.store.apply_retention() == 0


# -- the store route ---------------------------------------------------------------


def test_a_write_passes_through_byte_for_byte(lead_store):
    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    row = service.registry.node_store(NODE)
    body = gzip.compress(LINES * 2000)  # several chunks
    code, headers, out, _ = write(service, NODE, token, body=body,
                                  query=f"bucket={row['bucket_id']}&org={ORG_ID}"
                                  "&precision=ns")
    assert code == 204 and out == b"" and "X-Fleet-Refused" not in headers
    sent = fake.writes[-1]
    assert sent["body"] == body
    assert sent["target"] == (f"/api/v2/write?org={ORG_ID}&bucket={row['bucket_id']}"
                              "&precision=ns")
    assert sent["headers"]["Authorization"] == "Token " + token
    assert sent["headers"]["Content-Encoding"] == "gzip"
    assert sent["headers"]["User-Agent"] == "influxdb-oss-replication"
    assert fake.connections[-1].closed


def test_names_are_accepted_for_bucket_and_org_and_rewritten_to_ids(lead_store):
    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    row = service.registry.node_store(NODE)
    code, *_ = write(service, NODE, token, query=f"bucket=node-{NODE}&org=smokeping")
    assert code == 204
    assert fake.writes[-1]["query"] == {"org": ORG_ID, "bucket": row["bucket_id"]}


@pytest.mark.parametrize("status_code,headers,body", [
    (400, {"Content-Type": "application/json"}, b'{"code":"invalid","message":"line 1"}'),
    (401, {"Content-Type": "application/json"}, b'{"code":"unauthorized"}'),
    (404, {"Content-Type": "application/json"}, b'{"code":"not found"}'),
    (413, {"Content-Type": "application/json"}, b'{"code":"request too large"}'),
    (429, {"Retry-After": "7"}, b""),
    (500, {"Content-Type": "application/json"}, b'{"code":"internal error"}'),
    (503, {"Retry-After": "30", "X-Platform-Error-Code": "unavailable"}, b"{}"),
])
def test_influxdb_answers_come_back_as_they_were(lead_store, status_code, headers, body):
    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    fake.write_answer = (status_code, headers, body)
    code, got, out, _ = write(service, NODE, token)
    assert code == status_code and out == body
    for name, value in headers.items():
        assert got[name] == value
    assert "X-Fleet-Refused" not in got


def test_influxdb_down_is_a_retryable_refusal(lead_store):
    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    fake.down = True
    code, headers, out, _ = write(service, NODE, token)
    assert code == 503 and headers["Retry-After"] == "10"
    assert headers["X-Fleet-Refused"] == "unavailable"
    assert protocol.agent_action(json.loads(out)["code"]) == "backoff"
    assert fake.connections[-1].closed


def test_a_node_cannot_write_another_nodes_bucket(lead_store):
    _clock, paths, service, fake = lead_store
    token_a = join_node(service, paths).store.write_token.reveal()
    token_b = join_node(service, paths, node_id=NODE2,
                        instance="33333333-4444-4555-8666-777777777777").store.write_token.reveal()
    row_b = service.registry.node_store(NODE2)
    # A's certificate, B's bucket (by id or by name): refused by the lead.
    for bucket in (row_b["bucket_id"], row_b["bucket_name"]):
        code, headers, out, stream = write(service, NODE, token_a,
                                           query=f"bucket={bucket}&org={ORG_ID}")
        assert code == 400 and "query: bucket is not this node's" in json.loads(out)["reasons"]
        assert stream.tell() == 0
    # A's certificate, its own bucket, B's token: InfluxDB says no (403).
    code, headers, _out, _ = write(service, NODE, token_b)
    assert code == 403 and "X-Fleet-Refused" not in headers
    writes_before = len(fake.writes)
    assert write(service, NODE2, token_b)[0] == 204
    assert len(fake.writes) == writes_before + 1


@pytest.mark.parametrize("change,reason", [
    ({"method": "PUT"}, "method: POST only"),
    ({"query": "bucket={b}"}, "query: org is not this store's"),
    ({"query": "bucket={b}&org=fedcba9876543210"}, "query: org is not this store's"),
    ({"query": "bucket={b}&org={o}&orgID={o}"}, "query: org or orgID, not both"),
    ({"query": "bucket={b}&org={o}&bucket={b}"},
     "query: bucket, org (or orgID) and precision, once each"),
    ({"query": "bucket={b}&org={o}&rp=autogen"},
     "query: bucket, org (or orgID) and precision, once each"),
    ({"query": "bucket={b}&org={o}&precision=h"}, "query: precision is one of ns, us, ms, s"),
    ({"token": None}, "Authorization: Token and the node's write token"),
    ({"encoding": "br"}, "Content-Encoding: gzip or none"),
    ({"length": ""}, "Content-Length: required"),
])
def test_anything_but_this_nodes_write_call_is_refused_unread(lead_store, change, reason):
    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    row = service.registry.node_store(NODE)
    kw = {"token": token}
    kw.update(change)
    if "query" in kw:
        kw["query"] = kw["query"].format(b=row["bucket_id"], o=ORG_ID)
    code, headers, out, stream = write(service, NODE, **kw)
    assert code == 400 and headers["X-Fleet-Refused"] == "bad_request"
    if reason != "method: POST only":
        assert reason in json.loads(out)["reasons"]
    assert stream.tell() == 0 and fake.writes == []


def test_other_store_paths_are_not_routes(lead_store):
    _clock, paths, service, _fake = lead_store
    join_node(service, paths)
    for path in ("/fleet/store/api/v2/query", "/fleet/store/api/v2/buckets", "/fleet/store"):
        code, body = call(service, "POST", path, {}, cert_pem=service._test_cert[NODE])
        assert code == 400 and body["code"] == "bad_request"


def test_certificate_checks_on_the_store_route(lead_store, tmp_path):
    clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    row = service.registry.node_store(NODE)
    query = f"bucket={row['bucket_id']}&org={ORG_ID}"
    code, headers, _out, _ = store_write(service, None, b"x", query, token=token)
    assert code == 401 and headers["X-Fleet-Refused"] == "unauthenticated"
    # A certificate from another fleet's lead (verified by its own handshake
    # there, unknown here).
    other_paths, other = make_lead(tmp_path / "other")
    _k, resp = enroll(other, other_paths)
    code, headers, _out, _ = store_write(service, resp.cert_chain[0], b"x", query, token=token)
    assert code == 401
    # Expired.
    clock.advance(91 * 86400)
    code, headers, _out, _ = write(service, NODE, token)
    assert code == 401 and fake.writes == []


def test_too_large_is_refused_unread(lead_store):
    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    code, headers, _out, stream = write(service, NODE, token,
                                        length=str(protocol.MAX_STORE_BODY_BYTES + 1))
    assert code == 413 and headers["X-Fleet-Refused"] == "too_large"
    assert stream.tell() == 0 and fake.connections == []


def test_a_truncated_body_never_reaches_influxdb_as_a_write(lead_store):
    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    body = gzip.compress(LINES)
    code, _h, out, _ = write(service, NODE, token, body=body, length=str(len(body) + 10))
    assert code == 400 and json.loads(out)["reasons"] == ["body: truncated"]
    conn = fake.connections[-1]
    assert conn.closed and not conn.answered and fake.writes == []


def test_writes_beyond_the_concurrency_limit_are_asked_to_retry(lead_store):
    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    service._store_slots = threading.BoundedSemaphore(1)
    service._store_slots.acquire()
    code, headers, _out, _ = write(service, NODE, token)
    assert code == 503 and headers["Retry-After"] == "5"
    service._store_slots.release()
    assert write(service, NODE, token)[0] == 204


def test_a_revoked_nodes_refusals_are_logged_once_a_minute(lead_store, caplog):
    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    service.registry.set_state(NODE, "revoked", "operator")
    with caplog.at_level(logging.WARNING, logger="fleet.lead"):
        for _ in range(20):
            assert write(service, NODE, token)[0] == 403
    assert caplog.text.count("store write from node") == 1
    assert token not in caplog.text


def test_a_node_without_a_token_yet_is_asked_to_wait(lead_store):
    _clock, paths, service, fake = lead_store
    store = service.store
    service.store = None
    join_node(service, paths)
    service.store = store
    code, headers, _out, _ = store_write(service, service._test_cert[NODE], b"x",
                                         f"bucket=node-{NODE}&org={ORG_ID}", token="t" * 20)
    assert code == 503 and headers["Retry-After"] == "300"


# -- labels ------------------------------------------------------------------------


def test_operator_labels_win_over_what_the_node_proposes(lead_store):
    _clock, paths, service, _fake = lead_store
    join_node(service, paths)
    beat(service)
    node = service.registry.node(NODE)
    assert (node["node_name"], node["site_name"]) == ("Kitchen Pi", "Home")
    said = admin.label(paths, "Kitchen Pi", "Cocina", "Casa", False)
    assert "win over" in said
    beat(service)  # the node still calls itself Kitchen Pi / Home
    node = service.registry.node(NODE)
    assert (node["node_name"], node["site_name"]) == ("Cocina", "Casa")
    view = admin.nodes(paths, cfg(), service.store)[0]
    assert view["name_set_by"] == view["site_set_by"] == "operator"
    assert "Cocina *" in admin.nodes_text([view], 0)
    # --reset hands both back to the node.
    admin.label(paths, NODE, None, None, True)
    beat(service)
    node = service.registry.node(NODE)
    assert (node["node_name"], node["site_name"]) == ("Kitchen Pi", "Home")
    with pytest.raises(admin.Refusal, match="Say what"):
        admin.label(paths, NODE, None, None, False)
    with pytest.raises(admin.Refusal, match="--name"):
        admin.label(paths, NODE, "bad/name", None, False)


def test_token_labels_are_operator_labels(lead_store):
    _clock, paths, service, _fake = lead_store
    join = new_join(paths, name="Garage", site="Office")
    _key, body = enroll_body(join)
    code, out = call(service, "POST", "/fleet/enroll", body)
    assert code == 200
    service._test_cert = {NODE: out["cert_chain"][0]}
    beat(service)
    node = service.registry.node(NODE)
    assert (node["node_name"], node["site_name"]) == ("Garage", "Office")
    admin.label(paths, NODE, None, "Home", False)
    assert service.registry.node(NODE)["node_name"] == "Garage"


# -- the registry ------------------------------------------------------------------


def test_a_schema_1_registry_is_migrated_in_place(tmp_path):
    from fleet import registry as registry_mod

    path = tmp_path / "registry.db"
    conn = sqlite3.connect(path)
    conn.executescript(registry_mod._SCHEMA)
    conn.execute("INSERT INTO meta VALUES ('schema', '1')")
    conn.execute("INSERT INTO sites VALUES ('s1', 'Home', 0)")
    conn.execute("INSERT INTO nodes (node_id, node_name, site_id, state, state_at,"
                 " enrolled_at, instance_id) VALUES (?, 'n', 's1', 'active', 0, 0, ?)",
                 (NODE, INSTANCE))
    conn.commit()
    conn.close()
    reg = Registry(path)
    reg.check()
    assert reg.migrate() is True
    assert reg.migrate() is False
    assert reg.node(NODE)["reported_store_id"] is None
    assert reg.node_store(NODE) is None and reg.token_deletions() == []
    reg.check()


def test_a_registry_of_an_unknown_schema_is_refused(tmp_path):
    from fleet import registry as registry_mod

    path = tmp_path / "registry.db"
    conn = sqlite3.connect(path)
    conn.executescript(registry_mod._SCHEMA)
    conn.execute("INSERT INTO meta VALUES ('schema', '99')")
    conn.commit()
    conn.close()
    with pytest.raises(registry_mod.RegistryUnreadable):
        Registry(path).check()


def test_status_shows_the_store(lead_store):
    _clock, paths, service, _fake = lead_store
    service.store.ready()
    lead.housekeeping({"role": "lead", "state": "serving"}, paths, service.ca,
                      service.fleet.lead_id, ["lead.example"], service.registry, _stopped(),
                      store=service.store)
    facts = status.read(paths.root)["lead"]["store"]
    assert facts == {"state": "ready", "detail": "InfluxDB answers", "retention_days": 0,
                     "queue_mb": 256, "seed_days": 30, "url": LEAD_URL + "/fleet/store",
                     "directory": None, "credential": "operator"}


# -- review fixes: stalls, inflation, timeouts, untracked tokens, delete race ---------


class StallingInput:
    """A node that sends its first chunk, then nothing: the real socket's
    read timeout (set by the lead) raises; here it is raised directly."""

    def __init__(self, first: bytes):
        self.first = first
        self.reads = 0

    def read(self, n):
        self.reads += 1
        if self.reads == 1:
            return self.first[:n]
        raise TimeoutError()


class TimedSocket:
    def __init__(self, der):
        self.der = der
        self.timeouts = []
        self.current = None

    def getpeercert(self, binary_form=False):
        return self.der

    def gettimeout(self):
        return self.current

    def settimeout(self, value):
        self.timeouts.append(value)
        self.current = value


def test_a_stalled_body_frees_its_slot_and_is_retried(lead_store):
    from leadkit import der_of

    from fleet import service as service_mod

    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    service._store_slots = threading.BoundedSemaphore(1)
    row = service.registry.node_store(NODE)
    sock = TimedSocket(der_of(service._test_cert[NODE]))
    environ = {"REQUEST_METHOD": "POST", "PATH_INFO": protocol.STORE_WRITE_PATH,
               "QUERY_STRING": f"bucket={row['bucket_id']}&org={ORG_ID}",
               "CONTENT_LENGTH": str(10 * service_mod.STORE_CHUNK),
               "HTTP_AUTHORIZATION": "Token " + token,
               "wsgi.input": StallingInput(b"x" * service_mod.STORE_CHUNK),
               "gunicorn.socket": sock}
    seen = {}
    out = b"".join(service(environ, lambda st, h: seen.update(status=st, headers=dict(h))))
    assert seen["status"].startswith("503") and seen["headers"]["Retry-After"] == "10"
    assert seen["headers"]["X-Fleet-Refused"] == "unavailable"
    assert json.loads(out)["code"] == "unavailable"
    # Reads were bounded, and the socket got its own timeout back.
    assert sock.timeouts[0] == service_mod.STORE_READ_TIMEOUT and sock.current is None
    conn = fake.connections[-1]
    assert conn.closed and not conn.answered and fake.writes == []
    # The one slot is free again.
    assert write(service, NODE, token)[0] == 204


def test_a_body_slower_than_the_deadline_is_cut(lead_store):
    from fleet import service as service_mod

    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    ticks = iter(range(0, 10000, service_mod.STORE_BODY_DEADLINE // 2))
    service.monotonic = lambda: next(ticks)
    body = b"y" * (4 * service_mod.STORE_CHUNK)
    code, headers, _out, _ = write(service, NODE, token, body=body, encoding=None)
    assert code == 503 and headers["X-Fleet-Refused"] == "unavailable"
    assert fake.writes == [] and fake.connections[-1].closed


def test_a_gzip_body_that_inflates_past_the_limit_is_refused(lead_store, monkeypatch):
    from fleet import service as service_mod

    _clock, paths, service, fake = lead_store
    token = join_node(service, paths).store.write_token.reveal()
    monkeypatch.setattr(service_mod, "MAX_STORE_DECODED_BYTES", 1 << 20)
    bomb = gzip.compress(b"0" * (2 << 20))
    code, headers, _out, _ = write(service, NODE, token, body=bomb)
    assert code == 413 and headers["X-Fleet-Refused"] == "too_large"
    assert fake.writes == [] and not fake.connections[-1].answered
    # Two members, each under the limit, together over it: counted too.
    pair = gzip.compress(b"0" * (700 << 10)) + gzip.compress(b"0" * (700 << 10))
    assert write(service, NODE, token, body=pair)[0] == 413
    # Under the limit, and a body that is not gzip at all (InfluxDB judges).
    assert write(service, NODE, token, body=gzip.compress(b"0" * (900 << 10)))[0] == 204
    fake.write_answer = (400, {"Content-Type": "application/json"}, b'{"code":"invalid"}')
    assert write(service, NODE, token, body=b"not gzip")[0] == 400


def test_writes_get_30_seconds_management_calls_10():
    from fleet import influx

    s = store_mod.Store(store_mod.load_config({"INFLUX_TOKEN": ADMIN_TOKEN}), registry=None)
    conn = s.connect()  # not connected: no socket opens here
    assert conn.timeout == store_mod.WRITE_TIMEOUT == 30
    assert influx.TIMEOUT == 10


def test_a_token_a_crash_left_untracked_is_deleted(lead_store):
    clock, paths, service, fake = lead_store
    join_node(service, paths)
    current = service.registry.node_store(NODE)["auth_id"]
    influx = Influx(fake.send)
    # Created in InfluxDB, then the lead died before recording it.
    orphan, _ = influx.create_write_token(
        ORG_ID, service.registry.node_store(NODE)["bucket_id"],
        store_mod.TOKEN_DESCRIPTION.format(store_id=service.store.store_id(), node_id=NODE))
    # Someone else's token on the same InfluxDB is not ours to touch.
    foreign, _ = influx.create_write_token(ORG_ID, "aaaaaaaaaaaaaaaa", "grafana writer")
    assert service.store.reconcile_tokens() == 1
    assert set(fake.auths) == {current, foreign}
    # Hourly, not every tick.
    influx.create_write_token(ORG_ID, "aaaaaaaaaaaaaaaa", store_mod.TOKEN_DESCRIPTION.format(
        store_id=service.store.store_id(), node_id=NODE2))
    assert service.store.reconcile_tokens() == 0
    clock.advance(store_mod.RECONCILE_SECONDS)
    assert service.store.reconcile_tokens() == 1


def test_delete_data_rechecks_in_the_transaction_and_deletes_only_node_buckets(lead_store):
    _clock, paths, service, fake = lead_store
    join_node(service, paths)
    service.registry.set_state(NODE, "revoked", "operator")
    # A rejoin lands between the confirmation and the delete.
    with service.registry._db(write=True) as conn:
        conn.execute("UPDATE nodes SET state = 'active' WHERE node_id = ?", (NODE,))
    bucket_id = service.registry.node_store(NODE)["bucket_id"]
    assert service.store.delete_data(NODE) == "active"
    assert bucket_id in fake.buckets
    # A row that names any other bucket is never deleted.
    service.registry.set_state(NODE, "revoked", "operator")
    service.registry.update_store(NODE, bucket_name="smokeping", bucket_id="aaaaaaaaaaaaaaaa")
    with pytest.raises(store_mod.NotANodeBucket):
        service.store.delete_data(NODE)
    assert "aaaaaaaaaaaaaaaa" in fake.buckets and service.registry.node_store(NODE)


def test_the_lead_row_says_unknown_when_its_bucket_is_not_confirmed(tmp_path):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    fake = FakeInflux()
    attach_store(service, fake, lead_node_id=NODE, clock=clock)
    fake.down = True
    lead_cfg = settings.load({"FLEET_LEAD_URLS": LEAD_URL, "FLEET_NODE_ID": NODE})
    view = admin.nodes(paths, lead_cfg, service.store)[0]
    assert view["is_lead"] and view["state"] is None
    assert view["data"]["state"] == "unknown" and view["data"]["bucket_id"] is None


def test_the_lead_reads_influxdbs_null_lists_as_empty(lead_store):
    # 2.9 answers {"buckets": null} / {"authorizations": null} for an empty
    # list (the fake does too, by default): no bucket, no token, no error.
    _clock, _paths, service, fake = lead_store
    influx = service.store.influx
    assert influx.find_bucket(ORG_ID, "node-none") is None
    fake.auths.clear()
    assert influx.list_tokens(ORG_ID) == []


@pytest.mark.parametrize("body", [b'{"orgs": null}', b'{"buckets": null}',
                                  b'{"authorizations": null}'])
def test_each_lead_parser_reads_a_literal_null_list_as_empty(body):
    # Not through the fake: the exact bytes InfluxDB 2.9 sends, to each
    # parser of fleet/influx.py.
    from fleet.influx import Answer, InfluxRefused
    influx = Influx(lambda method, path, payload: Answer(200, body))
    if b"orgs" in body:
        with pytest.raises(InfluxRefused) as err:  # no such org: 404, not a crash
            influx.org_id("smokeping")
        assert err.value.status == 404
    elif b"buckets" in body:
        assert influx.find_bucket(ORG_ID, "node-x") is None
    else:
        assert influx.list_tokens(ORG_ID) == []
