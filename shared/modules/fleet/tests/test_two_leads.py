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
    assert rec["from_epoch"] == n + 1 and (rec["notice"], rec["digest"]) == ("confirmed", "kept")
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
    # As if L2 had confirmed once (else L1 never steps down to it: the
    # bounds, test_a_retired_leads_claim_is_bounded), and terms within both
    # lists (a term begins at or below its own list).
    l1.lead.unplanned = dict(l1.lead.unplanned, unconfirmed=[])
    top = min(a1.lead_endpoints.epoch, a2.lead_endpoints.epoch)
    for s1 in sorted({1, 2, top - 1, top}):
        for s2 in sorted({1, 2, top - 1, top}):
            l1.lead.active_since, l2.lead.active_since = s1, s2
            v1 = stepdown.verdict(l1.lead, e2, dataclasses.replace(a1, active_since_epoch=s2))
            v2 = stepdown.verdict(l2.lead, e1, dataclasses.replace(a2, active_since_epoch=s1))
            assert sorted([v1, v2]) == ["keep", "rule"], (s1, s2, v1, v2)
            if s1 != s2:
                assert (v1 == "rule") == (s1 < s2)
            else:
                assert (v1 == "rule") == (l1.lead.lead_id < l2.lead.lead_id)
    # The one told keep: step_down refuses it all the same.
    l1.lead.active_since, l2.lead.active_since = top, 1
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


# -- review of #507: a retired lead's claim is bounded ------------------------------


def _claiming(**changes):
    """An answer hook: the other lead's answer, with its claim changed."""
    def hook(_url, data):
        out = dict(data, **{k: v for k, v in changes.items() if k != "epoch"})
        if "epoch" in changes:
            out["lead_endpoints"] = dict(data["lead_endpoints"], epoch=changes["epoch"])
        return out
    return hook


@pytest.mark.parametrize("since_d, list_d, awaited, why", [
    (2**53, 4, False, "term_above_list"),  # the first review's: far above
    (5, 4, False, "term_above_list"),      # a term above its own list, within +8
    (9, 9, False, "list_far_above"),       # its list one past RETIRED_AHEAD_MAX
    (2, 2, True, "awaited"),               # the lead L1 took the role from, awaited
])
def test_a_retired_leads_claim_is_bounded_and_a_refusal_is_said(world, since_d, list_d,
                                                                awaited, why):
    """L1 (the legitimate winner) asks L2, whose answer claims a term
    ``since_d`` above L1's list, its list ``list_d`` above. Each bound on
    its own (L1 no longer awaits L2 except in the last case): L1 keeps
    serving, and says that two leads serve and why it does not resolve
    (``two_leads``, for `fleet status` and the doctor)."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    if not awaited:
        l1.lead.unplanned = dict(l1.lead.unplanned, unconfirmed=[])
    own = l1.endpoints.epoch
    since = since_d if since_d == 2**53 else own + since_d
    t = Rewrite(answer=_claiming(active_since_epoch=since, epoch=own + list_d),
                **{STANDBY_URL: l2})
    assert _check(w, LEAD_URL, STANDBY_URL, l2, t) is None
    assert l1.lead.serving and not l1.lead.stepped_down
    told = _facts(w, LEAD_URL)["two_leads"]
    assert [(x["lead_id"], x["why"]) for x in told] == [(l2.lead.lead_id, why)]
    assert why in stepdown.UNRESOLVED_TEXT
    # Gone once that lead no longer serves as active.
    t = Rewrite(answer=_claiming(serving=False, role="retired"), **{STANDBY_URL: l2})
    assert _check(w, LEAD_URL, STANDBY_URL, l2, t) is None
    assert _facts(w, LEAD_URL)["two_leads"] == []


def test_the_last_admitted_list_is_eight_above(world):
    """The boundary: L2's list exactly RETIRED_AHEAD_MAX above L1's, its term
    at its list, L1 not awaiting it: admitted (the residual, below)."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    l1.lead.unplanned = dict(l1.lead.unplanned, unconfirmed=[])
    own = l1.endpoints.epoch
    top = own + roster.RETIRED_AHEAD_MAX
    t = Rewrite(answer=_claiming(active_since_epoch=top, epoch=top), **{STANDBY_URL: l2})
    assert _check(w, LEAD_URL, STANDBY_URL, l2, t) == l2.lead.lead_id


