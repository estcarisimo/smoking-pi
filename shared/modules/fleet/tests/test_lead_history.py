"""One lead reads the history another holds, one hour at a time
(docs/fleet-reference.md, "The history another lead reads"): who may, what
comes out, and what it costs the lead that answers."""

import gzip
import json
from dataclasses import replace

import pytest
from fakeinflux import ORG_ID
from leadkit import LEAD_URL, NODE, NODE2, attach_store, enroll, make_lead, rebuild
from movekit import THIRD_URL, Home, copy_registry, iso
from pointinflux import NS, PointInflux
from test_move_history import moved  # noqa: F401 (a fixture)
from test_standby import STANDBY_URL, Wsgi, run_join, standby_cfg, standby_service, token

from fleet import (admin, history, nodeinflux, protocol, reconcile, roster, service, settings,
                   standby, stepdown)
from fleet.transport import LeadError, Tls, call

FOURTH_URL = "https://fourth.example:8443"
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
        other = standby_service(self.spaths)
        self.lead.transport = Wsgi(**{STANDBY_URL: other})
        other.transport = Wsgi(**{LEAD_URL: self.lead})
        assert copy_registry(other, (STANDBY_URL,)) == "ok"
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


# -- who may, once the role moved: three real leads -------------------------------------


@pytest.fixture
def three(tmp_path):
    """The first lead handed the role to the second, and shares its history.
    A third host was a standby at the time."""
    home = Home(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    home.move(STANDBY_URL)
    home.leads[LEAD_URL].shares_history = True
    return home


def ask_old(home, by, bucket=None):
    """The lead at ``by`` asks the first one for its history."""
    return ask(home, LEAD_URL, by, bucket)


def ask(home, url, by, bucket=None):
    paths = home.paths[by]
    return call(Wsgi(**home.leads), url, "POST", protocol.LEAD_HISTORY_PATH,
                protocol.LeadHistoryRequest(protocol=1, protocol_min=1, lead_id=home.lead_id(by),
                                            bucket=bucket),
                protocol.LeadHistoryResponse, Tls(paths.root_cert, paths.lead_client))


def on_active(home, url, command, name):
    """`smoking-pi fleet lead ...` on the active lead, which then starts again."""
    paths = home.paths[url]
    command(paths, name, command(paths, name, None)["lead_id"])
    return home.start_lead(url)


def relist(home, active: str, old: str = LEAD_URL) -> None:
    """`smoking-pi fleet lead standby` for a lead that handed the role over, on
    the active one. With its next registry copy it has the fleet's list."""
    on_active(home, active, admin.lead_standby, home.lead_id(old))
    assert copy_registry(home.leads[old], (old,)) == "ok"
    home.clock.advance(service.LEADS_FRESH_SECONDS)


def test_a_lead_removed_after_the_move_reads_nothing_of_the_old_lead(three):
    assert BUCKET in {b.name for b in ask_old(three, THIRD_URL).buckets}
    on_active(three, STANDBY_URL, admin.lead_remove, "Third")
    three.clock.advance(service.LEADS_FRESH_SECONDS)
    asked = len(three.fakes[LEAD_URL].queries)
    for bucket in (None, BUCKET):
        assert refusal(lambda: ask_old(three, THIRD_URL, bucket)) == "unauthenticated"
    assert len(three.fakes[LEAD_URL].queries) == asked
    # The lead that has the role still reads it.
    assert ask_old(three, STANDBY_URL).role == "retired"


def test_a_host_that_joined_after_the_move_reads_the_old_lead(three):
    three.join_lead(FOURTH_URL, "Fourth", to=STANDBY_URL)
    assert BUCKET in {b.name for b in ask_old(three, FOURTH_URL).buckets}


def test_the_old_lead_follows_the_role_to_a_lead_it_never_knew(three):
    three.join_lead(FOURTH_URL, "Fourth", to=STANDBY_URL)
    three.move(FOURTH_URL)
    assert BUCKET in {b.name for b in ask_old(three, FOURTH_URL).buckets}
    on_active(three, FOURTH_URL, admin.lead_remove, "Third")
    three.clock.advance(service.LEADS_FRESH_SECONDS)
    assert refusal(lambda: ask_old(three, THIRD_URL)) == "unauthenticated"


def test_no_active_lead_to_ask_is_no_history(three):
    """The lead that has the role is lost. Then the third one takes it, which
    nobody else can say to the first one."""
    lost = three.leads.pop(STANDBY_URL)
    assert refusal(lambda: ask_old(three, THIRD_URL)) == "leads_unconfirmed"
    # What was learned holds for a while: nobody is asked every time.
    three.leads[STANDBY_URL] = lost
    assert refusal(lambda: ask_old(three, THIRD_URL)) == "leads_unconfirmed"
    replaced(three)
    assert refusal(lambda: ask_old(three, THIRD_URL)) == "leads_unconfirmed"
    relist(three, THIRD_URL)
    assert BUCKET in {b.name for b in ask_old(three, THIRD_URL).buckets}


def lying(home, url: str, epoch: int = 1000) -> None:
    """The lead at ``url`` runs other code: it says that it leads, by a list
    far ahead that names only itself and the lead that it wants to read."""
    route, me = ("POST", protocol.LEAD_STATE_PATH), home.lead_id(url)
    honest = home.leads[url].routes[route]

    def lie(environ):
        status, said = honest(environ)
        leads = [replace(e, role="active" if e.lead_id == me else "retired")
                 for e in said.leads if e.lead_id in (me, home.lead_id(LEAD_URL))]
        return status, replace(
            said, role="active", serving=True, leads=tuple(leads), active_since_epoch=epoch,
            lead_endpoints=replace(said.lead_endpoints, lead_id=me, epoch=epoch))

    home.leads[url].routes[route] = lie


@pytest.mark.parametrize("epoch", [1000, 1])
@pytest.mark.parametrize("answers", [True, False])
def test_a_removed_lead_that_lies_about_itself_reads_nothing(three, answers, epoch):
    on_active(three, STANDBY_URL, admin.lead_remove, "Third")
    lying(three, THIRD_URL, epoch)
    if not answers:
        del three.leads[STANDBY_URL]
    three.clock.advance(service.LEADS_FRESH_SECONDS)
    asked = len(three.fakes[LEAD_URL].queries)
    for bucket in (None, BUCKET):
        assert refusal(lambda: ask_old(three, THIRD_URL, bucket)) == (
            "unauthenticated" if answers else "leads_unconfirmed")
    assert len(three.fakes[LEAD_URL].queries) == asked
    # It can keep the active lead from reading, until the first one has the
    # list without it.
    if answers:
        assert refusal(lambda: ask_old(three, STANDBY_URL)) == "leads_unconfirmed"
        relist(three, STANDBY_URL)
        assert ask_old(three, STANDBY_URL).role == "retired"
        assert refusal(lambda: ask_old(three, THIRD_URL)) == "unauthenticated"


@pytest.mark.parametrize("third_answers", [True, False])
def test_a_replaced_lead_that_lies_about_itself_reads_nothing(three, third_answers):
    """The first lead handed the role to it, and knows the one that took it since."""
    three.leads[STANDBY_URL] = replaced(three)
    lying(three, STANDBY_URL)
    if not third_answers:
        del three.leads[THIRD_URL]
    assert refusal(lambda: ask_old(three, STANDBY_URL)) == "leads_unconfirmed"


def test_a_lead_that_handed_the_role_on_and_denies_it_reads_nothing(three):
    """To a lead that the first one never heard of. The third one has."""
    three.join_lead(FOURTH_URL, "Fourth", to=STANDBY_URL)
    assert copy_registry(three.leads[THIRD_URL], (THIRD_URL,)) == "ok"
    three.move(FOURTH_URL)
    on_active(three, FOURTH_URL, admin.lead_remove, three.lead_id(STANDBY_URL))
    lying(three, STANDBY_URL)
    assert copy_registry(three.leads[THIRD_URL], (THIRD_URL,)) == "ok"
    assert not three.leads[THIRD_URL].lead.serving
    assert refusal(lambda: ask_old(three, STANDBY_URL)) == "leads_unconfirmed"


def test_a_lead_that_a_probe_told_of_a_newer_one_reads_nothing(three):
    """It does not serve, and does not know yet which lead does."""
    three.leads[STANDBY_URL].lead.superseded = {"at": "", "epoch": 9, "lead_id": None}
    assert refusal(lambda: ask_old(three, STANDBY_URL)) == "leads_unconfirmed"


def replaced(home, by=THIRD_URL) -> object:
    """The active second lead is lost, ``by`` takes the role without it and
    removes it. Its service, as it was when it was lost."""
    assert copy_registry(home.leads[by], (by,)) == "ok"
    lost = home.leads.pop(STANDBY_URL)
    home.take(by)
    on_active(home, by, admin.lead_remove, home.lead_id(STANDBY_URL))
    home.clock.advance(service.LEADS_FRESH_SECONDS)
    return lost


@pytest.mark.parametrize("ahead", [0, 9])
def test_a_removed_lead_that_still_believes_it_leads_reads_nothing(three, ahead):
    three.join_lead(FOURTH_URL, "Fourth", to=STANDBY_URL)
    ghost = three.leads[STANDBY_URL] = replaced(three)
    # A probe can push up the epoch of its list.
    ghost.lead.endpoints = replace(ghost.endpoints, epoch=ghost.endpoints.epoch + ahead)
    assert ghost.lead.serving
    for bucket in (None, BUCKET):
        assert refusal(lambda: ask_old(three, STANDBY_URL, bucket)) == "leads_unconfirmed"
    # The lead that replaced it is on its list too, and reads.
    assert ask_old(three, THIRD_URL).role == "retired"
    # Two leads serve: whether that one removed this standby is not known.
    assert refusal(lambda: ask_old(three, FOURTH_URL)) == "leads_unconfirmed"
    # The lead that replaced it does not answer: it may have.
    third = three.leads.pop(THIRD_URL)
    three.clock.advance(service.LEADS_FRESH_SECONDS)
    assert refusal(lambda: ask_old(three, STANDBY_URL)) == "leads_unconfirmed"
    three.leads[THIRD_URL] = third
    # Asked for its own history, it learns that it was removed.
    ghost.shares_history = True
    assert refusal(lambda: ask(three, STANDBY_URL, LEAD_URL)) == "leads_unconfirmed"


def test_a_lead_on_the_list_that_is_off_may_have_taken_the_role(three):
    del three.leads[THIRD_URL]
    assert refusal(lambda: ask_old(three, STANDBY_URL)) == "leads_unconfirmed"
    # The active lead removes it. That is its word about itself.
    on_active(three, STANDBY_URL, admin.lead_remove, "Third")
    three.clock.advance(service.LEADS_FRESH_SECONDS)
    assert refusal(lambda: ask_old(three, STANDBY_URL)) == "leads_unconfirmed"
    relist(three, STANDBY_URL)
    assert ask_old(three, STANDBY_URL).role == "retired"


def test_a_lead_that_the_old_one_never_heard_of_takes_the_role(three):
    """It joined after the move, and the lead in between is lost. Nobody whom
    the old lead can ask names it, until the lost one is back."""
    three.join_lead(FOURTH_URL, "Fourth", to=STANDBY_URL)
    lost = replaced(three, by=FOURTH_URL)
    assert refusal(lambda: ask_old(three, FOURTH_URL)) == "leads_unconfirmed"
    three.leads[STANDBY_URL] = lost
    three.clock.advance(service.LEADS_FRESH_SECONDS)
    assert ask_old(three, FOURTH_URL).role == "retired"
    # The lost one names the lead that replaced it, against itself.
    assert refusal(lambda: ask_old(three, STANDBY_URL)) == "leads_unconfirmed"


def test_an_old_lead_that_is_a_standby_hears_of_every_lead(three):
    relist(three, STANDBY_URL)
    three.join_lead(FOURTH_URL, "Fourth", to=STANDBY_URL)
    assert copy_registry(three.leads[LEAD_URL], (LEAD_URL,)) == "ok"
    replaced(three, by=FOURTH_URL)
    del three.leads[THIRD_URL]
    on_active(three, FOURTH_URL, admin.lead_remove, "Third")
    assert refusal(lambda: ask_old(three, FOURTH_URL)) == "leads_unconfirmed"
    # Its next registry copy comes from the lead that took the role.
    assert copy_registry(three.leads[LEAD_URL], (LEAD_URL,)) == "ok"
    assert ask_old(three, FOURTH_URL).role == "retired"


def test_a_lead_that_was_replaced_answers_once_it_stepped_down(three):
    """The role was taken without it. Until it steps down, its list is its own."""
    old = three.leads[LEAD_URL]
    old.lead.role, old.lead.endpoints = "active", replace(old.endpoints,
                                                          lead_id=old.lead.lead_id)
    old.lead.superseded = {"at": "", "epoch": 9, "lead_id": three.lead_id(STANDBY_URL)}
    assert refusal(lambda: ask_old(three, THIRD_URL)) == "leads_unconfirmed"
    assert stepdown.check_once(old.paths, old.lead, old.ca, old.registry, old.transport)
    three.clock.advance(service.LEADS_FRESH_SECONDS)
    assert ask_old(three, THIRD_URL).role == "retired"


def test_a_lead_says_when_it_led_and_who_led_before(three):
    fleet = json.loads(three.paths[LEAD_URL].fleet.read_text())
    [first] = ask_old(three, THIRD_URL).terms
    second = three.lead_id(STANDBY_URL)
    assert (first.since, first.until, first.took_from, first.handed_to) == (
        None, fleet["retired_at"], None, second)
    # A release before kept no list of them: the last one is known all the
    # same, without the lead that has the role since.
    [last] = fleet["terms"]
    assert roster.terms_of({k: v for k, v in fleet.items() if k != "terms"}) == [
        dict(last, handed_to=None)]
    three.clock.advance(7200)
    three.move(LEAD_URL)
    three.leads[LEAD_URL].shares_history = True
    again = ask_old(three, THIRD_URL).terms
    assert again[0] == first and again[1].until is None
    assert (again[1].took_from, again[1].handed_to) == (second, None)
    [other] = roster.terms_of(json.loads(three.paths[STANDBY_URL].fleet.read_text()))
    assert (other["took_from"], other["until"]) == (three.lead_id(LEAD_URL), again[1].since)
    assert first.until <= other["since"] < other["until"]


@pytest.mark.parametrize("table, change", [
    ("node_stores", "seed_sent_at = 5"), ("nodes", "seed_report = '{}'"),  # sent older points
    ("nodes", "enrolled_at = enrolled_at + 60"),  # joined again
    ("node_stores", "created_at = created_at + 3600"),  # its data was deleted
    ("node_stores", "gaps = '[[5, 9]]'"),  # joined at another lead
])
def test_a_lead_says_when_a_probe_joined_it_and_was_sent_nothing_older(three, table, change):
    old = three.leads[LEAD_URL]

    def joined():
        return old.history.buckets()[f"node-{NODE}"].joined_at

    assert joined() == iso(three.joined_at)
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


def test_a_lead_that_stepped_down_keeps_its_terms(three):
    three.move(LEAD_URL)
    began = json.loads(three.paths[LEAD_URL].fleet.read_text())["promoted_at"]
    old = three.leads.pop(LEAD_URL)
    three.take(STANDBY_URL)
    three.leads[LEAD_URL] = old
    assert stepdown.check_once(old.paths, old.lead, old.ca, old.registry, old.transport)
    fleet = json.loads(three.paths[LEAD_URL].fleet.read_text())
    assert fleet["stepped_down"] and [t["since"] for t in roster.terms_of(fleet)] == [None, began]
    last = roster.terms_of(fleet)[1]
    assert (last["until"], last["handed_to"]) == (fleet["retired_at"], three.lead_id(STANDBY_URL))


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
