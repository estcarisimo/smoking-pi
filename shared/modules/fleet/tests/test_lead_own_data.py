"""A lead's own measurements when the lead role moves (docs/fleet.md, "The
old lead's own probe").

A lead that measures (FLEET_LEAD_MODE=node) keeps its own data in its local
bucket and never replicates to itself. Its agent joins its own fleet
(`smoking-pi fleet join --self`, run by `fleet init` and `fleet lead
promote`), so that when the role moves it is a probe like any other: it
follows the lead list to the new lead, is given a store there, sends its
new data and copies its history. The Pi that takes the role stops
replicating (the command drops its store) and reads its own data from its
local bucket.

Driven through the real service loop: heartbeats, directives and store
writes, in both directions, for the planned move and for `--old-lead-gone`
with the old lead coming back. What is checked on every lead at every step:
its own node has no store row, no bucket and no write accepted (no point is
written twice), and every other lead's node is served there."""

import pytest
from fakeinflux import FakeInflux
from leadkit import (LEAD_URL, Clock, attach_store, call, enroll_body, make_lead, new_join,
                     store_write)
from test_recovery import Probe
from test_standby import STANDBY_URL, Wsgi, fleet_json, run_join, token

from fleet import admin, lead, promote, protocol, registry, settings, standby, stepdown
from fleet import store as store_mod

NODE_A = "a1b2c3d4-0000-4000-8000-00000000000a"  # the first lead's own installation
NODE_B = "b1c2d3e4-0000-4000-8000-00000000000b"  # the standby's
NODE_OF = {LEAD_URL: NODE_A, STANDBY_URL: NODE_B}


def _instance(node_id):
    return node_id[:24] + "cccccccccccc"


def _cfg(url):
    """The settings of the Pi at ``url``: its own node id, lead mode node."""
    return settings.load({"FLEET_LEAD_URLS": url, "FLEET_NODE_ID": NODE_OF[url],
                          "FLEET_NODE_NAME": "Home" if url == LEAD_URL else "Staging"})


def _start(w, url):
    """That Pi's lead service started (after a promote, or a restart), with
    its own InfluxDB and its own node id, as `lead.build` gives it."""
    service, *_ = lead.build(_cfg(url), w["paths"][url])
    service.clock = service.registry.clock = w["clock"]
    since = getattr(service.store, "active_since", None)
    store = attach_store(service, w["fakes"][url], lead_node_id=NODE_OF[url],
                         clock=w["clock"])
    store.active_since = since
    store.check(force=True)
    w["leads"][url] = service
    return service


def _self_join(w, url):
    """`smoking-pi fleet join --self` on the lead at ``url``: its agent
    enrolls in its own fleet. Given no store: its data is its local bucket."""
    service = w["leads"][url]
    node = NODE_OF[url]
    # The token is made as `fleet token` makes it, with the real clock: a
    # day, so the tests' clock (moved hours ahead) does not expire it.
    _key, body = enroll_body(new_join(w["paths"][url], ttl=86400, urls=(url,)),
                             node_id=node, instance=_instance(node))
    status, out = call(service, "POST", "/fleet/enroll", body)
    assert status == 200, out
    resp = protocol.decode(protocol.EnrollResponse, out)
    assert resp.store is None
    agent = Probe(node, resp)
    agent.instance = _instance(node)
    w["agents"][url] = agent
    return agent


@pytest.fixture
def world(tmp_path):
    """A: the active lead, its agent joined to its own fleet. B: a standby
    that is no probe (its agent joins once it leads)."""
    clock = Clock()
    apaths, la = make_lead(tmp_path / "a", clock=clock)
    spaths, _result, *_ = run_join(tmp_path, apaths, la, token(apaths))
    w = {"clock": clock, "paths": {LEAD_URL: apaths, STANDBY_URL: spaths},
         "fakes": {LEAD_URL: FakeInflux(), STANDBY_URL: FakeInflux()},
         "leads": {}, "agents": {}}
    _start(w, LEAD_URL)
    _self_join(w, LEAD_URL)
    return w


def _buckets(w, url):
    return {b["name"] for b in w["fakes"][url].buckets.values()}


