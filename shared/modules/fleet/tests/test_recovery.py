"""Taking the lead role without the old lead (`fleet lead promote
--old-lead-gone`), driven through the real service loop: probes that
heartbeat in the agent's lead order (the held list's current lead, the
rest of the list; a lead that does not answer is skipped), follow 421s and
`set_lead_endpoints`, renew when asked, take store directives and write
through the store route. A dead lead is one the transport cannot reach.

The cases: a dead lead and a standby that takes over (with a certificate
renewed after the copy, a node revoked before it, one revoked after it, a
node unknown to the copy); the old lead coming back, serving a late probe
for a moment, stepping down by itself, made a standby again, and the
planned move back; and a retired lead taking the role back when the lead
it handed over to is lost."""

import gzip
import json

import pytest
from fakeinflux import ORG_ID, FakeInflux
from leadkit import (LEAD_URL, NODE, Clock, attach_store, call, cfg, csr_pem, enroll,
                     heartbeat_body, make_lead, store_write)
from test_standby import STANDBY_URL, Wsgi, fleet_json, run_join, standby_cfg, token

from fleet import admin, lead, promote, protocol, registry, roster, standby, stepdown
from fleet import store as store_mod
from fleet.standby import StandbyFailed
from fleet.transport import TransportError

LINES = b"latency,host=www.google.com median=0.0123,loss=0 1795799595000000000\n"
N_RENEWED = "2b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d6e"
N_REVOKED_BEFORE = "3c4d5e6f-7a8b-4c9d-8e0f-1a2b3c4d5e6f"
N_REVOKED_AFTER = "4d5e6f7a-8b9c-4d0e-9f1a-2b3c4d5e6f7a"
N_UNKNOWN = "5e6f7a8b-9c0d-4e1f-8a2b-3c4d5e6f7a8b"
N_LATE = "6f7a8b9c-0d1e-4f2a-9b3c-4d5e6f7a8b9c"


def _instance(node_id):
    return node_id[:24] + "aaaaaaaaaaaa"


class Probe:
    """What a probe's agent does with the leads' answers (fleet/agent.py:
    lead_order, exchange, apply), nothing more."""

    def __init__(self, node_id, resp):
        self.node_id, self.instance = node_id, _instance(node_id)
        self.cert = resp.cert_chain[0]
        self.list = protocol.encode(resp.lead_endpoints)
        self.store = protocol.encode(resp.store) if resp.store else None
        self.seeds: list[dict] = []
        self.results: list[dict] = []
        self.refused: str | None = None
        self.served_by: str | None = None

    @property
    def epoch(self):
        return self.list["epoch"]

    def order(self):
        out = []
        for u in [self.list["current"], *self.list["urls"]]:
            if u not in out:
                out.append(u)
        return out

    def beat(self, leads: dict) -> list[str]:
        restarts, order, i = 0, self.order(), 0
        while i < len(order):
            service = leads.get(order[i])
            if service is None:  # does not answer
                i += 1
                continue
            body = heartbeat_body(self.node_id, self.instance, epoch=self.epoch,
                                  capabilities=["influxdb", "replication", "seed"])
            body["lead_id"] = self.list.get("lead_id")
            body["store_id"] = self.store["store_id"] if self.store else None
            if self.results:
                body["directive_results"], self.results = self.results, []
            status, out = call(service, "POST", "/fleet/heartbeat", body, cert_pem=self.cert)
            if status == 421:
                new = out.get("lead_endpoints")
                if new and new["epoch"] > self.epoch and restarts < 3:
                    self.list, restarts, order, i = new, restarts + 1, None, 0
                    order = self.order()
                    continue
                i += 1
                continue
            if status != 200:
                self.refused = out.get("code")
                return [out.get("code")]
            self.refused, self.served_by = None, order[i]
            kinds = []
            for d in out.get("directives", []):
                kinds.append(d["type"])
                if d["type"] == "lead_endpoints" and d["lead_endpoints"]["epoch"] > \
                        self.epoch:
                    self.list = d["lead_endpoints"]
                elif d["type"] == "repoint_store":
                    self.store = d["store"]
                elif d["type"] == "start_seed":
                    self.seeds.append(d)
                elif d["type"] == "renew_now":
                    self.renew(service)
                self.results.append({"id": d["id"], "status": "done"})
            return kinds
        return ["unreachable"]

    def renew(self, service) -> None:
        _k, csr = csr_pem()
        status, out = call(service, "POST", "/fleet/renew",
                           {"protocol": 1, "protocol_min": 1, "node_id": self.node_id,
                            "instance_id": self.instance, "csr_pem": csr}, cert_pem=self.cert)
        assert status == 200, out
        self.cert = out["cert_chain"][0]

    def settle(self, leads, beats=3):
        for _ in range(beats):
            self.beat(leads)

    def write(self, leads) -> int:
        service = leads[self.served_by]
        status, *_ = store_write(service, self.cert, gzip.compress(LINES),
                                 f"bucket={self.store['bucket_id']}&org={ORG_ID}",
                                 token=self.store["write_token"])
        return status


@pytest.fixture
def world(tmp_path):
    """L1 active with a store and five probes; L2 a standby with a copy."""
    clock = Clock()
    apaths, l1 = make_lead(tmp_path / "l1", clock=clock)
    fakes = {LEAD_URL: FakeInflux(), STANDBY_URL: FakeInflux()}
    attach_store(l1, fakes[LEAD_URL])
    spaths, result, *_ = run_join(tmp_path, apaths, l1, token(apaths))
    probes = {}
    for node in (NODE, N_RENEWED, N_REVOKED_BEFORE, N_REVOKED_AFTER, N_LATE):
        _key, resp = enroll(l1, apaths, node_id=node, instance=_instance(node))
        probes[node] = Probe(node, resp)
    w = {"clock": clock, "paths": {LEAD_URL: apaths, STANDBY_URL: spaths}, "fakes": fakes,
         "leads": {LEAD_URL: l1}, "probes": probes, "standby_id": result["lead_id"]}
    for p in probes.values():
        p.settle(w["leads"])
    admin.revoke(apaths, N_REVOKED_BEFORE[:8], cfg())
    return w


def _start(w, url, urls=None):
    paths = w["paths"][url]
    service, *_ = lead.build(standby_cfg(urls or (url,)), paths)
    service.clock = service.registry.clock = w["clock"]
    since = getattr(service.store, "active_since", None)
    store = attach_store(service, w["fakes"][url], clock=w["clock"])
    store.active_since = since
    store.check(force=True)
    w["leads"][url] = service
    return service


def _copy(w):
    """The standby's registry copy, as its copy loop takes it."""
    sb = _start(w, STANDBY_URL)
    copy = standby.CopyState()
    standby.copy_once(w["paths"][STANDBY_URL], sb.lead, sb.fleet.fleet_id, sb.ca,
                      Wsgi(**{LEAD_URL: w["leads"][LEAD_URL]}), copy, (STANDBY_URL,))
    assert copy.state == "ok", copy.last_error
    return copy


def _die(w, url):
    """The lead is gone: nothing answers at its URL."""
    return w["leads"].pop(url)


def _gone_promote(w, url, confirm, alive=()):
    other = {u: s for u, s in w["leads"].items() if u in alive}
    return promote.promote_unplanned(standby_cfg((url,)), w["paths"][url], Wsgi(**other),
                                     lambda s: None, confirm, now=w["clock"])


def _view(service, node_id):
    views = admin.node_views(service.registry, standby_cfg(), service.store, serving=True)
    return next(v for v in views if v["node_id"] == node_id)


def _renew_on(w, url, node):
    """The probe renews on that lead now (as at 2/3 of its life)."""
    w["probes"][node].renew(w["leads"][url])


# -- a dead lead, a standby takes over ---------------------------------------------


def test_a_standby_takes_over_from_a_dead_lead_and_every_probe_finds_its_place(world):
    w, clock = world, world["clock"]
    _copy(w)
    copied_epoch = fleet_json(w["paths"][STANDBY_URL])["lead_list"]["epoch"]
    # After the copy: one probe renews on the old lead, one is revoked there,
    # one joins there. Then the old lead dies.
    clock.advance(300)
    _renew_on(w, LEAD_URL, N_RENEWED)
    admin.revoke(w["paths"][LEAD_URL], N_REVOKED_AFTER[:8], cfg())
    _k, resp = enroll(w["leads"][LEAD_URL], w["paths"][LEAD_URL], node_id=N_UNKNOWN,
                      instance=_instance(N_UNKNOWN))
    w["probes"][N_UNKNOWN] = Probe(N_UNKNOWN, resp)
    marker_before = int(clock())
    _die(w, LEAD_URL)
    clock.advance(1800)
    # Preview: what it would do; then the fleet's name typed.
    about = _gone_promote(w, STANDBY_URL, None)
    assert about["preview"] and not about["promoted"]
    assert about["old_lead"]["urls"] == [LEAD_URL] and about["nodes"] == 5
    assert about["fleet_name"] and 1800 <= about["age_seconds"] <= 2200
    with pytest.raises(StandbyFailed) as err:
        _gone_promote(w, STANDBY_URL, "not the name")
    assert err.value.code == "not_confirmed"
    out = _gone_promote(w, STANDBY_URL, about["fleet_name"])
    assert out["promoted"] and out["unplanned"] and out["epoch"] == copied_epoch + 1
    f = fleet_json(w["paths"][STANDBY_URL])
    roles = {e["lead_id"]: e["role"] for e in f["leads"]}
    l1_id = about["old_lead"]["lead_id"]
    assert roles[l1_id] == "retired" and roles[w["standby_id"]] == "active"
    assert f["unplanned"]["unconfirmed"] == [l1_id] and f["unplanned"]["as_of"]
    # Running it again finishes nothing more.
    assert _gone_promote(w, STANDBY_URL, about["fleet_name"])["already"]
    l2 = _start(w, STANDBY_URL)
    assert l2.lead.serving and l2.lead.unplanned["unconfirmed"] == [l1_id]
    # The probes: each tries the dead lead, then the standby's URL in its list.
    p = w["probes"]
    p[NODE].settle(w["leads"])
    assert p[NODE].served_by == STANDBY_URL and p[NODE].epoch == out["epoch"]
    assert p[NODE].write(w["leads"]) == 204
    since = protocol.parse_time(p[NODE].seeds[-1]["since"]).timestamp()
    assert since <= marker_before  # its history comes back from the probe
    # Renewed after the copy: adopted, then renewed here.
    p[N_RENEWED].settle(w["leads"])
    assert p[N_RENEWED].served_by == STANDBY_URL
    assert _view(l2, N_RENEWED)["adopted_at"] and _view(l2, NODE)["adopted_at"] is None
    assert l2.registry.cert(protocol_fp(p[N_RENEWED].cert)).issuer == l2.intermediate_sha256
    assert "adopted" in admin.nodes_text([_view(l2, N_RENEWED)], clock())
    # Revoked before the copy: told to stop. Revoked after: the revocation is lost.
    assert p[N_REVOKED_BEFORE].beat(w["leads"]) == ["revoked"]
    p[N_REVOKED_AFTER].settle(w["leads"])
    assert p[N_REVOKED_AFTER].served_by == STANDBY_URL
    assert _view(l2, N_REVOKED_AFTER)["state"] == "active"
    # Joined after the copy: unknown here, refused; it joins again.
    assert p[N_UNKNOWN].beat(w["leads"]) == ["unauthenticated"]
    assert l2.registry.node(N_UNKNOWN) is None
    # The status facts: unconfirmed old lead, adopted probes.
    facts = lead.lead_facts(w["paths"][STANDBY_URL], l2.ca, l2.registry, l2.store, l2.lead)
    assert facts["unplanned"]["unconfirmed"] == [l1_id]
    assert [a["node_id"] for a in facts["adopted"]] == [N_RENEWED]


