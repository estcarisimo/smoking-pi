"""A serving lead asks the other leads of its roster who leads (docs/fleet.md,
"When the lead is lost"; docs/fleet-reference.md, "Taking the role without
the old lead").

A lead that was off (a power cut, a dead SD card brought back) while a
standby took the role without it (`smoking-pi fleet lead promote
--old-lead-gone`) still believes it is the active lead, at the older epoch.
Its probes have moved on, but a probe that was off too still holds its
list, and it would be served. So, at start and every CHECK_SECONDS while it
is the active lead (serving, or already superseded by a probe), it sends ``POST /fleet/lead/state`` to every other lead of its
roster, over mTLS with its lead client certificate, pinned to the roster's
intermediates. When one answers that it is the active lead, with a newer
list that names it, this lead steps down (roster.step_down): it takes that
roster and list, in which it is retired, closes its stores, marks its
registry retired, and says so to the new lead (``stepped_down``), which
then stops warning about it. What it received meanwhile stays here; the
new lead copies each probe's history from the probe.

A probe that holds the new lead's list and reaches this lead also makes it
stop serving (superseded, fleet/service.py): that is the other way it
learns, when the leads cannot reach each other.

Two active leads that each list the other retired (a planned move X -> Y,
Y lost, X back by --old-lead-gone, Y returns; or takeovers both ways) never
step down by the rule above. Between them, the lead whose term began at
the lower lead list epoch (``active_since_epoch``; then the lower lead id)
steps down: :func:`verdict`. A lead without that value, or a peer that
does not send it (an older release), changes nothing.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import NamedTuple

from . import pki, protocol, roster
from .layout import LeadPaths
from .registry import Registry
from .transport import (BadAnswer, HttpsTransport, LeadError, Tls, Transport, TransportError,
                        call)

log = logging.getLogger("fleet")

#: How often a serving lead asks the others (and once at start).
CHECK_SECONDS = 60
#: How long one ask may take: a lead that does not answer is skipped.
TIMEOUT_SECONDS = 5


def _ask(transport: Transport, url: str, tls: Tls, request) -> protocol.LeadStateResponse | None:
    try:
        status, data = transport.request("POST", url.rstrip("/") + protocol.LEAD_STATE_PATH,
                                         protocol.encode_json(request).encode(), tls)
    except TransportError:
        return None
    if status != 200:
        return None
    try:
        return protocol.decode(protocol.LeadStateResponse, json.loads(data))
    except (ValueError, protocol.ValidationError):
        return None


def _request(state: roster.LeadState, stepped_down: bool = False, revoked: tuple = (),
             registry: tuple = (), published: int | None = None):
    return protocol.LeadStateRequest(
        protocol=protocol.PROTOCOL_MAX, protocol_min=protocol.PROTOCOL_MIN,
        lead_id=state.lead_id, held_epoch=state.endpoints.epoch, stepped_down=stepped_down,
        revoked=revoked, registry=registry, published_epoch=published)


class LeadsUnknown(Exception):
    """Which leads the fleet has cannot be told; the text says why."""


class _Word(NamedTuple):
    """What a lead says of itself and of the fleet's leads."""

    serving: bool
    epoch: int
    leads: list[dict]

    @property
    def leader(self) -> dict:
        return next((e for e in self.leads if e["role"] == "active"), {"lead_id": None})


def _word(paths: LeadPaths, state: roster.LeadState, transport: Transport,
          entry: dict) -> _Word | str:
    """The word of another lead, or why there is none."""
    tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
              pins=(entry["intermediate_sha256"],))
    for url in entry["urls"]:
        try:
            said = call(transport, url, "POST", protocol.LEAD_STATE_PATH, _request(state),
                        protocol.LeadStateResponse, tls)
        except LeadError as err:
            if err.code == "lead_removed":
                return f"lead {entry['lead_id']} says that this one was removed from the fleet"
        except (TransportError, BadAnswer):
            pass
        else:
            return _Word(said.serving and said.lead_endpoints.lead_id == said.lead_id,
                         said.lead_endpoints.epoch, [protocol.encode(e) for e in said.leads])
    return f"no answer from lead {entry['lead_id']}"


