"""Verifying the lead's copy of a probe and repairing its holes
(fleet/reconcile.py on the probe, fleet/audit.py and store.py on the lead).

Every path with fakes: a hole found and repaired, an hour still in flight
not flagged, the lead away mid-repair, a probe holding less than the lead,
an hour that cannot be repaired, late points reopening a verified hour,
and peers of an older release on either side."""

import gzip
import json

import pytest
from fakeinflux import FakeInflux as FakeLeadInflux
from fakeinflux import flux_csv
from fakenodeinflux import ADMIN_TOKEN, FakeInflux, FakeStore

from fleet import audit, layout, nodeinflux, protocol, reconcile, seed, statefile
from fleet.forwarder import Forwarder, Route
from fleet.influx import Answer, Influx
from fleet.transport import Tls
from leadkit import Clock, attach_store, make_lead

STORE = "a5e1e000-0000-4000-8000-0000000000b1"
H = 3600
#: An hour start well in the past, and "now" two days after it.
T0 = 1_796_000_400 // H * H
NOW = T0 + 48 * H


def iso(ts):
    return reconcile._iso(ts)


# -- counting --------------------------------------------------------------------


def test_the_count_query_is_one_hour_and_a_bare_count_pushed_down():
    q = reconcile.count_flux("node-x", T0, T0 + H)
    # count right after range: the storage engine's bare aggregate, one row
    # per series reaches Flux; no aggregateWindow (22 s for 6 h on a Pi).
    assert q.startswith(f'from(bucket: "node-x") |> range(start: {iso(T0)}, '
                        f"stop: {iso(T0 + H)}) |> count()")
    assert "aggregateWindow" not in q
    assert 'group(columns: ["_measurement"]) |> sum()' in q


def test_counts_are_keyed_by_the_hours_start_and_folded():
    rows = [{"_measurement": "latency", "_value": "120"},
            {"_measurement": "wifi link", "_value": "3"},
            {"_measurement": "dns_latency", "_value": "0"},
            {"_measurement": "bad", "_value": "nonsense"}]
    # A name the protocol cannot carry goes to _other; zero is nothing.
    assert reconcile.parse_counts(rows, T0) == {T0: {"latency": 120, "_other": 3}}
    assert reconcile.parse_counts([], T0) == {}
    many = {f"m{i:03d}": i + 1 for i in range(70)}
    folded = reconcile.fold(many)
    assert len(folded) == 64 and folded["_other"] == sum(range(1, 8))
    for m, n in folded.items():
        protocol.decode(protocol.MeasurementCount, {"m": m, "n": n})


def test_complete_means_the_lead_holds_at_least_as_much_of_everything():
    assert reconcile.complete({"latency": 10}, {"latency": 10})
    assert reconcile.complete({"latency": 10}, {"latency": 12, "wifi": 3})
    assert not reconcile.complete({"latency": 10, "wifi": 2}, {"latency": 12})
    # _other is covered by whatever the probe did not name.
    assert reconcile.complete({"latency": 1, "_other": 5}, {"latency": 1, "a": 3, "b": 2})
    assert not reconcile.complete({"latency": 1, "_other": 5}, {"latency": 1, "a": 3})


# -- the probe: a world with a probe database and a lead database ------------------


class World:
    """The probe's hours, the lead's hours, and what flows between them."""

    def __init__(self, tmp_path, probe, lead=None, now=NOW):
        self.paths = layout.node_paths(tmp_path / "state")
        self.probe = {h: dict(c) for h, c in probe.items()}
        self.lead = {h: dict(c) for h, c in (lead if lead is not None else probe).items()}
        self.now = now
        self.sent: list[int] = []
        self.down = False
        self.refuse = False
        self.queries = 0
        self.count_down = False
        self.rec = self.make()

    def make(self):
        return reconcile.Reconciler(self.paths, self.count, self.send, 1 << 20,
                                    clock=lambda: self.now, timer=lambda: 0.0)

    def count(self, start, stop):
        if self.count_down:
            raise reconcile.Later("InfluxDB could not be reached")
        self.queries += 1
        return {h: dict(c) for h, c in self.probe.items() if start <= h < stop and c}

    def send(self, start, stop, rate):
        if self.down:
            raise reconcile.Later("the store could not be reached")
        if self.refuse:
            raise reconcile.Refused("the store refused the history (400)")
        self.sent.append(start)
        if start in self.probe:
            got = self.lead.setdefault(start, {})
            for m, n in self.probe[start].items():
                got[m] = max(got.get(m, 0), n)  # re-sent points overwrite themselves
        return 1000

    def directive(self, since=T0, verdicts=()):
        return protocol.Reconcile(id="r1", store_id=STORE, since=iso(since),
                                  max_bytes_per_second=65536, verdicts=tuple(verdicts))

    def judge(self, report):
        """What the lead answers (fleet/audit.py, without InfluxDB)."""
        out = []
        for d in report.digests:
            h = int(protocol.parse_time(d.start).timestamp())
            counts = {c.m: c.n for c in d.counts}
            lead = self.lead.get(h, {})
            ok = reconcile.complete(counts, lead)
            out.append(protocol.WindowVerdict(
                start=d.start, status="complete" if ok else "missing",
                probe_total=sum(counts.values()), lead_total=sum(lead.values())))
        return out

    def run(self, rounds=20):
        """Heartbeats and steps until nothing moves; the last report."""
        report = None
        for _ in range(rounds):
            self.rec.note_queue(self.now, 0)
            while self.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS:
                pass
            report = self.rec.report(STORE)
            if report is None or not report.digests:
                break
            # Over the wire and back, as the protocol carries it.
            report = protocol.decode(protocol.ReconcileReport, protocol.encode(report))
            self.rec.configure(self.directive(verdicts=self.judge(report)), STORE)
            self.now += 60
        return report