def test_the_winner_that_keeps_the_role_says_so_and_the_loser_that_cannot_too(world):
    """L1 asks first: it keeps the role and says another serves (``keep``).
    L2, given an answer as from an older release, cannot resolve and says
    why. Both lines go once L2 stepped down."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    assert _check(w, LEAD_URL, STANDBY_URL, l2) is None
    assert [x["why"] for x in _facts(w, LEAD_URL)["two_leads"]] == ["keep"]
    t = Rewrite(answer=_old_release, **{LEAD_URL: l1})
    assert _check(w, STANDBY_URL, LEAD_URL, l1, t) is None
    assert [x["why"] for x in _facts(w, STANDBY_URL)["two_leads"]] == ["no_term_there"]
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    assert _check(w, LEAD_URL, STANDBY_URL, l2) is None
    assert _facts(w, LEAD_URL)["two_leads"] == []


def test_the_residual_a_confirmed_retired_leads_key_can_still_claim_a_later_term(world):
    """What remains, said in docs/fleet-reference.md: once L1 awaits L2 no
    more, an answer in L2's name claiming a term within the bounds (at or
    below its list, its list at most 8 above L1's) makes L1 step down,
    from one forged answer. The answer is that lead's word: whoever holds
    its key can send it, as its own `--old-lead-gone` would. L1 keeps its
    own entry as it held it (a rewritten URL for it is not taken).
    `fleet lead remove` of a retired lead takes that away."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    l1.lead.unplanned = dict(l1.lead.unplanned, unconfirmed=[])
    own = l1.endpoints.epoch
    mine = next(e for e in l1.lead.roster if e["lead_id"] == l1.lead.lead_id)

    def forged(url, data):
        data = _claiming(active_since_epoch=own + 2, epoch=own + 2)(url, data)
        data["leads"] = [dict(x, urls=["https://evil.example:1"])
                         if x["lead_id"] == l1.lead.lead_id else x for x in data["leads"]]
        return data

    t = Rewrite(answer=forged, **{STANDBY_URL: l2})
    assert _check(w, LEAD_URL, STANDBY_URL, l2, t) == l2.lead.lead_id
    assert not l1.lead.serving
    rec = fleet_json(w["paths"][LEAD_URL])["stepped_down"]
    assert (rec["epoch"], rec["from_epoch"]) == (own + 2, own)
    kept = next(e for e in fleet_json(w["paths"][LEAD_URL])["leads"]
                if e["lead_id"] == l1.lead.lead_id)
    assert kept["urls"] == mine["urls"] and kept["role"] == "retired"


def test_a_roster_that_changes_a_known_leads_certificate_is_refused(world):
    """The other lead's roster gives L1 another signing certificate: L1
    does not step down to it."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    l1.lead.unplanned = dict(l1.lead.unplanned, unconfirmed=[])
    own = l1.endpoints.epoch

    def forged(url, data):
        data = _claiming(active_since_epoch=own + 2, epoch=own + 2)(url, data)
        data["leads"] = [dict(x, intermediate_sha256="0" * 64)
                         if x["lead_id"] == l1.lead.lead_id else x for x in data["leads"]]
        return data

    t = Rewrite(answer=forged, **{STANDBY_URL: l2})
    assert _check(w, LEAD_URL, STANDBY_URL, l2, t) is None
    assert l1.lead.serving


# -- three leads ---------------------------------------------------------------------

THIRD_URL = "https://third.example:8443"


def _with_third(w, tmp_path):
    """A third lead joins as a standby before the deadlock is made."""
    from fakeinflux import FakeInflux
    from test_standby import run_join, token
    apaths = w["paths"][LEAD_URL]
    tpaths, result, *_ = run_join(tmp_path / "third", apaths, w["leads"][LEAD_URL],
                                  token(apaths, name="Third"), name="Third",
                                  urls=(THIRD_URL,))
    w["paths"][THIRD_URL], w["fakes"][THIRD_URL] = tpaths, FakeInflux()
    return result["lead_id"]


def _check_all(w, url, transport):
    svc = w["leads"][url]
    return stepdown.check_once(w["paths"][url], svc.lead, svc.ca, svc.registry, transport,
                               (url,), svc.store)


def test_three_leads_a_standby_third_never_stops_the_resolution(world, tmp_path):
    """L3 a standby (it answers, and leads nothing). Every lead asks the
    other two, in every order: L2 alone steps down, to L1; L1 and L3 keep
    their roles. Never two, never all."""
    w = world
    l3_id = _with_third(w, tmp_path)
    n, l1, l2 = _mutual_retired(w)
    l3 = _start(w, THIRD_URL)
    assert l3.lead.role == "standby"
    every = {LEAD_URL: l1, STANDBY_URL: l2, THIRD_URL: l3}
    for url in (LEAD_URL, THIRD_URL, STANDBY_URL, LEAD_URL, THIRD_URL):
        _check_all(w, url, Wsgi(**{u: s for u, s in every.items() if u != url}))
    assert [l1.lead.serving, l2.lead.serving] == [True, False]
    assert l2.lead.stepped_down["lead_id"] == l1.lead.lead_id
    assert l3.lead.role == "standby" and l3_id not in (l1.lead.lead_id, l2.lead.lead_id)


@pytest.mark.parametrize("z_role", ["retired", "standby"])
def test_a_first_lead_that_keeps_or_does_not_lead_never_ends_the_scan(world, z_role):
    """L2 lists a third lead Z first. Z, listed retired, answers active with
    a term below L2's (``keep``); or Z, listed standby, answers that it is a
    standby (nothing). Either way L2 asks L1 next, and steps down to it."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    z_id, z_url = str(uuid.uuid4()), "https://z.example:8443"
    me = next(e for e in l2.lead.roster if e["lead_id"] == l1.lead.lead_id)
    l2.lead.roster = [dict(me, lead_id=z_id, role=z_role, urls=[z_url]), *l2.lead.roster]
    l2.lead.roster_ids = frozenset(e["lead_id"] for e in l2.lead.roster)

    def as_z(url, data):
        if not url.startswith(z_url):
            return data
        leads = [dict(x, role="retired") if x["lead_id"] == l2.lead.lead_id else x
                 for x in data["leads"]]
        return dict(data, lead_id=z_id, leads=leads, active_since_epoch=1,
                    role="active" if z_role == "retired" else "standby",
                    serving=z_role == "retired",
                    lead_endpoints=dict(data["lead_endpoints"], lead_id=z_id))

    t = Rewrite(answer=as_z, **{z_url: l1, LEAD_URL: l1})
    assert _check_all(w, STANDBY_URL, t) == l1.lead.lead_id
    assert [c[1].split("/fleet")[0] for c in t.calls][:2] == [z_url, LEAD_URL]