def leads_now(paths: LeadPaths, state: roster.LeadState, ca: pki.CA, transport: Transport,
              caller: str, words: dict[tuple, _Word | str]) -> list[dict]:
    """The fleet's leads, for a lead to decide whether the lead ``caller`` may
    read what it holds. ``words``: what was said to it lately, kept by the one
    that calls this. Raises LeadsUnknown.

    A removed lead keeps its key, and may run any code. So what the caller
    says never speaks for it, and neither does a lead that only the caller
    names. This one starts from the lead that had the role as far as it knew
    before: itself, or the one that it handed the role to. That lead says that
    it serves, or which one it handed the role to, and so on. The list is that
    of the one that serves. When the role went to the caller, it is the list
    by which it went there.

    A lead can take the role without the one that had it. So every other lead
    on the list has to answer, and none may say that the role went on."""
    def ask(entry: dict) -> _Word:
        key = entry["lead_id"], entry["intermediate_sha256"], *entry["urls"]
        if key not in words:
            pki.ensure_lead_client(paths, ca, state.lead_id)
            words[key] = _word(paths, state, transport, entry)
        if isinstance(words[key], str):
            raise LeadsUnknown(words[key])
        return words[key]

    held, leader = _Word(state.serving, state.endpoints.epoch, state.roster), state.lead_id
    passed = set()
    while not held.serving and leader != caller:
        passed.add(leader)
        leader = held.leader["lead_id"]
        if leader is None or leader in passed:
            raise LeadsUnknown("the leads that this one knows do not say which one has the role")
        if leader != caller:
            held = ask(held.leader)
    others = {e["lead_id"]: e for e in held.leads}
    if leader == caller:
        said = ask(held.leader)
        if not said.serving:
            raise LeadsUnknown(f"lead {caller} says that it does not serve")
        # It may name the lead that took the role from it.
        others = {e["lead_id"]: e for e in said.leads} | others
    for lead_id, entry in others.items():
        if lead_id in (state.lead_id, leader, caller):
            continue
        word = ask(entry)
        if word.serving or (word.epoch > held.epoch and word.leader["lead_id"] != leader):
            raise LeadsUnknown(f"by the word of lead {lead_id}, the lead that has the role is not "
                               f"{leader}")
    return held.leads


#: How many nodes of each kind the record of a step-down lists (term_list);
#: the count of any beyond is kept.
TERM_LIST_MAX = 64


def verdict(state: roster.LeadState, entry: dict,
            answer: protocol.LeadStateResponse) -> str | None:
    """What this active lead does with another lead's answer: ``newer``
    (that lead took the role while this one was away: step down, as since
    the start), ``rule`` (two leads serve and each lists the other retired:
    this one's term began lower, roster.resolve_order: step down to it),
    ``keep`` (the same deadlock, and this one's term began higher: it keeps
    serving; the other steps down when it asks), ``refused`` (the same
    deadlock, which the rule cannot decide: :func:`unresolved` says why),
    ``stop`` (this lead replaced that one, outside that deadlock: nothing,
    as before this rule) or None
    (that lead does not lead). On any but a step-down, the check goes on
    to the next lead. A pure function of the two leads' fixed facts, so
    two leads deciding at once never both step down.

    The other lead's term is its own word (nothing in the answer is signed
    or pinned beyond its lead certificate), so a lead it names is stepped
    down to only when (rule_admits): its term began at or below its own
    list's epoch; that list is at most RETIRED_AHEAD_MAX above this lead's
    (a lead that took the role from this one's lineage started from a list
    it knew); and it is not the lead this one took the role from without
    it and still awaits (``unplanned.unconfirmed``: the lead most likely
    lost, its key with it). What a holder of another retired lead's key
    can still do: docs/fleet-reference.md, "Two leads that each list the
    other retired"."""
    if not (answer.serving and answer.role == "active"
            and answer.lead_id == entry["lead_id"]
            and answer.lead_endpoints.lead_id == answer.lead_id):
        return None
    retired_there = any(x.lead_id == state.lead_id and x.role == "retired"
                        for x in answer.leads)
    theirs = next((e for e in state.roster if e["lead_id"] == answer.lead_id), None)
    if theirs is not None and theirs["role"] == "retired":
        # This lead replaced that one: never the epoch rule (an old lead
        # caught up above must not take the role back that way). Only the
        # deadlock, and only when both know when their terms began;
        # otherwise ``stop``: as before this rule, the check ends here.
        if not retired_there:
            return "stop"
        if unresolved(state, answer) is not None:
            return "refused"
        mine = roster.resolve_order(state.active_since, state.lead_id)
        other = roster.resolve_order(answer.active_since_epoch, answer.lead_id)
        return "rule" if mine < other else "keep"
    if answer.lead_endpoints.epoch > state.endpoints.epoch or retired_there:
        return "newer"
    return None