def protocol_fp(pem: str) -> str:
    from fleet import pki
    return pki.fingerprint(pki.load_cert(pem))


def test_the_old_lead_comes_back_steps_down_and_returns_by_the_planned_move(world):
    """The old lead restarts at its old epoch. A probe that was off too still
    holds its list and is served there for a moment; the old lead asks the
    others, steps down, and that probe follows to the new lead, whose copy
    of its history covers what the old lead took meanwhile. Then the new
    lead makes it a standby again, and the planned move brings it back."""
    w, clock = world, world["clock"]
    _copy(w)
    l1_dead = _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    for node in (NODE, N_RENEWED):
        w["probes"][node].settle(w["leads"])
    l1_id = l1_dead.lead.lead_id
    # The old lead comes back, believing it leads; the late probe reaches it.
    clock.advance(3600)
    l1 = _start(w, LEAD_URL)
    assert l1.lead.serving and l1.lead.role == "active"
    late = w["probes"][N_LATE]
    late.settle(w["leads"], beats=1)
    assert late.served_by == LEAD_URL
    assert late.write(w["leads"]) == 204
    written_on_l1 = int(clock())
    # Its check, at start and every minute: it steps down.
    transport = Wsgi(**{STANDBY_URL: l2})
    assert stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry, transport,
                               (LEAD_URL,), l1.store) == l2.lead.lead_id
    assert not l1.lead.serving and l1.lead.role == "retired"
    f1 = fleet_json(w["paths"][LEAD_URL])
    assert f1["stepped_down"]["lead_id"] == l2.lead.lead_id
    assert f1["lead_list"]["current"] == STANDBY_URL
    assert registry.Registry(w["paths"][LEAD_URL].registry).retired()
    assert registry.Registry(w["paths"][LEAD_URL].registry).node_store(N_LATE)["closed_at"]
    assert not l2.lead.unplanned["unconfirmed"]  # it said so
    # The late probe now follows to the new lead, which copies its history,
    # what it sent the old lead meanwhile included.
    clock.advance(60)
    late.settle(w["leads"])
    assert late.served_by == STANDBY_URL and late.write(w["leads"]) == 204
    seed = late.seeds[-1]
    assert protocol.parse_time(seed["since"]).timestamp() <= written_on_l1
    assert protocol.parse_time(seed["until"]).timestamp() >= written_on_l1
    # A restart of the old lead does not serve again.
    l1 = _start(w, LEAD_URL)
    assert not l1.lead.serving and l1.lead.role == "retired"
    # Made a standby again, on the new lead (its service stopped), then it
    # takes the new roster with its next copy.
    l1_name = next(e for e in fleet_json(w["paths"][STANDBY_URL])["leads"]
                   if e["lead_id"] == l1_id)
    assert l1_name["intermediate_pem"]
    admin.lead_standby(w["paths"][STANDBY_URL], l1_id, l1_id)
    l2 = _start(w, STANDBY_URL)
    copy = standby.CopyState()
    standby.copy_once(w["paths"][LEAD_URL], l1.lead, l1.fleet.fleet_id, l1.ca,
                      Wsgi(**{STANDBY_URL: l2}), copy, (LEAD_URL,))
    assert copy.state == "ok", copy.last_error
    assert l1.lead.role == "standby"
    # The planned move back.
    out = promote.promote(standby_cfg((LEAD_URL,)), w["paths"][LEAD_URL],
                          Wsgi(**{STANDBY_URL: l2}), lambda s: None)
    assert out["promoted"] and not out["already"]
    l1 = _start(w, LEAD_URL)
    # It leads again: the record of having stepped down goes with the move,
    # or the doctor keeps warning "this lead stepped down" on the active lead.
    assert "stepped_down" not in fleet_json(w["paths"][LEAD_URL])
    assert l1.lead.role == "active" and not l1.lead.stepped_down
    _start(w, STANDBY_URL)
    probe = w["probes"][NODE]
    probe.settle(w["leads"])
    assert probe.served_by == LEAD_URL and probe.write(w["leads"]) == 204
    # Q3: L2 joined as a standby, led, and handed back: retired, and it
    # says it led. Made a standby again (on L1, then its next copy), it
    # still does: `fleet lead leave` refuses to delete the key it led with.
    l2_id = w["standby_id"]
    me = admin.lead_self(w["paths"][STANDBY_URL])
    assert (me["role"], me["joined_as"], me["has_led"]) == ("retired", "standby", True)
    admin.lead_standby(w["paths"][LEAD_URL], l2_id, l2_id)
    l1 = _start(w, LEAD_URL)
    l2 = _start(w, STANDBY_URL)
    copy = standby.CopyState()
    standby.copy_once(w["paths"][STANDBY_URL], l2.lead, l2.fleet.fleet_id, l2.ca,
                      Wsgi(**{LEAD_URL: l1}), copy, (STANDBY_URL,))
    assert copy.state == "ok", copy.last_error
    me = admin.lead_self(w["paths"][STANDBY_URL])
    assert (me["role"], me["joined_as"], me["has_led"]) == ("standby", "standby", True)
    assert fleet_json(w["paths"][STANDBY_URL])["led_at"]


class _NoticeLost:
    """A transport that loses every step-down notice (the new lead does not
    answer it) and carries everything else."""

    def __init__(self, inner):
        self.inner = inner

    def request(self, method, url, body, tls):
        if url.endswith(protocol.LEAD_STATE_PATH) and json.loads(body).get("stepped_down"):
            raise TransportError("timeout")
        return self.inner.request(method, url, body, tls)


def _stepped_down_unheard(w):
    """The old lead comes back and steps down, and its notice to the new lead
    is lost: the old lead's record says pending, the new lead still awaits
    it. Then the new lead makes it a standby, and it takes that at its copy."""
    clock = w["clock"]
    _copy(w)
    l1_dead = _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    l1_id = l1_dead.lead.lead_id
    clock.advance(3600)
    l1 = _start(w, LEAD_URL)
    lost = _NoticeLost(Wsgi(**{STANDBY_URL: l2}))
    assert stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry, lost,
                               (LEAD_URL,), l1.store) == l2.lead.lead_id
    assert fleet_json(w["paths"][LEAD_URL])["stepped_down"]["notice"] == "pending"
    assert fleet_json(w["paths"][STANDBY_URL])["unplanned"]["unconfirmed"] == [l1_id]
    admin.lead_standby(w["paths"][STANDBY_URL], l1_id, l1_id)
    l2 = _start(w, STANDBY_URL)
    l1 = _start(w, LEAD_URL)
    copy = standby.CopyState()
    standby.copy_once(w["paths"][LEAD_URL], l1.lead, l1.fleet.fleet_id, l1.ca,
                      Wsgi(**{STANDBY_URL: l2}), copy, (LEAD_URL,))
    assert copy.state == "ok", copy.last_error
    assert l1.lead.role == "standby"
    assert fleet_json(w["paths"][LEAD_URL])["stepped_down"]["notice"] == "pending"
    return l1_id, l2


def test_the_planned_move_back_delivers_a_step_down_notice_still_pending(world):
    """The old lead stepped down while the new lead did not answer its
    notice, and its service was stopped for the planned move before the next
    try. The move drops the step-down record (the doctor read it as "this
    lead stepped down" for good), and it once dropped the notice with it:
    the new lead, retired by the move, awaited the old one for good
    (``unplanned.unconfirmed``). The move sends the notice first now."""
    w = world
    l1_id, l2 = _stepped_down_unheard(w)
    said: list[str] = []
    out = promote.promote(standby_cfg((LEAD_URL,)), w["paths"][LEAD_URL],
                          Wsgi(**{STANDBY_URL: l2}), said.append)
    assert out["promoted"] and not out["already"]
    assert "stepped_down" not in fleet_json(w["paths"][LEAD_URL])
    # The notice reached the other lead before it handed over: it awaits
    # nothing any more.
    assert fleet_json(w["paths"][STANDBY_URL])["unplanned"]["unconfirmed"] == []
    l1 = _start(w, LEAD_URL)
    assert l1.lead.role == "active" and not l1.lead.stepped_down


def test_the_planned_move_waits_for_a_notice_the_active_lead_does_not_take(world):
    """The same, and the active lead does not take the notice now either:
    nothing changes (the move would drop it), and the command says so; once
    it answers, the same command finishes."""
    w = world
    l1_id, l2 = _stepped_down_unheard(w)
    before = fleet_json(w["paths"][LEAD_URL])
    with pytest.raises(StandbyFailed) as err:
        promote.promote(standby_cfg((LEAD_URL,)), w["paths"][LEAD_URL],
                        _NoticeLost(Wsgi(**{STANDBY_URL: l2})), lambda s: None)
    assert err.value.code == "notice_pending"
    assert "Nothing changed" in err.value.message
    assert fleet_json(w["paths"][LEAD_URL]) == before
    assert fleet_json(w["paths"][STANDBY_URL])["unplanned"]["unconfirmed"] == [l1_id]
    assert l2.lead.role == "active"  # it did not hand over
    out = promote.promote(standby_cfg((LEAD_URL,)), w["paths"][LEAD_URL],
                          Wsgi(**{STANDBY_URL: l2}), lambda s: None)
    assert out["promoted"]
    assert fleet_json(w["paths"][STANDBY_URL])["unplanned"]["unconfirmed"] == []


def test_a_joined_standby_that_never_led_says_so(world):
    """Q3: what `fleet lead leave` may delete without more: joined as a
    standby, never promoted."""
    _copy(world)
    me = admin.lead_self(world["paths"][STANDBY_URL])
    assert (me["role"], me["joined_as"], me["has_led"]) == ("standby", "standby", False)


def test_making_a_standby_at_the_epoch_limit_changes_nothing(world):
    """Q5: a role change the probes could not learn of (no new epoch) is
    refused, never written alone."""
    from fleet import roster
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l1_id = fleet_json(w["paths"][LEAD_URL])["lead_id"]
    paths = w["paths"][STANDBY_URL]
    f = fleet_json(paths)
    f["leads"] = [dict(e, role="retired") if e["lead_id"] == l1_id else e
                  for e in f["leads"]]
    f["lead_list"]["epoch"] = roster.EPOCH_LIMIT
    paths.fleet.write_text(json.dumps(f))
    before = paths.fleet.read_bytes()
    with pytest.raises(roster.RosterError) as err:
        roster.make_standby(paths, l1_id)
    assert err.value.args == (roster.NO_NEW_EPOCH,)
    assert paths.fleet.read_bytes() == before
    with pytest.raises(admin.Refusal) as err:
        admin.lead_standby(paths, l1_id, l1_id)
    assert "nothing was changed" in str(err.value)
    assert paths.fleet.read_bytes() == before