def test_a_restart_between_the_ask_and_the_step_down(world, tmp_path):
    """With a third lead in the roster: L1 restarts right after it answered
    L2's ask. L2 steps down all the same, and the restarted L1 hears it:
    no longer awaiting, above L2's last list, on disk."""
    w = world
    _with_third(w, tmp_path)
    n, l1, l2 = _mutual_retired(w)
    l3 = _start(w, THIRD_URL)
    holder = {}

    def restart_after(url, data):
        if url.startswith(LEAD_URL) and "done" not in holder:
            holder["done"] = True
            t.leads[LEAD_URL] = _start(w, LEAD_URL)
        return data

    t = Rewrite(answer=restart_after, **{LEAD_URL: l1, THIRD_URL: l3})
    assert _check_all(w, STANDBY_URL, t) == l1.lead.lead_id
    l1 = w["leads"][LEAD_URL]
    assert l1 is t.leads[LEAD_URL] and l1.lead.unplanned["unconfirmed"] == []
    assert l1.endpoints.epoch == n + 2
    assert fleet_json(w["paths"][LEAD_URL])["lead_list"]["epoch"] == n + 2


# -- the notice: too large, replayed --------------------------------------------------


def test_a_registry_over_the_body_limit_goes_without_its_digest_and_says_so(world,
                                                                            monkeypatch):
    w = world
    _n, l1, l2 = _mutual_retired(w)
    sent = {}

    def keep_notice(body):
        sent["body"] = body
        return body

    monkeypatch.setattr(protocol, "MAX_BODY_BYTES", 600)
    t = Rewrite(notice=keep_notice, **{LEAD_URL: l1})
    assert _check(w, STANDBY_URL, LEAD_URL, l1, t) == l1.lead.lead_id
    assert fleet_json(w["paths"][STANDBY_URL])["stepped_down"]["digest"] == "too_large"
    assert sent["body"]["registry"] == [] and sent["body"]["stepped_down"] is True
    assert l1.lead.unplanned["unconfirmed"] == []  # the notice itself got through
    assert _facts(w, LEAD_URL)["differences"] == []