#: Why two leads that each list the other retired do not resolve by
#: themselves (unresolved), as the log, `fleet status` and the doctor say it.
UNRESOLVED_TEXT = {
    "no_term_here": "this lead's term began before this release, so it does not know when",
    "no_term_there": "the other lead does not say when its term began: an older release, "
                     "or a term begun before this one",
    "term_above_list": "the other lead claims a term that began above its own lead list, "
                       "which no lead does",
    "list_far_above": "the other lead's list is more than 8 versions above this lead's, "
                      "more than a lead that took the role from this one's records publishes",
    "awaited": "the other lead is the one this lead took the role from without it, and "
               "it has not said it stepped down: this lead never steps down to it",
    "refused": "its answer did not pass this lead's checks (a roster that gives a lead "
               "this one knows another signing certificate, or none): this lead's log "
               "says which",
}


def unresolved(state: roster.LeadState, answer: protocol.LeadStateResponse) -> str | None:
    """In the deadlock (each lists the other retired, both serve), why the
    rule cannot decide it, or None when it can: ``no_term_here`` (this
    lead's term began before this release), ``no_term_there`` (the other
    sends none: an older release, or a term begun before it),
    ``term_above_list`` (the other's term above its own list),
    ``list_far_above`` (its list more than RETIRED_AHEAD_MAX above this
    lead's), ``awaited`` (the lead this one took the role from without it
    and still awaits). Each is two leads serving that only a person can
    settle: check_once records it (``two_leads``). The bounds are checked
    only when this lead's term began lower (it would step down): one whose
    term began later keeps the role whatever the other claims."""
    if state.active_since is None:
        return "no_term_here"
    since = answer.active_since_epoch
    if since is None:
        return "no_term_there"
    if (roster.resolve_order(state.active_since, state.lead_id)
            > roster.resolve_order(since, answer.lead_id)):
        return None  # this lead keeps the role: the bounds guard only a step-down
    if since < 1 or since > answer.lead_endpoints.epoch:
        return "term_above_list"
    if answer.lead_endpoints.epoch - state.endpoints.epoch > roster.RETIRED_AHEAD_MAX:
        return "list_far_above"
    if answer.lead_id in ((state.unplanned or {}).get("unconfirmed") or []):
        return "awaited"
    return None


def term_list(registry: Registry, state: roster.LeadState) -> dict:
    """What this lead did during its term as the active lead (since its
    ``promoted_at``; its whole registry for a lead that never took the role
    over): the nodes it enrolled and those an operator revoked here. Kept
    in the step-down's record (`fleet status`, the doctor), so it is known
    on this side even when the other lead cannot take the registry digest
    (an older release)."""
    since = state.promoted_at or 0
    enrolled, revoked = [], []
    for n in registry.nodes():
        if int(n.get("enrolled_at") or 0) >= since:
            enrolled.append({"node_id": n["node_id"], "node_name": n["node_name"],
                             "state": n["state"]})
        if (n.get("state") == "revoked" and n.get("state_reason") == "operator"
                and int(n.get("state_at") or 0) >= since):
            revoked.append({"node_id": n["node_id"], "node_name": n["node_name"]})
    return {"since": roster._rfc(since) if since else None,
            "enrolled": enrolled[:TERM_LIST_MAX],
            "enrolled_not_listed": max(len(enrolled) - TERM_LIST_MAX, 0),
            "revoked": revoked[:TERM_LIST_MAX],
            "revoked_not_listed": max(len(revoked) - TERM_LIST_MAX, 0)}


