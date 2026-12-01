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


def _request(state: roster.LeadState, stepped_down: bool = False, revoked: tuple = ()):
    return protocol.LeadStateRequest(
        protocol=protocol.PROTOCOL_MAX, protocol_min=protocol.PROTOCOL_MIN,
        lead_id=state.lead_id, held_epoch=state.endpoints.epoch, stepped_down=stepped_down,
        revoked=revoked)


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
            retired_there = any(x.lead_id == state.lead_id and x.role == "retired"
                                for x in answer.leads)
            if not (answer.serving and answer.role == "active"
                    and answer.lead_id == e["lead_id"]
                    and answer.lead_endpoints.lead_id == answer.lead_id
                    and (answer.lead_endpoints.epoch > state.endpoints.epoch
                         or retired_there)):
                break  # this lead answered and does not lead: the next one
            leads = [protocol.encode(x) for x in answer.leads]
            if not roster.step_down(paths, state, leads,
                                    protocol.encode(answer.lead_endpoints), answer.lead_id,
                                    protocol.now_rfc3339()):
                return None
            _retire_here(registry, store)
            # Tell the new lead (it warns until then); a lost answer is
            # harmless: it keeps warning, and the doctor says what to do.
            _ask(transport, url, tls, _request(state, stepped_down=True,
                                               revoked=_revoked_here(registry)))
            return answer.lead_id
    return None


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
