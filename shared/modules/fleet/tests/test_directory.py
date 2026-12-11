"""The lead's node directory (fleet/directory.py): what the lead's Grafana
reads to show the fleet. Against tests/fakeinflux.py, which answers like
InfluxDB 2.9 (empty lists as null, Flux CSV with \\r\\n and a blank line
after each table, an empty result as a lone line end)."""

import logging

import pytest
from fakeinflux import ORG_ID, FakeInflux, flux_csv

from fleet import admin, directory, settings
from fleet.directory import BUCKET, Directory, Point
from fleet.influx import Answer, Influx, InfluxRefused, parse_csv
from leadkit import NODE, NODE2, Clock, attach_store, make_lead
from test_lead_store import beat, join_node

LEAD_SELF = "0b1e2f3a-5c6d-4e7f-8a9b-0c1d2e3f4a5b"


@pytest.fixture
def lead(tmp_path):
    clock = Clock(start=1_800_000_000.0)
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    fake = FakeInflux()
    store = attach_store(service, fake, clock=clock)
    assert store.check(force=True) == "ready"
    return clock, paths, service, fake


def make_directory(service, fake, clock, cfg=None):
    cfg = cfg or settings.load({"FLEET_LEAD_MODE": "dedicated"})
    return Directory(service.store,
                     views=lambda: admin.node_views(service.registry, cfg, service.store),
                     influx=Influx(fake.send), clock=clock)


def points(fake, measurement):
    return [line for line in fake.lines.get(BUCKET, []) if line.startswith(measurement + ",")]


def fields_of(line):
    """{field: raw text} of one line-protocol line (test-simple parser)."""
    _head, body, _ts = _split(line)
    out = {}
    for part in _fields(body):
        key, value = part.split("=", 1)
        out[key] = value
    return out


def _split(line):
    head, rest = line.split(" ", 1)
    body, ts = rest.rsplit(" ", 1)
    return head, body, ts


def _fields(body):
    parts, cur, quoted = [], "", False
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            cur += body[i:i + 2]
            i += 2
            continue
        if ch == '"':
            quoted = not quoted
        if ch == "," and not quoted:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    parts.append(cur)
    return parts


# -- line protocol ------------------------------------------------------------------


def test_point_escapes_and_types():
    line = (Point("fleet_node").tag("node_id", "a b").field("name", 'Ana\'s "kitchen"')
            .field("is_lead", True).field("queue_bytes", 3).field("loss", 0.25)
            .field("absent", None).field("nan", float("nan")).line(1800000000))
    assert line == ('fleet_node,node_id=a\\ b name="Ana\'s \\"kitchen\\"",is_lead=true,'
                    'queue_bytes=3i,loss=0.25 1800000000')
    assert Point("fleet_node").tag("node_id", "x").line(1) is None


def test_parse_csv_reads_every_table_and_no_rows():
    body = (b",result,table,_time,_value\r\n,_result,0,2027-01-01T00:00:00Z,1\r\n\r\n"
            b",result,table,_time,_value,target\r\n,_result,1,2027-01-01T00:05:00Z,2,G\r\n\r\n")
    assert parse_csv(body) == [
        {"result": "_result", "table": "0", "_time": "2027-01-01T00:00:00Z", "_value": "1"},
        {"result": "_result", "table": "1", "_time": "2027-01-01T00:05:00Z", "_value": "2",
         "target": "G"}]
    assert parse_csv(b"\r\n") == [] and parse_csv(b"") == []


# -- what each node's row says ----------------------------------------------------------