def _digest(registry: Registry) -> tuple | None:
    """Every node of this registry, as LeadStateRequest.registry sends it;
    None when there are more than REGISTRY_DIGEST_MAX (then none is sent,
    and the record says so). An entry the other lead cannot validate is
    dropped and counted there."""
    nodes = registry.nodes()
    if len(nodes) > protocol.REGISTRY_DIGEST_MAX:
        return None
    return tuple(protocol.RegistryEntry(node_id=n["node_id"], state=n["state"],
                                        node_name=n["node_name"],
                                        site_name=n.get("site_name"))
                 for n in nodes)


def _revoked_here(registry: Registry) -> tuple:
    """Every node an operator revoked on this lead (newest 4096): sent with
    stepped_down, so the new lead applies those it does not know of."""
    rows = [n for n in registry.nodes() if n.get("state") == "revoked"
            and n.get("state_reason") == "operator" and n.get("state_at")]
    rows.sort(key=lambda n: n["state_at"], reverse=True)
    return tuple(protocol.RevokedNode(node_id=n["node_id"],
                                      revoked_at=roster._rfc(n["state_at"]))
                 for n in rows[:4096])


def check_once(paths: LeadPaths, state: roster.LeadState, ca: pki.CA, registry: Registry,
               transport: Transport, own_urls: tuple[str, ...] = (),
               store=None) -> str | None:
    """Ask each other lead once; step down when one leads with a newer list.
    Returns the lead id this lead stepped down for, or None. Also on an
    active lead that a probe already superseded: it learns by whom."""
    seen: dict[str, dict] = {}
    try:
        if state.role != "active":
            return None
        others = [e for e in state.roster if e["lead_id"] != state.lead_id]
        if not others:
            return None
        pki.ensure_lead_client(paths, ca, state.lead_id)
        tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
                  pins=tuple(e["intermediate_sha256"] for e in state.roster))
        # Its own addresses, never one the roster gives to another lead: a
        # setting that names it (v2.66.0's `fleet join --self`) would have
        # this lead skip that lead, and never learn it was replaced. Whatever
        # filtered own_urls before (lead.own_settings), this holds here.
        mine = ({roster.url_key(u) for u in own_urls}
                - roster.others_url_keys(state.roster, state.lead_id))
        return _scan(paths, state, registry, transport, others, mine, tls, store, seen)
    finally:
        # Every way out, a failure included: what this check saw, nothing
        # older (a check that saw nothing clears the record).
        _note_two_leads(state, seen)


def _note_two_leads(state: roster.LeadState, seen: dict[str, dict]) -> None:
    """What this check saw of other leads that also serve, each listing
    this one retired (``LeadState.two_leads``, for `fleet status` and the
    doctor): replaced at each check, so it goes once that lead stops
    serving, steps down, or this one does. ``since``: when it was first
    seen, kept across checks."""
    with state._lock:
        before = {t["lead_id"]: t for t in state.two_leads or []}
        state.two_leads = [dict(t, since=(before.get(k) or {}).get("since", t["since"]))
                           for k, t in sorted(seen.items())] if state.role == "active" else []


