"""``python -m fleet.promote``: this standby (or a retired lead moving back)
takes the fleet's lead role from the active lead (docs/fleet.md, "Moving
the lead"; docs/fleet-reference.md, "Moving the lead role").

Run by ``smoking-pi fleet lead promote`` in the fleet image, in the
``fleet-lead`` volume, with this lead's service stopped (so the two never
write fleet.json or the registry at once).

1. This lead's fleet.json says what it is: already ``active`` (done: the
   command only finishes its own steps), ``standby`` or ``retired`` (go
   on), anything else (refused).
2. ``POST /fleet/lead/handover`` to the active lead, over mTLS with this
   lead's client certificate. The active lead retires in one write and
   answers the final registry copy with the new lead list (epoch N+1,
   ``current`` = this lead). Sent again, the same request gets the same
   answer: a lost answer, or a crash anywhere below, is mended by running
   this again.
3. The copy is checked (this fleet, this lead active in its roster, a
   higher epoch) and imported into this lead's registry (nodes, sites,
   certificates and revocations, instances; a new store id; a seed hint
   per probe: copy from when it joined, minus FLEET_STORE_SEED_DAYS).
4. fleet.json is written last, in one atomic write: the roster and the
   list from the copy. From here this lead is the active one.

Output: sentences on stderr, one JSON object on stdout (no secret). Exit 0
promoted (or already), 1 refused or failed (the line says whether the old
lead already handed over).

``python -m fleet.promote --old-lead-gone [--confirm FLEET-NAME]`` takes
the role WITHOUT the active lead, which must be gone (docs/fleet.md, "When
the lead is lost"; promote_unplanned). Without ``--confirm`` it only says
what it would do (``preview``); with it, the fleet's name typed by a person.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any, Callable

from cryptography import x509

from . import pki, protocol, roster, settings, statefile
from . import store as store_mod
from .layout import LeadPaths, lead_paths
from .lead import open_state, read_fleet
from .registry import keeps_history
from .standby import SNAPSHOT_MAX_BYTES, StandbyFailed, valid_snapshot
from .stepdown import _ask, _request, retry_notice
from .transport import NO_ANSWER_KINDS, HttpsTransport, Tls, Transport, TransportError


def _answer(paths, fleet: dict, me: str, held: protocol.LeadEndpoints, transport: Transport,
            mine: set[str]) -> tuple[dict, str]:
    request = protocol.LeadHandoverRequest(
        protocol=protocol.PROTOCOL_MAX, protocol_min=protocol.PROTOCOL_MIN, lead_id=me,
        held_epoch=held.epoch)
    tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
              pins=tuple(held.lead_intermediates))
    body = protocol.encode_json(request).encode()
    order = [held.current] + [u for u in held.urls if u != held.current]
    tried: list[str] = []
    for url in order:
        if url.rstrip("/") in mine:
            continue
        try:
            status, data = transport.request("POST", url.rstrip("/") +
                                             protocol.LEAD_HANDOVER_PATH, body, tls)
        except TransportError as err:
            tried.append(f"{url}: {err.reason}")
            continue
        if status == 200 and len(data) <= SNAPSHOT_MAX_BYTES:
            try:
                return json.loads(data), url
            except ValueError:
                tried.append(f"{url}: not JSON")
                continue
        try:
            code = json.loads(data).get("code")
        except (ValueError, AttributeError):
            code = None
        if status == 503 and code == "unavailable":
            raise StandbyFailed(
                "busy",
                f"The lead at {url} was busy (its records were locked by another task) and "
                "could not finish the handover. It may already have retired: run "
                "'smoking-pi fleet lead promote' again (safe at every step); probes keep "
                "their data queued meanwhile.")
        if status == 403 and code == "lead_removed":
            roster.mark_removed(paths, None, held.lead_id, protocol.now_rfc3339())
            raise StandbyFailed(
                "removed", f"{url} says this lead was removed from the fleet's leads: it "
                "takes no role. Nothing changed (smoking-pi fleet lead leave turns it off).")
        if status == 401:
            raise StandbyFailed(
                "refused",
                f"{url} refused this lead: it is not a standby or retired lead of that "
                "lead's roster (removed?). Nothing changed.")
        tried.append(f"{url}: HTTP {status}" + (f" ({code})" if code else ""))
    raise StandbyFailed(
        "unreachable",
        "No lead handed over (" + "; ".join(tried or ["no other lead in the list"]) + "). "
        "Nothing changed: this Pi is still what it was. Is the active lead running and "
        "reachable from here? (Taking over from a lead that is gone is not built yet.)")


def _deliver_notice(paths, fleet: dict, me: str, entry: dict, leads: list[dict],
                    held: protocol.LeadEndpoints, ca, registry, transport: Transport,
                    say: Callable[[str], None]) -> None:
    """This lead stepped down (it came back after another took the role
    without it) and the lead it stepped down to has not answered its notice
    yet (``stepped_down.notice`` pending: it was unreachable, or this lead's
    service was stopped before the next try). The planned move drops the
    ``stepped_down`` record, and with it the tries (stepdown.retry_notice),
    so that lead would await this one (``unplanned.unconfirmed``) for good.
    The notice goes first, exactly as the service sends it. Not delivered,
    to the active lead the move asks next: refused, nothing changed (the
    handover would not reach it either). To a lead that is no longer the
    active one: said, and the move goes on (it serves no probe)."""
    rec = fleet.get("stepped_down")
    if not isinstance(rec, dict) or rec.get("notice") != "pending":
        return
    state = roster.LeadState(lead_id=me, role=entry["role"], endpoints=held, roster=leads,
                             roster_ids=frozenset(e["lead_id"] for e in leads),
                             stepped_down=dict(rec))
    if retry_notice(paths, state, ca, registry, transport):
        return
    to = str(rec.get("lead_id") or "")
    target = next((e for e in leads if e["lead_id"] == to), {})
    about = roster.lead_described(dict(target, lead_id=to)) if to else "the other lead"
    if target.get("role") == "active":
        raise StandbyFailed(
            "notice_pending",
            f"This Pi stepped down to {about} and has not been able to tell it so yet; "
            "the move would drop that notice, and that lead would await it for good. It "
            "did not answer now either. Nothing changed: run 'smoking-pi fleet lead "
            "promote' again once it answers.")
    say(f"This Pi stepped down to {about}, which did not answer that notice and is no "
        "longer the active lead: it is not sent again ('smoking-pi doctor' there may "
        "still say it awaits this lead).")


def promote(cfg: settings.Settings, paths: LeadPaths, transport: Transport,
            say: Callable[[str], None], now: Callable[[], float] = time.time) -> dict:
    fleet = read_fleet(paths)
    if not isinstance(fleet, dict):
        raise StandbyFailed("no_lead_state", "This Pi has no usable lead state: it is not a "
                            "standby of a fleet. Nothing changed.")
    me = str(fleet.get("lead_id", ""))
    if isinstance(fleet.get("removed"), dict):
        raise StandbyFailed("removed", "The active lead said this lead was removed from the "
                            f"fleet (at {fleet['removed'].get('at')}): it takes no role. "
                            "Nothing changed.")
    try:
        leads = roster.roster_of(fleet) or []
        held = roster._held_list(fleet)
    except roster.RosterError:
        raise StandbyFailed("corrupt", "This Pi's fleet.json is unusable. Nothing "
                            "changed.") from None
    entry = next((e for e in leads if e["lead_id"] == me), None)
    if entry is None or held is None:
        raise StandbyFailed("not_standby", "This Pi is not in its fleet's roster. Nothing "
                            "changed.")
    if entry["role"] == "active" and not fleet.get("superseded"):
        return {"promoted": True, "already": True, "epoch": held.epoch,
                "urls": list(entry["urls"]), "lead_id": me}
    if entry["role"] not in ("standby", "retired") or fleet.get("superseded"):
        raise StandbyFailed("not_standby", f"This Pi's role is {entry['role']}: only a "
                            "standby, or a retired lead moving back, takes the role. Nothing "
                            "changed.")
    ca, registry, problem = open_state(paths)
    if problem is not None:
        raise StandbyFailed("ca_broken", f"This Pi's lead state is broken ({problem}). "
                            "Nothing changed.")
    pki.ensure_lead_client(paths, ca, me)
    _deliver_notice(paths, fleet, me, entry, leads, held, ca, registry, transport, say)
    mine = {u.rstrip("/") for u in entry["urls"]}
    data, url = _answer(paths, fleet, me, held, transport, mine)
    say(f"The lead at {url} handed over: it is retired now, and serves no probe until this "
        "Pi finishes. If anything below fails, run 'smoking-pi fleet lead promote' again.")
    try:
        new_list = protocol.decode(protocol.LeadEndpoints, data.get("lead_list"))
        new_roster = roster.roster_of({"leads": data.get("leads")}) or []
    except (protocol.ValidationError, roster.RosterError):
        raise StandbyFailed("bad_answer", "The handover's answer is not usable. The old lead "
                            "has retired: run 'smoking-pi fleet lead promote' again.") from None
    mine_now = next((e for e in new_roster if e["lead_id"] == me), None)
    if (not valid_snapshot(data, str(fleet["fleet_id"])) or mine_now is None
            or mine_now["role"] != "active" or new_list.lead_id != me
            or new_list.epoch <= held.epoch or "handover" not in data):
        raise StandbyFailed("bad_answer", "The handover's answer does not make this Pi the "
                            "lead. The old lead may have retired: run 'smoking-pi fleet lead "
                            "promote' again.")
    seed_days = store_mod.load_config().seed_days
    count = registry.import_snapshot(data["registry"], seed_days, int(now()),
                                     skip=cfg.node_id or None)
    old_id = str(data["handover"].get("from_lead_id") or "")
    old = next((e for e in new_roster if e["lead_id"] == old_id), {})
    out = dict(fleet, leads=new_roster, lead_list=protocol.encode(new_list),
               promoted_at=protocol.now_rfc3339(), handover_from=old_id or None)
    out.setdefault("led_at", out["promoted_at"])
    out["active_since"] = roster.term_start(new_list.epoch, out["promoted_at"])
    # ``stepped_down`` too: a lead that stepped down, then took the role back
    # by this move, leads again, and the doctor reads that record as "this
    # lead stepped down" for as long as it stays.
    for gone in ("superseded", "retired_at", "stepped_down"):
        out.pop(gone, None)
    # The commit point: one atomic write. Before it this lead is what it was
    # (and running this again finishes the job); after it, the active lead.
    statefile.write_bytes(paths.fleet, (json.dumps(out, indent=1) + "\n").encode(), 0o644)
    registry.mirror_epoch(new_list.epoch, tuple(mine_now["urls"]), new_list.lead_mode)
    return {"promoted": True, "already": False, "epoch": new_list.epoch, "lead_id": me,
            "urls": list(mine_now["urls"]), "nodes": count,
            "old_lead": roster.lead_about(dict(old, lead_id=old_id))}


# ---------------------------------------------------------------------------
# The history that does not follow the role
# ---------------------------------------------------------------------------


def _named(probes: list[dict], more: int = 0) -> str:
    return (", ".join(f"{p['node_name']} ({p['node_id'][:8]})" for p in probes)
            + (f" and {more} more" if more else ""))


def history_left(nodes: list[dict], where: str, more: int = 0) -> tuple[list[str], list[str]]:
    """Whose history would stay at ``where`` (each ``nodes`` entry an active
    probe of that lead, with its ``keeps_history``): what is known, about
    those that keep no measurements, and what that lead cannot tell."""
    gone = [n for n in nodes if n.get("keeps_history") is False]
    unsure = [n for n in nodes if n.get("keeps_history") is None]
    # ``more`` is the tail of a list sorted with the known ones first.
    more, more_unsure = (0, more) if unsure else (more, 0)
    known, unknown = [], []
    if gone:
        known.append(f"{len(gone) + more} probe(s) keep no measurements of their own: "
                     f"{_named(gone, more)}. What they sent to {where} is only there, unless this "
                     "Pi copied it: this Pi gets what they measure from the move on. While that "
                     "lead answers, 'smoking-pi fleet lead copy-history' here brings the rest, "
                     "before or after the move. Nothing is deleted: keep that lead's InfluxDB "
                     "and its disk until that copy is done.")
    if unsure:
        unknown.append(f"{where} has had no report yet from {_named(unsure, more_unsure)}: if one keeps no "
                       "measurements of its own (a probe with no store), its history is there "
                       "too.")
    return known, unknown


def plan(paths: LeadPaths, transport: Transport) -> dict:
    """What the planned move would leave behind, asked of the active lead
    (``POST /fleet/lead/state``, which changes nothing) before it is asked to
    hand over. ``risks``: to be accepted first. ``notes``: said only, when
    it cannot be known, and once that lead has already retired (a move being
    finished). Raises StandbyFailed only for an unusable state here."""
    fleet = read_fleet(paths)
    try:
        leads = roster.roster_of(fleet) if isinstance(fleet, dict) else None
        held = roster._held_list(fleet) if leads else None
    except roster.RosterError:
        leads = held = None
    if not leads or held is None:
        raise StandbyFailed("corrupt", "This Pi's fleet.json is unusable.")
    me = str(fleet.get("lead_id", ""))
    old = next((e for e in leads if e["role"] == "active" and e["lead_id"] != me), None)
    out: dict = {"risks": [], "notes": [], "old_lead": roster.lead_about(old) if old else None}
    if old is None:
        return out
    ca, _registry, problem = open_state(paths)
    if problem is not None:
        raise StandbyFailed("ca_broken", f"This Pi's lead state is broken ({problem}).")
    pki.ensure_lead_client(paths, ca, me)
    tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
              pins=tuple(e["intermediate_sha256"] for e in leads))
    state = roster.LeadState(lead_id=me, role="standby", endpoints=held)
    about = roster.lead_described(old)
    answer = next((a for u in old["urls"]
                   if (a := _ask(transport, u, tls, _request(state))) is not None), None)
    if answer is None or answer.no_store_probes is None:
        out["notes"] = [(f"{about} did not answer which" if answer is None else
                         f"{about} runs a release that does not say which")
                        + " probes keep no measurements of their own. If one does (smoking-pi "
                          "role probe --no-store on it), its history up to the move is only on "
                          "that lead: keep that lead's InfluxDB and its disk until 'smoking-pi "
                          "fleet lead copy-history' brought it here."]
        return out
    known, unknown = history_left([protocol.encode(p) for p in answer.no_store_probes],
                                  about, answer.no_store_probes_not_listed or 0)
    if answer.role == "active":
        return dict(out, risks=known, notes=unknown)
    return dict(out, notes=known + unknown)


# ---------------------------------------------------------------------------
# Without the old lead (--old-lead-gone)
# ---------------------------------------------------------------------------

#: How long the old lead's addresses are given to answer before it counts as
#: gone (each URL, once).
GONE_TIMEOUT_SECONDS = 5


#: Records older than this are a risk to accept (`--accept-risk`; the
#: doctor's own threshold for "the lead looks gone", FLEET_LEAD_GONE_AFTER).
OLD_RECORDS_SECONDS = 3600


#: Said with every risk of the kind: why accepting it is serious.
TWO_LEADS = ("If the lead is in fact alive, the fleet will have two leads, and its probes "
             "will be split between them until one steps down.")


def peer_category(peer, gone: dict, leads: list[dict], root) -> tuple[str, str]:
    """Decide from the certificates a peer actually presented (a
    transport.Peer read without trusting it) whether it is a lead of this
    fleet. ``lead``: a presented certificate is a roster lead's signing
    certificate, or was issued by one (checked with that certificate, itself
    issued by the fleet's root). ``not_lead``: a chain was read and none of
    it is under any lead of the roster (whose signing certificate this Pi
    holds for the lead in question), or a plain HTTP server answers instead
    of TLS. ``unsure``: nothing could be read (an EOF, a reset, an alert: a
    lead restarting or overloaded looks like this), or this Pi cannot check
    the old lead's signing certificate."""
    if peer is None or peer.kind == "none":
        return ("unsure", "nothing of its certificates could be read"
                + (f" ({peer.detail})" if peer is not None and peer.detail else ""))
    if peer.kind == "http":
        return ("not_lead", "a plain HTTP server answers there, not TLS")
    certs = []
    for der in peer.certs:
        try:
            certs.append(x509.load_der_x509_certificate(der))
        except ValueError:
            continue
    if not certs:
        # A handshake with no certificate read (or none that parses) says
        # nothing about who is there.
        return ("unsure", "it presented no certificate this Pi could read")
    known_sha = {e["intermediate_sha256"]: e["lead_id"] for e in leads}
    inters: dict[str, Any] = {}
    for e in leads:
        try:
            inter = pki.load_cert(e.get("intermediate_pem") or "")
        except ValueError:
            continue
        if pki.verify_issued_by(inter, root):
            inters[e["lead_id"]] = inter
    for cert in certs:
        sha = pki.fingerprint(cert)
        if sha in known_sha:
            return ("lead", f"it presents lead {known_sha[sha]}'s signing certificate")
        for lead_id, inter in inters.items():
            if pki.verify_issued_by(cert, inter):
                return ("lead", f"its certificate was issued by lead {lead_id}'s signing "
                        "certificate")
    if gone["lead_id"] not in inters:
        return ("unsure", "its certificates do not include the old lead's signing "
                "certificate, and this Pi does not hold that certificate to check them")
    return ("not_lead", "its certificate was not issued by any lead of this fleet")


def _answers(transport: Transport, paths, url: str, gone: dict, leads: list[dict],
             root) -> tuple[str, str]:
    """What is at this lead URL: ("gone", kind) when nothing accepts a TCP connection
    (refused, no route, the connection attempt timed out:
    transport.NO_ANSWER_KINDS); otherwise (category, how). A timeout after
    the connection was accepted is never "gone": something is there (a lead
    that hangs, or a paused container behind a proxy), and what it presents
    decides, as for any other failure:
    ``lead`` (refused: the lead is alive), ``not_lead`` or ``unsure`` (risks).

    First the ordinary check, TLS against the fleet root: an HTTP answer
    means the peer's chain reached that root, a lead of this fleet. When it
    fails for any other reason (a certificate out of date, a chain without
    its intermediate, a TLS version or cipher it refuses, an EOF), the
    decision is made from what the peer actually presents (peer_category,
    over transport.peer), never from the failure's kind alone: a live lead
    with a TLS problem is still the lead. An unresolvable name is ``unsure``
    (this Pi's own resolver may be what is broken)."""
    try:
        status, _data = transport.request("GET", url.rstrip("/") + "/fleet/root", None,
                                          Tls(root=paths.root_cert))
    except TransportError as err:
        if err.reason in NO_ANSWER_KINDS:
            return ("gone", err.reason)
        if err.reason == "local_credentials":
            raise StandbyFailed("local_credentials", "This Pi's own lead certificates could "
                                "not be read, so it cannot tell whether the active lead "
                                "answers. Nothing changed.") from None
        if err.reason == "dns":
            return ("unsure", "its name does not resolve from this Pi (this Pi's own "
                              "resolver may be what is broken)")
        peer = transport.peer(url) if hasattr(transport, "peer") else None
        kind, how = peer_category(peer, gone, leads, root)
        if kind == "lead":
            how = f"{how}, though the TLS check failed ({err.reason})"
        return (kind, how)
    return ("lead", f"HTTP {status} over TLS with this fleet's certificates")


def _who_leads_per(transport: Transport, paths, me: str, leads: list[dict], url: str,
                   held_epoch: int) -> str | None:
    """The lead list's current URL as the lead at ``url`` holds it, if it tells."""
    tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
              pins=tuple(e["intermediate_sha256"] for e in leads))
    state = roster.LeadState(lead_id=me, role="standby", endpoints=protocol.LeadEndpoints(
        epoch=held_epoch, current=url, urls=(url,), lead_mode="node"))
    answer = _ask(transport, url, tls, _request(state))
    if answer is None:
        return None
    return (f"{answer.lead_endpoints.current} (lead {answer.lead_endpoints.lead_id}, epoch "
            f"{answer.lead_endpoints.epoch}; the lead at {url} is {answer.role})")