def test_a_probe_holding_the_new_list_also_makes_the_old_lead_stop(world):
    """When the leads cannot reach each other: a probe with the new lead's
    list that reaches the old lead supersedes it (#495's mechanism)."""
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    _start(w, STANDBY_URL)
    probe = w["probes"][NODE]
    probe.settle(w["leads"])
    l1 = _start(w, LEAD_URL)
    body = heartbeat_body(NODE, _instance(NODE), epoch=probe.epoch)
    body["lead_id"] = probe.list["lead_id"]
    status, out = call(l1, "POST", "/fleet/heartbeat", body, cert_pem=probe.cert)
    assert status == 421 and l1.lead.superseded
    # Restarted, it stays off; its check (run on a superseded lead too) then
    # steps it down properly: retired, by whom, and the new lead told.
    l1 = _start(w, LEAD_URL)
    assert not l1.lead.serving and l1.lead.superseded
    l2 = w["leads"][STANDBY_URL]
    assert stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry,
                               Wsgi(**{STANDBY_URL: l2}), (LEAD_URL,)) == l2.lead.lead_id
    assert l1.lead.role == "retired" and l1.lead.superseded is None
    f1 = fleet_json(w["paths"][LEAD_URL])
    assert "superseded" not in f1 and f1["stepped_down"]["lead_id"] == l2.lead.lead_id
    assert not l2.lead.unplanned["unconfirmed"]


# -- the refusals ----------------------------------------------------------------


def test_it_refuses_while_the_old_lead_answers_and_changes_nothing(world):
    w = world
    _copy(w)
    before = fleet_json(w["paths"][STANDBY_URL])
    with pytest.raises(StandbyFailed) as err:
        _gone_promote(w, STANDBY_URL, "x", alive=(LEAD_URL,))
    assert err.value.code == "old_lead_answers" and "planned move" in err.value.message
    assert fleet_json(w["paths"][STANDBY_URL]) == before


def test_it_refuses_without_a_copy_on_the_active_lead_and_on_a_probe(world, tmp_path):
    from fleet import layout
    w = world
    _start(w, STANDBY_URL)  # no copy taken
    _die(w, LEAD_URL)
    with pytest.raises(StandbyFailed) as err:
        _gone_promote(w, STANDBY_URL, None)
    assert err.value.code == "no_copy" and "backup" in err.value.message
    with pytest.raises(StandbyFailed) as err:
        promote.promote_unplanned(cfg(), w["paths"][LEAD_URL], Wsgi(), lambda s: None, None)
    assert err.value.code == "is_active"
    with pytest.raises(StandbyFailed) as err:
        promote.promote_unplanned(cfg(), layout.lead_paths(tmp_path / "probe"), Wsgi(),
                                  lambda s: None, None)
    assert err.value.code == "no_lead_state"


def test_it_refuses_when_another_lead_already_took_the_role(world, monkeypatch):
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    monkeypatch.setattr(promote, "_someone_leads", lambda *a: {
        "lead_id": "9e8d7c6b-5a49-4382-a716-151413121110", "url": "https://third.example",
        "epoch": 9})
    with pytest.raises(StandbyFailed) as err:
        _gone_promote(w, STANDBY_URL, None)
    assert err.value.code == "another_leads"


def test_the_entry_point_previews_then_takes_the_typed_name(world, monkeypatch, capsys):
    import io
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    loaded = standby_cfg()
    monkeypatch.setattr(promote.settings, "load", lambda: loaded)
    out = io.StringIO()
    err = io.StringIO()
    rc = promote.main(["--old-lead-gone"], stdout=out, stderr=err,
                        transport=Wsgi(), paths=w["paths"][STANDBY_URL])
    assert rc == 0, err.getvalue()
    about = json.loads(out.getvalue())
    assert about["preview"] and "token" not in out.getvalue()
    out = io.StringIO()
    assert promote.main(["--old-lead-gone", "--confirm", about["fleet_name"]], stdout=out,
                        stderr=io.StringIO(), transport=Wsgi(),
                        paths=w["paths"][STANDBY_URL]) == 0
    assert json.loads(out.getvalue())["promoted"]


# -- a retired lead takes the role back when its successor is lost ---------------


def test_a_retired_lead_takes_the_role_back_when_the_new_lead_is_lost(world):
    """A handed over to B (planned); B is lost. A takes the role back from
    its own registry as it handed it over: what only B knew is lost (a node
    that joined on B must join again); a probe B renewed is adopted (A holds
    B's signing certificate from the roster)."""
    w, clock = world, world["clock"]
    l1 = w["leads"][LEAD_URL]
    promote.promote(standby_cfg(), w["paths"][STANDBY_URL], Wsgi(**{LEAD_URL: l1}),
                    lambda s: None)
    l2 = _start(w, STANDBY_URL)
    l1 = _start(w, LEAD_URL)
    assert l1.lead.role == "retired"
    for node in (NODE, N_RENEWED):
        w["probes"][node].settle(w["leads"])  # renewed by B (RenewNow at the move)
    assert w["probes"][NODE].served_by == STANDBY_URL
    _k, resp = enroll(l2, w["paths"][STANDBY_URL], node_id=N_UNKNOWN,
                      instance=_instance(N_UNKNOWN))
    w["probes"][N_UNKNOWN] = Probe(N_UNKNOWN, resp)
    # B answers: refused.
    with pytest.raises(StandbyFailed) as err:
        _gone_promote(w, LEAD_URL, None, alive=(STANDBY_URL,))
    assert err.value.code == "old_lead_answers"
    _die(w, STANDBY_URL)
    clock.advance(600)
    about = _gone_promote(w, LEAD_URL, None)
    assert about["role"] == "retired" and about["as_of"]
    out = _gone_promote(w, LEAD_URL, about["fleet_name"])
    assert out["promoted"] and out["unplanned"]
    a = _start(w, LEAD_URL)
    assert a.lead.serving and not a.registry.retired()
    # The probes hold B's list: B is dead, A is listed last and pinned.
    probe = w["probes"][NODE]
    assert probe.list["urls"][-1] == LEAD_URL
    probe.settle(w["leads"])
    assert probe.served_by == LEAD_URL and probe.epoch == out["epoch"]
    assert _view(a, NODE)["adopted_at"]  # its certificate was B's
    assert probe.write(w["leads"]) == 204
    # Joined on B only: unknown here.
    assert w["probes"][N_UNKNOWN].beat(w["leads"]) == ["unauthenticated"]


# -- the independent review of #501 ------------------------------------------------


class FailingAt:
    """The transport, with one lead URL failing the given way (a
    TransportError kind) or answering an HTTP status; ``peer`` is what
    transport.peer reads there (None: nothing)."""

    def __init__(self, inner, url, kind=None, status=None, peer=None):
        self.inner, self.url, self.kind, self.status = inner, url, kind, status
        self._peer = peer

    def peer(self, url):
        from fleet.transport import Peer
        return self._peer if self._peer is not None else Peer("none", detail="reset")

    def request(self, method, url, body, tls):
        from fleet.transport import TransportError
        if url.startswith(self.url + "/"):
            if self.kind is not None:
                raise TransportError(self.kind)
            return self.status, b"{}"
        return self.inner.request(method, url, body, tls)


def _server_chain(paths):
    """The DER chain a lead's TLS server presents (leaf, intermediate)."""
    from fleet import pki
    from cryptography.hazmat.primitives import serialization
    _key, leaf, inter = pki.read_server_pair(paths.server_key)
    return tuple(c.public_bytes(serialization.Encoding.DER) for c in (leaf, inter))


def _attempt(w, transport, confirm=None, accept=False):
    return promote.promote_unplanned(standby_cfg(), w["paths"][STANDBY_URL], transport,
                                     lambda s: None, confirm, now=w["clock"],
                                     accept_risk=accept)


@pytest.mark.parametrize("kind,outcome", [
    ("refused", "gone"), ("connect_timeout", "gone"), ("no_route", "gone"),
    ("dns", "risk")])
def test_no_connection_is_gone_and_an_unresolvable_name_is_a_risk(world, kind, outcome):
    """M4, Q1: no TCP connection (refused, no route, the connection attempt
    timed out): gone. A connect timeout is said in a note, since a firewall
    dropping this Pi's packets looks the same. A name that does not resolve
    from here: this Pi cannot tell (its resolver may be broken)."""
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    about = _attempt(w, FailingAt(Wsgi(), LEAD_URL, kind=kind))
    assert about["needs_ack"] is (outcome == "risk")
    notes = about["notes"]
    assert bool(notes) is (kind == "connect_timeout")
    if notes:
        assert LEAD_URL in notes[0] and "firewall" in notes[0]


@pytest.mark.parametrize("presented,outcome", [
    ("lead_chain", "lead"), ("nothing", "unsure")])
def test_a_timeout_after_the_connection_was_accepted_is_never_gone(world, presented,
                                                                  outcome):
    """Q1: a lead that accepts the connection and then hangs (a registry
    lock, a paused container behind docker-proxy) times out like a dead
    one would, but something is there: what it presents decides. Its
    certificates: the lead, refused. Nothing read: cannot tell, a risk;
    never gone without a word."""
    from fleet.transport import Peer
    w = world
    _copy(w)
    chain = _server_chain(w["paths"][LEAD_URL])
    _die(w, LEAD_URL)
    peer = Peer("chain", chain) if presented == "lead_chain" else Peer("none",
                                                                       detail="timeout")
    transport = FailingAt(Wsgi(), LEAD_URL, kind="timeout", peer=peer)
    if outcome == "lead":
        with pytest.raises(StandbyFailed) as err:
            _attempt(w, transport)
        assert err.value.code == "old_lead_answers"
        assert "the TLS check failed (timeout)" in err.value.message
        return
    about = _attempt(w, transport)
    assert about["needs_ack"] and not about["notes"]
    assert "cannot tell whether the lead" in about["risks"][0]
    assert "(timeout)" in about["risks"][0]
    with pytest.raises(StandbyFailed) as err:
        _attempt(w, transport, about["fleet_name"])
    assert err.value.code == "risk_not_accepted"


@pytest.mark.parametrize("certs", [(), (b"not a certificate", b"\x30\x00")])
def test_a_handshake_with_no_readable_certificate_is_unsure(certs):
    """Q2: a TLS handshake that yielded no certificate, or none that
    parses, says nothing about who is there."""
    from fleet.transport import Peer
    kind, how = promote.peer_category(Peer("chain", certs), {"lead_id": "x"}, [], None)
    assert kind == "unsure" and "no certificate" in how


@pytest.mark.parametrize("presented,outcome", [
    ("lead_chain", "lead"), ("lead_leaf_only", "lead"), ("foreign", "not_lead"),
    ("http", "not_lead"), ("nothing", "unsure")])
@pytest.mark.parametrize("kind", ["tls", "certificate", "foreign", "reset", "network",
                                  "timeout"])
def test_whether_it_is_the_lead_is_decided_from_what_it_presents(world, tmp_path, kind,
                                                                  presented, outcome):
    """P1: whatever the TLS check's failure kind, a peer presenting the old
    lead's certificates is the lead (refused); a chain under no lead of the
    fleet, or plain HTTP, is not this fleet's lead (a risk); nothing read is
    unsure (a risk). Both risks say the fleet would have two leads."""
    from fleet.transport import Peer
    w = world
    _copy(w)
    chain = _server_chain(w["paths"][LEAD_URL])
    _die(w, LEAD_URL)
    other_paths, _other = make_lead(tmp_path / "other")
    peers = {"lead_chain": Peer("chain", chain), "lead_leaf_only": Peer("chain", chain[:1]),
             "foreign": Peer("chain", _server_chain(other_paths)), "http": Peer("http"),
             "nothing": Peer("none", detail="reset")}
    transport = FailingAt(Wsgi(), LEAD_URL, kind=kind, peer=peers[presented])
    if outcome == "lead":
        with pytest.raises(StandbyFailed) as err:
            _attempt(w, transport)
        assert err.value.code == "old_lead_answers" and LEAD_URL in err.value.message
        assert f"the TLS check failed ({kind})" in err.value.message
        return
    about = _attempt(w, transport)
    assert about["needs_ack"]
    risk = about["risks"][0]
    assert ("not this fleet's lead" in risk) is (outcome == "not_lead")
    assert "the fleet will have two leads" in risk
    with pytest.raises(StandbyFailed) as err:
        _attempt(w, transport, about["fleet_name"])
    assert err.value.code == "risk_not_accepted"
    assert "promoted_at" not in fleet_json(w["paths"][STANDBY_URL])
    assert _attempt(w, transport, about["fleet_name"], accept=True)["promoted"]