def test_data_text_says_queue_full_and_seeding_before_the_state():
    base = {"data": {"state": "replicating"}}
    assert directory.data_text(base) == "replicating"
    assert directory.data_text(dict(base, replication={"queue_full_seen": True})) == "queue full"
    seed = {"state": "running", "since": "2027-01-01T00:00:00Z",
            "until": "2027-01-31T00:00:00Z", "cursor": "2027-01-16T00:00:00Z"}
    assert directory.data_text(dict(base, seed=seed)) == "seeding 50 %"
    assert directory.data_text(dict(base, seed=dict(seed, state="paused"))) == "seed paused 50 %"
    assert directory.data_text(dict(base, seed=dict(seed, state="done"))) == "replicating"
    assert directory.data_text(dict(base, seed=dict(seed, state="failed"))) == \
        "replicating, seed failed"
    assert directory.data_text({"data": {"state": "closed"}}) == "closed (kept)"
    assert directory.data_text({"data": None}) == "-"


def test_state_word():
    assert directory.state_word({"state": "active", "stale": False}) == "active"
    assert directory.state_word({"state": "active", "stale": True}) == "silent"
    assert directory.state_word({"state": "revoked", "stale": False}) == "revoked"
    assert directory.state_word({"state": None}) == "not_joined"


def test_quality_takes_the_median_of_medians_and_the_mean_loss():
    rows = parse_csv(flux_csv(["_time", "_field", "_value", "target"], [
        ["2027-01-15T08:00:00Z", "median", "0.010", "A"],
        ["2027-01-15T08:00:00Z", "loss", "0", "A"],
        ["2027-01-15T08:05:00.123456Z", "median", "0.030", "B"],
        ["2027-01-15T08:05:00Z", "loss", "0.2", "B"],
        ["2027-01-15T08:00:00Z", "median", "0.020", "C"],
        ["2027-01-15T08:00:00Z", "loss", "", "C"],
    ]))
    fields, newest = directory.quality(rows)
    assert fields == {"targets": 3, "latency": 0.020, "loss": pytest.approx(0.1)}
    assert newest == 1800000300
    assert directory.quality([]) == ({"targets": 0}, None)


# -- the writer ----------------------------------------------------------------------


def _answer_queries(rows_by_kind):
    def answer(fake, flux):
        if "-30m" in flux:
            kind = "quality"
        elif "-2h" in flux:
            kind = "targets"
        else:
            kind = "fresh"
        bucket = flux.split('"', 2)[1]
        header, rows = rows_by_kind.get((kind, bucket), ([], []))
        if not rows:
            return Answer(200, b"\r\n")
        return Answer(200, flux_csv(header, rows))
    return answer


