"""Two active leads that each list the other retired resolve by themselves
(docs/fleet.md, "Two leads serve"), driven through the real commands and
the real service: the lead whose term began at the lower lead list epoch
(``active_since_epoch``; at equal epochs the lower lead id) steps down,
and the other keeps serving. Never both, in any order of their asks; never
with a lead that does not send the field (an older release, or a term begun
before it): then nothing changes from before. What the lead that stepped
down had that the other does not is compared and shown, never applied."""

import dataclasses
import json
import uuid
from types import SimpleNamespace

import pytest
from leadkit import call, enroll, heartbeat_body
from test_recovery import (LEAD_URL, N_LATE, NODE, N_RENEWED, STANDBY_URL, _beat_and_take,
                           _both_ways, _instance, _mutual_retired, _start, fleet_json, world)
from test_standby import Wsgi, standby_cfg

from fleet import admin, differences, lead, protocol, roster, stepdown

assert world  # the fixture, imported for pytest

N_NEW = "7a8b9c0d-1e2f-4a3b-8c4d-5e6f7a8b9c0d"


class Rewrite(Wsgi):
    """Wsgi with hooks: ``answer(url, data) -> data`` on lead-state answers
    (to play an older lead, or freeze one), ``notice(body) -> body`` on
    ``stepped_down`` requests (to play a broken or hostile old lead)."""

    def __init__(self, answer=None, notice=None, **leads):
        super().__init__(**leads)
        self.answer, self.notice = answer, notice

    def request(self, method, url, body, tls):
        if body and self.notice and json.loads(body).get("stepped_down"):
            body = json.dumps(self.notice(json.loads(body))).encode()
        status, out = super().request(method, url, body, tls)
        if self.answer and url.endswith(protocol.LEAD_STATE_PATH) and status == 200 \
                and not json.loads(body).get("stepped_down"):
            out = json.dumps(self.answer(url, json.loads(out))).encode()
        return status, out


def _old_release(_url, data):
    """What a v2.60.0 lead answers: no active_since_epoch."""
    data.pop("active_since_epoch", None)
    return data


def _check(w, url, other_url, other, transport=None):
    svc = w["leads"][url]
    return stepdown.check_once(w["paths"][url], svc.lead, svc.ca, svc.registry,
                               transport or Wsgi(**{other_url: other}), (url,), svc.store)


def _facts(w, url):
    s = w["leads"][url]
    return lead.lead_facts(w["paths"][url], s.ca, s.registry, s.store, s.lead)


# -- the planned move, its lead lost, the role taken back, the lead back -----------


