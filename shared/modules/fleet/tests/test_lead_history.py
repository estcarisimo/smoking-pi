"""One lead reads the history another holds, one hour at a time
(docs/fleet-reference.md, "The history another lead reads"): who may, what
comes out, and what it costs the lead that answers."""

import gzip
import json

import pytest
from fakeinflux import ORG_ID
from leadkit import LEAD_URL, NODE, NODE2, attach_store, enroll, make_lead, rebuild
from pointinflux import NS, PointInflux
from test_move_history import moved  # noqa: F401 (a fixture)
from test_standby import STANDBY_URL, Wsgi, run_join, standby_cfg, standby_service, token

from fleet import admin, history, nodeinflux, protocol, reconcile, settings
from fleet.transport import LeadError, Tls, call

T0 = int(protocol.parse_time("2026-11-01T00:00:00Z").timestamp())
BUCKET = f"node-{NODE}"
ON = {"FLEET_LEAD_SHARE_HISTORY": "true"}
#: Every type InfluxDB has, an empty text, and the characters line protocol escapes.
POINTS = f"""\
latency,target=Google\\ DNS,category=dns median=0.0123,loss=0,pings=10i {T0}123456789
latency,target=Google\\ DNS,category=dns median=2.5e-07 {T0 + 300}000000000
incident,id=1 detail="",summary="Loss on \\"wlan0\\", path C:\\\\x",open=true,seen=7u {T0}000000000
odd\\,\\ name,k\\=ey=a\\b\\,\\=\\ c text="two
lines" {T0 + 3599}999999999
latency,target=Google\\ DNS,category=dns median=0.02 {T0 + 3 * 3600}000000000
"""
FLEET = f'fleet_node,node_id={NODE} name="Cabin",bucket="",is_lead=false {T0}000000000\n'


class Leads:
    """The active lead with its store, and a standby that asks it."""

    def __init__(self, tmp_path):
        self.paths, self.lead = make_lead(tmp_path / "active")
        self.fake = PointInflux()
        store = attach_store(self.lead, self.fake)
        store.check(force=True)
        _key, self.node = enroll(self.lead, self.paths)
        self.spaths, *_ = run_join(tmp_path, self.paths, self.lead, token(self.paths))
        self.lead_id = json.loads(self.spaths.fleet.read_text())["lead_id"]
        self.lead.shares_history = True
        self.fake.send("POST", "/api/v2/buckets", {"orgID": ORG_ID, "name": "fleet"})
        self.fake.put(BUCKET, POINTS)
        self.fake.put("fleet", FLEET)

    def ask(self, route, answer, message, chain=None, url=LEAD_URL, service=None):
        tls = Tls(self.spaths.root_cert, chain or self.spaths.lead_client)
        return call(Wsgi(**{url: service or self.lead}), url, "POST", route, message, answer, tls)

    def request(self, cls=protocol.LeadHistoryRequest, lead_id=None, **fields):
        return cls(protocol=1, protocol_min=1, lead_id=lead_id or self.lead_id, **fields)

    def buckets(self, bucket=None, **kw) -> dict:
        out = self.ask(protocol.LEAD_HISTORY_PATH, protocol.LeadHistoryResponse,
                       self.request(bucket=bucket), **kw)
        return {b.name: b for b in out.buckets}

    def hour(self, bucket, start, **fields):
        return self.request(protocol.LeadHistoryHourRequest, bucket=bucket,
                            hour=reconcile._iso(start), **fields)

    def count(self, bucket, start) -> dict:
        out = self.ask(protocol.LEAD_HISTORY_COUNT_PATH, protocol.LeadHistoryCount,
                       self.hour(bucket, start))
        return {c.m: c.n for c in out.counts}

    def points(self, bucket, start) -> str:
        status, body = Wsgi(**{LEAD_URL: self.lead}).request(
            "POST", LEAD_URL + protocol.LEAD_HISTORY_POINTS_PATH,
            protocol.encode_json(self.hour(bucket, start)).encode(),
            Tls(self.spaths.root_cert, self.spaths.lead_client))
        assert status == 200, body
        return gzip.decompress(body).decode()


@pytest.fixture
def leads(tmp_path):
    return Leads(tmp_path)


def refusal(ask) -> str:
    with pytest.raises(LeadError) as refused:
        ask()
    return refused.value.code


# -- what comes out -------------------------------------------------------------------