# -- P1 with real TLS: an in-memory handshake reading what a server presents -----


def _read_peer(server_ctx, feed=None):
    """The Peer transport.peer would make of this server: a handshake with
    transport.unverified_context() over memory BIOs. ``feed``: bytes the
    "server" sends instead of TLS (then it is not a TLS server at all), or
    b"" for an EOF in the middle of the handshake."""
    import ssl

    from fleet import transport
    c_in, c_out, s_in, s_out = (ssl.MemoryBIO() for _ in range(4))
    client = transport.unverified_context().wrap_bio(c_in, c_out,
                                                     server_hostname="lead.example")
    server = (server_ctx.wrap_bio(s_in, s_out, server_side=True)
              if server_ctx is not None else None)
    for _ in range(50):
        try:
            client.do_handshake()
            return transport.Peer("chain", transport.chain_of(client))
        except ssl.SSLWantReadError:
            pass
        except ssl.SSLError as err:
            return transport.Peer("none", detail=transport.failure_kind(err))
        if feed is not None:
            c_out.read()
            if feed:
                c_in.write(feed)
            else:
                c_in.write_eof()
            feed = b"\0" if feed == b"" else feed
            continue
        if c_out.pending:
            s_in.write(c_out.read())
        try:
            server.do_handshake()
        except ssl.SSLWantReadError:
            pass
        if s_out.pending:
            c_in.write(s_out.read())
    raise AssertionError("handshake did not finish")


def _server_ctx(tmp_path, pem_parts):
    import ssl
    f = tmp_path / "srv-chain.pem"
    f.write_bytes(b"".join(pem_parts))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(f)
    return ctx


def _pem_parts(path):
    import re
    return re.findall(rb"-----BEGIN [A-Z ]+-----.+?-----END [A-Z ]+-----\n?", path.read_bytes(),
                      re.S)


def _category(w, peer):
    gone = next(e for e in fleet_json(w["paths"][STANDBY_URL])["leads"]
                if e["role"] == "active")
    snap = json.loads(w["paths"][STANDBY_URL].snapshot.read_text())
    leads = [dict(e, intermediate_pem=next(
        (x.get("intermediate_pem") for x in snap["leads"] if x["lead_id"] == e["lead_id"]),
        None)) for e in fleet_json(w["paths"][STANDBY_URL])["leads"]]
    return promote.peer_category(peer, gone, leads, w["leads"][STANDBY_URL].ca.root)[0]


def test_real_tls_the_lead_with_a_valid_chain_an_expired_one_or_only_its_leaf(world, tmp_path):
    import datetime as dt

    from fleet import pki
    w = world
    _copy(w)
    l1 = w["leads"][LEAD_URL]
    key_file = w["paths"][LEAD_URL].server_key
    # Valid: key, leaf and intermediate, as the lead serves them.
    assert _category(w, _read_peer(_server_ctx(tmp_path, _pem_parts(key_file)))) == "lead"
    # Only its leaf (the chain file lacks the intermediate).
    parts = _pem_parts(key_file)
    leaf_only = [p for p in parts if b"PRIVATE KEY" in p] + [
        p for p in parts if b"CERTIFICATE" in p][:1]
    assert _category(w, _read_peer(_server_ctx(tmp_path, leaf_only))) == "lead"
    # Expired: issued by the lead's intermediate long ago.
    real_now = pki._now
    pki._now = lambda: real_now() - dt.timedelta(days=pki.SERVER_LIFETIME_DAYS + 30)
    try:
        key = pki.new_key()
        old = pki.issue_server_cert(["lead.example"], l1.lead.lead_id, key,
                                    l1.ca.intermediate, l1.ca.intermediate_key)
    finally:
        pki._now = real_now
    assert pki.not_after(old) < real_now()
    peer = _read_peer(_server_ctx(tmp_path, [pki.key_pem(key), pki.cert_pem(old).encode(),
                                             pki.cert_pem(l1.ca.intermediate).encode()]))
    assert peer.kind == "chain" and _category(w, peer) == "lead"


def test_real_tls_a_foreign_ca_an_eof_and_plain_http(world, tmp_path):
    from fleet.transport import Peer
    w = world
    _copy(w)
    other_paths, _other = make_lead(tmp_path / "other")
    foreign = _read_peer(_server_ctx(tmp_path, _pem_parts(other_paths.server_key)))
    assert foreign.kind == "chain" and _category(w, foreign) == "not_lead"
    # An EOF in the middle of the handshake (a lead restarting): unsure.
    eof = _read_peer(None, feed=b"")
    assert eof.kind == "none" and _category(w, eof) == "unsure"
    # Plain HTTP where TLS was expected: no chain over TLS; transport.peer
    # then asks in plain HTTP, and an HTTP answer is not this fleet's lead.
    http = _read_peer(None, feed=b"HTTP/1.1 400 Bad Request\r\n\r\n")
    assert http.kind == "none"
    assert _category(w, Peer("http")) == "not_lead"


def test_any_http_status_is_an_answer(world):
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    with pytest.raises(StandbyFailed) as err:
        promote.promote_unplanned(standby_cfg(), w["paths"][STANDBY_URL],
                                  FailingAt(Wsgi(), LEAD_URL, status=502), lambda s: None,
                                  None, now=w["clock"])
    assert "HTTP 502" in err.value.message and err.value.code == "old_lead_answers"


def test_records_over_an_hour_old_need_a_second_acknowledgement(world):
    """S1 (c): the copy's real age, and above an hour, --accept-risk."""
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    w["clock"].advance(3 * 3600 + 12 * 60)
    about = _gone_promote(w, STANDBY_URL, None)
    assert about["needs_ack"] and about["age_text"].startswith("3 h 1")
    with pytest.raises(StandbyFailed) as err:
        _gone_promote(w, STANDBY_URL, about["fleet_name"])
    assert err.value.code == "risk_not_accepted" and "revocations" in err.value.message
    assert "promoted_at" not in fleet_json(w["paths"][STANDBY_URL])
    out = promote.promote_unplanned(standby_cfg(), w["paths"][STANDBY_URL], Wsgi(),
                                    lambda s: None, about["fleet_name"], now=w["clock"],
                                    accept_risk=True)
    assert out["promoted"]


def test_the_preview_shows_the_copy_loop_as_the_standby_reported_it(world):
    """S1 (b): last success, failures in a row, the last error."""
    from fleet import status as status_mod
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    status_mod.write({"at": w["clock"](), "lead": {"copy": {
        "state": "failing", "taken_at": "2027-01-15T08:00:00Z", "failures": 4,
        "last_error": "https://lead.example:8443: timeout"}}}, w["paths"][STANDBY_URL].root)
    about = _gone_promote(w, STANDBY_URL, None)
    assert about["copy"] == {"state": "failing", "taken_at": "2027-01-15T08:00:00Z",
                             "failures": 4, "last_error": "https://lead.example:8443: timeout"}


def test_revocations_the_returning_old_lead_reports_wait_for_the_operator(world):
    """S2, M2: revoked on L1 after L2's copy, active on L2 after the
    takeover. When L1 returns and steps down, it reports that revocation;
    L2 records it as pending and changes nothing until the operator runs
    the `fleet revoke` line it lists."""
    w = world
    _copy(w)
    w["clock"].advance(60)
    # As `fleet revoke` does, on the old lead's own clock.
    w["leads"][LEAD_URL].registry.set_state(N_REVOKED_AFTER, "revoked", "operator")
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    assert l2.registry.node(N_REVOKED_AFTER)["state"] == "active"
    note = admin._unplanned_note(w["paths"][STANDBY_URL])
    assert "revoke it again" in note and "as of" in note
    l1 = _start(w, LEAD_URL)
    stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry,
                        Wsgi(**{STANDBY_URL: l2}), (LEAD_URL,), l1.store)
    # Recorded, not applied: the probe is still served.
    assert l2.registry.node(N_REVOKED_AFTER)["state"] == "active"
    pending = fleet_json(w["paths"][STANDBY_URL])["unplanned"]["revocations_pending"]
    assert [a["node_id"] for a in pending] == [N_REVOKED_AFTER]  # not the one before
    note = admin._unplanned_note(w["paths"][STANDBY_URL])
    assert f"smoking-pi fleet revoke {N_REVOKED_AFTER}" in note
    facts = lead.lead_facts(w["paths"][STANDBY_URL], l2.ca, l2.registry, l2.store,
                            _start(w, STANDBY_URL).lead)
    assert [a["node_id"] for a in facts["revocations_pending"]] == [N_REVOKED_AFTER]
    l2 = w["leads"][STANDBY_URL]
    w["probes"][N_REVOKED_AFTER].settle(w["leads"], beats=1)
    assert w["probes"][N_REVOKED_AFTER].served_by == STANDBY_URL
    # The operator runs the line: applied, and no longer listed.
    admin.revoke(w["paths"][STANDBY_URL], N_REVOKED_AFTER, cfg())
    assert admin.pending_revocations(w["paths"][STANDBY_URL]) == []
    assert w["probes"][N_REVOKED_AFTER].beat(w["leads"]) == ["revoked"]


def test_a_returning_lead_claiming_every_probe_revoked_changes_nothing(world, monkeypatch):
    """M2: whoever holds the old lead's key could claim every probe revoked.
    Nothing is revoked until the operator acts; the claims are listed."""
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    active = [n["node_id"] for n in l2.registry.nodes() if n["state"] == "active"]
    w["clock"].advance(60)
    from fleet import roster as roster_mod
    claims = tuple(protocol.RevokedNode(node_id=n, revoked_at=roster_mod._rfc(w["clock"]()))
                   for n in active)
    monkeypatch.setattr(stepdown, "_revoked_here", lambda _r: claims)
    l1 = _start(w, LEAD_URL)
    stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry,
                        Wsgi(**{STANDBY_URL: l2}), (LEAD_URL,), l1.store)
    assert [n["node_id"] for n in l2.registry.nodes() if n["state"] == "active"] == active
    pending = admin.pending_revocations(w["paths"][STANDBY_URL])
    assert sorted(a["node_id"] for a in pending) == sorted(active)
    for p in (NODE, N_RENEWED):
        w["probes"][p].settle(w["leads"], beats=1)
        assert w["probes"][p].served_by == STANDBY_URL


