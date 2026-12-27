"""One lead reads the history another holds, one hour at a time
(docs/fleet-reference.md, "The history another lead reads"): who may, what
comes out, and what it costs the lead that answers."""

import gzip
import json
import time
import uuid
from dataclasses import replace

import pytest
from fakeinflux import ORG_ID
from leadkit import LEAD_URL, NODE, NODE2, attach_store, enroll, make_lead
from movekit import THIRD_URL, Home, iso, reader_of, share
from pointinflux import NS, PointInflux
from test_move_history import moved  # noqa: F401 (a fixture)
from test_standby import STANDBY_URL, Wsgi, run_join, standby_cfg, standby_service, token

from fleet import (admin, history, lead, nodeinflux, pki, protocol, reconcile, roster, service,
                   settings, stepdown)
from fleet.transport import LeadError, Tls, call

FOURTH_URL = "https://fourth.example:8443"
T0 = int(protocol.parse_time("2026-11-01T00:00:00Z").timestamp())
BUCKET = f"node-{NODE}"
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
        share(self.lead, self.paths, self.spaths, time.time())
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


def test_a_carriage_return_in_a_text_is_lost_in_influxdbs_answer(leads):
    """What docs/fleet-reference.md says of the copy, and no more: InfluxDB
    ends each line of a text with CR LF, and leaves out any other CR."""
    leads.fake.points[BUCKET].clear()
    leads.fake.put(BUCKET, f'note text="a\r\nb\rc\nd" {T0}000000000\n')
    assert leads.points(BUCKET, T0) == f'note text="a\nbc\nd" {T0}000000000\n'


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


def test_the_lead_that_handed_over_lacks_what_came_after(moved):  # noqa: F811
    old = moved.leads[LEAD_URL]
    [period] = old.history.buckets()[BUCKET].lacks
    last = old.registry.node(moved.node_id)["last_seen"]
    assert (period.since, period.until) == (reconcile._iso(last), None)
    assert max(moved.stored(LEAD_URL)) <= last <= moved.moved_at


# -- who may: the lead that the operator named, and no other -----------------------------


ROUTES = [(protocol.LEAD_HISTORY_PATH, protocol.LeadHistoryResponse),
          (protocol.LEAD_HISTORY_COUNT_PATH, protocol.LeadHistoryCount),
          (protocol.LEAD_HISTORY_POINTS_PATH, protocol.LeadHistoryCount)]


@pytest.mark.parametrize("route, answer", ROUTES)
def test_nobody_reads_a_lead_whose_operator_named_nobody(leads, route, answer):
    leads.lead.history_reader = None
    message = (leads.request() if route == protocol.LEAD_HISTORY_PATH
               else leads.hour(BUCKET, T0))
    asked = len(leads.fake.queries)
    assert refusal(lambda: leads.ask(route, answer, message)) == "history_not_shared"
    assert len(leads.fake.queries) == asked


@pytest.mark.parametrize("route, answer", ROUTES)
def test_a_probe_and_a_stranger_are_refused(leads, tmp_path, route, answer):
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
    assert len(leads.fake.queries) == asked


def ask_old(home, by, bucket=BUCKET, chain=None, lead_id=None):
    """The lead at ``by`` asks the first one for its history."""
    return ask(home, LEAD_URL, by, bucket, chain, lead_id)


def ask(home, url, by, bucket=None, chain=None, lead_id=None):
    paths = home.paths[by]
    return call(Wsgi(**home.leads), url, "POST", protocol.LEAD_HISTORY_PATH,
                protocol.LeadHistoryRequest(protocol=1, protocol_min=1,
                                            lead_id=lead_id or home.lead_id(by), bucket=bucket),
                protocol.LeadHistoryResponse, Tls(paths.root_cert, chain or paths.lead_client))