def test_a_replayed_notice_moves_nothing_more(world):
    """The step-down notice sent again, five times, with the winner and the
    loser restarted between: the winner moved once (on disk), confirms
    nothing again, and keeps one record of differences."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    spaths = w["paths"][STANDBY_URL]
    enroll(l2, spaths, node_id=N_NEW, instance=_instance(N_NEW), name="Garage Pi")
    l2 = _start(w, STANDBY_URL)
    sent = {}
    t = Rewrite(notice=lambda b: sent.setdefault("body", b), **{LEAD_URL: l1})
    assert _check(w, STANDBY_URL, LEAD_URL, l1, t) == l1.lead.lead_id
    for i in range(5):
        if i == 2:
            l1, l2 = _start(w, LEAD_URL), _start(w, STANDBY_URL)
        status, _out = Wsgi(**{LEAD_URL: l1}).request(
            "POST", LEAD_URL + protocol.LEAD_STATE_PATH, json.dumps(sent["body"]).encode(),
            _tls(w, STANDBY_URL, l2))
        assert status == 200
        assert l1.endpoints.epoch == n + 2
    assert fleet_json(w["paths"][LEAD_URL])["lead_list"]["epoch"] == n + 2
    assert len(_facts(w, LEAD_URL)["differences"]) == 1


# -- revocations: after the records the winner led from, and before ------------------


def _as_of(l1):
    return protocol.parse_time(l1.lead.unplanned["as_of"]).timestamp()


def test_a_revocation_made_there_after_the_takeover_records_is_pending_listed_once(world):
    """Pinned clock: L2 revokes after the records L1 took the role from.
    It reaches L1 as a pending revocation (fleet revoke), not under
    DIFFERS too."""
    w = world
    _n, l1, l2 = _mutual_retired(w)
    l2.registry.clock = lambda: _as_of(l1) + 60
    assert l2.registry.set_state(N_RENEWED, "revoked", "operator")
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    assert [a["node_id"] for a in l1.lead.unplanned["revocations_pending"]] == [N_RENEWED]
    rec = _facts(w, LEAD_URL)["differences"]
    assert all(e["node_id"] != N_RENEWED for r in rec for e in r["state_there"])
    assert _facts(w, LEAD_URL)["revocations_pending"][0]["node_id"] == N_RENEWED


def test_a_revocation_before_the_takeover_records_and_a_leave_are_listed_under_differs(
        world):
    """Pinned clock: L2's revocation dated before L1's records (so not a
    pending one), and a probe that left on L2: both under DIFFERS
    (``state_there``, revoked and left), active on L1, nothing applied;
    each line goes once L1 revokes it."""
    w = world
    _n, l1, l2 = _mutual_retired(w)
    l2.registry.clock = lambda: _as_of(l1) - 60
    assert l2.registry.set_state(N_RENEWED, "revoked", "operator")
    l2.registry.clock = lambda: _as_of(l1) + 60
    assert l2.registry.set_state(NODE, "left", "node")
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    assert not l1.lead.unplanned.get("revocations_pending")
    rec = _facts(w, LEAD_URL)["differences"][0]
    assert sorted((e["node_id"], e["state"]) for e in rec["state_there"]) == sorted(
        [(N_RENEWED, "revoked"), (NODE, "left")])
    assert {n: l1.registry.node(n)["state"] for n in (NODE, N_RENEWED)} == {
        NODE: "active", N_RENEWED: "active"}
    # What the CLI reads of each line (cli/lib/fleet.sh, DIFFERS).
    assert all(set(e) >= {"node_id", "node_name", "state"} for e in rec["state_there"])
    l1.registry.set_state(N_RENEWED, "revoked", "operator")
    rec = _facts(w, LEAD_URL)["differences"][0]
    assert [e["node_id"] for e in rec["state_there"]] == [NODE]


def test_a_rename_of_the_lead_keeps_its_term(world):
    """`fleet lead name` moves the list one up; the term does not move."""
    w = world
    since = w["leads"][LEAD_URL].lead.active_since
    admin.lead_name(w["paths"][LEAD_URL], None, "Production", apply=True)
    l1 = _start(w, LEAD_URL)
    assert l1.lead.active_since == since and l1.endpoints.epoch > since


# -- review 2 of #507: the notice is retried until answered ---------------------------


class Lossy(Rewrite):
    """Rewrite that loses the first ``lose`` step-down notices (no answer)."""

    def __init__(self, lose, **leads):
        super().__init__(**leads)
        self.lose, self.notices = lose, 0

    def request(self, method, url, body, tls):
        from fleet.transport import TransportError
        if body and json.loads(body).get("stepped_down"):
            self.notices += 1
            if self.notices <= self.lose:
                raise TransportError("timeout")
        return super().request(method, url, body, tls)


def test_a_lost_notice_stays_pending_and_is_sent_again_across_a_restart(world):
    """The first notice and the next try are lost: the loser records it
    pending (not sent), the winner still awaits and shows no differences.
    After the loser restarts it sends again, from its retired role, until
    the winner answers: confirmed, compared, published above."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    spaths = w["paths"][STANDBY_URL]
    enroll(l2, spaths, node_id=N_NEW, instance=_instance(N_NEW), name="Garage Pi")
    l2 = _start(w, STANDBY_URL)
    t = Lossy(2, **{LEAD_URL: l1})
    assert _check(w, STANDBY_URL, LEAD_URL, l1, t) == l1.lead.lead_id
    rec = fleet_json(spaths)["stepped_down"]
    assert rec["notice"] == "pending" and "digest" not in rec
    assert l1.lead.unplanned["unconfirmed"] == [l2.lead.lead_id]
    assert _facts(w, LEAD_URL)["differences"] == [] and l1.endpoints.epoch == n + 1
    assert not stepdown.retry_notice(spaths, l2.lead, l2.ca, l2.registry, t)  # lost again
    l2 = _start(w, STANDBY_URL)  # restarted: retired, the notice still pending
    assert l2.lead.role == "retired" and roster.notice_pending(l2.lead)
    assert stepdown.retry_notice(spaths, l2.lead, l2.ca, l2.registry, t)
    rec = fleet_json(spaths)["stepped_down"]
    assert (rec["notice"], rec["digest"]) == ("confirmed", "kept")
    assert l1.lead.unplanned["unconfirmed"] == [] and l1.endpoints.epoch == n + 2
    assert [e["node_id"] for e in _facts(w, LEAD_URL)["differences"][0]["unknown_here"]] \
        == [N_NEW]
    assert not roster.notice_pending(l2.lead)
    assert t.notices == 3


def test_the_loop_keeps_retrying_a_pending_notice_and_stops_once_answered(world):
    """check_loop on the retired loser: one try per wait, doubling, until
    the winner answers; then it ends."""
    w = world
    _n, l1, l2 = _mutual_retired(w)
    t = Lossy(3, **{LEAD_URL: l1})
    assert _check(w, STANDBY_URL, LEAD_URL, l1, t) == l1.lead.lead_id
    waits = []

    class Stop:
        def wait(self, seconds):
            waits.append(seconds)
            return False

    stepdown.check_loop(w["paths"][STANDBY_URL], l2.lead, l2.ca, l2.registry, Stop(),
                        transport=t, every=60)
    assert waits == [120, 240] and t.notices == 4
    assert fleet_json(w["paths"][STANDBY_URL])["stepped_down"]["notice"] == "confirmed"