def test_writes_the_directory_for_every_node_with_its_labels(lead):
    clock, paths, service, fake = lead
    join_node(service, paths, NODE)
    join_node(service, paths, NODE2)
    store_id = service.registry.store_id()
    beat(service, NODE, store_id=store_id, replication={
        "store_id": store_id, "remaining_bytes": 3 << 20, "latest_response_code": 204,
        "queue_full_seen": False, "max_queue_bytes": 256 << 20})
    admin_cfg = settings.load({"FLEET_LEAD_MODE": "dedicated"})
    service.registry.set_labels(NODE2, name="Office", site="Work")
    bucket = f"node-{NODE}"
    fake.query_answer = _answer_queries({
        ("quality", bucket): (["_time", "_field", "_value", "target"], [
            ["2027-01-15T08:00:00Z", "median", "0.012", "Google"],
            ["2027-01-15T08:00:00Z", "loss", "0.1", "Google"]]),
        ("targets", bucket): (["_measurement", "_field", "_value", "target", "category"], [
            ["latency", "median", "0.012", "Google", "topsites"],
            ["latency", "step", "300", "Google", "topsites"],
            ["http_latency", "median", "0.2", "Google_h2", "topsites"],
            ["http_latency", "step", "60", "Google_h2", "topsites"],
            # A probe whose step the exporter did not know: listed, no step.
            ["dns_latency", "median", "0.03", "Quad9", "dns"],
            # A step with no median is no measurement.
            ["tcp_latency", "step", "300", "Gone", "topsites"],
            ["wifi_link", "median", "10", "x", "y"]]),
    })
    d = make_directory(service, fake, clock, admin_cfg)
    d.tick()

    assert BUCKET in [b["name"] for b in fake.buckets.values()]
    nodes = {fields_of(line)["name"]: fields_of(line) for line in points(fake, "fleet_node")}
    assert set(nodes) == {'"Kitchen Pi"', '"Office"'}
    kitchen, office = nodes['"Kitchen Pi"'], nodes['"Office"']
    assert kitchen["entry"] == f'"{bucket}|Kitchen Pi · Home"'
    assert kitchen["state"] == '"active"' and kitchen["data_text"] == '"replicating"'
    assert kitchen["state_text"] == '"active"'
    assert kitchen["queue_bytes"] == f"{3 << 20}i" and kitchen["queue_full"] == "false"
    assert kitchen["newest_point"] == "1800000000i"
    assert office["label"] == '"Office · Work"'
    # Office does not replicate yet: it holds a bucket, so it is pickable.
    assert office["entry"] == f'"node-{NODE2}|Office · Work"'
    # The tag is the node id, never the name.
    assert all(f"node_id={NODE}" in line or f"node_id={NODE2}" in line
               for line in points(fake, "fleet_node"))

    quality = {line.split(" ")[0]: fields_of(line) for line in points(fake, "fleet_quality")}
    assert quality[f"fleet_quality,node_id={NODE}"] == {
        "targets": "1i", "latency": "0.012", "loss": "0.1"}
    # Nothing measured in the window: 0 targets, no latency or loss.
    assert quality[f"fleet_quality,node_id={NODE2}"] == {"targets": "0i"}
    targets = points(fake, "fleet_target")
    assert sorted(t.split(" ")[0] for t in targets) == sorted([
        f"fleet_target,category=dns,layer=dns_latency,node_id={NODE},target=Quad9",
        f"fleet_target,category=topsites,layer=latency,node_id={NODE},target=Google",
        f"fleet_target,category=topsites,layer=http_latency,node_id={NODE},target=Google_h2"])
    by_layer = {t.split(",layer=")[1].split(",")[0]: fields_of(t) for t in targets}
    assert by_layer["latency"] == {"measured": "true", "step": "300i"}
    assert by_layer["dns_latency"] == {"measured": "true"}


def test_a_label_change_shows_at_the_next_minute_and_the_slow_parts_wait(lead):
    clock, paths, service, fake = lead
    join_node(service, paths, NODE)
    d = make_directory(service, fake, clock)
    d.tick()
    queries = len(fake.queries)
    clock.advance(30)
    d.tick()
    assert len(points(fake, "fleet_node")) == 1  # not due yet
    service.registry.set_labels(NODE, name="Ana's kitchen")
    clock.advance(31)
    d.tick()
    last = fields_of(points(fake, "fleet_node")[-1])
    assert last["name"] == "\"Ana's kitchen\""
    # A node with nothing yet is asked again within the minute (quality)...
    assert len([q for q in fake.queries[queries:] if "-30m" in q]) == 1
    assert not [q for q in fake.queries[queries:] if "-2h" in q]
    clock.advance(300)
    d.tick()
    # ...and its targets every five minutes until it has some.
    assert [q for q in fake.queries[queries:] if "-2h" in q]


def test_a_node_with_data_is_asked_every_5_minutes_and_hourly(lead):
    clock, paths, service, fake = lead
    join_node(service, paths, NODE)
    bucket = f"node-{NODE}"
    fake.query_answer = _answer_queries({
        ("quality", bucket): (["_time", "_field", "_value", "target"], [
            ["2027-01-15T08:00:00Z", "median", "0.012", "Google"]]),
        ("targets", bucket): (["_measurement", "_field", "_value", "target", "category"], [
            ["latency", "median", "0.012", "Google", "topsites"]])})
    d = make_directory(service, fake, clock)
    d.tick()
    first = len(fake.queries)
    for _ in range(4):
        clock.advance(60)
        d.tick()
    assert len(fake.queries) == first  # nothing due for 5 minutes
    clock.advance(60)
    d.tick()
    assert [q for q in fake.queries[first:]] and all("-30m" in q for q in fake.queries[first:])