def _views(service, url):
    return {v["node_id"]: v for v in admin.node_views(service.registry, _cfg(url),
                                                      service.store, serving=True)}


def _assert_lead_reads_its_own(w, url):
    """On the active lead at ``url``: its own node is the lead's row, its
    data the local bucket; no store row, no bucket, no directive, and its
    agent's writes are refused (nothing is written twice)."""
    service, node = w["leads"][url], NODE_OF[url]
    agent = w["agents"][url]
    for _ in range(3):  # (a renewal from this lead may come first: any probe's)
        assert not {"repoint_store", "start_seed"} & set(agent.beat(w["leads"]))
    assert agent.served_by == url and agent.store is None
    assert service.registry.node_store(node) is None
    assert store_mod.bucket_name(node) not in _buckets(w, url)
    view = _views(service, url)[node]
    assert view["is_lead"] and view["state"] == "active"
    assert view["data"]["location"] == "local" and view["data"]["bucket_name"] == "smokeping"
    status, *_ = store_write(service, agent.cert, b"", "bucket=x&org=y", token="t")
    assert status == 503


def _assert_served_as_probe(w, url, node, seed_since):
    """On the active lead at ``url``: the agent of the Pi ``node`` (a lead
    that handed over) follows the list here, is given a store in its own
    ``node-`` bucket, writes, and copies its history once, from
    ``seed_since``."""
    service = w["leads"][url]
    agent = next(a for a in w["agents"].values() if a.node_id == node)
    agent.seeds.clear()
    agent.settle(w["leads"])
    assert agent.served_by == url
    assert agent.store["store_id"] == service.registry.store_id()
    assert agent.store["bucket_name"] == store_mod.bucket_name(node)
    assert agent.write(w["leads"]) == 204
    assert [protocol.parse_time(s["since"]).timestamp() for s in agent.seeds] == [seed_since]
    seed = agent.seeds[0]
    view = _views(service, url)[node]
    assert not view["is_lead"] and view["data"]["state"] == "replicating"
    # The copy reaches up to when it was asked: the time the role was
    # moving is in it (the old lead measured into its own bucket meanwhile).
    return protocol.parse_time(seed["until"]).timestamp()


def test_the_lead_that_hands_over_keeps_sending_and_the_new_one_reads_its_own(world):
    w, clock = world, world["clock"]
    seed_days = store_mod.load_config().seed_days
    # Before: A reads its own data from its local bucket.
    _assert_lead_reads_its_own(w, LEAD_URL)
    enrolled_a = w["leads"][LEAD_URL].registry.node(NODE_A)["enrolled_at"]

    # A -> B, planned. B's agent was no probe: it joins once B leads.
    clock.advance(600)
    moved_at = int(clock())
    promote.promote(_cfg(STANDBY_URL), w["paths"][STANDBY_URL],
                    Wsgi(**{LEAD_URL: w["leads"][LEAD_URL]}), lambda s: None, now=clock)
    _start(w, STANDBY_URL)
    clock.advance(300)  # the move takes a while: A measures into its own bucket
    until = _assert_served_as_probe(w, STANDBY_URL, NODE_A,
                                    enrolled_a - seed_days * 86400)
    assert until > moved_at
    _self_join(w, STANDBY_URL)
    _assert_lead_reads_its_own(w, STANDBY_URL)
    # On the retired A: nothing of A's own was ever a store there.
    assert w["leads"][LEAD_URL].registry.node_store(NODE_A) is None

    # B -> A, the move back. The command drops A's store at B first
    # (fleet.dropstore): A's agent holds none.
    clock.advance(600)
    enrolled_b = w["leads"][STANDBY_URL].registry.node(NODE_B)["enrolled_at"]
    promote.promote(_cfg(LEAD_URL), w["paths"][LEAD_URL],
                    Wsgi(**{STANDBY_URL: w["leads"][STANDBY_URL]}), lambda s: None,
                    now=clock)
    w["agents"][LEAD_URL].store = None
    la = _start(w, LEAD_URL)
    assert la.registry.seed_hint(NODE_A) is None  # never a copy of its own data
    _assert_lead_reads_its_own(w, LEAD_URL)
    _assert_served_as_probe(w, LEAD_URL, NODE_B, enrolled_b - seed_days * 86400)
    # A's copy on B stays there, closed: nothing is deleted by a move.
    lb = registry.Registry(w["paths"][STANDBY_URL].registry)
    assert lb.node_store(NODE_A)["closed_at"] is not None
    assert store_mod.bucket_name(NODE_A) in _buckets(w, STANDBY_URL)

    # A -> B again: A's bucket on B is reopened and only the gap is copied.
    clock.advance(600)
    closed = lb.node_store(NODE_A)["closed_at"]
    promote.promote(_cfg(STANDBY_URL), w["paths"][STANDBY_URL],
                    Wsgi(**{LEAD_URL: w["leads"][LEAD_URL]}), lambda s: None, now=clock)
    w["agents"][STANDBY_URL].store = None
    _start(w, STANDBY_URL)
    _assert_lead_reads_its_own(w, STANDBY_URL)
    _assert_served_as_probe(w, STANDBY_URL, NODE_A, closed - store_mod.SEED_OVERLAP_SECONDS)