def test_a_winner_of_an_older_release_answers_and_the_loser_says_it_compared_nothing(world):
    """The winner answers as v2.60.0 does (no stepped_down_confirmed): the
    loser stops sending, and its record says the other lead neither
    confirmed it nor took its registry (compare `fleet nodes`)."""
    w = world
    _n, l1, l2 = _mutual_retired(w)

    def old(url, data):
        return {k: v for k, v in data.items()
                if k not in ("stepped_down_confirmed", "registry_kept")}

    class OldWinner(Rewrite):
        def request(self, method, url, body, tls):
            status, out = Wsgi.request(self, method, url, body, tls)
            if status == 200:
                out = json.dumps(old(url, json.loads(out))).encode()
            return status, out

    t = OldWinner(**{LEAD_URL: l1})
    assert _check(w, STANDBY_URL, LEAD_URL, l1, t) == l1.lead.lead_id
    rec = fleet_json(w["paths"][STANDBY_URL])["stepped_down"]
    assert (rec["notice"], rec["digest"]) == ("older_release", "not_taken")
    assert not roster.notice_pending(l2.lead)


# -- review 2: one retired, old-release lead no longer ends the scan ------------------


def test_a_retired_lead_answering_first_no_longer_ends_the_scan(world):
    """The old lead comes back after a standby took the role without it
    (that standby listed as a standby in its roster). A third lead Z,
    listed retired and first, answers as an older release in the deadlock:
    on v2.60.0 the scan ended there and the old lead kept serving; now it
    goes on, asks the new lead, and steps down to it."""
    from test_recovery import _copy, _die, _gone_promote
    w = world
    _copy(w)
    l1_dead = _die(w, LEAD_URL)
    name = _gone_promote(w, STANDBY_URL, None)["fleet_name"]
    _gone_promote(w, STANDBY_URL, name)
    l2 = _start(w, STANDBY_URL)
    l1 = _start(w, LEAD_URL)
    assert l1.lead.serving and l1_dead is not l1
    z_id, z_url = str(uuid.uuid4()), "https://z.example:8443"
    me = next(e for e in l1.lead.roster if e["lead_id"] == l2.lead.lead_id)
    l1.lead.roster = [dict(me, lead_id=z_id, role="retired", urls=[z_url]), *l1.lead.roster]
    l1.lead.roster_ids = frozenset(e["lead_id"] for e in l1.lead.roster)

    def as_z(url, data):
        if not url.startswith(z_url):
            return data
        leads = [dict(x, role="retired") if x["lead_id"] == l1.lead.lead_id else x
                 for x in data["leads"]]
        data = {k: v for k, v in data.items() if k != "active_since_epoch"}
        return dict(data, lead_id=z_id, leads=leads,
                    lead_endpoints=dict(data["lead_endpoints"], lead_id=z_id))

    t = Rewrite(answer=as_z, **{z_url: l2, STANDBY_URL: l2})
    assert _check_all(w, LEAD_URL, t) == l2.lead.lead_id
    assert not l1.lead.serving


# -- staging (8c8578c): a probe back from the loser's store is repointed at once ------


def test_a_probe_repointed_to_the_losers_store_comes_back_at_its_next_heartbeat(world):
    """The probe replicated to L1 (token issued at the takeover), went to
    L2 while both served (L2 repointed it), and comes back once L2 steps
    down: L1 repoints it MOVED_REISSUE_SECONDS (5 min) after its token at
    most, not REISSUE_SECONDS (15), and its queue moves with it (in place,
    fleet/dataplane.py)."""
    w, clock = world, world["clock"]
    _n, l1, l2 = _mutual_retired(w)
    late = w["probes"][N_LATE]
    late.renew = lambda _service: None  # keeps the certificate both leads accept
    late.settle({LEAD_URL: l1}, beats=2)
    assert late.store["store_id"] == l1.store.store_id()
    clock.advance(60)
    late.settle({STANDBY_URL: l2}, beats=2)
    assert late.store["store_id"] == l2.store.store_id()
    clock.advance(60)
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id
    from fleet import store as store_mod
    clock.advance(store_mod.MOVED_REISSUE_SECONDS - 120)  # 5 min after L1's token
    late.settle(w["leads"], beats=1)
    assert late.served_by == LEAD_URL
    assert late.store["store_id"] == l1.store.store_id()
    assert late.write(w["leads"]) == 204