def test_a_finished_history_copy_is_looked_at_at_once(lead):
    clock, paths, service, fake = lead
    join_node(service, paths, NODE)
    bucket = f"node-{NODE}"
    fake.query_answer = _answer_queries({
        ("quality", bucket): (["_time", "_field", "_value", "target"], [
            ["2027-01-15T08:00:00Z", "median", "0.012", "Google"]]),
        ("targets", bucket): (["_measurement", "_field", "_value", "target", "category"], [
            ["latency", "median", "0.012", "Google", "topsites"]])})
    views = [admin.node_views(service.registry, settings.load({"FLEET_LEAD_MODE": "dedicated"}),
                              service.store)[0]]
    views[0] = dict(views[0], seed={"state": "running"})
    d = Directory(service.store, views=lambda: views, influx=Influx(fake.send), clock=clock)
    d.tick()
    first = len(fake.queries)
    clock.advance(60)
    views[0] = dict(views[0], seed={"state": "done"})
    d.tick()
    assert any("-2h" in q for q in fake.queries[first:])


def test_an_unreachable_influxdb_ends_the_round_and_nothing_is_marked_done(lead, caplog):
    from fleet.influx import InfluxUnreachable

    clock, paths, service, fake = lead
    join_node(service, paths, NODE)
    join_node(service, paths, NODE2)
    asked = []

    def hung(method, path, body):
        if path.startswith("/api/v2/query"):
            asked.append(path)
            raise InfluxUnreachable()
        return fake.send(method, path, body)

    d = make_directory(service, fake, clock)
    d.influx = Influx(hung)
    with caplog.at_level(logging.WARNING, logger="fleet.directory"):
        d.tick()
    assert len(asked) == 1  # not one timeout per node
    assert "the directory write failed (InfluxDB answered 0)" in caplog.text
    d.influx = Influx(fake.send)
    clock.advance(60)
    d.tick()
    # The whole round again: both nodes' quality and targets.
    assert len([q for q in fake.queries if "-30m" in q]) == 2
    assert len([q for q in fake.queries if "-2h" in q]) == 2


def test_an_error_table_is_a_failure_not_rows(lead):
    clock, paths, service, fake = lead
    fake.query_answer = lambda f, flux: Answer(
        200, b",result,table,error,reference\r\n,_result,0,runtime error,\r\n\r\n")
    with pytest.raises(InfluxRefused):
        Influx(fake.send).query(ORG_ID, "x")


def test_a_node_without_data_on_the_lead_is_not_pickable(lead):
    clock, paths, service, fake = lead
    join_node(service, paths, NODE)
    admin.revoke(paths, NODE)
    service.registry.forget_store_if_inactive(NODE, lambda row: None)
    d = make_directory(service, fake, clock)
    d.tick()
    row = fields_of(points(fake, "fleet_node")[0])
    assert row["state"] == '"revoked"' and row["entry"] == '""' and row["bucket"] == '""'
    # No bucket, nothing to ask.
    assert fake.queries == []


def test_the_lead_itself_is_a_node_with_its_own_bucket(lead, tmp_path):
    clock, paths, service, fake = lead
    attach_store(service, fake, clock=clock, lead_node_id=LEAD_SELF)
    service.store.check(force=True)
    cfg = settings.load({"FLEET_LEAD_MODE": "node", "FLEET_NODE_ID": LEAD_SELF,
                         "FLEET_NODE_NAME": "Lead Pi", "FLEET_SITE_NAME": "Home"})
    d = make_directory(service, fake, clock, cfg)
    d.tick()
    row = fields_of(points(fake, "fleet_node")[0])
    assert row["is_lead"] == "true" and row["state"] == '"not_joined"'
    assert row["state_text"] == '"this lead"'
    assert row["entry"] == '"smokeping|Lead Pi · Home"'
    assert any('from(bucket: "smokeping")' in q for q in fake.queries)