def test_a_lead_that_never_joined_its_own_fleet_is_lost_to_the_new_lead(tmp_path):
    """What the change is for, driven through a move: without its agent in
    the fleet, the lead's own node is in no registry, so the lead that takes
    over never hears of it and nothing of its data path exists there."""
    clock = Clock()
    apaths, la = make_lead(tmp_path / "a", clock=clock)
    spaths, _result, *_ = run_join(tmp_path, apaths, la, token(apaths))
    w = {"clock": clock, "paths": {LEAD_URL: apaths, STANDBY_URL: spaths},
         "fakes": {LEAD_URL: FakeInflux(), STANDBY_URL: FakeInflux()},
         "leads": {}, "agents": {}}
    _start(w, LEAD_URL)
    assert _views(w["leads"][LEAD_URL], LEAD_URL)[NODE_A]["is_lead"]  # local, while it leads
    promote.promote(_cfg(STANDBY_URL), spaths, Wsgi(**{LEAD_URL: w["leads"][LEAD_URL]}),
                    lambda s: None, now=clock)
    lb = _start(w, STANDBY_URL)
    assert lb.registry.node(NODE_A) is None
    assert NODE_A not in _views(lb, STANDBY_URL)
    assert store_mod.bucket_name(NODE_A) not in _buckets(w, STANDBY_URL)


def test_the_old_lead_lost_then_back_sends_what_it_measured_meanwhile(world):
    """--old-lead-gone: B takes the role from its copy, which holds A's own
    node (A's agent joined before the copy). A was not gone for good: back,
    it steps down, and its agent follows to B, which copies A's history,
    the time A was away included."""
    w, clock = world, world["clock"]
    seed_days = store_mod.load_config().seed_days
    enrolled_a = w["leads"][LEAD_URL].registry.node(NODE_A)["enrolled_at"]
    sb = _start(w, STANDBY_URL)
    copy = standby.CopyState()
    standby.copy_once(w["paths"][STANDBY_URL], sb.lead, sb.fleet.fleet_id, sb.ca,
                      Wsgi(**{LEAD_URL: w["leads"][LEAD_URL]}), copy, (STANDBY_URL,))
    assert copy.state == "ok", copy.last_error
    la_dead = w["leads"].pop(LEAD_URL)
    clock.advance(1800)
    name = promote.promote_unplanned(_cfg(STANDBY_URL), w["paths"][STANDBY_URL], Wsgi(),
                                     lambda s: None, None, now=clock)["fleet_name"]
    out = promote.promote_unplanned(_cfg(STANDBY_URL), w["paths"][STANDBY_URL], Wsgi(),
                                    lambda s: None, name, now=clock)
    assert out["promoted"] and out["unplanned"]
    lb = _start(w, STANDBY_URL)
    assert lb.registry.seed_hint(NODE_B) is None
    _self_join(w, STANDBY_URL)
    _assert_lead_reads_its_own(w, STANDBY_URL)
    # A's own agent cannot reach anyone while A is away (its Pi is off).
    assert lb.registry.node_store(NODE_A) is None

    # A is back an hour later and steps down; its agent follows to B.
    clock.advance(3600)
    back_at = int(clock())
    la = _start(w, LEAD_URL)
    assert stepdown.check_once(w["paths"][LEAD_URL], la.lead, la.ca, la.registry,
                               Wsgi(**{STANDBY_URL: lb}), (LEAD_URL,),
                               la.store) == lb.lead.lead_id
    assert fleet_json(w["paths"][LEAD_URL])["lead_list"]["current"] == STANDBY_URL
    clock.advance(60)
    until = _assert_served_as_probe(w, STANDBY_URL, NODE_A,
                                    enrolled_a - seed_days * 86400)
    assert until > back_at
    assert la_dead.registry.node_store(NODE_A) is None  # A never stored its own data


