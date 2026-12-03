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

from . import pki, protocol, roster
from .layout import LeadPaths
from .registry import Registry
from .transport import HttpsTransport, Tls, Transport, TransportError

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
    serving; the other steps down when it asks), ``stop`` (this lead
    replaced that one, outside that deadlock, without both terms known, or
    the answer fails a bound below: nothing, as before this rule) or None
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
        if (not retired_there or state.active_since is None
                or answer.active_since_epoch is None
                or not roster.rule_admits(state, answer.lead_id, answer.active_since_epoch,
                                          answer.lead_endpoints.epoch)):
            return "stop"
        mine = roster.resolve_order(state.active_since, state.lead_id)
        other = roster.resolve_order(answer.active_since_epoch, answer.lead_id)
        return "rule" if mine < other else "keep"
    if answer.lead_endpoints.epoch > state.endpoints.epoch or retired_there:
        return "newer"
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
    if state.role != "active":
        return None
    others = [e for e in state.roster if e["lead_id"] != state.lead_id]
    if not others:
        return None
    pki.ensure_lead_client(paths, ca, state.lead_id)
    tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
              pins=tuple(e["intermediate_sha256"] for e in state.roster))
    mine = {u.rstrip("/") for u in own_urls}
    for e in others:
        for url in e["urls"]:
            if url.rstrip("/") in mine:
                continue
            answer = _ask(transport, url, tls, _request(state))
            if answer is None:
                continue
            what = verdict(state, e, answer)
            if what == "keep":
                if roster._once(state, answer.lead_id, -answer.active_since_epoch):
                    log.error("lead %s also serves as this fleet's lead, and each lead lists "
                              "the other retired; this lead's term began later (lead list "
                              "epoch %d, the other's %d): it keeps the role, and the other "
                              "steps down when it asks (docs/fleet.md, \"Two leads serve\")",
                              answer.lead_id, state.active_since, answer.active_since_epoch)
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
                return None
            _retire_here(registry, store)
            # Tell the new lead (it warns until then); a lost answer is
            # harmless: it keeps warning, and the doctor says what to do.
            _tell(paths, state, transport, url, tls, registry, before)
            return answer.lead_id
    return None


def _tell(paths: LeadPaths, state: roster.LeadState, transport: Transport, url: str,
          tls: Tls, registry: Registry, before: int) -> None:
    """The ``stepped_down`` notice: the revocations made here and this
    registry's digest (when it fits), with the epoch this lead published
    before it stepped down (``published_epoch``: the new lead publishes
    above it, so probes still holding this lead's list take the new
    lead's)."""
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
    if sent != "sent":
        log.warning("this lead's registry is too large to send to the lead it stepped down "
                    "to (%s): compare 'smoking-pi fleet nodes' on both leads",
                    "more than %d nodes" % protocol.REGISTRY_DIGEST_MAX
                    if sent == "too_many" else "over the request size limit")
    roster.note_digest(paths, state, sent)
    _ask(transport, url, tls, request)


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


def check_loop(paths: LeadPaths, state: roster.LeadState, ca: pki.CA, registry: Registry,
               stop: threading.Event, own_urls: tuple[str, ...] = (), store=None,
               transport: Transport | None = None, every: float = CHECK_SECONDS) -> None:
    """In a serving lead's process: check_once at start and every ``every``
    seconds while it is the active lead (serving or superseded). Never raises."""
    transport = transport or HttpsTransport(timeout=TIMEOUT_SECONDS)
    while True:
        try:
            if state.role == "active":
                check_once(paths, state, ca, registry, transport, own_urls, store)
        except Exception as err:  # the check must never stop the lead
            log.warning("asking the other leads failed (%s)", type(err).__name__)
        if state.role != "active" or stop.wait(every):
            return