@pytest.mark.parametrize("first", ["winner", "loser"])
def test_planned_move_lost_taken_back_and_back_one_steps_down(world, first):
    """X -> Y planned (Y's term begins at N), Y renamed (N+1) and lost, X
    takes the role back without it (its term begins at N+1), Y returns:
    each lists the other retired. Whichever asks first, Y steps down by
    itself, X keeps serving and publishes above Y's last list, and every
    probe ends on X."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    assert (l1.lead.active_since, l2.lead.active_since) == (n + 1, n)
    # While both serve, a probe reaches L2 and writes there.
    late = w["probes"][N_LATE]
    late.settle({STANDBY_URL: l2}, beats=1)
    assert late.served_by == STANDBY_URL and late.write(w["leads"]) == 204
    written_on_l2 = int(w["clock"]())
    w["clock"].advance(60)
    if first == "winner":
        assert _check(w, LEAD_URL, STANDBY_URL, l2) is None
        assert l1.lead.serving and l2.lead.serving  # the winner keeps; it waits
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    assert l1.lead.serving and not l2.lead.serving and l2.lead.role == "retired"
    rec = fleet_json(w["paths"][STANDBY_URL])["stepped_down"]
    assert rec["lead_id"] == l1.lead.lead_id
    assert rec["rule"] == {"own": n, "theirs": n + 1}
    assert rec["from_epoch"] == n + 1 and rec["digest"] == "sent"
    assert "active_since" not in fleet_json(w["paths"][STANDBY_URL])
    # The winner heard it: no longer awaited, and above L2's last list.
    assert l1.lead.unplanned["unconfirmed"] == []
    assert l1.endpoints.epoch == n + 2
    for p in w["probes"].values():
        p.settle(w["leads"])
    for node in (NODE, N_RENEWED, N_LATE):
        assert w["probes"][node].served_by == LEAD_URL
        assert w["probes"][node].epoch == n + 2
    # L1 asks that probe for its history over the time it wrote to L2
    # (the seed, as when an old lead comes back); L2 keeps what it took.
    seed = late.seeds[-1]
    assert protocol.parse_time(seed["since"]).timestamp() <= written_on_l2
    assert protocol.parse_time(seed["until"]).timestamp() >= written_on_l2
    # Nothing deleted on L2: its bucket for that probe and what it wrote stay.
    l2_store = w["fakes"][STANDBY_URL]
    bucket = next(k for k, b in l2_store.buckets.items() if b["name"] == f"node-{N_LATE}")
    assert [x for x in l2_store.writes if x["query"].get("bucket") == bucket]
    # (its write tokens go, as for any lead that steps down; no bucket does)
    assert not [c for c in l2_store.calls if c[0] == "DELETE" and "/buckets" in c[1]]
    facts = _facts(w, LEAD_URL)
    assert facts["nodes_other_list"] == 0 and facts["nodes_ahead"] == 0
    assert not facts["replaced_publishing"]
    # A second ask of the winner changes nothing (it waits on no one).
    assert _check(w, LEAD_URL, STANDBY_URL, l2) is None and l1.lead.serving


def test_takeovers_both_ways_the_later_one_keeps_the_role(world):
    """L2 takes the role from L1 without it (term T1); L1 returns and steps
    down; L2 is lost and L1 takes it back without it (T2 > T1); L2
    returns. L2's term began lower: it steps down, from either side."""
    w = world
    l1, l2 = _both_ways(w)
    assert l1.lead.active_since > l2.lead.active_since
    assert _check(w, LEAD_URL, STANDBY_URL, l2) is None
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    assert l1.lead.serving and not l2.lead.serving
    assert fleet_json(w["paths"][STANDBY_URL])["stepped_down"]["rule"] == {
        "own": l2.lead.stepped_down["rule"]["own"], "theirs": l1.lead.active_since}


# -- never both -------------------------------------------------------------------


def _answers(w, l1, l2):
    """Each lead's answer to the other, both taken before either decides."""
    frozen = {}
    for url, svc, other_url, other in ((LEAD_URL, l1, STANDBY_URL, l2),
                                       (STANDBY_URL, l2, LEAD_URL, l1)):
        grab = Rewrite(answer=lambda u, d, url=url: frozen.setdefault(url, d),
                       **{other_url: other})
        assert stepdown._ask(grab, other_url, _tls(w, url, svc),
                             stepdown._request(svc.lead)) is not None
    assert set(frozen) == {LEAD_URL, STANDBY_URL}
    return frozen


def _tls(w, url, svc):
    from fleet import pki
    from fleet.transport import Tls
    paths = w["paths"][url]
    pki.ensure_lead_client(paths, svc.ca, svc.lead.lead_id)
    return Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
               pins=tuple(e["intermediate_sha256"] for e in svc.lead.roster))


@pytest.mark.parametrize("order", [(LEAD_URL, STANDBY_URL), (STANDBY_URL, LEAD_URL)])
def test_both_answers_taken_before_either_decides_still_one_steps_down(world, order):
    """The worst interleaving: each lead has the other's answer, given while
    both still served, before either acts on it. Exactly one steps down,
    in either order of acting."""
    w = world
    _n, l1, l2 = _mutual_retired(w)
    frozen = _answers(w, l1, l2)
    by = {LEAD_URL: (l1, STANDBY_URL, l2), STANDBY_URL: (l2, LEAD_URL, l1)}
    for url in order:
        svc, other_url, other = by[url]
        t = Rewrite(answer=lambda u, d, url=url: frozen[url], **{other_url: other})
        _check(w, url, other_url, other, t)
    assert [l1.lead.serving, l2.lead.serving] == [True, False]