def end(w):
    """Where a fully verified probe's watermark stands: the settled edge
    (the hours after its data hold nothing, so they are complete)."""
    return iso(reconcile.hour_floor(w.now - reconcile.SETTLE_SECONDS))


def hours(n, per=None):
    return {T0 + i * H: dict(per or {"latency": 120, "wifi_link": 12}) for i in range(n)}


def test_a_hole_on_the_lead_is_found_repaired_and_then_verified(tmp_path):
    lead = hours(40)
    del lead[T0 + 5 * H]                       # a whole hour the queue dropped
    lead[T0 + 9 * H]["latency"] = 100          # part of one (a 400 batch)
    w = World(tmp_path, hours(40), lead)
    assert w.rec.configure(w.directive(), STORE)
    w.run()
    assert sorted(set(w.sent)) == [T0 + 5 * H, T0 + 9 * H]
    facts = w.rec.facts()
    # Settled: hours ending 30 min before the queue was last seen drained.
    assert facts["verified_through"] == end(w)
    assert facts["missing"] == facts["unrepairable"] == 0 and facts["repaired"] == 2
    assert facts["repair_bytes"] == 2000
    assert w.lead[T0 + 5 * H] == w.probe[T0 + 5 * H]
    # The ledger keeps nothing verified behind the watermark.
    assert statefile.read_object(w.paths.reconcile)["windows"] == {}


def test_the_hole_is_visible_until_it_is_repaired(tmp_path):
    lead = hours(10)
    del lead[T0 + 2 * H]
    w = World(tmp_path, hours(10), lead)
    w.down = True                               # the lead is away for the repair
    w.rec.configure(w.directive(), STORE)
    w.run()
    facts = w.rec.facts()
    assert facts["verified_through"] == iso(T0 + 2 * H)
    assert facts["missing"] == 1 and facts["oldest_hole"] == iso(T0 + 2 * H)
    assert facts["hole_found_at"] is not None and facts["error"]
    report = w.rec.report(STORE)
    assert report.holes == 1 and report.oldest_hole == iso(T0 + 2 * H)
    assert report.verified_through == iso(T0 + 2 * H)


def test_an_hour_still_in_flight_is_never_counted(tmp_path):
    w = World(tmp_path, hours(48))
    w.rec.configure(w.directive(), STORE)
    # The queue never seen drained: nothing is settled, nothing counted.
    assert w.rec.step() == reconcile.IDLE_SECONDS and w.queries == 0
    # Drained at NOW - 10 min: only hours ending 30 min before that count.
    drained = NOW - 600
    w.rec.note_queue(drained, 8)
    assert w.rec.settled_until(NOW) == reconcile.hour_floor(drained - 1800)
    while w.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS:
        pass
    assert w.rec.facts()["counted_through"] == iso(reconcile.hour_floor(drained - 1800))
    # A queue holding data (not drained) does not move the settled time.
    w.now += 7200
    w.rec.note_queue(w.now, 5 << 20)
    assert w.rec.settled_until(w.now) == reconcile.hour_floor(drained - 1800)


def test_the_lead_restarting_mid_repair_costs_a_retry_never_the_hour(tmp_path):
    lead = hours(6)
    del lead[T0 + 3 * H]
    w = World(tmp_path, hours(6), lead)
    w.rec.configure(w.directive(), STORE)
    w.down = True
    w.run()
    assert w.rec.facts()["missing"] == 1 and w.sent == []
    # The probe restarts too: the ledger is read back from its file.
    w.down = False
    w.rec = w.make()
    assert w.rec.facts()["missing"] == 1
    w.run()
    assert w.sent == [T0 + 3 * H]
    assert w.rec.facts()["verified_through"] == end(w)


def test_repairs_wait_for_a_drained_queue(tmp_path):
    lead = hours(4)
    del lead[T0 + H]
    w = World(tmp_path, hours(4), lead)
    w.rec.configure(w.directive(), STORE)
    w.run()
    assert w.rec.facts()["missing"] == 0  # repaired while drained
    lead2 = hours(4)
    del lead2[T0]
    w2 = World(tmp_path / "b", hours(4), lead2)
    w2.rec.configure(w2.directive(), STORE)
    w2.rec.note_queue(NOW, 0)
    while w2.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS:
        pass
    w2.rec.configure(w2.directive(verdicts=w2.judge(w2.rec.report(STORE))), STORE)
    w2.now += reconcile.REPAIR_DRAINED_SECONDS + 60   # the queue not seen drained since
    w2.rec.step()
    assert w2.sent == []


def test_a_probe_holding_less_than_the_lead_never_shrinks_the_lead(tmp_path):
    # A probe that lost its disk: fewer points everywhere, some hours empty.
    probe = {h: {"latency": 5} for h in list(hours(10))[5:]}
    w = World(tmp_path, probe, hours(10))
    w.rec.configure(w.directive(), STORE)
    w.run()
    facts = w.rec.facts()
    assert w.sent == []                              # nothing sent anywhere
    assert facts["verified_through"] == end(w)
    assert facts["lead_more"] == 5                   # said, and kept
    assert w.lead == hours(10)


def test_an_hour_the_lead_keeps_refusing_becomes_unrepairable_and_is_tried_daily(tmp_path):
    lead = hours(3)
    del lead[T0 + H]
    w = World(tmp_path, hours(3), lead)
    w.refuse = True
    w.rec.configure(w.directive(), STORE)
    w.run()
    facts = w.rec.facts()
    assert facts["unrepairable"] == 1 and facts["verified_through"] == iso(T0 + H)
    # A day later it is tried once more.
    w.refuse = False
    w.now += reconcile.UNREPAIRABLE_RETRY_SECONDS + 1
    w.run()
    assert w.rec.facts()["verified_through"] == end(w)