def _own_write(w, url):
    """A store write from this lead's own agent that would pass every other
    check: its node given a store row and a token here by hand, the query
    naming that bucket, a well-formed token. Only Store.is_lead_self stands
    between it and this lead's InfluxDB."""
    service, node = w["leads"][url], NODE_OF[url]
    service.registry.update_store(node, bucket_id="b" * 16, bucket_name=store_mod.bucket_name(node),
                                  org_id="o" * 16, created_at=int(w["clock"]()), closed_at=None)
    service.registry.set_token(node, "a" * 16, "enroll", None)
    status, *_ = store_write(service, w["agents"][url].cert, b"x",
                             f"bucket={'b' * 16}&orgID={'o' * 16}", token="T" * 32)
    return status


def test_a_lead_agent_store_write_to_itself_is_refused_by_identity(world, monkeypatch):
    """No double write on the lead even when its own node holds a store row
    and a token (as it would from an older release): the store route
    refuses this Pi's own node by its id. Without that check the same write
    goes on to InfluxDB."""
    assert _own_write(world, LEAD_URL) == 503
    monkeypatch.setattr(store_mod.Store, "is_lead_self", lambda self, node_id: False)
    assert _own_write(world, LEAD_URL) != 503


def test_a_lead_switched_to_dedicated_never_gives_its_own_agent_a_store(world):
    """FLEET_LEAD_MODE=dedicated after its agent joined (as `fleet init` now
    does): its own measurements leave the Fleet views, and are not seeded or
    replicated into a node- bucket of its own InfluxDB either. Its row is a
    node with no data here; never a probe with no store."""
    w = world
    service, *_ = lead.build(settings.load({"FLEET_LEAD_URLS": LEAD_URL,
                                            "FLEET_NODE_ID": NODE_A,
                                            "FLEET_LEAD_MODE": "dedicated"}),
                             w["paths"][LEAD_URL])
    assert service.store.lead_node_id is None and service.store.own_node_id == NODE_A
    service.clock = service.registry.clock = w["clock"]
    attach_store(service, w["fakes"][LEAD_URL], clock=w["clock"], own_node_id=NODE_A)
    service.store.check(force=True)
    w["leads"][LEAD_URL] = service
    agent = w["agents"][LEAD_URL]
    for _ in range(3):
        assert not {"repoint_store", "start_seed"} & set(agent.beat(w["leads"]))
    assert agent.store is None
    assert service.registry.node_store(NODE_A) is None
    assert store_mod.bucket_name(NODE_A) not in _buckets(w, LEAD_URL)
    view = admin.node_views(service.registry, settings.load(
        {"FLEET_LEAD_URLS": LEAD_URL, "FLEET_NODE_ID": NODE_A, "FLEET_LEAD_MODE": "dedicated"}),
        service.store, serving=True)
    mine = next(v for v in view if v["node_id"] == NODE_A)
    assert not mine["is_lead"] and mine["data"]["state"] == "none"
    assert _own_write(w, LEAD_URL) == 503


# -- FLEET_LEAD_URLS on a lead is its own addresses only -------------------------------