def test_the_verdict_names_exactly_one_loser_for_any_two_terms(world):
    """verdict() over many pairs of term epochs, both lead id orders and
    equal epochs: of the two leads, exactly one is told ``rule`` (step
    down) and the other ``keep``; roster.step_down refuses the one told
    ``keep`` even if it tried."""
    w = world
    _n, l1, l2 = _mutual_retired(w)
    frozen = _answers(w, l1, l2)
    a1 = protocol.decode(protocol.LeadStateResponse, frozen[LEAD_URL])   # L2's answer
    a2 = protocol.decode(protocol.LeadStateResponse, frozen[STANDBY_URL])  # L1's answer
    e2 = next(e for e in l1.lead.roster if e["lead_id"] == l2.lead.lead_id)
    e1 = next(e for e in l2.lead.roster if e["lead_id"] == l1.lead.lead_id)
    for s1 in (1, 2, 5, 9):
        for s2 in (1, 2, 5, 9):
            l1.lead.active_since, l2.lead.active_since = s1, s2
            v1 = stepdown.verdict(l1.lead, e2, dataclasses.replace(a1, active_since_epoch=s2))
            v2 = stepdown.verdict(l2.lead, e1, dataclasses.replace(a2, active_since_epoch=s1))
            assert sorted([v1, v2]) == ["keep", "rule"], (s1, s2, v1, v2)
            if s1 != s2:
                assert (v1 == "rule") == (s1 < s2)
            else:
                assert (v1 == "rule") == (l1.lead.lead_id < l2.lead.lead_id)
    # The one told keep: step_down refuses it all the same.
    l1.lead.active_since, l2.lead.active_since = 9, 1
    assert not roster.step_down(w["paths"][LEAD_URL], l1.lead,
                                [protocol.encode(x) for x in a1.leads],
                                protocol.encode(a1.lead_endpoints), l2.lead.lead_id,
                                protocol.now_rfc3339(), rule={"theirs": 1})
    assert l1.lead.serving


# -- mixed versions, old records ----------------------------------------------------


@pytest.mark.parametrize("old", [LEAD_URL, STANDBY_URL])
def test_a_lead_of_an_older_release_changes_nothing(world, old):
    """Either lead as v2.60.0: it answers without active_since_epoch and
    never applies the rule itself. Neither steps down, whichever asks, as
    before this change."""
    w = world
    _n, l1, l2 = _mutual_retired(w)
    peer = {LEAD_URL: l1, STANDBY_URL: l2}
    peer[old].lead.active_since = None  # an older release has no such rule
    for url, other_url in ((LEAD_URL, STANDBY_URL), (STANDBY_URL, LEAD_URL)):
        t = Rewrite(answer=_old_release if other_url == old else None,
                    **{other_url: peer[other_url]})
        assert _check(w, url, other_url, peer[other_url], t) is None
    assert l1.lead.serving and l2.lead.serving
    assert not fleet_json(w["paths"][LEAD_URL]).get("stepped_down")
    assert not fleet_json(w["paths"][STANDBY_URL]).get("stepped_down")


def test_a_term_begun_before_this_release_changes_nothing(world):
    """A takeover recorded by an older release (no ``active_since`` in
    fleet.json) loads and behaves as before: the lead sends no
    active_since_epoch, so neither steps down. One left from an earlier
    term (its promoted_at is not fleet.json's) counts for nothing too."""
    w = world
    _n, l1, l2 = _mutual_retired(w)
    f = fleet_json(w["paths"][LEAD_URL])
    f.pop("active_since")
    w["paths"][LEAD_URL].fleet.write_text(json.dumps(f))
    l1 = _start(w, LEAD_URL)
    assert l1.lead.active_since is None and l1.lead.serving
    assert _check(w, STANDBY_URL, LEAD_URL, l1) is None
    assert _check(w, LEAD_URL, STANDBY_URL, l2) is None
    assert l1.lead.serving and l2.lead.serving
    f["active_since"] = {"epoch": 99, "promoted_at": "2020-01-01T00:00:00Z"}
    w["paths"][LEAD_URL].fleet.write_text(json.dumps(f))
    assert _start(w, LEAD_URL).lead.active_since is None