def _copy_facts(paths) -> dict | None:
    """The standby's copy loop as its running service last reported it."""
    read = statefile.read_object(paths.status)
    if not isinstance(read, dict):
        return None
    copy = (read.get("lead") or {}).get("copy")
    if not isinstance(copy, dict):
        return None
    return {k: copy.get(k) for k in ("state", "taken_at", "failures", "last_error")}


def _age_text(age: int | None) -> str:
    if age is None:
        return "of unknown age"
    hours, minutes = divmod(max(age, 0) // 60, 60)
    return (f"{hours} h {minutes} min old" if hours else f"{minutes} min old")


def _someone_leads(transport: Transport, paths, me: str, leads: list[dict], skip: str,
                   held_epoch: int) -> dict | None:
    """Another lead of the roster (not ``skip``, the one gone) that answers
    it already serves as the active lead: another standby took the role."""
    tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
              pins=tuple(e["intermediate_sha256"] for e in leads))
    state = roster.LeadState(lead_id=me, role="standby", endpoints=protocol.LeadEndpoints(
        epoch=held_epoch, current=leads[0]["urls"][0], urls=tuple(leads[0]["urls"]),
        lead_mode="node"))
    for e in leads:
        if e["lead_id"] in (me, skip):
            continue
        for url in e["urls"]:
            answer = _ask(transport, url, tls, _request(state))
            if answer is not None and answer.serving and answer.role == "active":
                return {"lead_id": answer.lead_id, "url": url,
                        "epoch": answer.lead_endpoints.epoch}
    return None