def _server_hosts(paths):
    from cryptography import x509
    cert = x509.load_pem_x509_certificate(paths.server_cert.read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return set(san.get_values_for_type(x509.DNSName)) | {
        str(a) for a in san.get_values_for_type(x509.IPAddress)}


@pytest.mark.parametrize("standby_spelled", [STANDBY_URL, "https://STANDBY.example:8443/"])
def test_an_active_lead_never_takes_a_standbys_address_from_its_setting(tmp_path,
                                                                        standby_spelled):
    """What v2.66.0's `fleet join --self` did: FLEET_LEAD_URLS on the active
    lead rewritten with the whole lead list, the standby's addresses
    included. At its next start the lead refuses them, in any spelling:
    its roster entry, lead list, certificate and own-URL set stay its own,
    and its status says what to run."""
    apaths, la = make_lead(tmp_path / "a")
    run_join(tmp_path, apaths, la, token(apaths))
    env = {"FLEET_LEAD_URLS": f"{LEAD_URL},{standby_spelled}", "FLEET_NODE_ID": NODE_A}
    service, *_ = lead.build(settings.load(env), apaths)
    entry = next(e for e in fleet_json(apaths)["leads"] if e["role"] == "active")
    assert entry["urls"] == [LEAD_URL]
    assert service.lead_urls == (LEAD_URL,)
    assert sorted(fleet_json(apaths)["lead_list"]["urls"]) == sorted([LEAD_URL, STANDBY_URL])
    assert "standby.example" not in _server_hosts(apaths)
    report, line = lead.describe(settings.load(env), apaths)
    assert report["lead_urls"] == [LEAD_URL] and STANDBY_URL not in line
    problem = next(p for p in report["problems"] if "another lead" in p)
    assert "fleet lead addresses https://lead.example:8443" in problem


def test_a_lead_whose_setting_names_only_other_leads_keeps_its_roster_urls(tmp_path):
    apaths, la = make_lead(tmp_path / "a")
    run_join(tmp_path, apaths, la, token(apaths))
    service, *_ = lead.build(settings.load({"FLEET_LEAD_URLS": STANDBY_URL}), apaths)
    assert service.lead_urls == (LEAD_URL,)
    entry = next(e for e in fleet_json(apaths)["leads"] if e["role"] == "active")
    assert entry["urls"] == [LEAD_URL]


def test_own_lead_urls_takes_the_setting_as_it_is_without_a_conflict(tmp_path):
    from fleet import roster
    assert roster.own_lead_urls({}, "x", (LEAD_URL,)) == ((LEAD_URL,), ())
    apaths, la = make_lead(tmp_path / "a")
    run_join(tmp_path, apaths, la, token(apaths))
    fleet = fleet_json(apaths)
    me = next(e["lead_id"] for e in fleet["leads"] if e["role"] == "active")
    new = "https://lead.example:9443"
    assert roster.own_lead_urls(fleet, me, (LEAD_URL, new)) == ((LEAD_URL, new), ())
    assert roster.own_lead_urls(fleet, me, (new, STANDBY_URL)) == ((new,), (STANDBY_URL,))


def test_a_lead_started_by_v2_66_0_with_the_whole_list_is_repaired_at_its_next_start(
        tmp_path, monkeypatch):
    """The state v2.66.0 left: one start with FLEET_LEAD_URLS holding the
    whole list (no filter then) put the standby's URL in the active lead's
    roster entry. The lead list it published was the same as before (the
    list drops a URL already named, and the active lead's own came first),
    so probes saw nothing. The next start, with the setting still
    unrepaired, serves under its own URLs only; the list is unchanged, so
    no new epoch."""
    from fleet import roster
    apaths, la = make_lead(tmp_path / "a")
    run_join(tmp_path, apaths, la, token(apaths))
    before = fleet_json(apaths)["lead_list"]
    env = {"FLEET_LEAD_URLS": f"{LEAD_URL},{STANDBY_URL}"}
    with monkeypatch.context() as m:
        m.setattr(roster, "own_lead_urls", lambda fleet, lead_id, urls: (tuple(urls), ()))
        lead.build(settings.load(env), apaths)
    broken = fleet_json(apaths)
    active = next(e for e in broken["leads"] if e["role"] == "active")
    assert active["urls"] == [LEAD_URL, STANDBY_URL]
    assert broken["lead_list"] == before
    service, *_ = lead.build(settings.load(env), apaths)
    fixed = fleet_json(apaths)
    assert next(e for e in fixed["leads"] if e["role"] == "active")["urls"] == [LEAD_URL]
    assert fixed["lead_list"] == before
    assert service.lead_urls == (LEAD_URL,)
    assert "standby.example" not in _server_hosts(apaths)