def test_late_points_reopen_a_verified_hour_and_move_the_watermark_back(tmp_path):
    w = World(tmp_path, hours(10), now=T0 + 12 * H)
    w.rec.configure(w.directive(), STORE)
    w.run()
    assert w.rec.facts()["verified_through"] == end(w)
    # The exporter catches up after an outage: more points in hour 7, and
    # the replication dropped them (they never reached the lead).
    w.probe[T0 + 7 * H]["latency"] += 30
    w.now += reconcile.RECHECK_SECONDS
    w.rec.note_queue(w.now, 0)
    while w.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS:
        pass
    assert w.rec.facts()["verified_through"] == iso(T0 + 7 * H)
    w.run()
    assert w.sent == [T0 + 7 * H]
    assert w.rec.facts()["verified_through"] == end(w)


def test_a_verdict_on_an_older_count_is_ignored(tmp_path):
    w = World(tmp_path, hours(1))
    w.rec.configure(w.directive(), STORE)
    w.rec.note_queue(NOW, 0)
    w.rec.step()
    (d,) = w.rec.report(STORE).digests
    stale = protocol.WindowVerdict(start=d.start, status="missing", probe_total=1)
    w.rec.configure(w.directive(verdicts=[stale]), STORE)
    assert w.rec.facts()["missing"] == 0 and w.rec.facts()["waiting"] == 1
    # An unknown verdict leaves it waiting too (sent again later).
    odd = protocol.WindowVerdict(start=d.start, status="later", probe_total=132)
    w.rec.configure(w.directive(verdicts=[odd]), STORE)
    assert w.rec.facts()["waiting"] == 1


def test_digests_are_sent_once_and_again_after_a_failed_heartbeat_or_silence(tmp_path):
    w = World(tmp_path, hours(60), now=T0 + 80 * H)
    w.rec.configure(w.directive(), STORE)
    w.rec.note_queue(w.now, 0)
    while w.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS:
        pass
    first = w.rec.report(STORE)
    assert [d.start for d in first.digests] == [iso(T0 + i * H) for i in range(48)]
    assert len(protocol.encode_json(first)) < protocol.MAX_BODY_BYTES // 4
    second = w.rec.report(STORE)
    assert [d.start for d in second.digests] == [iso(T0 + i * H) for i in range(48, 60)]
    assert w.rec.report(STORE).digests == ()
    w.rec.unsent(first)  # that heartbeat failed
    assert w.rec.report(STORE).digests[0].start == iso(T0)
    w.now += reconcile.RESEND_SECONDS
    # Unanswered: sent again, oldest first.
    assert w.rec.report(STORE).digests[0].start == iso(T0)


def test_a_new_store_or_scope_starts_a_new_ledger_and_another_store_is_not_ours(tmp_path):
    w = World(tmp_path, hours(3))
    assert not w.rec.configure(w.directive(), "00000000-0000-4000-8000-000000000000")
    assert w.rec.facts() is None
    w.rec.configure(w.directive(), STORE)
    w.run()
    assert w.rec.facts()["verified_through"] == end(w)
    w.rec.configure(w.directive(since=T0 + H + 1), STORE)  # rounded up to the hour
    facts = w.rec.facts()
    assert facts["since"] == iso(T0 + 2 * H) and facts["verified_through"] == iso(T0 + 2 * H)
    assert w.rec.report("00000000-0000-4000-8000-000000000000") is None


def test_empty_hours_are_complete_without_asking(tmp_path):
    w = World(tmp_path, {T0 + 2 * H: {"latency": 3}})
    w.rec.configure(w.directive(), STORE)
    w.rec.note_queue(NOW, 0)
    while w.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS:
        pass                                     # one hour per query
    report = w.rec.report(STORE)
    assert [d.start for d in report.digests] == [iso(T0 + 2 * H)]
    assert report.verified_through == iso(T0 + 2 * H)


def test_a_corrupt_ledger_is_started_again(tmp_path):
    w = World(tmp_path, hours(2))
    statefile.write_object(w.paths.reconcile, {"store_id": STORE, "since": "x"})
    assert w.make().facts() is None


# -- the probe: repair goes through the seed's path ----------------------------------

ROUTE = Route(targets=("https://lead.example:8443/fleet/store",), tls=Tls(root=None),
              org_id="f1fa537058857594", bucket_id="9270c06460e70461")
CSV = (
    "#datatype,string,long,dateTime:RFC3339,double,string,string,string\r\n"
    "#group,false,false,false,false,true,true,true\r\n"
    ",result,table,_time,_value,_field,_measurement,target\r\n"
    ",_result,0,2026-11-01T00:05:00Z,0.0123,median,latency,dns\r\n"
)


def _seeder(tmp_path, db, store):
    paths = layout.node_paths(tmp_path / "state")
    statefile.write_bytes(paths.store_token, b"SENTINEL-WRITE-TOKEN-7f3e", 0o600)
    ix = nodeinflux.Influx("http://influxdb:8086", protocol.Secret(ADMIN_TOKEN), "smokeping",
                           "smokeping", db)
    sleeps = []
    s = seed.Seeder(paths, ix, Forwarder(lambda: ROUTE, store), 1 << 20,
                    sleep=lambda t: sleeps.append(t) and False)
    return s, sleeps