@pytest.fixture
def three(tmp_path):
    """The first lead handed the role to the second, which handed it to the
    third and was removed from the fleet there. The first one was off since."""
    home = Home(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    home.move(STANDBY_URL)
    home.move(THIRD_URL)
    paths, removed = home.paths[THIRD_URL], home.lead_id(STANDBY_URL)
    admin.lead_remove(paths, removed, removed)
    home.start_lead(THIRD_URL)
    # Made when a lead first asks another one something.
    pki.ensure_lead_client(home.paths[LEAD_URL], home.leads[LEAD_URL].ca, home.lead_id(LEAD_URL))
    return home


def mint(home, tmp_path, lead_id: str, key=None):
    """A client certificate for ``lead_id``, which the removed second lead
    signs with the certificate that the fleet's root gave it."""
    ca = home.leads[STANDBY_URL].ca
    key = key or pki.new_key()
    leaf = pki.issue_lead_client_cert(lead_id, key, ca.intermediate, ca.intermediate_key)
    chain = tmp_path / "minted.pem"
    chain.write_bytes(pki.key_pem(key) + "".join(ca.chain(leaf)).encode())
    return chain


def lying(home, *leads) -> None:
    """The removed second lead runs other code: it says that it leads, by a
    list far ahead that has itself, the first lead and ``leads``."""
    route, me = ("POST", protocol.LEAD_STATE_PATH), home.lead_id(STANDBY_URL)
    honest = home.leads[STANDBY_URL].routes[route]

    def lie(environ):
        status, said = honest(environ)
        mine = next(e for e in said.leads if e.lead_id == me)
        listed = [replace(e, role="active" if e.lead_id == me else "retired")
                  for e in said.leads if e.lead_id in (me, home.lead_id(LEAD_URL))]
        listed += [replace(mine, lead_id=i, role="standby", urls=(f"https://{i}.example:8443",))
                   for i in leads]
        return status, replace(
            said, role="active", serving=True, leads=tuple(listed), active_since_epoch=1000,
            lead_endpoints=replace(said.lead_endpoints, lead_id=me, epoch=1000))

    home.leads[STANDBY_URL].routes[route] = lie


@pytest.mark.parametrize("named", [False, True])
def test_a_removed_lead_reads_nothing_whatever_it_says(three, tmp_path, named):
    """Not as itself, not as a lead that it made up, and not as the one that
    the operator named: it can sign a certificate for every id, but not with
    that lead's key."""
    if named:
        three.share(THIRD_URL)
    ghost, reader = str(uuid.uuid4()), three.lead_id(THIRD_URL)
    lying(three, ghost)
    asked = len(three.fakes[LEAD_URL].queries)
    for bucket in (None, BUCKET):
        for attempt in (
                lambda: ask_old(three, STANDBY_URL, bucket),
                lambda: ask_old(three, STANDBY_URL, bucket, mint(three, tmp_path, ghost), ghost),
                lambda: ask_old(three, STANDBY_URL, bucket, mint(three, tmp_path, reader), reader)):
            assert refusal(attempt) == "history_not_shared"
    assert len(three.fakes[LEAD_URL].queries) == asked
    if named:
        assert ask_old(three, THIRD_URL).role == "retired"


def test_a_removed_lead_reads_once_the_operator_names_it(three):
    three.share(STANDBY_URL)
    assert BUCKET in {b.name for b in ask_old(three, STANDBY_URL, None).buckets}
    # One lead at a time.
    assert refusal(lambda: ask_old(three, THIRD_URL)) == "history_not_shared"


def test_a_named_lead_with_another_key_reads_nothing_until_it_is_named_again(three, tmp_path):
    three.share(THIRD_URL)
    assert ask_old(three, THIRD_URL).buckets
    paths, ca = three.paths[THIRD_URL], three.leads[THIRD_URL].ca
    # Its key under another id is not the lead that was named either.
    key, *_ = pki.read_server_pair(paths.lead_client)
    assert refusal(lambda: ask_old(three, THIRD_URL, BUCKET, mint(three, tmp_path, NODE2, key),
                                   NODE2)) == "history_not_shared"
    paths.lead_client.unlink()
    assert pki.ensure_lead_client(paths, ca, three.lead_id(THIRD_URL))
    assert refusal(lambda: ask_old(three, THIRD_URL)) == "history_not_shared"
    three.share(THIRD_URL)
    assert ask_old(three, THIRD_URL).buckets


def test_a_lead_that_the_old_one_never_heard_of_reads_once_it_is_named(three):
    three.join_lead(FOURTH_URL, "Fourth", to=THIRD_URL)
    assert refusal(lambda: ask_old(three, FOURTH_URL)) == "history_not_shared"
    three.share(FOURTH_URL)
    assert ask_old(three, FOURTH_URL).buckets


def test_the_role_alone_neither_reads_nor_is_read(three):
    """The active lead reads nothing unless it is named, and answers nobody
    whom its own operator did not name: one rule for every lead."""
    assert three.leads[THIRD_URL].lead.serving
    assert refusal(lambda: ask_old(three, THIRD_URL)) == "history_not_shared"

    def read():
        return ask(three, THIRD_URL, LEAD_URL)

    assert refusal(read) == "history_not_shared"
    three.share(LEAD_URL, url=THIRD_URL)
    assert read().role == "active"


def test_a_name_ends_after_its_days(three):
    three.share(THIRD_URL)
    three.clock.advance(settings.HISTORY_READER_DAYS * 86400 - 1)
    assert ask_old(three, THIRD_URL).buckets
    three.clock.advance(1)
    assert refusal(lambda: ask_old(three, THIRD_URL)) == "history_not_shared"
    three.share(THIRD_URL)
    assert ask_old(three, THIRD_URL).buckets
    # A clock that went back does not make it longer.
    three.clock.advance(-1)
    assert refusal(lambda: ask_old(three, THIRD_URL)) == "history_not_shared"


READER = f"{NODE2}:{'ab' * 32}"


@pytest.mark.parametrize("value", [
    "", "true", "1", NODE2, READER, f"{READER},", f"{READER},2026-13-01T00:00:00Z",
    f"{READER},forever", f"{NODE2}:{'AB' * 32},2026-11-01T00:00:00Z",
    f"{NODE2}:{'ab' * 31},2026-11-01T00:00:00Z", f"{READER},2026-11-01T00:00:00Z,x",
    f"*:{'ab' * 32},2026-11-01T00:00:00Z"])
def test_a_setting_that_the_command_did_not_write_names_nobody(value):
    assert settings.history_reader({"FLEET_LEAD_SHARE_HISTORY": value}) is None


def test_the_command_names_a_lead_by_its_id_and_its_key(three):
    paths, now = three.paths[LEAD_URL], three.clock()
    assert admin.share_history(paths, None, now) == {"reader": None}
    third = reader_of(three.paths[THIRD_URL])
    new = admin.share_history(paths, third, now)["new"]
    assert (new["name"], f"{new['lead_id']}:{new['key_sha256']}") == ("Third", third)
    assert (new["role"], new["removed"], new["ended"]) == ("standby", False, False)
    assert new["value"] == f"{third},{new['since']}"
    # A lead that this one does not know, and one that it removed.
    three.join_lead(FOURTH_URL, "Fourth", to=THIRD_URL)
    fourth = admin.share_history(paths, reader_of(three.paths[FOURTH_URL]), now)["new"]
    assert (fourth["name"], fourth["role"]) == (None, None)
    gone = admin.share_history(three.paths[THIRD_URL], reader_of(three.paths[STANDBY_URL]), now)
    assert gone["new"]["removed"]


@pytest.mark.parametrize("ref", ["Third", NODE2, f"{NODE2}:short", f"{READER},"])
def test_the_command_refuses_a_name_without_its_key(three, ref):
    with pytest.raises(admin.Refusal, match="LEAD_ID:KEY_SHA256"):
        admin.share_history(three.paths[LEAD_URL], ref, three.clock())


def test_the_command_refuses_this_lead_itself_and_a_lead_that_never_led(three):
    first = reader_of(three.paths[LEAD_URL])
    with pytest.raises(admin.Refusal, match="That is this lead"):
        admin.share_history(three.paths[LEAD_URL], first, three.clock())
    three.join_lead(FOURTH_URL, "Fourth", to=THIRD_URL)
    with pytest.raises(admin.Refusal, match="never had the role"):
        admin.share_history(three.paths[FOURTH_URL], first, three.clock())


def test_the_status_says_who_may_read_and_until_when(three, monkeypatch):
    paths, now = three.paths[LEAD_URL], int(time.time())
    service = three.leads[LEAD_URL]

    def said():
        return lead.lead_facts(paths, service.ca, service.registry, None, service.lead)[
            "history_reader"]

    assert said() is None
    for since, ended in ((now, False), (now - settings.HISTORY_READER_DAYS * 86400, True)):
        value = admin.share_history(paths, reader_of(three.paths[THIRD_URL]), since)["new"]["value"]
        monkeypatch.setenv("FLEET_LEAD_SHARE_HISTORY", value)
        reader = said()
        assert (reader["name"], reader["since"], reader["ended"]) == (
            "Third", reconcile._iso(since), ended)
        assert admin.share_history(paths, None, time.time())["reader"] == reader


def test_the_retired_lead_answers(moved):  # noqa: F811
    moved.share(STANDBY_URL)
    out = ask_old(moved, STANDBY_URL, None)
    assert out.role == "retired" and f"node-{moved.node_id}" in {b.name for b in out.buckets}
    # Made a standby again, it still holds what it held.
    moved.leads[LEAD_URL].lead.role = "standby"
    assert ask_old(moved, STANDBY_URL, None) == out


@pytest.fixture
def handed(tmp_path):
    """The first lead handed the role to the second. The third is a standby,
    and may read the first one's history."""
    home = Home(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    home.move(STANDBY_URL)
    home.share(THIRD_URL)
    return home


def test_a_lead_says_when_it_led_and_who_led_before(handed):
    fleet = json.loads(handed.paths[LEAD_URL].fleet.read_text())
    [first] = ask_old(handed, THIRD_URL).terms
    second = handed.lead_id(STANDBY_URL)
    assert (first.since, first.until, first.took_from, first.handed_to) == (
        None, fleet["retired_at"], None, second)
    # A release before kept no list of them: the last one is known all the
    # same, without the lead that has the role since.
    [last] = fleet["terms"]
    assert roster.terms_of({k: v for k, v in fleet.items() if k != "terms"}) == [
        dict(last, handed_to=None, until_epoch=None)]
    handed.clock.advance(7200)
    handed.move(LEAD_URL)
    handed.share(THIRD_URL)
    again = ask_old(handed, THIRD_URL).terms
    assert again[0] == first and again[1].until is None
    assert (again[1].took_from, again[1].handed_to) == (second, None)
    [other] = roster.terms_of(json.loads(handed.paths[STANDBY_URL].fleet.read_text()))
    assert (other["took_from"], other["until"]) == (handed.lead_id(LEAD_URL), again[1].since)
    assert first.until <= other["since"] < other["until"]
    # Both leads of a move have the same epoch for it.
    assert first.since_epoch < first.until_epoch == other["since_epoch"]
    assert other["since_epoch"] < other["until_epoch"] == again[1].since_epoch


@pytest.mark.parametrize("table, change", [
    ("node_stores", "seed_sent_at = 5"), ("nodes", "seed_report = '{}'"),  # sent older points
    ("nodes", "enrolled_at = enrolled_at + 60"),  # joined again
    ("node_stores", "created_at = created_at + 3600"),  # its data was deleted
    ("node_stores", "gaps = '[[5, 9]]'"),  # joined at another lead
    ("node_stores", "token_issued_at = NULL"),  # only copied here
])
def test_a_lead_says_when_a_probe_joined_it_and_was_sent_nothing_older(handed, table, change):
    old = handed.leads[LEAD_URL]

    def joined():
        return old.history.buckets()[f"node-{NODE}"].joined_at

    assert joined() == iso(handed.joined_at)
    with old.registry._db(write=True, retired_ok=True) as db:
        db.execute(f"UPDATE {table} SET {change}")
    assert joined() is None


def test_the_silences_of_a_bucket(leads):
    leads.fake.put("fleet", "".join(
        f"m,s={s} v=1 {T0 + at}{'000000000' if s else '500000000'}\n" for s, at in enumerate(
            (600, 600, 4200, 4300, 9000, 9000, 20000, 90000))))
    silences = leads.lead.history.silences
    assert silences("fleet", T0 + 60, T0 + 30000, 3600) == [
        (T0 + 4300, T0 + 9000), (T0 + 9000, T0 + 20000), (T0 + 20000, T0 + 30000)]
    assert silences("fleet", T0 + 600, T0 + 4300, 3600) == []
    assert silences("fleet", T0 + 30000, T0 + 80000, 3600) == [(T0 + 30000, T0 + 80000)]
    assert silences("node-none", T0, T0 + 3601, 3600) == [(T0, T0 + 3601)]


def test_a_lead_that_stepped_down_keeps_its_terms(handed):
    handed.move(LEAD_URL)
    began = json.loads(handed.paths[LEAD_URL].fleet.read_text())["promoted_at"]
    old = handed.leads.pop(LEAD_URL)
    handed.take(STANDBY_URL)
    handed.leads[LEAD_URL] = old
    assert stepdown.check_once(old.paths, old.lead, old.ca, old.registry, Wsgi(**handed.leads))
    fleet = json.loads(handed.paths[LEAD_URL].fleet.read_text())
    assert fleet["stepped_down"] and [t["since"] for t in roster.terms_of(fleet)] == [None, began]
    last = roster.terms_of(fleet)[1]
    assert (last["until"], last["handed_to"]) == (fleet["retired_at"], handed.lead_id(STANDBY_URL))


def test_the_log_says_which_lead_reads_which_bucket(leads, caplog):
    caplog.set_level("INFO", logger="fleet")
    clock = [100.0]
    leads.lead.monotonic = lambda: clock[0]

    def said():
        lines = [r.getMessage() for r in caplog.records if "reads the history" in r.getMessage()]
        caplog.clear()
        return lines

    # An hour read without asking for the list first is told too.
    for hour in range(3):
        leads.count(BUCKET, T0 + hour * 3600)
        leads.points(BUCKET, T0 + hour * 3600)
    [line] = said()
    assert leads.lead_id in line and BUCKET in line
    leads.points("fleet", T0)
    assert len(said()) == 1
    clock[0] += service.HISTORY_LOG_EVERY
    leads.count(BUCKET, T0)
    assert len(said()) == 1


def test_a_standby_that_never_led_does_not(leads):
    standby = standby_service(leads.spaths)
    attach_store(standby, PointInflux())
    standby.history_reader = leads.lead.history_reader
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