def test_adoption_is_bounded_in_time_and_once_per_node(world):
    """M1: a certificate the old lead's key minted after the takeover is not
    adopted; nor one after ADOPT_WINDOW; nor a second one for a node already
    adopted, or renewed here. The window and its state are reported."""
    from fleet import service as service_mod
    w = world
    _copy(w)
    w["clock"].advance(60)
    p = w["probes"][N_RENEWED]
    _renew_on(w, LEAD_URL, N_RENEWED)
    first = p.cert
    _renew_on(w, LEAD_URL, N_RENEWED)  # a second, also before the takeover
    second = p.cert
    l1_dead = _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    facts = service_mod.adoption_facts(l2.lead, l2.registry, l2.intermediate_sha256,
                                       l2.clock())
    assert facts["state"] == "open" and facts["until"]

    def beat(cert, node=N_RENEWED):
        body = heartbeat_body(node, _instance(node), epoch=p.epoch)
        return call(l2, "POST", "/fleet/heartbeat", body, cert_pem=cert)[0]
    # Minted by the old lead's key after the takeover: not adopted.
    l1_dead.clock = lambda: l2.lead.promoted_at + 3600
    import datetime as _dt

    from fleet import pki
    real_now = pki._now
    pki._now = lambda: _dt.datetime.fromtimestamp(int(l2.lead.promoted_at + 3600),
                                                  _dt.timezone.utc)
    try:
        p.cert = first
        p.renew(l1_dead)
        late = p.cert
    finally:
        pki._now = real_now
    # Neither adopted nor served. Issued by another lead of the roster during
    # this lead's term (two leads issuing): answered where the lead is (421),
    # not 'unauthenticated', which would stop a probe for hours.
    assert beat(late) == 421 and l2.registry.adopted() == {}
    # After the window: not adopted (the window is the takeover + 90 days).
    saved = l2.lead.promoted_at
    l2.lead.promoted_at = saved - service_mod.ADOPT_WINDOW - 1
    # (The takeover moved back, so the certificate now reads as issued by the
    # old lead during this lead's term: not adopted, answered where the lead
    # is, as just above.)
    assert beat(first) == 421 and l2.registry.adopted() == {}
    l2.lead.promoted_at = saved
    # Within it: the first is adopted; the second, for the same node, is not.
    assert beat(first) == 200 and N_RENEWED in l2.registry.adopted()
    assert beat(second) == 401
    # Once every active probe renewed here, adoption closes and says why.
    for node in (NODE, N_RENEWED, N_REVOKED_AFTER, N_LATE):
        w["probes"][node].cert = first if node == N_RENEWED else w["probes"][node].cert
        w["probes"][node].settle(w["leads"])
    facts = service_mod.adoption_facts(l2.lead, l2.registry, l2.intermediate_sha256,
                                       l2.clock())
    assert facts["state"] == "closed" and "renewed here" in facts["why"]


def test_a_retired_lead_asks_the_lead_it_handed_over_to_and_names_the_real_one(world, tmp_path):
    """S3: A handed over to B, and B to C. B, retired, still answers: A is
    refused, naming C. With B gone too, A cannot know C: it says how old
    its own view of the fleet is, and needs the second acknowledgement."""
    w = world
    third = "https://third.example:8443"
    l1 = w["leads"][LEAD_URL]
    promote.promote(standby_cfg(), w["paths"][STANDBY_URL], Wsgi(**{LEAD_URL: l1}),
                    lambda s: None)
    b = _start(w, STANDBY_URL)
    _start(w, LEAD_URL)
    # C joins B as a standby (approved on B), then B hands over to C.
    from fleet import layout
    cpaths = layout.lead_paths(tmp_path / "c")
    text, _a = admin.lead_token(w["paths"][STANDBY_URL], standby_cfg(), 3600, "Third")
    js = protocol.LeadJoinString.parse(text)
    approved = {}

    def sleep(_s):
        if not approved:
            ref = admin.lead_approve(w["paths"][STANDBY_URL], "Third", None)
            approved.update(admin.lead_approve(  # the root key stayed on L1
                w["paths"][STANDBY_URL], "Third", f"{ref['lead_id']}:{ref['key_sha256']}",
                w["paths"][LEAD_URL].root_key.read_bytes()))
    standby.join(js, standby_cfg((third,)), cpaths, Wsgi(**{STANDBY_URL: b}), "Third", 60,
                 lambda s: None, clock=lambda: 0.0, sleep=sleep)
    b = _start(w, STANDBY_URL)
    promote.promote(standby_cfg((third,)), cpaths, Wsgi(**{STANDBY_URL: b}), lambda s: None)
    c, *_ = lead.build(standby_cfg((third,)), cpaths)
    b = _start(w, STANDBY_URL)
    assert b.lead.role == "retired"
    with pytest.raises(StandbyFailed) as err:
        promote.promote_unplanned(standby_cfg(), w["paths"][LEAD_URL],
                                  Wsgi(**{STANDBY_URL: b}), lambda s: None, None,
                                  now=w["clock"])
    assert err.value.code == "old_lead_answers" and third in err.value.message
    # B gone too: A only knows B; it says how old its view is.
    w["clock"].advance(2 * 3600)
    about = promote.promote_unplanned(standby_cfg(), w["paths"][LEAD_URL], Wsgi(),
                                      lambda s: None, None, now=w["clock"])
    assert about["role"] == "retired" and about["needs_ack"]
    assert about["known_epoch"] == fleet_json(w["paths"][LEAD_URL])["lead_list"]["epoch"]


def test_an_old_lead_restored_or_caught_up_above_the_new_one_still_steps_down(world):
    """Nit: the old lead comes back from a backup, or a probe made it catch
    up above the new lead's epoch (roster.catch_up, at most 64 ahead). It
    still steps down, because the new lead's roster names it retired; and
    the new lead never steps down to it."""
    import json as _json
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    f1 = fleet_json(w["paths"][LEAD_URL])
    f1["lead_list"]["epoch"] = l2.endpoints.epoch + 40  # caught up above it
    w["paths"][LEAD_URL].fleet.write_text(_json.dumps(f1))
    l1 = _start(w, LEAD_URL)
    assert l1.lead.serving and l1.endpoints.epoch > l2.endpoints.epoch
    # The new lead asks first: it does not step down to a lead it replaced.
    assert stepdown.check_once(w["paths"][STANDBY_URL], l2.lead, l2.ca, l2.registry,
                               Wsgi(**{LEAD_URL: l1}), (STANDBY_URL,)) is None
    assert l2.lead.serving
    assert stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry,
                               Wsgi(**{STANDBY_URL: l2}), (LEAD_URL,)) == l2.lead.lead_id
    assert l1.lead.role == "retired"
    # A probe still holding L1's list 40 above: more than a lead that is
    # gone publishes (RETIRED_AHEAD_MAX), so L2 does not move by itself; it
    # counts it, and a person's fleet lead catch-up publishes above it.
    probe = w["probes"][NODE]
    probe.list = dict(probe.list, lead_id=l1.lead.lead_id)
    probe.list["epoch"] = f1["lead_list"]["epoch"]
    probe.settle(w["leads"])
    assert probe.served_by == STANDBY_URL and probe.epoch == f1["lead_list"]["epoch"]
    assert l2.lead.last_refused["lead_id"] == l1.lead.lead_id
    _die(w, STANDBY_URL)
    target = admin.catch_up(w["paths"][STANDBY_URL], standby_cfg())["target"]
    admin.catch_up(w["paths"][STANDBY_URL], standby_cfg(), str(target))
    _start(w, STANDBY_URL)
    probe.settle(w["leads"])
    assert probe.served_by == STANDBY_URL and probe.epoch == target > f1["lead_list"]["epoch"]


def test_adoption_refuses_another_nodes_id_and_an_expired_certificate(world):
    """Nits: the certificate must name the node asked for, and be unexpired."""
    w = world
    _copy(w)
    w["clock"].advance(60)
    _renew_on(w, LEAD_URL, N_RENEWED)
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    p = w["probes"][N_RENEWED]
    body = heartbeat_body(NODE, _instance(NODE), epoch=p.epoch)  # another node's id
    status, out = call(l2, "POST", "/fleet/heartbeat", body, cert_pem=p.cert)
    assert status == 401 and l2.registry.adopted() == {}
    real = l2.clock
    l2.clock = lambda: real() + 120 * 86400  # past its 90 days
    status, out = call(l2, "POST", "/fleet/heartbeat",
                       heartbeat_body(N_RENEWED, _instance(N_RENEWED), epoch=p.epoch),
                       cert_pem=p.cert)
    assert status == 401 and l2.registry.adopted() == {}
    l2.clock = real
    p.settle(w["leads"])
    assert N_RENEWED in l2.registry.adopted()


def test_a_lead_that_stepped_down_while_running_is_made_a_standby_without_a_restart(world):
    """The staging run of 140282c: L1 stepped down while its service ran,
    then `fleet lead standby` on L2. (a) L2 publishes a new epoch whose
    list names L1 as a standby, pinned; (b) L1's running process, whose
    copy loop runs on every lead, takes the roster within one copy and reads
    `standby` on disk (it keeps `joined_as` absent: it was the fleet's
    first lead, so `fleet lead leave` still refuses to delete its state);
    (c) probes take the new list."""
    import threading

    from fleet import layout
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    l1 = _start(w, LEAD_URL)  # comes back as active ...
    started = []

    class Recorder:
        def __init__(self, target, name, daemon, args, kwargs):
            started.append(name)

        def start(self):
            pass
    names = lead.start_workers(l1, w["paths"][LEAD_URL], standby_cfg((LEAD_URL,)),
                               l1.fleet, l1.ca, l1.registry, [], {}, thread=Recorder)
    # ... and its copy loop runs from the start, though it is active then.
    assert "fleet-standby-copy" in names and "fleet-stepdown" in names
    stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry,
                        Wsgi(**{STANDBY_URL: l2}), (LEAD_URL,), l1.store)
    assert l1.lead.role == "retired"  # stepped down at runtime
    epoch = l2.endpoints.epoch
    # On L2, with its service stopped (the command does that), then started.
    admin.lead_standby(w["paths"][STANDBY_URL], l1.lead.lead_id, l1.lead.lead_id)
    l2 = _start(w, STANDBY_URL)
    # (a) a new epoch, L1 a standby in it, its URL and pin listed.
    assert l2.endpoints.epoch == epoch + 1
    roles = {e["lead_id"]: e["role"] for e in l2.lead.roster}
    assert roles[l1.lead.lead_id] == "standby"
    assert LEAD_URL in l2.endpoints.urls
    assert pki_fp(l1.ca.intermediate) in l2.endpoints.lead_intermediates
    # (b) L1's running copy loop: one pass (as every SNAPSHOT_SECONDS).
    stop = threading.Event()
    stop.set()
    copy = standby.CopyState()
    standby.copy_loop(w["paths"][LEAD_URL], l1.lead, l1.fleet.fleet_id, l1.ca, copy,
                      (LEAD_URL,), stop, transport=Wsgi(**{STANDBY_URL: l2}))
    assert copy.state == "ok" and l1.lead.role == "standby"
    me = admin.lead_self(w["paths"][LEAD_URL])
    assert me["role"] == "standby" and me["joined_as"] is None
    assert layout.lead_paths(w["paths"][LEAD_URL].root).snapshot.exists()
    # (c) probes take the new list at their next report.
    probe = w["probes"][NODE]
    probe.settle(w["leads"])
    assert probe.epoch == epoch + 1 and probe.served_by == STANDBY_URL
    assert LEAD_URL in probe.list["urls"]


def pki_fp(cert):
    from fleet import pki
    return pki.fingerprint(cert)


# -- the third pass on #501 ----------------------------------------------------------