def _scan(paths, state, registry, transport, others, mine, tls, store, seen):
    for e in others:
        for url in e["urls"]:
            if roster.url_key(url) in mine:
                continue
            answer = _ask(transport, url, tls, _request(state))
            if answer is None:
                continue
            what = verdict(state, e, answer)
            if what in ("keep", "refused"):
                why = "keep" if what == "keep" else unresolved(state, answer)
                seen[answer.lead_id] = {
                    "lead_id": answer.lead_id, "why": why, "since": protocol.now_rfc3339(),
                    "own": state.active_since, "theirs": answer.active_since_epoch,
                    "own_epoch": state.endpoints.epoch,
                    "their_epoch": answer.lead_endpoints.epoch}
                if roster._once(state, answer.lead_id, hash(why) % 10**9):
                    if what == "keep":
                        log.error("lead %s also serves as this fleet's lead, and each lead "
                                  "lists the other retired; this lead's term began later "
                                  "(lead list epoch %d, the other's %d): it keeps the role, "
                                  "and the other steps down when it asks (docs/fleet.md, "
                                  "\"Two leads serve\")", answer.lead_id, state.active_since,
                                  answer.active_since_epoch)
                    else:
                        log.error("lead %s also serves as this fleet's lead, and each lead "
                                  "lists the other retired; this does not resolve by itself "
                                  "(%s): two leads serve until a person acts (docs/fleet.md, "
                                  "\"Two leads serve\")", answer.lead_id, UNRESOLVED_TEXT[why])
                break  # the next lead: another may still be the one to step down to
            if what in ("stop", None):
                break  # this lead answered and is not one to step down to: the next one
            before = state.endpoints.epoch
            term = term_list(registry, state)
            leads = [protocol.encode(x) for x in answer.leads]
            if not roster.step_down(paths, state, leads,
                                    protocol.encode(answer.lead_endpoints), answer.lead_id,
                                    protocol.now_rfc3339(),
                                    rule={"theirs": answer.active_since_epoch}
                                    if what == "rule" else None, term=term):
                if what == "rule":
                    # The rule says step down, and step_down refused the
                    # answer (it logs why, once): two leads serve still.
                    seen[answer.lead_id] = {
                        "lead_id": answer.lead_id, "why": "refused",
                        "since": protocol.now_rfc3339(), "own": state.active_since,
                        "theirs": answer.active_since_epoch,
                        "own_epoch": state.endpoints.epoch,
                        "their_epoch": answer.lead_endpoints.epoch}
                break  # refused: the next lead
            _retire_here(registry, store)
            # Tell the new lead (it warns until then); a lost answer is
            # harmless: it keeps warning, and the doctor says what to do.
            if not _tell(paths, state, transport, url, tls, registry, before):
                log.warning("lead %s did not answer this lead's step-down notice; it is sent "
                            "again until it does (it keeps warning meanwhile)", answer.lead_id)
            return answer.lead_id
    return None


def _tell(paths: LeadPaths, state: roster.LeadState, transport: Transport, url: str,
          tls: Tls, registry: Registry, before: int) -> bool:
    """The ``stepped_down`` notice: the revocations made here and this
    registry's digest (when it fits), with the epoch this lead published
    before it stepped down (``published_epoch``: the new lead publishes
    above it, so probes still holding this lead's list take the new
    lead's). The record says what became of it, only from an answer: no
    answer leaves it ``pending``, and the notice is sent again
    (retry_notice). True when the new lead answered."""
    revoked = _revoked_here(registry)
    digest = _digest(registry)
    request = _request(state, stepped_down=True, revoked=revoked, registry=digest or (),
                       published=before)
    sent = "sent"
    if digest is None:
        sent = "too_many"
    elif len(protocol.encode_json(request).encode()) > protocol.MAX_BODY_BYTES:
        request = _request(state, stepped_down=True, revoked=revoked, published=before)
        sent = "too_large"
    if sent != "sent" and roster._once(state, "notice-digest", 0):
        log.warning("this lead's registry is too large to send to the lead it stepped down "
                    "to (%s): compare 'smoking-pi fleet nodes' on both leads",
                    "more than %d nodes" % protocol.REGISTRY_DIGEST_MAX
                    if sent == "too_many" else "over the request size limit")
    answer = _ask(transport, url, tls, request)
    if answer is None:
        return False
    if answer.stepped_down_confirmed is None:
        # An older release: it confirms a lead it awaits, says nothing, and
        # never compares a digest.
        notice, kept = "older_release", "not_taken"
    elif answer.stepped_down_confirmed:
        notice = "confirmed"
        kept = sent if sent != "sent" else ("kept" if answer.registry_kept else "not_kept")
    else:
        notice, kept = "not_awaited", "not_taken" if sent == "sent" else sent
    roster.note_notice(paths, state, notice=notice, digest=kept)
    if notice != "confirmed":
        log.warning("lead %s answered this lead's step-down notice but %s: compare "
                    "'smoking-pi fleet nodes' on both leads (docs/fleet.md, \"Two leads "
                    "serve\")", answer.lead_id,
                    "runs an older release, which neither confirms it nor compares this "
                    "lead's registry" if notice == "older_release" else
                    "was not waiting for this lead, so it took none of it")
    return True