def test_a_first_setup_and_a_planned_move_record_when_the_term_began(tmp_path, world):
    """The founder's first start writes its term (no promoted_at); the
    planned move writes the new lead's, bound to its promoted_at."""
    w = world
    f1 = fleet_json(w["paths"][LEAD_URL])
    assert f1["active_since"] == {"epoch": 1, "promoted_at": None}
    assert w["leads"][LEAD_URL].lead.active_since == 1
    _n, l1, l2 = _mutual_retired(w)
    f2 = fleet_json(w["paths"][STANDBY_URL])
    assert f2["active_since"]["promoted_at"] == f2["promoted_at"]


# -- restarts, probes during it -----------------------------------------------------


def test_restarts_of_either_lead_midway_resolve_the_same(world):
    """The winner restarts after it asked; the loser restarts before it
    asks: the terms are on disk, the loser steps down. After, a restart of
    each: the loser does not serve again, the winner holds what it
    learned (no longer awaiting, above the loser's last list)."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    assert _check(w, LEAD_URL, STANDBY_URL, l2) is None
    l1 = _start(w, LEAD_URL)
    l2 = _start(w, STANDBY_URL)
    assert (l1.lead.active_since, l2.lead.active_since) == (n + 1, n)
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    l1, l2 = _start(w, LEAD_URL), _start(w, STANDBY_URL)
    assert l1.lead.serving and not l2.lead.serving and l2.lead.role == "retired"
    assert l1.lead.unplanned["unconfirmed"] == [] and l1.endpoints.epoch == n + 2
    assert _check(w, LEAD_URL, STANDBY_URL, l2) is None and l1.lead.serving


def test_a_probe_reporting_to_each_side_meanwhile(world):
    """A probe both leads accept reaches each in turn while both serve:
    only L1 (the lead with the unplanned record of L2) moves, at most
    MOVES_ABOVE_MAX times; L2 never moves. Then L2 asks and steps down;
    the probe ends on L1's list and L2 refuses it from then on."""
    w, clock = world, world["clock"]
    n, l1, l2 = _mutual_retired(w)
    probe = w["probes"][N_LATE]
    held = (probe.epoch, probe.list["lead_id"])
    for _ in range(6):
        for svc in (l1, l2):
            clock.advance(roster.CATCH_UP_EVERY + 1)
            held = _beat_and_take(svc, probe, held)
    assert l2.endpoints.epoch == n + 1
    assert fleet_json(w["paths"][LEAD_URL])["unplanned"].get("moves_above", 0) <= \
        roster.MOVES_ABOVE_MAX
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    probe.settle(w["leads"])
    assert probe.served_by == LEAD_URL and probe.list["lead_id"] == l1.lead.lead_id
    status, out = call(l2, "POST", "/fleet/heartbeat", dict(_hb(probe), lead_id=held[1]),
                       cert_pem=probe.cert)
    assert status == 421


def _hb(probe):
    return heartbeat_body(probe.node_id, probe.instance, epoch=probe.epoch)


# -- what the loser had ---------------------------------------------------------------