def test_freshness_looks_back_once_when_the_recent_window_is_empty(lead):
    clock, paths, service, fake = lead
    join_node(service, paths, NODE)
    bucket = f"node-{NODE}"
    fake.query_answer = _answer_queries({
        ("fresh", bucket): (["_time"], [["2027-01-10T00:00:00Z"]])})
    d = make_directory(service, fake, clock)
    d.tick()
    row = fields_of(points(fake, "fleet_node")[0])
    assert row["newest_point"] == str(1799539200) + "i"
    fresh_queries = [q for q in fake.queries if "-7d" in q]
    assert len(fresh_queries) == 1
    clock.advance(300)
    d.tick()
    assert len([q for q in fake.queries if "-7d" in q]) == 1  # cached for 30 minutes
    # No quality point without rows, but the count of targets is there.
    assert all("targets=0i" in q for q in points(fake, "fleet_quality"))


def test_retention_follows_the_store(lead):
    clock, paths, service, fake = lead
    d = make_directory(service, fake, clock)
    d.tick()
    bucket = next(b for b in fake.buckets.values() if b["name"] == BUCKET)
    assert service.store.cfg.retention_seconds == 0  # the default: keep forever
    assert bucket["retention"] == 0


def test_the_directory_bucket_follows_a_change_both_ways(lead):
    clock, paths, service, fake = lead
    attach_store(service, fake, env={"FLEET_STORE_RETENTION_DAYS": "90"}, clock=clock)
    service.store.check(force=True)
    make_directory(service, fake, clock).tick()
    bucket = next(b for b in fake.buckets.values() if b["name"] == BUCKET)
    assert bucket["retention"] == 90 * 86400
    attach_store(service, fake, env={"FLEET_STORE_RETENTION_DAYS": "0"}, clock=clock)
    service.store.check(force=True)
    make_directory(service, fake, clock).tick()
    assert bucket["retention"] == 0
    assert fake.patches[-1] == {"retentionRules": [{"type": "expire", "everySeconds": 0}]}


def test_influx_away_is_logged_and_retried(lead, caplog):
    clock, paths, service, fake = lead
    join_node(service, paths, NODE)
    d = make_directory(service, fake, clock)
    original = fake.send

    def refuse_writes(method, path, body):
        if path.startswith("/api/v2/write"):
            return Answer(503, b'{"code":"unavailable"}')
        return original(method, path, body)

    d.influx = Influx(refuse_writes)
    with caplog.at_level(logging.WARNING, logger="fleet.directory"):
        d.tick()
    assert "the directory write failed (InfluxDB answered 503)" in caplog.text
    assert "unavailable" not in caplog.text  # never what InfluxDB said
    d.influx = Influx(fake.send)
    clock.advance(60)
    d.tick()
    assert points(fake, "fleet_node")


def test_nothing_when_the_store_is_not_ready(lead):
    clock, paths, service, fake = lead
    service.store.state = "unreachable"
    d = make_directory(service, fake, clock)
    d.tick()
    assert fake.lines == {} and BUCKET not in [b["name"] for b in fake.buckets.values()]


def test_a_query_answer_too_long_is_a_failure_not_a_shorter_answer():
    class Conn:
        def __init__(self, *a, **k):
            pass

        def request(self, *a, **k):
            pass

        def getresponse(self):
            class R:
                status = 200

                def read(self, n):
                    return b"x" * n
            return R()

        def close(self):
            pass

    from fleet import influx

    original = influx.http.client.HTTPConnection
    influx.http.client.HTTPConnection = Conn
    try:
        send = influx.http_sender("http://influxdb:8086", influx.Secret("t"), max_bytes=10)
        with pytest.raises(InfluxRefused):
            Influx(send).query(ORG_ID, "x")
    finally:
        influx.http.client.HTTPConnection = original