def retry_notice(paths: LeadPaths, state: roster.LeadState, ca: pki.CA, registry: Registry,
                 transport: Transport) -> bool:
    """A lead that stepped down and has no answer to its notice yet (lost,
    the new lead unreachable, this lead restarted before it was sent):
    send it again to the lead it stepped down to, at each of its URLs.
    True once that lead answered."""
    if not roster.notice_pending(state):
        return True
    rec = state.stepped_down or {}
    entry = next((e for e in state.roster if e["lead_id"] == rec.get("lead_id")), None)
    if entry is None:
        # That lead is no longer in this lead's roster (removed since): no
        # one to tell. Recorded, and the tries stop.
        roster.note_notice(paths, state, notice="lead_gone")
        log.warning("lead %s, which this lead stepped down to, is no longer in its roster: "
                    "the step-down notice is not sent again; compare 'smoking-pi fleet "
                    "nodes' on the leads", rec.get("lead_id"))
        return True
    pki.ensure_lead_client(paths, ca, state.lead_id)
    tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
              pins=tuple(e["intermediate_sha256"] for e in state.roster))
    before = int(rec.get("from_epoch") or state.endpoints.epoch)
    for url in entry["urls"]:
        if _tell(paths, state, transport, url, tls, registry, before):
            return True
    return False


def _retire_here(registry: Registry, store) -> None:
    """What a lead that handed over does, for one that stepped down: its
    stores close (the write tokens go, buckets and data stay) and its
    registry refuses writes."""
    try:
        registry.retire_and_snapshot()
        closed = registry.close_all_stores()
        if closed:
            log.warning("stepped down: %d probe store(s) closed here (their data stays)",
                        closed)
        if store is not None and store.configured and store.ready():
            store.flush_deletions()
    except Exception as err:  # the next start finishes it (lead.build)
        log.warning("stepped down, but closing the stores failed (%s); the next start "
                    "closes them", type(err).__name__)


#: The longest wait between two tries of a step-down notice with no answer.
NOTICE_RETRY_MAX = 3600


def check_loop(paths: LeadPaths, state: roster.LeadState, ca: pki.CA, registry: Registry,
               stop: threading.Event, own_urls: tuple[str, ...] = (), store=None,
               transport: Transport | None = None, every: float = CHECK_SECONDS) -> None:
    """In a lead's process: check_once at start and every ``every`` seconds
    while it is the active lead (serving or superseded); then, once it
    stepped down, its notice again until the new lead answers (retry_notice:
    ``every``, doubling, at most NOTICE_RETRY_MAX apart; the record keeps it
    pending across restarts). Never raises."""
    transport = transport or HttpsTransport(timeout=TIMEOUT_SECONDS)
    tries = 0
    while True:
        wait = every
        try:
            if state.role == "active":
                check_once(paths, state, ca, registry, transport, own_urls, store)
            elif roster.notice_pending(state):
                if not retry_notice(paths, state, ca, registry, transport):
                    tries += 1
                    wait = min(every * 2 ** min(tries, 12), NOTICE_RETRY_MAX)
        except Exception as err:  # the check must never stop the lead
            log.warning("asking the other leads failed (%s)", type(err).__name__)
        if (state.role != "active" and not roster.notice_pending(state)) or stop.wait(wait):
            return