def test_a_repair_is_the_seeds_window_paced_and_the_seed_goes_first(tmp_path):
    db = FakeInflux(query_chunks=[[CSV.encode()]])
    store = FakeStore()
    s, sleeps = _seeder(tmp_path, db, store)
    hour = int(protocol.parse_time("2026-11-01T00:00:00Z").timestamp())
    sent = s.repair_window(hour, hour + H, 2048)
    assert "range(start: 2026-11-01T00:00:00Z, stop: 2026-11-01T01:00:00Z)" in db.queries[0]
    assert len(store.sent) == 1 and sent == len(store.sent[0].body)
    assert gzip.decompress(store.sent[0].body).decode().startswith("latency,target=dns")
    assert sleeps == [pytest.approx(sent / 2048)]
    # Refused for good, or away: the reconciler's two outcomes.
    store.status = 403
    db.query_chunks.append([CSV.encode()])
    with pytest.raises(reconcile.Refused):
        s.repair_window(hour, hour + H, 2048)
    store.status = 503
    db.query_chunks.append([CSV.encode()])
    with pytest.raises(reconcile.Later):
        s.repair_window(hour, hour + H, 2048)
    # While a seed is under way, the reconciler does not run.
    steps = []

    class Rec:
        def step(self):
            steps.append(1)
            return 5.0

    s.reconciler = Rec()
    s.request(protocol.StartSeed(id="s1", since="2026-11-01T00:00:00Z",
                                 until="2026-11-01T01:00:00Z", max_bytes_per_second=4096))
    store.status = 204
    db.query_chunks.append([])
    s.step()                      # the seed's one window
    assert steps == []
    assert s.step() == 0.0        # the seed is done...
    assert s.step() == 5.0        # ...and the reconciler's turn comes at once
    assert steps == [1]


def test_the_probes_count_reads_a_small_answer_and_refuses_a_large_one(tmp_path):
    body = flux_csv(["_measurement", "_value"], [["latency", "120"], ["wifi_link", "12"]])

    class Db(FakeInflux):
        answer = body

        def _route(self, method, path, query, data):
            if (method, path) == ("POST", "/api/v2/query"):
                from fakenodeinflux import Resp
                self.queries.append(data["query"])
                return Resp(200, self.answer)
            return super()._route(method, path, query, data)

    db = Db()
    ix = nodeinflux.Influx("http://influxdb:8086", protocol.Secret(ADMIN_TOKEN), "smokeping",
                           "smokeping", db)
    from fleet.agent import _count_local
    assert _count_local(ix, T0, T0 + H) == {T0: {"latency": 120, "wifi_link": 12}}
    assert 'from(bucket: "smokeping")' in db.queries[0]
    db.answer = b"x" * (reconcile.COUNT_MAX_BYTES + 10)
    with pytest.raises(reconcile.Later):
        _count_local(ix, T0, T0 + H)


# -- the lead --------------------------------------------------------------------------


@pytest.fixture
def lead(tmp_path):
    from test_lead_store import join_node
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    fake = FakeLeadInflux()
    attach_store(service, fake, clock=clock)
    join_node(service, paths)
    return clock, paths, service, fake


def _beat(service, capabilities, **extra):
    from leadkit import NODE, call, heartbeat_body
    body = heartbeat_body(capabilities=capabilities)
    body["store_id"] = service.registry.store_id()
    body.update(extra)
    code, out = call(service, "POST", "/fleet/heartbeat", body,
                     cert_pem=service._test_cert[NODE])
    assert code == 200, out
    return out.get("directives", [])


NEW = ["influxdb", "replication", "seed", "reconcile"]
OLD = ["influxdb", "replication", "seed"]


def test_an_older_probe_is_never_asked_to_verify(lead):
    _clock, _paths, service, _fake = lead
    for _ in range(3):
        assert "reconcile" not in [d["type"] for d in _beat(service, OLD)]


def test_the_lead_asks_judges_on_its_own_thread_and_answers_at_the_next_heartbeat(lead):
    from leadkit import NODE
    clock, _paths, service, fake = lead
    directives = _beat(service, NEW)
    assert [d["type"] for d in directives] == ["start_seed", "reconcile"]
    rd = protocol.decode(protocol.Reconcile, directives[1])
    row = service.registry.node_store(NODE)
    assert rd.store_id == service.registry.store_id() and rd.verdicts == ()
    assert protocol.parse_time(rd.since).timestamp() == reconcile.hour_ceil(row["seed_since"])
    # Not asked again at every heartbeat while the probe has not taken it.
    assert "reconcile" not in [d["type"] for d in _beat(service, NEW)]
    since = rd.since
    t = int(protocol.parse_time(since).timestamp())
    report = {"store_id": rd.store_id, "since": since, "verified_through": since,
              "counted_through": iso(t + 2 * H), "holes": 0, "unrepairable": 0,
              "digests": [{"start": iso(t), "counts": [{"m": "latency", "n": 120}]},
                          {"start": iso(t + H), "counts": [{"m": "latency", "n": 120},
                                                           {"m": "wifi_link", "n": 12}]}]}
    assert _beat(service, NEW, reconcile=report) == []   # recorded, nothing judged yet
    # The last report is kept without its counts.
    last = json.loads(service.registry.node(NODE)["last_heartbeat"])
    assert "digests" not in last["reconcile"] and last["reconcile"]["since"] == since
    # The lead's bucket holds hour 0 whole and hour 1 without its Wi-Fi.
    asked = []

    def answer(_fake, flux):
        assert f'from(bucket: "{row["bucket_name"]}")' in flux
        asked.append(flux)
        return Answer(200, flux_csv(["_measurement", "_value"], [["latency", "120"]]))
    fake.query_answer = answer
    auditor = audit.Auditor(service.store, service.registry, influx=Influx(fake.send),
                            clock=clock, timer=lambda: 0.0)
    assert auditor.tick() == 2
    # One query per hour.
    assert [f"range(start: {iso(t + i * H)}, stop: {iso(t + (i + 1) * H)})" in q
            for i, q in enumerate(asked)] == [True, True]
    assert auditor.tick() == 0
    out = [d for d in _beat(service, NEW, reconcile=dict(report, digests=[]))
           if d["type"] == "reconcile"]
    verdicts = protocol.decode(protocol.Reconcile, out[0]).verdicts
    assert [(v.start, v.status, v.probe_total, v.lead_total) for v in verdicts] == [
        (iso(t), "complete", 120, 120), (iso(t + H), "missing", 132, 120)]
    # Delivered once: the rows are gone, the next heartbeat carries nothing.
    assert service.registry.reconcile_unjudged() == {}
    assert _beat(service, NEW, reconcile=dict(report, digests=[])) == []