def test_a_probe_going_back_and_forth_gets_a_token_at_most_every_five_minutes(world):
    """Both leads serve, and a probe (a certificate both accept) reaches
    each in turn, one minute apart, for 20 minutes: each lead repoints it
    at most once per MOVED_REISSUE_SECONDS, not at every turn."""
    from fleet import store as store_mod
    w, clock = world, world["clock"]
    _n, l1, l2 = _mutual_retired(w)
    late = w["probes"][N_LATE]
    late.renew = lambda _service: None
    repoints = {LEAD_URL: 0, STANDBY_URL: 0}
    for i in range(20):
        url, svc = (LEAD_URL, l1) if i % 2 == 0 else (STANDBY_URL, l2)
        kinds = late.beat({url: svc})
        repoints[url] += kinds.count("repoint_store")
        clock.advance(60)
    assert store_mod.MOVED_REISSUE_SECONDS == 5 * 60
    most = 20 * 60 // (5 * 60) + 1
    assert all(1 <= n <= most for n in repoints.values()), repoints


def test_dismiss_on_a_disk_it_cannot_write_says_so(world, monkeypatch):
    w = world
    _n, l1, l2 = _mutual_retired(w)
    enroll(l2, w["paths"][STANDBY_URL], node_id=N_NEW, instance=_instance(N_NEW))
    _start(w, STANDBY_URL)
    assert _check(w, STANDBY_URL, LEAD_URL, l1) == l1.lead.lead_id

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(differences.statefile, "write_object", full)
    with pytest.raises(admin.Refusal, match="nothing was dismissed"):
        admin.dismiss_differences(w["paths"][LEAD_URL], None, apply=True)


# -- staging of #507 (c7d35df): the returning lead never answers 'unauthenticated' ----




def _pinned_now(monkeypatch, when: float):
    """Certificates are issued at ``when`` (pki._now)."""
    import datetime as _dt

    from fleet import pki
    monkeypatch.setattr(pki, "_now", lambda: _dt.datetime.fromtimestamp(
        int(when), _dt.timezone.utc))


def _renewed_by_l1(w, monkeypatch, at):
    """N_LATE's certificate renewed by L1, issued at ``at(l2)`` exactly."""
    n, l1, l2 = _mutual_retired(w)
    late = w["probes"][N_LATE]
    with monkeypatch.context() as m:
        _pinned_now(m, at(l2))
        late.settle({LEAD_URL: l1}, beats=2)  # renew_now: renewed by L1
    return n, l1, l2, late


def _beat_l2(l2, late, node=N_LATE, cert=None):
    body = dict(heartbeat_body(node, _instance(node), epoch=late.epoch),
                lead_id=late.list["lead_id"])
    return call(l2, "POST", "/fleet/heartbeat", body, cert_pem=cert or late.cert)


def test_a_lead_back_from_away_answers_where_the_lead_is_to_a_certificate_the_other_renewed(
        world, monkeypatch):
    """L1 took the role back and renewed a probe's certificate, issued (time
    pinned) a minute after L2's term began; L2, back and serving before it
    steps down, has no record of it. It answers 421 with its list (an older
    one: the probe keeps its own and tries its next lead), never
    'unauthenticated', which stopped the agent for 6 hours."""
    w = world
    n, l1, l2, late = _renewed_by_l1(w, monkeypatch, lambda l2: l2.lead.promoted_at + 60)
    status, out = _beat_l2(l2, late)
    assert status == 421 and out["code"] == "not_current_lead"
    assert out["lead_endpoints"]["lead_id"] == l2.lead.lead_id
    assert out["lead_endpoints"]["epoch"] < late.epoch  # the probe keeps its own list
    assert l2.lead.serving and l2.registry.adopted() == {}


def test_a_certificate_issued_in_the_very_second_the_term_began_is_adoptions(world,
                                                                             monkeypatch):
    """The boundary, decided on purpose: _adopt considers a retired lead's
    certificate issued at or before the takeover, so one issued at exactly
    L2's promoted_at is on that side: never "another lead's" (421), one
    second later it is. What adoption then does is its own rule (once per
    node, not once renewed here: test_recovery's adoption tests); here it
    is never the softer answer."""
    from cryptography import x509

    from fleet import pki
    w = world
    n, l1, l2, late = _renewed_by_l1(w, monkeypatch, lambda l2: l2.lead.promoted_at)
    cert = x509.load_pem_x509_certificate(late.cert.encode())
    assert (cert.not_valid_before_utc + pki.BACKDATE).timestamp() == l2.lead.promoted_at
    assert not l2._another_leads(cert, N_LATE)
    l2.lead.promoted_at -= 1  # the same certificate, one second after the term began
    assert l2._another_leads(cert, N_LATE)
    l2.lead.promoted_at += 1
    assert _beat_l2(l2, late)[0] != 421