def test_a_renewal_here_within_minutes_of_the_takeover_counts_once_per_node(world):
    """P2: a probe renewed by this lead right after the takeover (within the
    5 minutes certificates are backdated) holds a certificate from it: no
    further certificate of the old lead is adopted for it. The registry
    records this lead's own issuing time, not notBefore."""
    w = world
    _copy(w)
    w["clock"].advance(60)
    p = w["probes"][N_RENEWED]
    _renew_on(w, LEAD_URL, N_RENEWED)
    other_cert = p.cert  # a second certificate of the old lead, never presented
    _renew_on(w, LEAD_URL, N_RENEWED)
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    p.settle(w["leads"])  # adopted, then renewed here at once
    assert N_RENEWED in l2.registry.adopted()
    assert l2.registry.has_cert_from(N_RENEWED, l2.intermediate_sha256, l2.lead.promoted_at)
    # Leave only the renewal-here rule standing: the adoption record goes.
    with l2.registry._db(write=True) as conn:
        conn.execute("DELETE FROM adopted")
    body = heartbeat_body(N_RENEWED, _instance(N_RENEWED), epoch=p.epoch)
    assert call(l2, "POST", "/fleet/heartbeat", body, cert_pem=other_cert)[0] == 401
    assert l2.registry.adopted() == {}


def test_pending_revocations_say_how_many_are_not_shown_and_go_with_the_old_lead(world,
                                                                                monkeypatch):
    """P4: more than 256 reported: the rest counted and said; the list is
    dismissed by `fleet lead remove` of the old lead."""
    from fleet import roster as roster_mod
    w = world
    _copy(w)
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    w["clock"].advance(60)
    at = roster_mod._rfc(w["clock"]())
    claims = tuple(protocol.RevokedNode(node_id=NODE, revoked_at=at) for _ in range(300))
    monkeypatch.setattr(stepdown, "_revoked_here", lambda _r: claims)
    l1 = _start(w, LEAD_URL)
    stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry,
                        Wsgi(**{STANDBY_URL: l2}), (LEAD_URL,), l1.store)
    rec = fleet_json(w["paths"][STANDBY_URL])["unplanned"]
    assert len(rec["revocations_pending"]) == 256 and rec["revocations_not_listed"] == 44
    note = admin._unplanned_note(w["paths"][STANDBY_URL])
    assert "44 more reported, not shown" in note and "dismisses the whole list" in note
    admin.lead_remove(w["paths"][STANDBY_URL], l1.lead.lead_id, l1.lead.lead_id)
    assert admin.pending_revocations(w["paths"][STANDBY_URL]) == []


def test_a_removed_lead_cannot_run_the_unplanned_promote(world):
    """P5: the active lead said this standby was removed; the unplanned
    promote refuses it, without asking anyone, and changes nothing."""
    w = world
    _copy(w)
    admin.lead_remove(w["paths"][LEAD_URL], w["standby_id"], w["standby_id"])
    l1 = _start(w, LEAD_URL)
    sb = w["leads"][STANDBY_URL]
    copy = standby.CopyState()
    standby.copy_once(w["paths"][STANDBY_URL], sb.lead, sb.fleet.fleet_id, sb.ca,
                      Wsgi(**{LEAD_URL: l1}), copy, (STANDBY_URL,))
    assert copy.state == "removed"
    _die(w, LEAD_URL)
    before = fleet_json(w["paths"][STANDBY_URL])
    with pytest.raises(StandbyFailed) as err:
        promote.promote_unplanned(standby_cfg(), w["paths"][STANDBY_URL], Wsgi(),
                                  lambda s: None, "x", now=w["clock"], accept_risk=True)
    assert err.value.code == "removed"
    assert fleet_json(w["paths"][STANDBY_URL]) == before


def test_a_rename_the_standby_had_not_copied_is_lost_in_a_takeover(world):
    """L1 is renamed (epoch N+1), and dies before L2's next copy (L2 holds
    N). L2 takes the role at its own N+1, without the name; L1 comes back,
    steps down, and both leads hold L2's lists (L2 one above L1's N+1,
    which L1 said it published). The name is lost: run `fleet
    lead name` again on the new lead. (The probes that took L1's N+1:
    test_probes_on_the_old_leads_list_at_the_new_leads_epoch_take_the_new_one.)"""
    w, clock = world, world["clock"]
    _copy(w)
    apaths, spaths = w["paths"][LEAD_URL], w["paths"][STANDBY_URL]
    n = fleet_json(apaths)["lead_list"]["epoch"]
    l1_id = fleet_json(apaths)["lead_id"]
    admin.lead_name(apaths, None, "Production", apply=True)
    assert _start(w, LEAD_URL).lead.endpoints.epoch == n + 1
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    assert _gone_promote(w, STANDBY_URL, name)["epoch"] == n + 1
    l2 = _start(w, STANDBY_URL)
    clock.advance(3600)
    l1 = _start(w, LEAD_URL)
    assert l1.lead.serving  # back, believing it leads
    assert stepdown.check_once(apaths, l1.lead, l1.ca, l1.registry,
                               Wsgi(**{STANDBY_URL: l2}), (LEAD_URL,),
                               l1.store) == l2.lead.lead_id
    assert not l1.lead.serving and l1.lead.role == "retired"
    assert l2.lead.serving
    f1, f2 = fleet_json(apaths), fleet_json(spaths)
    # L1 published N+1 too, and said so when it stepped down: L2 publishes
    # once above it, so probes holding L1's N+1 take L2's N+2.
    assert f1["lead_list"]["lead_id"] == f2["lead_list"]["lead_id"] == l2.lead.lead_id
    assert (f1["lead_list"]["epoch"], f2["lead_list"]["epoch"]) == (n + 1, n + 2)
    assert [e["lead_id"] for e in f2["leads"] if e["role"] == "active"] == [
        l2.lead.lead_id]
    # The name did not survive: L2 never copied it, and L1 took L2's roster.
    for f in (f1, f2):
        assert next(e for e in f["leads"] if e["lead_id"] == l1_id).get("name") is None
    # Named again on the new lead: done.
    admin.lead_name(spaths, l1_id[:8], "Production", apply=True)
    assert next(e for e in fleet_json(spaths)["leads"]
                if e["lead_id"] == l1_id)["name"] == "Production"


# -- a list at the same epoch (two leads minted N+1) ------------------------------


def _renamed_then_lost(w):
    """L1 renamed (N+1) after L2's copy (N); every probe takes L1's N+1;
    L1 dies; L2 takes the role at its own N+1. Returns (n, l1_id, l2)."""
    _copy(w)
    apaths = w["paths"][LEAD_URL]
    n = fleet_json(apaths)["lead_list"]["epoch"]
    l1_id = fleet_json(apaths)["lead_id"]
    admin.lead_name(apaths, None, "Production", apply=True)
    _start(w, LEAD_URL)
    for p in w["probes"].values():
        p.settle(w["leads"])
    assert w["probes"][NODE].list["lead_id"] == l1_id and w["probes"][NODE].epoch == n + 1
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    assert _gone_promote(w, STANDBY_URL, name)["epoch"] == n + 1
    return n, l1_id, _start(w, STANDBY_URL)


def test_probes_on_the_old_leads_list_at_the_new_leads_epoch_take_the_new_one(world):
    """The defect #505 reported: a probe holding L1's N+1 kept it (current
    = L1) while L2 published its own N+1. Now L2 sees whose list it is at
    its own epoch, publishes N+2 once, and every probe ends on L2's list.
    Then L1 comes back and steps down without moving any epoch."""
    w, clock = world, world["clock"]
    n, l1_id, l2 = _renamed_then_lost(w)
    l2_id = l2.lead.lead_id
    probes = [p for k, p in w["probes"].items() if k != N_REVOKED_BEFORE]
    # Before any heartbeat: the status already sees the probes on L1's list.
    facts = lead.lead_facts(w["paths"][STANDBY_URL], l2.ca, l2.registry, l2.store, l2.lead)
    assert facts["epoch"] == n + 1 and facts["nodes_ahead"] == 0
    first = probes[0]
    assert first.beat(w["leads"])[0] == "lead_endpoints"  # moved and sent in that answer
    assert l2.endpoints.epoch == n + 2 and first.epoch == n + 2
    assert first.list["lead_id"] == l2_id and first.list["current"] == STANDBY_URL
    after_first = l2.lead.last_catch_up_at
    # Four more probes with the same old list, several beats each: one bump.
    for p in probes:
        p.settle(w["leads"])
        assert p.epoch == n + 2 and p.list["lead_id"] == l2_id
        assert p.list["current"] == STANDBY_URL and p.served_by == STANDBY_URL
    assert l2.endpoints.epoch == n + 2 and l2.lead.last_catch_up_at == after_first
    assert fleet_json(w["paths"][STANDBY_URL])["lead_list"]["epoch"] == n + 2
    assert first.write(w["leads"]) == 204
    facts = lead.lead_facts(w["paths"][STANDBY_URL], l2.ca, l2.registry, l2.store, l2.lead)
    assert facts["nodes_other_list"] == 0 and facts["nodes_ahead"] == 0
    # L1 comes back at its own N+1 and steps down to L2's N+2 (a newer
    # list, and a roster that names it retired); it never publishes.
    clock.advance(3600)
    l1 = _start(w, LEAD_URL)
    assert l1.endpoints.epoch == n + 1 and l1.lead.serving
    assert stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry,
                               Wsgi(**{STANDBY_URL: l2}), (LEAD_URL,), l1.store) == l2_id
    assert l1.lead.role == "retired" and l1.endpoints.epoch == n + 2
    assert fleet_json(w["paths"][LEAD_URL])["lead_list"] == \
        fleet_json(w["paths"][STANDBY_URL])["lead_list"]
    for p in probes:
        p.settle(w["leads"])
    assert l2.endpoints.epoch == n + 2 and l1.endpoints.epoch == n + 2


def _beat_as(service, probe, epoch, lead_id):
    body = heartbeat_body(probe.node_id, probe.instance, epoch=epoch)
    body["lead_id"] = lead_id
    return call(service, "POST", "/fleet/heartbeat", body, cert_pem=probe.cert)


def test_a_split_after_an_unplanned_takeover_moves_the_epoch_once(world):
    """A split: L1 alive but unreachable from L2 when L2 takes the role
    (both at N+1, each its own). L1, for which L2 is a standby, does not
    move on a probe holding L2's N+1: it counts it. L2, which took the role
    from L1 without it, moves once to N+2. A probe then carries N+2 to L1,
    which stops serving (superseded): it never answers with a move of its
    own. (Two leads that each list the other retired:
    test_two_leads_that_each_list_the_other_retired_move_the_epoch_once.)"""
    w = world
    _copy(w)
    apaths = w["paths"][LEAD_URL]
    n = fleet_json(apaths)["lead_list"]["epoch"]
    admin.lead_name(apaths, None, "Production", apply=True)
    l1 = _start(w, LEAD_URL)
    for p in w["probes"].values():
        p.settle(w["leads"])
    w["leads"].pop(LEAD_URL)  # unreachable from L2, still running
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    assert l1.endpoints.epoch == l2.endpoints.epoch == n + 1 and l1.lead.serving
    a, b = w["probes"][NODE], w["probes"][N_RENEWED]
    # b holds L2's N+1 and reaches only L1: L1 changes nothing, counts it.
    for _ in range(5):
        status, out = _beat_as(l1, b, n + 1, l2.lead.lead_id)
        assert status == 200, out
    assert l1.endpoints.epoch == n + 1 and l1.lead.serving
    assert fleet_json(apaths)["lead_list"]["epoch"] == n + 1
    facts = lead.lead_facts(apaths, l1.ca, l1.registry, l1.store, l1.lead)
    assert facts["nodes_other_list"] == 1
    # a holds L1's N+1 and reaches only L2: L2 moves once.
    a.settle({STANDBY_URL: l2})
    assert l2.endpoints.epoch == n + 2 and a.epoch == n + 2
    for _ in range(5):
        _beat_as(l2, b, n + 1, l1.lead.lead_id)
    assert l2.endpoints.epoch == n + 2
    # a carries N+2 to L1: L1 is superseded, publishes nothing, moves nothing.
    status, _out = _beat_as(l1, a, n + 2, l2.lead.lead_id)
    assert status == 421 and l1.lead.superseded and not l1.lead.serving
    assert l1.endpoints.epoch == n + 1
    # Every later report at any epoch: L1 answers 421 before reading it.
    for epoch, lid in ((n + 1, l2.lead.lead_id), (n + 2, l2.lead.lead_id),
                       (n + 1, l1.lead.lead_id)):
        assert _beat_as(l1, b, epoch, lid)[0] == 421
    assert l1.endpoints.epoch == n + 1 and l2.endpoints.epoch == n + 2