def test_the_directory_has_its_own_thread_and_survives_failing(lead, caplog):
    import threading

    from fleet import lead as lead_mod

    clock, paths, service, fake = lead
    join_node(service, paths, NODE)
    d = make_directory(service, fake, clock)
    stop = threading.Event()
    stop.set()  # one round
    lead_mod.directory_loop(d, service.store, stop, tick=0)
    assert points(fake, "fleet_node")

    class Broken:
        def tick(self):
            raise RuntimeError("boom")

    with caplog.at_level(logging.WARNING, logger="fleet"):
        lead_mod.directory_loop(Broken(), service.store, stop, tick=0)
    assert "node directory failed (RuntimeError)" in caplog.text
    # The status is housekeeping's, which no longer runs the directory.
    import inspect
    assert "directory" not in inspect.signature(lead_mod.housekeeping).parameters


def test_every_query_the_lead_runs_makes_one_type_before_it_ungroups():
    """Flux refuses to merge tables whose _value types differ (staging,
    2026-11-29: TARGETS_FLUX's int step beside its float median). No test
    here can run Flux, so this reads each query the lead runs: a group()
    must come after toFloat(), or after a keep() that drops _value."""
    queries = {n: getattr(directory, n) for n in dir(directory) if n.endswith("_FLUX")}
    assert set(queries) == {"QUALITY_FLUX", "FRESHNESS_FLUX", "TARGETS_FLUX"}
    for name, flux in queries.items():
        before = flux[:flux.index("|> group()")]
        last_keep = before.rfind("keep(columns:")
        drops_value = last_keep >= 0 and '"_value"' not in before[last_keep:]
        assert "|> toFloat()" in before or drops_value, name


def test_targets_without_a_step_are_listed_and_steps_parse_from_floats():
    rows = parse_csv(flux_csv(["_measurement", "_field", "_value", "target", "category"], [
        # toFloat() makes the step a float: 300.0 is still 300 s.
        ["latency", "median", "0.012", "Google", "topsites"],
        ["latency", "step", "300", "Google", "topsites"],
        ["latency", "median", "0.020", "NoStep", "topsites"]]))
    out = {p.tags["target"]: p.fields for p in directory.target_points("n", rows)}
    assert out == {"Google": {"measured": True, "step": 300},
                   "NoStep": {"measured": True}}


def test_a_failing_query_is_warned_once_with_an_error_id_and_shown_in_status(lead, caplog):
    clock, paths, service, fake = lead
    join_node(service, paths, NODE)

    def refuse_targets(f, flux):
        if "-2h" in flux:
            return Answer(400, b'{"code":"invalid","message":"schema collision"}')
        return Answer(200, b"\r\n")

    fake.query_answer = refuse_targets
    d = make_directory(service, fake, clock)
    with caplog.at_level(logging.INFO, logger="fleet.directory"):
        d.tick()
        clock.advance(300)
        d.tick()
    warned = [r for r in caplog.records if "targets query for node" in r.getMessage()]
    assert len(warned) == 1 and warned[0].levelno == logging.WARNING
    assert NODE in warned[0].getMessage() and "error id" in warned[0].getMessage()
    assert "schema collision" not in caplog.text  # never what InfluxDB said
    facts = service.store.facts()["directory"]
    assert facts["state"] == "failing" and facts["failing"] == ["targets"]
    assert facts["nodes_failing"] == 1 and len(facts["error_ids"]) == 1
    fake.query_answer = None
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="fleet.directory"):
        clock.advance(300)
        d.tick()
    assert "works again" in caplog.text
    assert service.store.facts()["directory"]["state"] == "ok"


def test_only_a_serving_lead_writes_the_directory_the_alerter_reads(lead):
    """alerter/fleet_nodes.py alerts for a probe only from fresh fleet_node
    rows, so a lead that does not serve (a standby, one that handed the role
    over) must write none: that is what keeps two leads from alerting for
    the same probe."""
    import threading

    from fleet import lead as lead_mod

    clock, paths, service, fake = lead
    join_node(service, paths, NODE)
    d = make_directory(service, fake, clock)
    stop = threading.Event()
    stop.set()  # one round
    lead_mod.directory_loop(d, service.store, stop, tick=0, serving=lambda: False)
    assert not points(fake, "fleet_node")
    lead_mod.directory_loop(d, service.store, stop, tick=0, serving=lambda: True)
    assert points(fake, "fleet_node")