def promote_unplanned(cfg: settings.Settings, paths: LeadPaths, transport: Transport,
                      say: Callable[[str], None], confirm: str | None,
                      now: Callable[[], float] = time.time,
                      accept_risk: bool = False) -> dict:
    """Take the role without the active lead (docs/fleet.md, "When the lead
    is lost"). On a standby: from its last registry copy. On a retired lead
    whose successor is gone: from its own registry, as it was when it
    handed over. Refused when the active lead answers at any of its URLs
    (then the planned move is the way), when another lead already took the
    role, on anything but a standby or retired lead, and without a copy.
    Deletes nothing. Without ``confirm``: what it would do, nothing changed.
    With it (the fleet's name): the old lead is retired in this lead's
    roster (awaiting its confirmation), the epoch goes above every list
    this lead knows, and fleet.json is written last (the commit point)."""
    fleet = read_fleet(paths)
    if not isinstance(fleet, dict):
        raise StandbyFailed("no_lead_state", "This Pi has no usable lead state: it is not a "
                            "standby of a fleet (a probe, or a Pi on its own, cannot take a "
                            "lead role). Nothing changed.")
    me = str(fleet.get("lead_id", ""))
    try:
        leads = roster.roster_of(fleet) or []
        held = roster._held_list(fleet)
    except roster.RosterError:
        raise StandbyFailed("corrupt", "This Pi's fleet.json is unusable. Nothing "
                            "changed.") from None
    entry = next((e for e in leads if e["lead_id"] == me), None)
    if entry is None or held is None:
        raise StandbyFailed("not_standby", "This Pi is not in its fleet's roster: a lead on "
                            "its own has no other lead to take the role from. Nothing "
                            "changed.")
    if isinstance(fleet.get("removed"), dict):
        raise StandbyFailed("removed", "The active lead said this lead was removed from the "
                            f"fleet (at {fleet['removed'].get('at')}): it takes no role. "
                            "Nothing changed.")
    if entry["role"] == "active" and not fleet.get("superseded"):
        if isinstance(fleet.get("unplanned"), dict):
            return {"promoted": True, "already": True, "unplanned": True,
                    "epoch": held.epoch, "urls": list(entry["urls"]), "lead_id": me}
        raise StandbyFailed("is_active", "This Pi is the fleet's active lead: there is no "
                            "lead to replace. Nothing changed.")
    if entry["role"] not in ("standby", "retired") or fleet.get("superseded"):
        raise StandbyFailed("not_standby", f"This Pi's role is {entry['role']}: only a "
                            "standby, or a retired lead, takes the role. Nothing changed.")
    gone = next((e for e in leads if e["role"] == "active"), None)
    if gone is None or gone["lead_id"] == me:
        raise StandbyFailed("no_active", "This Pi's roster names no other active lead. "
                            "Nothing changed.")
    # The registry this lead would serve from, and as of when.
    if entry["role"] == "standby":
        snap = statefile.read_object(paths.snapshot)
        if not isinstance(snap, dict) or not valid_snapshot(snap, str(fleet["fleet_id"])):
            raise StandbyFailed(
                "no_copy", "This standby holds no usable copy of the active lead's registry "
                "(it never took one, or it is damaged): there is nothing to lead from. Restore "
                "the old lead's backup instead (docs/fleet.md, \"When the lead is lost\"). "
                "Nothing changed.")
        as_of, nodes = str(snap.get("taken_at") or ""), len(snap["registry"]["nodes"])
        their = {e.get("lead_id"): e for e in snap.get("leads") or [] if isinstance(e, dict)}
    else:
        snap = None
        as_of, their = str(fleet.get("retired_at") or ""), {}
    try:
        age = int(now() - protocol.parse_time(as_of).timestamp()) if as_of else None
    except ValueError:
        age = None
    pki_ok = open_state(paths)
    if pki_ok[2] is not None:
        raise StandbyFailed("ca_broken", f"This Pi's lead state is broken ({pki_ok[2]}). "
                            "Nothing changed.")
    ca, registry = pki_ok[0], pki_ok[1]
    pki.ensure_lead_client(paths, ca, me)
    # The roster with every signing certificate this Pi holds (a standby's
    # copy carries the active lead's).
    known = [dict(e, intermediate_pem=e.get("intermediate_pem")
                  or (their.get(e["lead_id"]) or {}).get("intermediate_pem")) for e in leads]
    risks: list[str] = []
    notes: list[str] = []
    for url in gone["urls"]:
        kind, how = _answers(transport, paths, url, gone, known, ca.root)
        if kind == "gone":
            if how == "connect_timeout":
                notes.append(f"nothing accepted a connection at {url} within "
                             f"{GONE_TIMEOUT_SECONDS} s: from here, a Pi that is off and a "
                             "firewall dropping this Pi's packets look the same. If the "
                             "old lead may be running behind such a firewall, stop it "
                             "first (unplug it).")
            continue
        if kind == "not_lead":
            risks.append(f"something answers at {url}, but it is not this fleet's lead "
                         f"({how}): the address may have gone to another device, or a proxy "
                         f"answers for it. {TWO_LEADS}")
            continue
        if kind == "unsure":
            risks.append(f"this Pi cannot tell whether the lead at {url} is alive: {how}. "
                         f"{TWO_LEADS}")
            continue
        real = _who_leads_per(transport, paths, me, leads, url, held.epoch)
        if real is not None and entry["role"] == "retired":
            raise StandbyFailed(
                "old_lead_answers",
                f"The lead this Pi handed over to answers at {url} ({how}), and says the "
                f"fleet's lead is now {real}. Nothing is lost: nothing changed here. To take "
                "the role back, ask that lead for it: run 'smoking-pi fleet lead promote' "
                "(without --old-lead-gone) once this Pi is a standby or retired lead of its "
                "roster.")
        raise StandbyFailed(
            "old_lead_answers",
            f"The active lead answers at {url} ({how}): it is not gone"
            + (f"; it says the fleet's lead is {real}" if real else "") + ". Use the planned "
            "move, 'smoking-pi fleet lead promote' without --old-lead-gone (it hands over "
            "everything; this would lose what it did since the copy). If it answers but is "
            "broken, fix it, or stop it (smoking-pi disable fleet-lead there, or unplug it): "
            "once nothing answers at its addresses, this works. Nothing changed.")
    other = _someone_leads(transport, paths, me, leads, gone["lead_id"], held.epoch)
    if other is not None:
        raise StandbyFailed(
            "another_leads",
            f"Lead {other['lead_id']} at {other['url']} already serves as the fleet's lead "
            f"(lead list epoch {other['epoch']}): another Pi took the role. Nothing changed "
            "here; this Pi follows it.")
    if snap is not None:
        nodes = len(snap["registry"]["nodes"])
    else:
        nodes = len(registry.nodes())
    old = age is None or age > OLD_RECORDS_SECONDS
    if old:
        risks.append(f"the records this Pi would lead from are {_age_text(age)} (more than "
                     f"{OLD_RECORDS_SECONDS // 60} minutes): enrollments, labels and "
                     "revocations made on the old lead since then are not on this Pi.")
    # Not a risk: the case this command is for, and refusing would not bring
    # that history back.
    records = snap["registry"]["nodes"] if snap is not None else [
        dict(n, keeps_history=keeps_history(n)) for n in registry.nodes()]
    where = roster.lead_described(gone)
    if any("keeps_history" not in n for n in records):
        notes.append(f"this Pi's copy does not say which probes keep no measurements of their "
                     f"own (an older release on {where}). If one does, what it measured is "
                     "only on that lead: keep its disk.")
    else:
        known, unknown = history_left([n for n in records if n["state"] == "active"
                                       and n["node_id"] != cfg.node_id], where)
        notes += known + unknown
    about = {"fleet_name": str(fleet.get("name") or ""), "role": entry["role"],
             "as_of": as_of or None, "age_seconds": age, "age_text": _age_text(age),
             "nodes": nodes, "known_epoch": held.epoch, "risks": risks, "notes": notes,
             "needs_ack": bool(risks),
             "copy": _copy_facts(paths) if entry["role"] == "standby" else None,
             "old_lead": roster.lead_about(gone)}
    if confirm is None:
        return dict(about, preview=True, promoted=False)
    if confirm != about["fleet_name"]:
        raise StandbyFailed("not_confirmed", "That is not this fleet's name: nothing "
                            "changed.")
    if risks and not accept_risk:
        raise StandbyFailed(
            "risk_not_accepted", "Accept these explicitly (--accept-risk), or nothing "
            "changes: " + " ".join(risks) + " Nothing changed.")
    new_roster = []
    for e in leads:
        if e["lead_id"] == gone["lead_id"]:
            pem = e.get("intermediate_pem") or (their.get(e["lead_id"]) or {}).get(
                "intermediate_pem")
            e = dict(e, role="retired", **({"intermediate_pem": pem} if pem else {}))
        elif e["lead_id"] == me:
            e = dict(e, role="active")
        new_roster.append(e)
    epoch = max(held.epoch, registry.legacy_epoch(),
                int((snap or {}).get("lead_list", {}).get("epoch") or 0)) + 1
    new_list = roster.list_for(new_roster, held.lead_mode, epoch)
    if new_list is None:
        raise StandbyFailed("corrupt", "This Pi has no URL of its own in the roster. "
                            "Nothing changed.")
    if snap is not None:
        registry.import_snapshot(snap["registry"], store_mod.load_config().seed_days,
                                 int(now()), skip=cfg.node_id or None)
    else:
        registry.unretire()
    at = roster._rfc(now())
    out = dict(fleet, leads=new_roster, lead_list=protocol.encode(new_list), promoted_at=at,
               handover_from=gone["lead_id"],
               unplanned={"at": at, "from_lead_id": gone["lead_id"], "as_of": as_of or None,
                          "unconfirmed": [gone["lead_id"]]},
               active_since=roster.term_start(epoch, at))
    out.setdefault("led_at", at)
    for drop in ("superseded", "retired_at", "stepped_down"):
        out.pop(drop, None)
    # The commit point: one atomic write. Before it this Pi is what it was.
    statefile.write_bytes(paths.fleet, (json.dumps(out, indent=1) + "\n").encode(), 0o644)
    registry.mirror_epoch(epoch, tuple(entry["urls"]), new_list.lead_mode)
    say(f"This Pi took the lead role without the old lead (lead list epoch {epoch}).")
    return dict(about, promoted=True, already=False, unplanned=True, epoch=epoch,
                lead_id=me, urls=list(entry["urls"]))