def test_a_lead_that_does_not_serve_never_moves_on_a_same_epoch_list(world):
    """Retired (stepped down), a standby, or removed: the heartbeat is
    answered 421 before it is read, and roster.catch_up itself refuses on a
    lead that does not serve."""
    w, clock = world, world["clock"]
    n, l1_id, l2 = _renamed_then_lost(w)
    clock.advance(3600)
    l1 = _start(w, LEAD_URL)
    stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry,
                        Wsgi(**{STANDBY_URL: l2}), (LEAD_URL,), l1.store)
    assert l1.lead.role == "retired"
    held = l1.endpoints.epoch
    probe = w["probes"][NODE]
    for lid in (l2.lead.lead_id, l1_id, "0" * 8 + "-0000-4000-8000-" + "0" * 12):
        assert _beat_as(l1, probe, held, lid)[0] == 421
    assert l1.endpoints.epoch == held
    assert roster.catch_up(w["paths"][LEAD_URL], l1.lead, l1.registry, held, (LEAD_URL,),
                           NODE, clock(), retired=l2.lead.lead_id) == "done"
    assert l1.endpoints.epoch == held
    assert fleet_json(w["paths"][LEAD_URL])["lead_list"]["epoch"] == held


def test_a_same_epoch_list_from_a_lead_not_retired_here_changes_nothing(world):
    """An unknown lead id, or this roster's own standby: logged and counted,
    never a move. A list without lead_id (an agent of v2.58.0 or older) is
    not counted at all."""
    w = world
    l1 = w["leads"][LEAD_URL]
    _copy(w)
    own = l1.endpoints.epoch
    probe = w["probes"][NODE]
    for lid in ("9" * 8 + "-9999-4999-8999-" + "9" * 12, w["standby_id"]):
        assert _beat_as(l1, probe, own, lid)[0] == 200
        assert l1.endpoints.epoch == own
        facts = lead.lead_facts(w["paths"][LEAD_URL], l1.ca, l1.registry, l1.store, l1.lead)
        assert facts["nodes_other_list"] == 1
    assert _beat_as(l1, probe, own, None)[0] == 200
    facts = lead.lead_facts(w["paths"][LEAD_URL], l1.ca, l1.registry, l1.store, l1.lead)
    assert facts["nodes_other_list"] == 0 and l1.endpoints.epoch == own


def test_a_same_epoch_move_keeps_the_catch_up_limits(world, monkeypatch):
    """At most one move per CATCH_UP_EVERY (a second divergence within it
    waits, counted meanwhile), and none into EPOCH_LIMIT (NO_NEW_EPOCH:
    refused, counted, recorded for the doctor, nothing written)."""
    w, clock = world, world["clock"]
    n, l1_id, l2 = _renamed_then_lost(w)
    probe = w["probes"][NODE]
    assert _beat_as(l2, probe, n + 1, l1_id)[0] == 200
    assert l2.endpoints.epoch == n + 2
    assert fleet_json(w["paths"][STANDBY_URL])["unplanned"]["moves_above"] == 1
    # Another divergence within 10 minutes (a probe claiming L1's N+2): later.
    clock.advance(60)
    assert _beat_as(l2, probe, n + 2, l1_id)[0] == 200
    assert l2.endpoints.epoch == n + 2
    assert fleet_json(w["paths"][STANDBY_URL])["unplanned"]["moves_above"] == 1  # not spent
    facts = lead.lead_facts(w["paths"][STANDBY_URL], l2.ca, l2.registry, l2.store, l2.lead)
    assert facts["nodes_other_list"] == 1
    clock.advance(roster.CATCH_UP_EVERY)
    _beat_as(l2, probe, n + 2, l1_id)
    assert l2.endpoints.epoch == n + 3
    # At the limit: refused and recorded; the file keeps its epoch.
    monkeypatch.setattr(roster, "EPOCH_LIMIT", n + 3)
    clock.advance(roster.CATCH_UP_EVERY)
    assert _beat_as(l2, probe, n + 3, l1_id)[0] == 200
    assert l2.endpoints.epoch == n + 3 and l2.lead.catch_up_refused == 1
    assert l2.lead.last_refused["epoch"] == n + 3
    assert fleet_json(w["paths"][STANDBY_URL])["lead_list"]["epoch"] == n + 3
    assert fleet_json(w["paths"][STANDBY_URL])["unplanned"]["moves_above"] == 2  # not spent
    assert l2.lead.replaced_publishing is None


THIRD_URL = "https://third.example:8443"


def test_a_standby_holding_the_old_leads_list_takes_the_new_leads_at_the_same_epoch(
        world, tmp_path):
    """Two standbys: S3 copies L1's renamed N+1, L1 dies, S2 (copy at N)
    takes the role at its own N+1. At S3's next copy, roster.adopt takes
    S2's roster and list though the epoch is the same: the roles differ (L1
    retired, S2 active), as they always do after a takeover."""
    w = world
    apaths = w["paths"][LEAD_URL]
    l1 = w["leads"][LEAD_URL]
    s3paths, s3res, *_ = run_join(tmp_path / "third", apaths, l1, token(apaths, "Third"),
                                  name="Third", urls=(THIRD_URL,))
    w["paths"][THIRD_URL], w["fakes"][THIRD_URL] = s3paths, FakeInflux()
    l1 = _start(w, LEAD_URL)
    _copy(w)  # S2 at N
    n = fleet_json(apaths)["lead_list"]["epoch"]
    admin.lead_name(apaths, None, "Production", apply=True)
    l1 = _start(w, LEAD_URL)

    def copy_s3(leads):
        s3 = _start(w, THIRD_URL, (THIRD_URL,))
        copy = standby.CopyState()
        standby.copy_once(s3paths, s3.lead, s3.fleet.fleet_id, s3.ca, Wsgi(**leads), copy,
                          (THIRD_URL,))
        assert copy.state == "ok", copy.last_error
        return s3

    s3 = copy_s3({LEAD_URL: l1})
    held = fleet_json(s3paths)
    assert held["lead_list"]["epoch"] == n + 1 and held["lead_list"]["lead_id"] == l1.lead.lead_id
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    assert l2.endpoints.epoch == n + 1
    s3 = copy_s3({STANDBY_URL: l2})
    f3 = fleet_json(s3paths)
    assert f3["lead_list"] == fleet_json(w["paths"][STANDBY_URL])["lead_list"]
    roles = {e["lead_id"]: e["role"] for e in f3["leads"]}
    assert roles[l1.lead.lead_id] == "retired" and roles[l2.lead.lead_id] == "active"
    assert roles[s3res["lead_id"]] == "standby" and s3.lead.role == "standby"


def _mutual_retired(w):
    """Through the commands: a planned move L1 -> L2 (L2's roster: L1
    retired); L2 renames itself (its list at N+1, which the probes take)
    and is lost; L1 takes the role back with --old-lead-gone from its
    records as it handed over (its own N+1: L2 retired, ``unplanned`` from
    L2); L2 comes back, still believing it leads. Each lists the other
    retired. Returns (n, l1, l2)."""
    l1 = w["leads"][LEAD_URL]
    promote.promote(standby_cfg(), w["paths"][STANDBY_URL], Wsgi(**{LEAD_URL: l1}),
                    lambda s: None)
    l2 = _start(w, STANDBY_URL)
    l1 = _start(w, LEAD_URL)
    n = l2.endpoints.epoch
    admin.lead_name(w["paths"][STANDBY_URL], None, "Lab", apply=True)
    l2 = _start(w, STANDBY_URL)
    for p in w["probes"].values():
        p.settle(w["leads"])
    assert w["probes"][NODE].epoch == n + 1 and w["probes"][NODE].served_by == STANDBY_URL
    _die(w, STANDBY_URL)
    w["clock"].advance(600)
    name = _gone_promote(w, LEAD_URL, None)["fleet_name"]
    assert _gone_promote(w, LEAD_URL, name)["epoch"] == n + 1
    l1 = _start(w, LEAD_URL)
    l2 = _start(w, STANDBY_URL)
    roles1 = {e["lead_id"]: e["role"] for e in l1.lead.roster}
    roles2 = {e["lead_id"]: e["role"] for e in l2.lead.roster}
    assert roles1[l2.lead.lead_id] == "retired" and roles2[l1.lead.lead_id] == "retired"
    assert l1.lead.unplanned["from_lead_id"] == l2.lead.lead_id and not l2.lead.unplanned
    return n, l1, l2


def test_two_leads_that_each_list_the_other_retired_move_the_epoch_once(world):
    """The review of #506: in the state above, a probe reaching each lead
    in turn made each publish one above the other's list, without end
    (with any retired lead counting, in _ahead and _beside alike). Only
    the lead with the ``unplanned`` record of the other (L1) moves here:
    once, then the epochs stay. L2 counts the probes (the doctor warns).
    When both hold such a record, the budget bounds it:
    test_takeovers_both_ways_stop_moving_after_the_budget_even_across_restarts."""
    w, clock = world, world["clock"]
    n, l1, l2 = _mutual_retired(w)
    # A probe both leads accept (L2's certificate, which L1 adopts), never
    # renewed, reaching each in turn as the reviewer's trace did: it takes
    # any higher list an answer carries, as an agent does.
    probe = w["probes"][N_LATE]
    held = (probe.epoch, probe.list["lead_id"])
    assert held == (n + 1, l2.lead.lead_id)
    seen = []
    for _ in range(8):
        for svc in (l1, l2):
            clock.advance(roster.CATCH_UP_EVERY + 1)
            status, out = _beat_as(svc, probe, *held)
            assert status == 200, out
            for d in out.get("directives", []):
                if d["type"] == "lead_endpoints" and d["lead_endpoints"]["epoch"] > held[0]:
                    held = (d["lead_endpoints"]["epoch"], d["lead_endpoints"]["lead_id"])
            seen.append((l1.endpoints.epoch, l2.endpoints.epoch))
    assert seen[0] == (n + 2, n + 1) and set(seen) == {(n + 2, n + 1)}
    assert held == (n + 2, l1.lead.lead_id)
    assert l1.lead.serving and l2.lead.serving
    facts = lead.lead_facts(w["paths"][STANDBY_URL], l2.ca, l2.registry, l2.store, l2.lead)
    assert facts["nodes_ahead"] == 1
    # A probe one ahead: at L2, L1's list starts nothing (counted). At L1,
    # L2's list (L1 took the role from L2) makes L1 publish above it once,
    # which L2 then never answers with a move of its own.
    assert _beat_as(l2, probe, n + 3, l1.lead.lead_id)[0] == 200
    assert l2.endpoints.epoch == n + 1
    clock.advance(roster.CATCH_UP_EVERY + 1)
    assert _beat_as(l1, probe, n + 3, l2.lead.lead_id)[0] == 200
    assert l1.endpoints.epoch == n + 4
    for _ in range(4):
        clock.advance(roster.CATCH_UP_EVERY + 1)
        assert _beat_as(l2, probe, n + 4, l1.lead.lead_id)[0] == 200
        assert _beat_as(l1, probe, n + 4, l1.lead.lead_id)[0] == 200
    assert l1.endpoints.epoch == n + 4 and l2.endpoints.epoch == n + 1
    # The agent's own loop: the probes that settle on L1 stay there.
    for p in w["probes"].values():
        p.settle({LEAD_URL: l1})
    assert l1.endpoints.epoch == n + 4 and l2.endpoints.epoch == n + 1