@pytest.mark.parametrize("bucket", [BUCKET, "fleet"])
def test_the_points_that_come_out_are_the_points_that_went_in(leads, bucket):
    about = leads.buckets(bucket)[bucket]
    first, last = (int(protocol.parse_time(h).timestamp())
                   for h in (about.first_hour, about.last_hour))
    held = leads.fake.points[bucket]
    assert (first, last) == (min(k[3] for k in held) // NS // 3600 * 3600,
                             max(k[3] for k in held) // NS // 3600 * 3600)
    copy = PointInflux()
    copy.send("POST", "/api/v2/buckets", {"orgID": ORG_ID, "name": bucket})
    for start in range(first, last + 1, 3600):
        text = leads.points(bucket, start)
        copy.put(bucket, text)
        lines = [k for k in held if start <= k[3] // NS < start + 3600]
        assert sum(leads.count(bucket, start).values()) == len(lines)
    assert copy.points[bucket] == held


def test_an_empty_hour_is_no_points_and_no_count(leads):
    assert leads.count(BUCKET, T0 + 3600) == {} and leads.points(BUCKET, T0 + 3600) == ""


def test_every_probes_bucket_is_listed_whatever_became_of_the_probe(leads):
    enroll(leads.lead, leads.paths, node_id=NODE2, name="Attic")
    admin.revoke(leads.paths, NODE2, standby_cfg())
    listed = leads.buckets()
    assert set(listed) == {BUCKET, f"node-{NODE2}", "fleet"}
    # Listing alone asks InfluxDB nothing; a bucket nobody wrote to has no hours.
    assert listed[BUCKET].first_hour is None
    assert leads.buckets(f"node-{NODE2}")[f"node-{NODE2}"].first_hour is None


def test_the_lead_says_what_it_does_not_hold_either(moved):  # noqa: F811
    """After a move, the new lead lacks what the probe with no store measured
    before it. A third lead that copies from it must not take it for whole."""
    service = moved.leads[STANDBY_URL]
    about = service.history.buckets()[f"node-{moved.node_id}"]
    row = service.registry.node_store(moved.node_id)
    (since, until), = json.loads(row["gaps"])
    assert [(p.since, p.until) for p in about.lacks] == [
        (reconcile._iso(since), reconcile._iso(until))]
    # Before the probe's first report here, the period has no end yet.
    service.registry.update_store(moved.node_id, gaps=None, gap_since=since)
    [period] = service.history.buckets()[f"node-{moved.node_id}"].lacks
    assert (period.since, period.until) == (reconcile._iso(since), None)


# -- who may --------------------------------------------------------------------------


def test_nothing_is_shared_until_the_operator_says_so(leads):
    leads.lead.shares_history = settings.shares_history({})
    asked = len(leads.fake.queries)
    for ask in (leads.buckets, lambda: leads.count(BUCKET, T0)):
        assert refusal(ask) == "history_not_shared"
    assert len(leads.fake.queries) == asked
    assert settings.shares_history(ON) and not settings.shares_history(
        {"FLEET_LEAD_SHARE_HISTORY": "false"})


ROUTES = [(protocol.LEAD_HISTORY_PATH, protocol.LeadHistoryResponse),
          (protocol.LEAD_HISTORY_COUNT_PATH, protocol.LeadHistoryCount),
          (protocol.LEAD_HISTORY_POINTS_PATH, protocol.LeadHistoryCount)]


@pytest.mark.parametrize("route, answer", ROUTES)
def test_a_probe_a_stranger_and_a_removed_lead_are_refused(leads, tmp_path, route, answer):
    message = (leads.request() if route == protocol.LEAD_HISTORY_PATH
               else leads.hour(BUCKET, T0))
    probe = tmp_path / "probe.pem"
    probe.write_text("".join(leads.node.cert_chain))
    asked = len(leads.fake.queries)
    assert refusal(lambda: leads.ask(route, answer, message, chain=probe)) == "unauthenticated"
    # No certificate at all.
    with pytest.raises(LeadError) as refused:
        call(Wsgi(**{LEAD_URL: leads.lead}), LEAD_URL, "POST", route, message, answer,
             Tls(leads.spaths.root_cert))
    assert refused.value.code == "unauthenticated"
    # A lead's certificate under another lead's name.
    other = protocol.decode(type(message), dict(protocol.encode(message), lead_id=NODE2))
    assert refusal(lambda: leads.ask(route, answer, other)) == "unauthenticated"
    # A lead no longer on the list.
    admin.lead_remove(leads.paths, "Staging", leads.lead_id)
    service = rebuild(leads.paths)
    attach_store(service, leads.fake)
    service.shares_history = True
    assert refusal(lambda: leads.ask(route, answer, message, service=service)) == "lead_removed"
    assert len(leads.fake.queries) == asked


def test_a_lead_the_roster_never_had_is_refused(leads):
    leads.lead.lead.roster = [e for e in leads.lead.lead.roster if e["lead_id"] != leads.lead_id]
    assert refusal(leads.buckets) == "unauthenticated"


def test_the_retired_lead_answers(moved):  # noqa: F811
    old, new = moved.leads[LEAD_URL], moved.paths[STANDBY_URL]
    old.shares_history = True
    asker = json.loads(new.fleet.read_text())["lead_id"]
    out = call(Wsgi(**{LEAD_URL: old}), LEAD_URL, "POST", protocol.LEAD_HISTORY_PATH,
               protocol.LeadHistoryRequest(protocol=1, protocol_min=1, lead_id=asker),
               protocol.LeadHistoryResponse, Tls(new.root_cert, new.lead_client))
    assert out.role == "retired" and f"node-{moved.node_id}" in {b.name for b in out.buckets}
    # Made a standby again, it still holds what it held.
    old.lead.role = "standby"
    assert call(Wsgi(**{LEAD_URL: old}), LEAD_URL, "POST", protocol.LEAD_HISTORY_PATH,
                protocol.LeadHistoryRequest(protocol=1, protocol_min=1, lead_id=asker),
                protocol.LeadHistoryResponse, Tls(new.root_cert, new.lead_client)) == out


def test_a_standby_that_never_led_does_not(leads):
    standby = standby_service(leads.spaths)
    attach_store(standby, PointInflux())
    standby.shares_history = True
    assert refusal(lambda: leads.buckets(url=STANDBY_URL, service=standby)) == "not_current_lead"


@pytest.mark.parametrize("field, value", [
    ("bucket", "smokeping"), ("bucket", f"node-{NODE2}"), ("bucket", 'fleet") |> drop()'),
    ("hour", "2026-11-01T00:30:00Z")])
def test_only_a_bucket_of_the_fleet_and_only_a_whole_hour(leads, field, value):
    message = dict(protocol.encode(leads.hour(BUCKET, T0)), **{field: value})
    status, body = Wsgi(**{LEAD_URL: leads.lead}).request(
        "POST", LEAD_URL + protocol.LEAD_HISTORY_POINTS_PATH, json.dumps(message).encode(),
        Tls(leads.spaths.root_cert, leads.spaths.lead_client))
    assert status == 400 and json.loads(body)["reasons"]


# -- what it costs --------------------------------------------------------------------


def paced(leads, clock, slept):
    """The lead's reader on a clock: each query takes 2 s."""
    fake = leads.fake

    class Slow:
        def open(self, *request):
            clock[0] += 2 if request[0] == "POST" else 0
            return fake.open(*request)

    def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    cfg = leads.lead.store.cfg
    return history.History(leads.lead.store, nodeinflux.Influx(
        cfg.url, cfg.token, cfg.org, cfg.local_bucket, Slow()), timer=lambda: clock[0],
        sleep=sleep)


def test_reads_take_half_the_time_at_most_and_a_long_wait_is_the_callers(leads):
    clock, slept = [100.0], []
    leads.lead.history = paced(leads, clock, slept)
    for _ in range(3):
        leads.count(BUCKET, T0)
    assert slept == [0.0, 2.0, 2.0]
    leads.lead.history.pace.not_before = clock[0] + history.MAX_HOLD_SECONDS + 1
    with pytest.raises(LeadError) as refused:
        leads.count(BUCKET, T0)
    assert refused.value.code == "unavailable"
    assert refused.value.body.retry_after == history.MAX_HOLD_SECONDS + 1


def test_one_read_at_a_time(leads):
    reader = leads.lead.history
    query = reader.influx.query_rows

    def meanwhile(flux, size):
        assert refusal(lambda: leads.points(BUCKET, T0)) == "unavailable"
        return query(flux, size)

    def points(bucket, start):  # as LeadError, for refusal()
        return leads.ask(protocol.LEAD_HISTORY_POINTS_PATH, protocol.LeadHistoryCount,
                         leads.hour(bucket, start))

    leads.points = points
    reader.influx.query_rows = meanwhile
    assert leads.count(BUCKET, T0)


def test_no_read_while_the_host_is_short_of_memory(leads, monkeypatch):
    monkeypatch.setattr(reconcile, "available_memory", lambda: 200 << 20)
    asked = len(leads.fake.queries)
    assert refusal(lambda: leads.count(BUCKET, T0)) == "unavailable"
    assert len(leads.fake.queries) == asked


def test_an_hour_is_whole_or_it_is_refused(leads, monkeypatch):
    def ask():
        leads.ask(protocol.LEAD_HISTORY_POINTS_PATH, protocol.LeadHistoryCount,
                  leads.hour(BUCKET, T0))
    monkeypatch.setattr(protocol, "MAX_STORE_BODY_BYTES", 5)
    assert refusal(ask) == "too_large"
    monkeypatch.undo()
    whole = leads.fake.tables
    failed = b"\r\n#datatype,string,string\r\n#group,true,true\r\n,error,reference\r\n,oom,897\r\n"
    leads.fake.tables = lambda *a: whole(*a) + failed
    assert refusal(ask) == "unavailable"
    leads.fake.down = True
    assert refusal(ask) == "unavailable"