def test_the_lead_reports_holes_in_fleet_nodes(lead):
    from fleet import admin
    from leadkit import cfg
    _clock, paths, service, _fake = lead
    _beat(service, NEW)
    report = {"store_id": service.registry.store_id(), "since": iso(T0),
              "verified_through": iso(T0 + 5 * H), "counted_through": iso(T0 + 9 * H),
              "holes": 3, "unrepairable": 1, "oldest_hole": iso(T0 + 5 * H),
              "hole_found_at": iso(T0 + 9 * H)}
    _beat(service, NEW, reconcile=report)
    view = admin.nodes(paths, cfg(), service.store)[0]
    assert view["reconcile"]["holes"] == 3
    text = admin.nodes_text([view], 0)
    assert "VERIFIED TO" in text
    assert "3 h to repair (1 unrepairable)" in text
    assert reconcile._iso(T0 + 5 * H)[:16].replace("T", " ") in text
    from fleet import directory
    line = directory.node_point(view, None).line(1)
    assert "holes=3i" in line and f"verified_through={T0 + 5 * H}i" in line


def test_a_closed_node_has_nothing_judged_and_its_rows_go(lead):
    from leadkit import NODE
    clock, _paths, service, fake = lead
    service.registry.reconcile_report(NODE, [(T0, {"latency": 1})])
    service.store.close(NODE)
    assert service.registry.reconcile_unjudged() == {}
    service.registry.reconcile_report(NODE, [(T0, {"latency": 1})])
    service.registry.update_store(NODE, closed_at=int(clock()))
    auditor = audit.Auditor(service.store, service.registry, influx=Influx(fake.send),
                            clock=clock, timer=lambda: 0.0)
    assert auditor.tick() == 0 and fake.queries == []
    assert service.registry.reconcile_unjudged() == {}


def test_a_failing_count_query_judges_nothing_and_is_retried(lead):
    from leadkit import NODE
    clock, _paths, service, fake = lead
    _beat(service, NEW)
    service.registry.reconcile_report(NODE, [(T0, {"latency": 1})])
    fake.query_answer = lambda _f, _q: Answer(400, b'{"code":"invalid"}')
    auditor = audit.Auditor(service.store, service.registry, influx=Influx(fake.send),
                            clock=clock, timer=lambda: 0.0)
    assert auditor.tick() == 0
    assert service.registry.reconcile_unjudged() == {NODE: [(T0, {"latency": 1})]}
    fake.query_answer = lambda _f, _q: Answer(200, b"\r\n")
    assert auditor.tick() == 1


# -- peers of an older release --------------------------------------------------------


def test_an_older_agent_ignores_the_directive(monkeypatch):
    raw = protocol.encode(protocol.Reconcile(id="r9", store_id=STORE, since=iso(T0),
                                             max_bytes_per_second=65536))
    raw["type"] = "reconcile"
    monkeypatch.delitem(protocol.DIRECTIVES, "reconcile")
    assert isinstance(protocol.decode_directive(raw), protocol.UnknownDirective)


def test_an_older_lead_reads_the_new_heartbeat(lead):
    """A v2.66.1 lead ignores the unknown field: the request decodes with
    the field removed from its specs exactly as with it."""
    report = {"store_id": STORE, "since": iso(T0), "verified_through": iso(T0),
              "counted_through": iso(T0), "holes": 0, "unrepairable": 0,
              "digests": [{"start": iso(T0), "counts": [{"m": "latency", "n": 1}]}]}
    from leadkit import heartbeat_body
    body = heartbeat_body(capabilities=NEW)
    body["reconcile"] = report
    plain = protocol.decode(protocol.HeartbeatRequest, heartbeat_body(capabilities=NEW))
    with_it = protocol.decode(protocol.HeartbeatRequest, body)
    assert with_it.reconcile.digests[0].counts[0].n == 1
    assert {k: v for k, v in with_it.__dict__.items() if k != "reconcile"} == \
        {k: v for k, v in plain.__dict__.items() if k != "reconcile"}


def test_without_a_lead_that_asks_the_probe_reports_nothing(tmp_path):
    w = World(tmp_path, hours(3))
    assert w.rec.report(STORE) is None and w.rec.facts() is None
    w.rec.note_queue(NOW, 0)
    assert w.rec.step() == 3600.0 and w.queries == 0


# -- the review's cases ----------------------------------------------------------


def _verdicts(w):
    """One heartbeat: the report, the lead's verdicts back."""
    report = w.rec.report(STORE)
    w.rec.configure(w.directive(verdicts=w.judge(report)), STORE)


def test_a_recheck_with_nothing_settled_does_not_spend_its_turn(tmp_path):
    w = World(tmp_path, hours(30))
    w.rec.configure(w.directive(), STORE)
    w.run()
    w.now += reconcile.RECHECK_SECONDS
    w.rec = w.make()                     # a restart: the queue not yet seen
    before = w.rec.ledger.rechecked_at
    assert w.rec.step() == reconcile.IDLE_SECONDS
    assert w.rec.ledger.rechecked_at == before
    w.rec.note_queue(w.now, 0)
    while w.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS:
        pass                             # the new hours, then the recheck
    assert w.rec.ledger.rechecked_at == w.now