def test_each_cause_has_its_own_limit_and_says_which_it_is(world, monkeypatch):
    """A move above the replaced lead's list never holds back the catch-up
    of a lead restored from a backup (its own list ahead), nor the other
    way; a refusal records whose list it was."""
    w, clock = world, world["clock"]
    n, l1_id, l2 = _renamed_then_lost(w)
    probe = w["probes"][NODE]
    assert _beat_as(l2, probe, n + 1, l1_id)[0] == 200
    assert l2.endpoints.epoch == n + 2
    clock.advance(60)  # well within CATCH_UP_EVERY
    assert _beat_as(l2, probe, n + 5, l2.lead.lead_id)[0] == 200  # its own list, ahead
    assert l2.endpoints.epoch == n + 6
    clock.advance(roster.CATCH_UP_EVERY + 1)
    monkeypatch.setattr(roster, "EPOCH_LIMIT", n + 6)
    assert _beat_as(l2, probe, n + 6, l1_id)[0] == 200
    assert l2.endpoints.epoch == n + 6
    assert l2.lead.last_refused == {"at": l2.lead.last_refused["at"], "node_id": NODE,
                                    "epoch": n + 6, "own": n + 6, "lead_id": l1_id}


def _both_ways(w):
    """L2 takes the role from L1 without it; L1 returns and steps down; L2
    is lost and L1 takes it back without it; L2 returns. Both serve, each
    lists the other retired and holds ``unplanned`` naming the other."""
    clock = w["clock"]
    _copy(w)
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    l1 = _start(w, LEAD_URL)
    assert stepdown.check_once(w["paths"][LEAD_URL], l1.lead, l1.ca, l1.registry,
                               Wsgi(**{STANDBY_URL: l2}), (LEAD_URL,), l1.store) == \
        l2.lead.lead_id
    _die(w, STANDBY_URL)
    clock.advance(600)
    out = promote.promote_unplanned(standby_cfg((LEAD_URL,)), w["paths"][LEAD_URL], Wsgi(),
                                    lambda s: None, name, now=clock, accept_risk=True)
    assert out["promoted"] and out["unplanned"]
    l1 = _start(w, LEAD_URL)
    l2 = _start(w, STANDBY_URL)
    assert l1.lead.serving and l2.lead.serving
    assert l1.lead.unplanned["from_lead_id"] == l2.lead.lead_id
    assert l2.lead.unplanned["from_lead_id"] == l1.lead.lead_id
    return l1, l2


def _beat_and_take(service, probe, held):
    """One heartbeat as the agent sends it (no renewal): it takes any
    higher list the answer carries. Returns what it holds after."""
    status, body = _beat_as(service, probe, *held)
    assert status == 200, body
    for d in body.get("directives", []):
        if d["type"] == "lead_endpoints" and d["lead_endpoints"]["epoch"] > held[0]:
            held = (d["lead_endpoints"]["epoch"], d["lead_endpoints"]["lead_id"])
            probe.list = d["lead_endpoints"]
    return held


def test_takeovers_both_ways_stop_moving_after_the_budget_even_across_restarts(world):
    """The second review of #506: L2 takes the role from L1 without it; L1
    returns and steps down; L2 is lost and L1 takes it back without it;
    L2 returns. Each serves, lists the other retired and holds an
    ``unplanned`` record naming the other. A probe both accept, reaching
    each in turn past the rate limit, with both leads restarted midway:
    each moves at most MOVES_ABOVE_MAX times, then both stay, and each
    says two leads serve."""
    w, clock = world, world["clock"]
    l1, l2 = _both_ways(w)
    ids = (l1.lead.lead_id, l2.lead.lead_id)
    probe = w["probes"][N_LATE]
    held = (probe.epoch, probe.list["lead_id"])
    seen = []
    for i in range(12):
        if i == 6:  # both restart: the budget is on disk
            l1, l2 = _start(w, LEAD_URL), _start(w, STANDBY_URL)
        for svc in (l1, l2):
            clock.advance(roster.CATCH_UP_EVERY + 1)
            held = _beat_and_take(svc, probe, held)
            seen.append((l1.endpoints.epoch, l2.endpoints.epoch))
    moves = [fleet_json(w["paths"][u])["unplanned"].get("moves_above", 0)
             for u in (LEAD_URL, STANDBY_URL)]
    assert all(m <= roster.MOVES_ABOVE_MAX for m in moves) and max(moves) == \
        roster.MOVES_ABOVE_MAX
    assert len(set(seen[-8:])) == 1  # stable
    assert l1.lead.serving and l2.lead.serving
    told = [lead.lead_facts(w["paths"][u], s.ca, s.registry, s.store, s.lead)
            ["replaced_publishing"] for u, s in ((LEAD_URL, l1), (STANDBY_URL, l2))]
    assert any(t and t["lead_id"] in ids for t in told)


def test_probes_on_two_different_lists_of_the_lost_lead_both_heal(world):
    """The legitimate case the budget leaves room for: L1 changed its list
    three times after L2's copy; one probe took its N+1, another its N+3.
    L2 takes the role at N+1: it moves above the first (N+2), then, after
    the rate limit, above the second (N+4). Both probes end on L2's list,
    two moves of the budget spent."""
    w, clock = world, world["clock"]
    _copy(w)
    apaths = w["paths"][LEAD_URL]
    n = fleet_json(apaths)["lead_list"]["epoch"]
    a, b = w["probes"][NODE], w["probes"][N_RENEWED]
    for i, label in enumerate(("Production", "Prod", "Main")):
        admin.lead_name(apaths, None, label, apply=True)
        _start(w, LEAD_URL)
        if i == 0:
            a.settle(w["leads"])
    b.settle(w["leads"])
    assert a.epoch == n + 1 and b.epoch == n + 3
    _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    a.settle(w["leads"])
    assert l2.endpoints.epoch == n + 2 and a.list["lead_id"] == l2.lead.lead_id
    b.settle(w["leads"])  # within the limit: later
    assert l2.endpoints.epoch == n + 2
    clock.advance(roster.CATCH_UP_EVERY + 1)
    b.settle(w["leads"])
    a.settle(w["leads"])
    assert l2.endpoints.epoch == n + 4
    for p in (a, b):
        assert p.epoch == n + 4 and p.list["lead_id"] == l2.lead.lead_id
    assert fleet_json(w["paths"][STANDBY_URL])["unplanned"]["moves_above"] == 2
    assert l2.lead.replaced_publishing is None


def test_keeping_the_lower_lead_and_removing_the_other_brings_every_probe_over(world):
    """Two leads serve and each spent its budget; keep the one with the
    LOWER epoch (docs/fleet.md, "Two leads serve"): the other's Pi stops
    (disable fleet-lead), then fleet lead remove on the kept one. Its new
    list goes above the highest list of the removed lead a probe reported
    here, so every probe holding the removed lead's list takes it."""
    w, clock = world, world["clock"]
    l1, l2 = _both_ways(w)
    probe = w["probes"][N_LATE]
    held = (probe.epoch, probe.list["lead_id"])
    for _ in range(8):
        for svc in (l1, l2):
            clock.advance(roster.CATCH_UP_EVERY + 1)
            held = _beat_and_take(svc, probe, held)
    keep_url, gone_url = ((LEAD_URL, STANDBY_URL) if l1.endpoints.epoch < l2.endpoints.epoch
                          else (STANDBY_URL, LEAD_URL))
    keep, gone = w["leads"][keep_url], w["leads"][gone_url]
    assert keep.endpoints.epoch < gone.endpoints.epoch
    top = gone.endpoints  # the removed lead's highest list
    # Every other probe holds the removed lead's highest list (as agents
    # that last heard from it would), certificates unchanged.
    others = [w["probes"][n] for n in (NODE, N_RENEWED, N_REVOKED_AFTER)]
    for p in others:
        p.list = protocol.encode(top)
    _beat_and_take(gone, probe, held)  # the probe also reported it to the kept lead earlier
    _die(w, gone_url)  # sudo smoking-pi disable fleet-lead, on the other Pi
    _die(w, keep_url)  # the command stops the kept lead's service around the write
    kpaths = w["paths"][keep_url]
    about = admin.lead_remove(kpaths, gone.lead.lead_id[:8], None)
    assert about["above"] is not None and about["above"] >= keep.endpoints.epoch
    admin.lead_remove(kpaths, gone.lead.lead_id[:8], gone.lead.lead_id)
    kept = _start(w, keep_url)
    assert kept.endpoints.epoch > top.epoch - 1
    for p in [probe, *others]:
        p.settle({keep_url: kept})
        assert p.served_by == keep_url, p.refused
        assert p.list["lead_id"] == kept.lead.lead_id and p.epoch == kept.endpoints.epoch
    facts = lead.lead_facts(kpaths, kept.ca, kept.registry, kept.store, kept.lead)
    assert facts["nodes_ahead"] == 0 and facts["nodes_other_list"] == 0


def test_a_claim_far_above_from_the_replaced_lead_spends_nothing(world):
    """One probe claiming the replaced lead's list 60 above: refused as not
    a lead that is gone (RETIRED_AHEAD_MAX), recorded with whose list, no
    move, no budget spent, and not taken for two leads; repeated every
    rate-limit period, the same."""
    w, clock = world, world["clock"]
    n, l1_id, l2 = _renamed_then_lost(w)
    probe = w["probes"][NODE]
    own = l2.endpoints.epoch
    for _ in range(4):
        clock.advance(roster.CATCH_UP_EVERY + 1)
        assert _beat_as(l2, probe, l2.endpoints.epoch + 60, l1_id)[0] == 200
    assert l2.endpoints.epoch == own
    assert fleet_json(w["paths"][STANDBY_URL])["unplanned"].get("moves_above", 0) == 0
    assert l2.lead.replaced_publishing is None and l2.lead.catch_up_refused == 4
    assert l2.lead.last_refused["lead_id"] == l1_id
    # Within the bound it still moves.
    assert _beat_as(l2, probe, own + roster.RETIRED_AHEAD_MAX, l1_id)[0] == 200
    assert l2.endpoints.epoch == own + roster.RETIRED_AHEAD_MAX + 1


def test_the_budget_counts_only_whole_numbers(world):
    from fleet.roster import _moves
    assert [_moves({"moves_above": v}) for v in (True, 2.0, "3", -1, 2)] == [0, 0, 0, 0, 2]


def test_catch_up_also_lifts_probes_on_another_leads_list_at_this_epoch(world):
    w = world
    l1 = w["leads"][LEAD_URL]
    _copy(w)
    own = l1.endpoints.epoch
    probe = w["probes"][NODE]
    assert _beat_as(l1, probe, own, w["standby_id"])[0] == 200
    about = admin.catch_up(w["paths"][LEAD_URL], cfg())
    assert about["target"] == own + 1 and about["nodes"][0]["node_id"] == NODE