@pytest.mark.parametrize("state", ["revoked", "left", "conflict"])
def test_a_node_this_lead_does_not_hold_active_gets_no_softer_answer(world, monkeypatch,
                                                                    state):
    """Revoked, left or in conflict on L2 (each a fresh node, active until
    then), presenting a certificate L1 issued during L2's term: refused as
    on v2.60.0 ('unauthenticated'), never 421."""
    w = world
    n, l1, l2, late = _renewed_by_l1(w, monkeypatch, lambda l2: l2.lead.promoted_at + 60)
    assert l2.registry.node(N_LATE)["state"] == "active"
    if state == "conflict":
        # A replaced instance speaking again (registry.claim_instance).
        for instance in ("a" * 36, "b" * 36, "a" * 36):
            l2.registry.claim_instance(N_LATE, instance)
    else:
        assert l2.registry.set_state(N_LATE, state, "operator" if state == "revoked"
                                     else "node")
    assert l2.registry.node(N_LATE)["state"] == state
    status, out = _beat_l2(l2, late)
    assert status == 401 and out["code"] == "unauthenticated"


def test_an_expired_certificate_of_another_lead_gets_no_softer_answer(world, monkeypatch):
    from cryptography import x509

    from fleet import pki
    w = world
    n, l1, l2, late = _renewed_by_l1(w, monkeypatch, lambda l2: l2.lead.promoted_at + 60)
    cert = x509.load_pem_x509_certificate(late.cert.encode())
    assert _beat_l2(l2, late)[0] == 421
    l2.clock = lambda: pki.not_after(cert).timestamp() + 1
    status, out = _beat_l2(l2, late)
    assert status == 401 and out["code"] == "unauthenticated"


def test_only_a_roster_leads_certificate_for_that_node_gets_the_softer_answer(
        world, monkeypatch, tmp_path):
    """Still 'unauthenticated': a certificate from another fleet; one from an
    intermediate in the roster that this fleet's root did not issue; one for
    another node than the one heartbeating; one L2's own intermediate issued
    that L2 has no record of."""
    from leadkit import csr_pem, make_lead

    from fleet import pki
    w = world
    n, l1, l2, late = _renewed_by_l1(w, monkeypatch, lambda l2: l2.lead.promoted_at + 60)
    _p, other = make_lead(tmp_path / "other-fleet")
    _k, csr = csr_pem()
    with monkeypatch.context() as m:
        _pinned_now(m, l2.lead.promoted_at + 60)
        foreign = pki.cert_pem(other.ca.sign_node(pki.load_node_csr(csr, N_LATE), N_LATE))
        own = pki.cert_pem(l2.ca.sign_node(pki.load_node_csr(csr, N_LATE), N_LATE))
    assert _beat_l2(l2, late, cert=foreign)[0] == 401
    # Its intermediate put in L2's roster as a retired lead: not this root's.
    entry = next(e for e in l2.lead.roster if e["lead_id"] == l1.lead.lead_id)
    l2.lead.roster = [*l2.lead.roster, dict(
        entry, lead_id=str(uuid.uuid4()), urls=["https://other.example:8443"],
        intermediate_pem=pki.cert_pem(other.ca.intermediate))]
    assert _beat_l2(l2, late, cert=foreign)[0] == 401
    # L1's certificate for N_LATE, presented for another node.
    assert _beat_l2(l2, late, node=NODE)[0] == 401
    # L2's own intermediate, a certificate it has no record of.
    assert _beat_l2(l2, late, cert=own)[0] == 401
    # And the real one still gets where the lead is.
    assert _beat_l2(l2, late)[0] == 421


# -- review 3 of #507 ------------------------------------------------------------


def test_a_refused_step_down_is_said_like_any_unresolved_case(world):
    """The rule says step down, and step_down refuses the answer (a roster
    that gives a known lead another certificate): recorded as ``refused`` in
    two_leads, logged once."""
    w = world
    n, l1, l2 = _mutual_retired(w)
    l1.lead.unplanned = dict(l1.lead.unplanned, unconfirmed=[])
    own = l1.endpoints.epoch

    def forged(url, data):
        data = _claiming(active_since_epoch=own + 2, epoch=own + 2)(url, data)
        data["leads"] = [dict(x, intermediate_sha256="0" * 64)
                         if x["lead_id"] == l1.lead.lead_id else x for x in data["leads"]]
        return data

    for _ in range(3):
        t = Rewrite(answer=forged, **{STANDBY_URL: l2})
        assert _check(w, LEAD_URL, STANDBY_URL, l2, t) is None
    assert [x["why"] for x in _facts(w, LEAD_URL)["two_leads"]] == ["refused"]
    assert "refused" in stepdown.UNRESOLVED_TEXT


def test_a_notice_to_a_lead_no_longer_in_the_roster_stops_with_a_record(world):
    w = world
    _n, l1, l2 = _mutual_retired(w)
    t = Lossy(1, **{LEAD_URL: l1})
    assert _check(w, STANDBY_URL, LEAD_URL, l1, t) == l1.lead.lead_id
    assert roster.notice_pending(l2.lead)
    l2.lead.roster = [e for e in l2.lead.roster if e["lead_id"] != l1.lead.lead_id]
    assert stepdown.retry_notice(w["paths"][STANDBY_URL], l2.lead, l2.ca, l2.registry, t)
    assert not roster.notice_pending(l2.lead)
    assert fleet_json(w["paths"][STANDBY_URL])["stepped_down"]["notice"] == "lead_gone"