def test_a_permanent_hole_does_not_grow_the_ledger(tmp_path):
    lead = hours(40)
    del lead[T0 + H]
    w = World(tmp_path, hours(40), lead)
    w.refuse = True
    w.rec.configure(w.directive(), STORE)
    w.run()
    facts = w.rec.facts()
    assert facts["unrepairable"] == 1 and facts["verified_through"] == iso(T0 + H)
    # Only the hole is kept; the 38 verified hours after it are implied.
    windows = statefile.read_object(w.paths.reconcile)["windows"]
    assert list(windows) == [str(T0 + H)]


def test_late_points_in_an_empty_verified_hour_reopen_it(tmp_path):
    probe = hours(30)
    del probe[T0 + 20 * H]
    w = World(tmp_path, probe, dict(probe), now=T0 + 32 * H)
    w.rec.configure(w.directive(), STORE)
    w.run()
    assert w.rec.facts()["verified_through"] == end(w)
    w.probe[T0 + 20 * H] = {"latency": 5}          # written late, never replicated
    w.now += reconcile.RECHECK_SECONDS
    w.run()
    assert w.sent == [T0 + 20 * H]
    assert w.lead[T0 + 20 * H] == {"latency": 5}
    assert w.rec.facts()["verified_through"] == end(w)


def test_a_repair_whose_recount_fails_still_counts_as_a_try(tmp_path):
    lead = hours(4)
    del lead[T0 + 2 * H]
    w = World(tmp_path, hours(4), lead)
    w.rec.configure(w.directive(), STORE)
    w.rec.note_queue(w.now, 0)
    while w.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS:
        pass
    _verdicts(w)
    w.count_down = True
    for _ in range(reconcile.MAX_REPAIRS + 2):
        w.rec.note_queue(w.now, 0)
        w.rec.step()
    # Sent MAX_REPAIRS times, then rested for a day; never a loop.
    assert w.sent == [T0 + 2 * H] * reconcile.MAX_REPAIRS
    assert w.rec.facts()["unrepairable"] == 1


def test_a_hole_stays_visible_between_its_repair_and_the_verdict(tmp_path):
    lead = hours(4)
    del lead[T0 + 2 * H]
    w = World(tmp_path, hours(4), lead)
    w.rec.configure(w.directive(), STORE)
    w.rec.note_queue(w.now, 0)
    while w.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS:
        pass
    _verdicts(w)
    found = w.rec.facts()["hole_found_at"]
    w.rec.step()                                   # the repair: sent, recounted
    assert w.sent == [T0 + 2 * H]
    facts = w.rec.facts()
    assert facts["missing"] == 1 and facts["hole_found_at"] == found
    report = w.rec.report(STORE)
    assert report.holes == 1
    w.rec.configure(w.directive(verdicts=w.judge(report)), STORE)
    facts = w.rec.facts()
    assert facts["missing"] == 0 and facts["hole_found_at"] is None


def test_the_lead_judges_against_its_unfolded_counts():
    named = {f"m{i:02d}": 10 for i in range(70)}
    probe = reconcile.fold(named)                  # 63 named + _other
    # The lead holds the same, plus more of measurements the probe did
    # not name: folded, they would push a probe-named one into _other.
    lead_raw = dict(named, **{f"x{i}": 1000 for i in range(5)})
    rows = [{"_measurement": m, "_value": str(n)} for m, n in lead_raw.items()]
    assert reconcile.parse_counts(rows, T0, folded=False)[T0] == lead_raw
    assert reconcile.complete(probe, reconcile.parse_counts(rows, T0, folded=False)[T0])
    assert not reconcile.complete(probe, reconcile.parse_counts(rows, T0)[T0])


def test_a_ledger_file_is_checked_and_an_older_one_still_reads():
    base = {"store_id": STORE, "since": T0, "rate": 65536, "cursor": T0 + 3 * H,
            "verified_through": T0}
    old = dict(base, windows={str(T0): {"s": "verified"},
                              str(T0 + H): {"s": "missing", "c": {"latency": 3}},
                              str(T0 + 2 * H): {"s": "verified"}})
    led = reconcile.Ledger.from_dict(old)
    assert list(led.windows) == [T0 + H] and led.verified_through == T0 + H
    assert reconcile.Ledger.from_dict(
        dict(base, windows={str(T0): {"s": "counted"}})) is None
    assert reconcile.Ledger.from_dict(
        dict(base, windows={str(T0 + 5 * H): {"s": "missing", "c": {}}})) is None


# -- the cost on a Pi: one hour per query, paced --------------------------------


class Ticking:
    """A monotonic timer each count query moves forward by ``took``."""

    def __init__(self, took):
        self.t = 1000.0
        self.took = took

    def __call__(self):
        return self.t


def test_counting_is_paced_to_a_share_of_the_time(tmp_path):
    timer = Ticking(2.0)
    w = World(tmp_path, hours(6))
    base_count = w.count

    def slow_count(start, stop):
        assert stop - start == H                  # one hour per query, always
        timer.t += timer.took
        return base_count(start, stop)
    w.count = slow_count
    w.rec = reconcile.Reconciler(w.paths, w.count, w.send, 1 << 20, clock=lambda: w.now,
                                 timer=timer)
    w.rec.configure(w.directive(), STORE)
    w.rec.note_queue(w.now, 0)
    # A 2 s query at 5%: the next one 40 s after the first began.
    assert w.rec.step() == pytest.approx(38.0)
    assert w.queries == 1
    # Woken early (a verdict arrived): no query, the rest of the wait.
    timer.t += 10
    assert w.rec.step() == pytest.approx(28.0) and w.queries == 1
    timer.t += 28
    w.rec.step()
    assert w.queries == 2
    facts = w.rec.facts()
    assert facts["queries"] == 2 and facts["query_seconds"] == pytest.approx(4.0)