def main(argv: list[str] | None = None, *, stdout=None, stderr=None,
         transport: Transport | None = None, paths: LeadPaths | None = None) -> int:
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr
    argv = sys.argv[1:] if argv is None else argv

    def say(text: str) -> None:
        print(text, file=stderr, flush=True)

    try:
        if "--old-lead-gone" in argv:
            confirm = None
            if "--confirm" in argv:
                i = argv.index("--confirm")
                if i + 1 >= len(argv):
                    print("--confirm FLEET-NAME", file=stderr)
                    return 2
                confirm = argv[i + 1]
            result: dict[str, Any] = promote_unplanned(
                settings.load(), paths or lead_paths(),
                transport or HttpsTransport(timeout=GONE_TIMEOUT_SECONDS,
                                            max_body=SNAPSHOT_MAX_BYTES), say, confirm,
                accept_risk="--accept-risk" in argv)
            print(json.dumps(result), file=stdout)
            return 0
        result = promote(
            settings.load(), paths or lead_paths(),
            transport or HttpsTransport(max_body=SNAPSHOT_MAX_BYTES), say)
    except StandbyFailed as err:
        print(err.message, file=stderr)
        print(json.dumps({"promoted": False, "code": err.code}), file=stdout)
        return 1
    except Exception as err:  # never a traceback that could quote a value
        error_id = protocol.new_error_id()
        print(f"Promoting failed unexpectedly ({type(err).__name__}, error id {error_id}). "
              "Run 'smoking-pi fleet lead promote' again: every step can be repeated.",
              file=stderr)
        print(json.dumps({"promoted": False, "code": "internal"}), file=stdout)
        return 1
    print(json.dumps(result), file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