def test_a_check_that_fails_early_clears_what_an_earlier_one_saw(world, monkeypatch):
    from fleet import pki
    w = world
    _n, l1, l2 = _mutual_retired(w)
    assert _check(w, LEAD_URL, STANDBY_URL, l2) is None
    assert _facts(w, LEAD_URL)["two_leads"]

    def broken(*_a, **_k):
        raise OSError("disk")

    monkeypatch.setattr(pki, "ensure_lead_client", broken)
    with pytest.raises(OSError):
        _check(w, LEAD_URL, STANDBY_URL, l2)
    assert _facts(w, LEAD_URL)["two_leads"] == []


def test_the_current_lead_is_matched_as_a_url():
    from fleet.agent import _same_url
    assert _same_url("https://Lead.Example:8443/", "https://lead.example:8443")
    assert _same_url("HTTPS://lead.example:8443", "https://lead.example:8443/")
    assert _same_url("https://lead.example", "https://lead.example:443")
    assert not _same_url("https://lead.example", "https://lead.example:8443")
    assert not _same_url("https://lead.example:8444", "https://lead.example:8443")
    assert not _same_url("https://lead2.example:8443", "https://lead.example:8443")


def test_three_leads_each_retiring_the_others_one_keeps_and_each_pair_has_one_loser(world):
    """The real verdict over three active leads that each list the other
    two retired, for every assignment of term epochs (ties included) and
    lead ids: in each pair exactly one is told ``rule`` and the other
    ``keep``; the lead with the highest (term, id) is never told to step
    down (never all), and every other lead is told so by it (it resolves)."""
    import itertools
    w = world
    _n, l1, l2 = _mutual_retired(w)
    a = protocol.decode(protocol.LeadStateResponse, _answers(w, l1, l2)[LEAD_URL])
    base = l1.endpoints.epoch
    ids = sorted(str(uuid.uuid4()) for _ in range(3))
    proto_entry = next(e for e in l1.lead.roster if e["lead_id"] == l1.lead.lead_id)

    def entry(i, role):
        return dict(proto_entry, lead_id=ids[i], role=role, urls=[f"https://l{i}.example"])

    for terms in itertools.product((base - 1, base), repeat=3):
        states, answers = [], []
        for i in range(3):
            st = dataclasses.replace(
                l1.lead, lead_id=ids[i], active_since=terms[i], unplanned=None,
                roster=[entry(j, "active" if j == i else "retired") for j in range(3)])
            states.append(st)
            answers.append(dataclasses.replace(
                a, lead_id=ids[i], active_since_epoch=terms[i],
                lead_endpoints=dataclasses.replace(a.lead_endpoints, lead_id=ids[i],
                                                   epoch=base),
                leads=tuple(protocol.decode(protocol.RosterEntry, protocol.encode(
                    protocol.decode(protocol.RosterEntry, {
                        k: v for k, v in entry(j, "active" if j == i else "retired").items()
                        if k in {f.name for f in dataclasses.fields(protocol.RosterEntry)}})))
                    for j in range(3))))
        told = {}
        for i, j in itertools.permutations(range(3), 2):
            e = next(x for x in states[i].roster if x["lead_id"] == ids[j])
            told[(i, j)] = stepdown.verdict(states[i], e, answers[j])
        for i, j in itertools.combinations(range(3), 2):
            assert sorted([told[(i, j)], told[(j, i)]]) == ["keep", "rule"], (terms, i, j)
        top = max(range(3), key=lambda k: (terms[k], ids[k]))
        assert all(told[(top, j)] == "keep" for j in range(3) if j != top)
        assert all(told[(j, top)] == "rule" for j in range(3) if j != top)


@pytest.mark.parametrize("why, setup", [
    ("not_in_roster", "unknown"),
    ("list_not_its_own", "other_list"),
    ("unusable", "bad_roster"),
])
def test_each_step_down_refusal_is_logged_once(world, caplog, why, setup):
    """Every way step_down refuses is logged, once per lead and reason, with
    a static sentence (roster.STEP_DOWN_REFUSED): 'its log says which' is
    true."""
    import logging
    w = world
    _n, l1, l2 = _mutual_retired(w)
    a = protocol.decode(protocol.LeadStateResponse, _answers(w, l1, l2)[STANDBY_URL])
    leads = [protocol.encode(x) for x in a.leads]
    lead_list = protocol.encode(a.lead_endpoints)
    by = l1.lead.lead_id
    if setup == "unknown":
        by = str(uuid.uuid4())
        lead_list = dict(lead_list, lead_id=by)
    elif setup == "other_list":
        lead_list = dict(lead_list, lead_id=str(uuid.uuid4()))
    else:
        leads = [{"not": "a roster entry"}]
    caplog.set_level(logging.WARNING, logger="fleet")
    for _ in range(3):
        assert not roster.step_down(w["paths"][STANDBY_URL], l2.lead, leads, lead_list, by,
                                    protocol.now_rfc3339())
    said = [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("not stepping down to lead")]
    assert said == [f"not stepping down to lead {by}: {roster.STEP_DOWN_REFUSED[why]}"]
    assert l2.lead.serving