def test_a_slower_count_is_spaced_further(tmp_path):
    timer = Ticking(4.0)
    w = World(tmp_path, hours(3))
    base_count = w.count

    def slow_count(start, stop):
        timer.t += timer.took
        return base_count(start, stop)
    w.count = slow_count
    w.rec = reconcile.Reconciler(w.paths, w.count, w.send, 1 << 20, clock=lambda: w.now,
                                 timer=timer)
    w.rec.configure(w.directive(), STORE)
    w.rec.note_queue(w.now, 0)
    # 4 s at 5%: 80 s from its start; under the 5 s stop, no suspension.
    assert w.rec.step() == pytest.approx(76.0)
    assert not w.rec.guard.suspended()


def test_the_recount_goes_hour_by_hour_and_ends_once(tmp_path):
    w = World(tmp_path, hours(30), now=T0 + 32 * H)
    w.rec.configure(w.directive(), STORE)
    w.run()
    w.now += reconcile.RECHECK_SECONDS
    asked = []
    base_count = w.count

    def count(start, stop):
        asked.append((start, stop))
        return base_count(start, stop)
    w.rec.count = count
    w.rec.note_queue(w.now, 0)
    while w.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS:
        pass
    led = w.rec.ledger
    assert led.recheck_pos is None and led.rechecked_at == w.now
    assert all(stop - start == H for start, stop in asked)
    # The new hours first, then each settled hour of the last RECHECK_HOURS.
    lo = reconcile.hour_floor(w.now) - reconcile.RECHECK_HOURS * H
    settled = reconcile.hour_floor(w.now - reconcile.SETTLE_SECONDS)
    recount = [start for start, _ in asked if start >= lo]
    assert recount[-(settled - lo) // H:] == list(range(lo, settled, H))
    # Done: nothing until the next one is due.
    assert w.rec.step() == reconcile.IDLE_SECONDS


def test_test_only_timings_come_from_the_environment(caplog):
    env = {"FLEET_TEST_RECONCILE_SETTLE": "0", "FLEET_TEST_RECONCILE_RECHECK_SECONDS": "60",
           "FLEET_TEST_RECONCILE_RECHECK_HOURS": "3", "FLEET_TEST_RECONCILE_DUTY": "0.5",
           "FLEET_TEST_RECONCILE_MAX_REPAIRS": "1", "FLEET_TEST_RECONCILE_PAUSE": "x",
           "FLEET_TEST_RECONCILE_RESEND": "-4"}
    t = reconcile.load_timings(env)
    assert (t.settle, t.recheck_seconds, t.recheck_hours, t.duty, t.max_repairs) == (
        0, 60, 3, 0.5, 1)
    assert t.pause == reconcile.BETWEEN_QUERIES_SECONDS     # did not parse
    assert t.resend == reconcile.RESEND_SECONDS             # out of range
    assert "TEST-ONLY" in caplog.text and "FLEET_TEST_RECONCILE_PAUSE" in caplog.text
    assert reconcile.load_timings({}) is reconcile.DEFAULT_TIMINGS
    assert reconcile.load_timings({"FLEET_TEST_RECONCILE_DUTY": "2"}).duty == reconcile.DUTY


def test_with_no_settle_delay_the_last_hour_counts_at_once(tmp_path):
    w = World(tmp_path, hours(3), now=T0 + 3 * H + 120)
    w.rec = reconcile.Reconciler(w.paths, w.count, w.send, 1 << 20, clock=lambda: w.now,
                                 timer=lambda: 0.0,
                                 timings=reconcile.Timings(settle=0, max_repairs=1))
    w.rec.configure(w.directive(), STORE)
    w.run()
    assert w.rec.facts()["verified_through"] == iso(T0 + 3 * H)


def test_the_lead_takes_the_nodes_in_turn_and_is_paced(lead):
    from leadkit import NODE
    clock, _paths, service, fake = lead
    _beat(service, NEW)
    service.registry.reconcile_report(NODE, [(T0, {"latency": 1}), (T0 + H, {"latency": 1})])
    timer = Ticking(1.0)

    def answer(_fake, flux):
        timer.t += timer.took
        return Answer(200, flux_csv(["_measurement", "_value"], [["latency", "1"]]))
    fake.query_answer = answer
    auditor = audit.Auditor(service.store, service.registry, influx=Influx(fake.send),
                            clock=clock, timer=timer)
    # 1 s per query at 5%: one hour this round, the next 20 s after.
    assert auditor.tick() == 1
    timer.t += 10
    assert auditor.tick() == 0
    timer.t += 10
    assert auditor.tick() == 1


def test_an_old_hour_is_not_recounted_while_the_queue_holds_data(tmp_path):
    # A point written late with an old timestamp is in the queue: its hour,
    # however old, is in flight until the queue drains.
    w = World(tmp_path, hours(10), now=T0 + 12 * H)
    w.rec.configure(w.directive(), STORE)
    w.run()
    w.probe[T0 + 7 * H]["latency"] += 30          # on its way, not yet at the lead
    w.now += reconcile.RECHECK_SECONDS
    queries = w.queries
    w.rec.note_queue(w.now, 5 << 20)              # the queue holds it
    assert w.rec.step() == reconcile.RETRY_SECONDS and w.queries == queries
    w.lead[T0 + 7 * H]["latency"] += 30           # delivered; the queue drains
    w.run()
    assert w.sent == [] and w.rec.facts()["verified_through"] == end(w)


# -- never what takes a Pi down: memory, a slow hour --------------------------------


def test_no_count_while_the_host_is_short_of_memory(tmp_path):
    w = World(tmp_path, hours(3))
    avail = [100 << 20]
    w.rec = reconcile.Reconciler(w.paths, w.count, w.send, 1 << 20, clock=lambda: w.now,
                                 timer=lambda: 0.0, memory=lambda: avail[0])
    w.rec.configure(w.directive(), STORE)
    w.rec.note_queue(w.now, 0)
    assert w.rec.step() == reconcile.RETRY_SECONDS and w.queries == 0
    assert "100 MiB of memory available, under 256 MiB" in w.rec.facts()["error"]
    avail[0] = 1 << 30
    w.run()
    assert w.rec.facts()["verified_through"] == end(w) and w.rec.facts()["error"] is None


def test_one_slow_hour_stops_counting_for_hours(tmp_path, caplog):
    timer = Ticking(25.0)
    w = World(tmp_path, hours(3))
    base_count = w.count

    def slow_count(start, stop):
        timer.t += timer.took
        return base_count(start, stop)
    w.count = slow_count
    w.rec = reconcile.Reconciler(w.paths, w.count, w.send, 1 << 20, clock=lambda: w.now,
                                 timer=timer)
    w.rec.configure(w.directive(), STORE)
    w.rec.note_queue(w.now, 0)
    w.rec.step()
    assert w.queries == 1 and "counting stops for 6 h" in caplog.text
    timer.t += 3600                       # an hour later: still suspended
    assert w.rec.step() == reconcile.IDLE_SECONDS and w.queries == 1
    assert w.rec.facts()["error"].startswith("suspended for 6 h")
    timer.t += reconcile.SUSPEND_SECONDS
    timer.took = 0.5
    w.rec.note_queue(w.now, 0)
    w.rec.step()
    assert w.queries == 2


def test_available_memory_reads_meminfo(tmp_path):
    f = tmp_path / "meminfo"
    f.write_text("MemTotal:  3884000 kB\nMemFree:  100000 kB\nMemAvailable:  262144 kB\n")
    assert reconcile.read_meminfo(str(f)) == 256 << 20
    f.write_text("MemTotal: 1 kB\n")
    assert reconcile.read_meminfo(str(f)) is None
    assert reconcile.read_meminfo(str(tmp_path / "none")) is None


def test_a_ledger_replaced_mid_recount_is_harmless(tmp_path):
    w = World(tmp_path, hours(10), now=T0 + 12 * H)
    w.rec.configure(w.directive(), STORE)
    w.run()
    w.now += reconcile.RECHECK_SECONDS
    base_count = w.count

    def count(start, stop):
        out = base_count(start, stop)
        w.rec.configure(w.directive(since=T0 + H), STORE)   # a new scope meanwhile
        return out
    w.rec.count = count
    w.rec.note_queue(w.now, 0)
    assert w.rec.step() == reconcile.BETWEEN_QUERIES_SECONDS
    assert w.rec.ledger.since == T0 + H


def test_test_only_timings_refuse_non_finite_values():
    t = reconcile.load_timings({"FLEET_TEST_RECONCILE_DUTY": "nan",
                                "FLEET_TEST_RECONCILE_SETTLE": "inf"})
    assert t is reconcile.DEFAULT_TIMINGS


class _Store:
    state, configured = "ready", True

    def org_id(self):
        return "o1"


class _Registry:
    def __init__(self, waiting):
        self.waiting = waiting
        self.judged = []

    def reconcile_unjudged(self, limit):
        return {n: list(h) for n, h in self.waiting.items() if h}

    def node_stores(self):
        return {n: {"bucket_name": f"node-{n}", "closed_at": None} for n in self.waiting}

    def reconcile_judge(self, node_id, h, counts, verdict, total):
        self.judged.append(node_id)
        self.waiting[node_id] = [x for x in self.waiting[node_id] if x[0] != h]

    def reconcile_forget(self, node_id):
        pass


class _Counts:
    def __init__(self, timer):
        self.timer = timer

    def query(self, org, flux):
        self.timer.t += 1.0
        return [{"_measurement": "latency", "_value": "1"}]


def test_the_lead_serves_every_node_in_turn_across_rounds():
    timer = Ticking(1.0)
    reg = _Registry({"a": [(T0, {"latency": 1}), (T0 + H, {"latency": 1})],
                     "b": [(T0, {"latency": 1})]})
    auditor = audit.Auditor(_Store(), reg, influx=_Counts(timer), timer=timer,
                            memory=lambda: None)
    # One query per round (1 s at 5%: 20 s before the next).
    assert auditor.tick() == 1 and auditor.more
    timer.t += 20
    assert auditor.tick() == 1
    timer.t += 20
    assert auditor.tick() == 1
    assert reg.judged == ["a", "b", "a"]


def test_the_lead_counts_nothing_while_short_of_memory():
    timer = Ticking(1.0)
    reg = _Registry({"a": [(T0, {"latency": 1})]})
    auditor = audit.Auditor(_Store(), reg, influx=_Counts(timer), timer=timer,
                            memory=lambda: 64 << 20)
    assert auditor.tick() == 0 and reg.judged == [] and not auditor.more


def test_a_probe_back_from_no_store_has_a_hole_the_lead_does_not_repair_or_doubt(tmp_path):
    # `role probe --no-store`, then `--store`: the local InfluxDB holds
    # nothing for the hours it kept no store (they went to the lead through
    # the spool), and part of the hours either side. The lead has them all.
    probe = hours(10)
    for h in list(probe)[3:7]:
        del probe[h]                                  # the no-store hours
    edge = list(probe)
    probe[edge[2]] = {m: n // 2 for m, n in probe[edge[2]].items()}  # left that hour midway
    probe[edge[3]] = {m: n // 3 for m, n in probe[edge[3]].items()}  # came back midway
    w = World(tmp_path, probe, hours(10))
    w.rec.configure(w.directive(), STORE)
    w.run()
    facts = w.rec.facts()
    assert w.sent == []                               # nothing repaired from the node
    assert facts["missing"] == 0
    assert facts["verified_through"] == end(w)        # every hour verified complete
    assert w.lead == hours(10)                        # the lead keeps all of it