def test_what_the_loser_had_is_shown_on_the_winner_never_applied_and_clears(world):
    """While both serve, L2 enrolls a probe, revokes one and renames one.
    After L2 steps down: on L1, the new probe is unknown (it must join
    again: L1 refuses it), the rename is shown, the revocation is pending
    (fleet revoke); none applied. Each entry goes once L1 agrees; the rest
    goes with dismiss, which leaves the registry alone. L2's own record
    lists what it did during its term."""
    w = world
    _n, l1, l2 = _mutual_retired(w)
    spaths = w["paths"][STANDBY_URL]
    _key, resp = enroll(l2, spaths, node_id=N_NEW, instance=_instance(N_NEW),
                        name="Garage Pi")
    admin.label(spaths, NODE[:8], "Den Pi", None, False, standby_cfg())
    admin.revoke(spaths, N_RENEWED[:8], standby_cfg())
    l2 = _start(w, STANDBY_URL)
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    term = fleet_json(spaths)["stepped_down"]["term"]
    assert N_NEW in [e["node_id"] for e in term["enrolled"]]
    assert N_RENEWED in [e["node_id"] for e in term["revoked"]]
    # On the winner: shown, nothing applied.
    pend = _facts(w, LEAD_URL)["differences"]
    assert len(pend) == 1 and pend[0]["lead_id"] == l2.lead.lead_id
    rec = pend[0]
    assert [e["node_id"] for e in rec["unknown_here"]] == [N_NEW]
    assert [(e["node_id"], e["node_name"], e["here_name"]) for e in rec["named_there"]] == [
        (NODE, "Den Pi", l1.registry.node(NODE)["node_name"])]
    assert l1.registry.node(N_NEW) is None
    assert l1.registry.node(N_RENEWED)["state"] == "active"
    # The revocation is listed once: as a pending revocation when it was
    # made after the records L1 took the role from, else here (this test's
    # admin commands stamp the real time, before the fake clock's takeover).
    pending = [a["node_id"] for a in l1.lead.unplanned.get("revocations_pending") or []]
    there = [(e["node_id"], e["state"]) for e in rec["state_there"]]
    assert (pending, there) in (([N_RENEWED], []), ([], [(N_RENEWED, "revoked")]))
    # The probe enrolled on L2 is refused here: it must join again.
    status, out = call(l1, "POST", "/fleet/heartbeat",
                       _hb(SimpleNamespace(node_id=N_NEW, instance=_instance(N_NEW),
                                           epoch=resp.lead_endpoints.epoch)),
                       cert_pem=resp.cert_chain[0])
    assert status != 200, out
    # Applied here: gone by itself.
    admin.label(w["paths"][LEAD_URL], NODE[:8], "Den Pi", None, False, standby_cfg())
    rec = _facts(w, LEAD_URL)["differences"][0]
    assert rec["named_there"] == [] and [e["node_id"] for e in rec["unknown_here"]] == [N_NEW]
    # The rest: dismissed. Registry untouched.
    before = l1.registry.nodes()
    assert differences.dismiss(w["paths"][LEAD_URL]) == 1
    assert _facts(w, LEAD_URL)["differences"] == []
    assert l1.registry.nodes() == before


def test_a_digest_is_validated_entry_by_entry_and_bounded(world):
    """A broken or hostile old lead's digest: entries with a bad id, an
    unknown state, a name with escape codes are dropped and counted, never
    stored; a digest over REGISTRY_DIGEST_MAX is not looked at, said so;
    nothing of either reaches the registry, roster or epoch."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    bad = [{"node_id": "not-a-uuid", "state": "active", "node_name": "x"},
           {"node_id": str(uuid.uuid4()), "state": "owned", "node_name": "x"},
           {"node_id": str(uuid.uuid4()), "state": "active", "node_name": "\x1b[31mred"},
           {"node_id": str(uuid.uuid4()), "state": "active", "node_name": "Ok Pi",
            "site_name": "x\ny"},
           "not an object"]
    good = str(uuid.uuid4())

    def notice(body):
        body["registry"] = [*bad, {"node_id": good, "state": "active", "node_name": "Ok Pi"}]
        return body

    roster_before = [dict(e) for e in l1.lead.roster]
    nodes_before = l1.registry.nodes()
    t = Rewrite(notice=notice, **{LEAD_URL: l1})
    assert _check(w, STANDBY_URL, LEAD_URL, l1, t) == l1.lead.lead_id
    rec = _facts(w, LEAD_URL)["differences"][0]
    assert rec["malformed"] == 5 and [e["node_id"] for e in rec["unknown_here"]] == [good]
    stored = w["paths"][LEAD_URL].differences.read_text()
    assert "\x1b" not in stored and "\\u001b" not in stored and "not-a-uuid" not in stored
    assert l1.registry.nodes() == nodes_before
    assert [e["lead_id"] for e in l1.lead.roster] == [e["lead_id"] for e in roster_before]
    assert l1.endpoints.epoch == n + 2  # the one move above L2's last list, nothing else
    # Over the cap: refused as a whole, said so.
    req = protocol.decode(protocol.LeadStateRequest, {
        "protocol": 1, "protocol_min": 1, "lead_id": str(uuid.uuid4()), "held_epoch": 1,
        "stepped_down": True,
        "registry": [{"node_id": str(uuid.uuid4()), "state": "active", "node_name": "a"}]
        * (protocol.REGISTRY_DIGEST_MAX + 1)})
    assert req.registry == () and req.registry_refused == "too_many"
    rec = differences.compare(l1.registry, str(uuid.uuid4()), "2027-01-01T00:00:00Z", (), 0,
                              "too_many")
    assert rec["refused"] == "too_many"


def test_the_records_are_bounded(world, tmp_path):
    """At most LIST_MAX entries of a kind per lead (the rest counted), and
    RECORDS_MAX leads."""
    w = world
    l1 = w["leads"][LEAD_URL]
    entries = [protocol.RegistryEntry(node_id=str(uuid.uuid4()), state="active",
                                      node_name="Pi") for _ in range(differences.LIST_MAX + 5)]
    for i in range(differences.RECORDS_MAX + 3):
        rec = differences.compare(l1.registry, str(uuid.uuid4()),
                                  f"2027-01-01T00:00:{i:02d}Z", entries, 0, None)
        differences.keep(w["paths"][LEAD_URL], rec)
    pend = differences.pending(w["paths"][LEAD_URL], l1.registry)
    assert len(pend) == differences.RECORDS_MAX
    assert all(len(r["unknown_here"]) == differences.LIST_MAX
               and r["unknown_here_not_listed"] == 5 for r in pend)


def test_a_loser_whose_registry_is_too_large_sends_none_and_says_so(world, monkeypatch):
    w = world
    _n, l1, l2 = _mutual_retired(w)
    monkeypatch.setattr(protocol, "REGISTRY_DIGEST_MAX", 1)
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    assert fleet_json(w["paths"][STANDBY_URL])["stepped_down"]["digest"] == "too_many"
    assert _facts(w, LEAD_URL)["differences"] == []


def test_the_dismiss_command_previews_takes_one_lead_and_touches_no_registry(world):
    w = world
    _n, l1, l2 = _mutual_retired(w)
    spaths = w["paths"][STANDBY_URL]
    enroll(l2, spaths, node_id=N_NEW, instance=_instance(N_NEW), name="Garage Pi")
    l2 = _start(w, STANDBY_URL)
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    apaths = w["paths"][LEAD_URL]
    other = l2.lead.lead_id
    assert admin.dismiss_differences(apaths, None) == {
        "dismissed": 0, "leads": [other], "preview": True}
    assert _facts(w, LEAD_URL)["differences"]  # a preview changes nothing
    with pytest.raises(admin.Refusal):
        admin.dismiss_differences(apaths, "x; rm -rf /", apply=True)
    assert admin.dismiss_differences(apaths, "ffff", apply=True)["dismissed"] == 0
    before = l1.registry.nodes()
    assert admin.dismiss_differences(apaths, other[:8], apply=True) == {
        "dismissed": 1, "leads": [other], "preview": False}
    assert _facts(w, LEAD_URL)["differences"] == [] and l1.registry.nodes() == before
