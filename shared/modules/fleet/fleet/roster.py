"""The fleet's leads and the epoch of the lead list, kept in ``fleet.json``.

Until v2.58.0 the epoch lived in each lead's registry (``meta``), one
counter per lead. A fleet with more than one lead needs one order for the
whole fleet, so it now lives in the fleet's identity (``fleet.json``),
beside the **roster**: every lead the fleet has, each with its role.

``fleet.json`` gains three keys (docs/fleet-reference.md, "The lead roster
and the epoch"):

* ``leads``: the roster, a list of ``{"lead_id", "role", "urls",
  "intermediate_sha256"}``. ``role`` is ``active`` (the one lead probes
  report to), ``standby`` (listed after it, serves nothing but the root and
  where the lead is) or ``retired`` (a former lead: redirects only; listed
  and pinned last, so it can take the role back if its successor is lost).
  A fleet that never adds a lead has one entry, itself, ``active``.
* ``lead_list``: the lead list as last published (``LeadEndpoints``, its
  epoch included). A new epoch is published only when the list's content
  changes: the active lead's URLs, the lead mode, the roster.
* ``superseded``: present once a probe proved that another lead of the
  roster published a newer list (fleet/service.py). Such a lead refuses
  every probe from then on, across restarts.

The migration from the registry is one atomic write of ``fleet.json``
(statefile.write_bytes), so a restart in the middle finds either the old
file or the new one and runs it again: idempotent. It never lowers the
epoch: the base is the higher of ``fleet.json``'s and the registry's
(``Registry.legacy_epoch``), which also covers a lead downgraded to an
older release and upgraded again. The first list a migrated lead publishes
adds ``lead_id`` and ``lead_intermediates``, so its content differs from
the old one and it gets the next epoch: every probe receives it once, as
an ordinary ``lead_endpoints`` directive, and only then pins the lead's
intermediate. The registry keeps a mirror of the epoch (``meta``) in its
old form, so a lead downgraded to v2.58 or older carries on from the same
number.

Only the ``active`` lead ever raises the epoch. Everything here is
in-process with the serving lead (one worker, fleet/server.py); the
command-line admin only reads it.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from . import protocol, statefile

log = logging.getLogger("fleet")

ROLES = ("active", "standby", "retired")

#: The highest epoch the protocol carries (LeadEndpoints.epoch).
EPOCH_MAX = 2**53


def lead_label(entry: dict) -> str:
    """How a lead is named to a person: its name, or, for a lead without
    one (every fleet's first lead: `fleet init` names the fleet, not its
    lead), ``lead`` and the first 8 characters of its id, which every
    command that takes a lead also accepts."""
    name = str(entry.get("name") or "").strip()
    return name or f"lead {str(entry.get('lead_id') or '?')[:8]}"


def lead_described(entry: dict) -> str:
    """A lead named to a person with where it is: its label, its first URL,
    and the others in parentheses; never a raw joined list."""
    urls = [str(u) for u in entry.get("urls") or []]
    if not urls:
        return lead_label(entry)
    return (f"{lead_label(entry)} at {urls[0]}"
            + (f" (also {', '.join(urls[1:])})" if urls[1:] else ""))


def lead_about(entry: dict) -> dict:
    """The fields every command's output carries about a lead: its id, its
    name (None when it has none), its URLs, and the two texts above."""
    return {"lead_id": entry.get("lead_id"), "name": entry.get("name"),
            "urls": list(entry.get("urls") or []), "label": lead_label(entry),
            "described": lead_described(entry)}


class RosterError(ValueError):
    """fleet.json's roster or lead list cannot be used. No message: the
    sentence a person reads is :data:`ROSTER_PROBLEM`."""


ROSTER_PROBLEM = "fleet.json's lead roster or lead list is not usable"
#: RosterError's one argument when a change needs a new lead list epoch and
#: none can be made (none held, or the epoch at its limit).
NO_NEW_EPOCH = "no_new_epoch"


def _entry_ok(e: Any) -> bool:
    return (isinstance(e, dict) and protocol.valid_uuid(str(e.get("lead_id", "")))
            and e.get("role") in ROLES and isinstance(e.get("urls"), list)
            and all(isinstance(u, str) and protocol.valid_https_url(u) for u in e["urls"])
            and isinstance(e.get("intermediate_sha256"), str))


def roster_of(fleet: dict) -> list[dict] | None:
    """The roster, or None when fleet.json has none yet (a fleet created
    by v2.58.0 or older). Raises RosterError when it is there but malformed."""
    leads = fleet.get("leads")
    if leads is None:
        return None
    if not isinstance(leads, list) or not all(_entry_ok(e) for e in leads):
        raise RosterError()
    if sum(1 for e in leads if e["role"] == "active") > 1:
        raise RosterError()
    return [dict(e) for e in leads]


def _held_list(fleet: dict) -> protocol.LeadEndpoints | None:
    data = fleet.get("lead_list")
    if data is None:
        return None
    try:
        return protocol.decode(protocol.LeadEndpoints, data)
    except protocol.ValidationError:
        raise RosterError() from None


def _epoch_of(fleet: dict) -> int:
    held = _held_list(fleet)
    return held.epoch if held is not None else 0


def list_for(roster: list[dict], lead_mode: str, epoch: int) -> protocol.LeadEndpoints | None:
    """The lead list the roster gives: the active lead's URLs first, then
    each standby's, then each retired lead's; all their intermediates
    pinned. None when the roster has no active lead.

    A retired lead is listed last so that a probe can still reach it when
    every other lead is gone: it answers where the lead is, and it is the
    one lead that can take the role back without the others (`fleet lead
    promote --old-lead-gone`). It keeps that power until `fleet lead
    remove`, which also takes it off the list."""
    active = next((e for e in roster if e["role"] == "active"), None)
    if active is None or not active["urls"]:
        return None
    urls: list[str] = []
    pins: list[str] = []
    for e in [active, *(e for e in roster if e["role"] == "standby"),
              *(e for e in roster if e["role"] == "retired")]:
        for u in e["urls"]:
            if u not in urls:
                urls.append(u)
        if e["intermediate_sha256"] not in pins:
            pins.append(e["intermediate_sha256"])
    return protocol.LeadEndpoints(
        epoch=epoch, current=active["urls"][0], urls=tuple(urls[:16]), lead_mode=lead_mode,
        lead_id=active["lead_id"], lead_intermediates=tuple(pins[:16]))


def _content(e: protocol.LeadEndpoints) -> dict:
    d = protocol.encode(e)
    d.pop("epoch", None)
    return d


@dataclass
class LeadState:
    """This lead's place in its fleet, as the serving lead holds it."""

    lead_id: str
    role: str                      # a ROLES value, or "unlisted"
    endpoints: protocol.LeadEndpoints
    superseded: dict | None = None
    #: Every lead id of the roster (this one included).
    roster_ids: frozenset = frozenset()
    #: The roster itself (fleet.json's ``leads``), as of the last change.
    roster: list = field(default_factory=list)
    #: Catch-ups refused since start (catch_up), and the last one: when
    #: (RFC 3339), which node, which epoch it claimed. The doctor warns
    #: while the last one is recent.
    catch_up_refused: int = 0
    last_refused: dict | None = None
    #: When this lead last caught up (time.time()): at most one per
    #: CATCH_UP_EVERY.
    last_catch_up_at: float | None = None
    #: The same for a list of the lead this one took the role from
    #: (catch_up with ``retired``): its own limit, so it never holds back
    #: the other. Both in memory only: a restart allows one more each.
    last_retired_at: float | None = None
    #: The last report of the replaced lead's list after the budget was
    #: spent (MOVES_ABOVE_MAX): that lead still publishes, two leads serve.
    #: In memory: the next such report after a restart sets it again.
    replaced_publishing: dict | None = None
    #: Other leads that also serve, each listing this one retired, as the
    #: last step-down check saw them (stepdown._note_two_leads): why it
    #: does not resolve, or ``keep`` (the other should step down). In
    #: memory: the next check sets it again.
    two_leads: list | None = None
    #: fleet.json's ``unplanned``: this lead took the role without the old
    #: one (`fleet lead promote --old-lead-gone`): when, from which lead, the
    #: copy's time, and the leads not yet confirmed stepped down.
    unplanned: dict | None = None
    #: fleet.json's ``stepped_down``: this lead came back after another took
    #: the role without it, and stepped down by itself (step_down).
    stepped_down: dict | None = None
    #: fleet.json's ``promoted_at``: when this lead took the role (planned or
    #: not), as a time; None for a lead that never took it over.
    promoted_at: float | None = None
    #: fleet.json's ``active_since``: the lead list epoch at which this
    #: lead's current term as the active lead began (term_start). None when
    #: it has none for this term (it began on an older release): then it
    #: never takes part in resolving two leads (resolve_order).
    active_since: int | None = None
    #: fleet.json's ``removed``: the active lead said this lead was removed.
    removed: dict | None = None
    #: Lead ids `fleet lead remove` took out (fleet.json ``removed_leads``):
    #: told ``lead_removed`` when they ask.
    removed_ids: frozenset = frozenset()
    #: (node, claimed epoch) already logged: one line each, not one a minute.
    _logged: set = field(default_factory=set, repr=False)
    migrated_from: int | None = None  # the registry's epoch, when this start migrated it
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def serving(self) -> bool:
        """Whether probes are served here (enroll, heartbeat, renew, leave,
        store). Otherwise every one of them is told where the lead is."""
        return self.role == "active" and self.superseded is None

    def facts(self) -> dict:
        """The non-secret facts `fleet status` and the doctor read."""
        return {"role": self.role, "epoch": self.endpoints.epoch,
                "superseded": dict(self.superseded) if self.superseded else None,
                "catch_up_refused": self.catch_up_refused,
                "catch_up_refused_last": dict(self.last_refused) if self.last_refused
                else None,
                "unplanned": dict(self.unplanned) if self.unplanned else None,
                "stepped_down": dict(self.stepped_down) if self.stepped_down else None,
                "removed": dict(self.removed) if self.removed else None,
                "replaced_publishing": dict(self.replaced_publishing)
                if self.replaced_publishing else None,
                "pinned": bool(self.endpoints.lead_intermediates),
                "two_leads": [dict(t) for t in self.two_leads or []],
                "active_since": self.active_since}


def _write(paths, fleet: dict) -> None:
    # fleet.json holds no secret; it keeps the mode `fleet init` gave it.
    statefile.write_bytes(paths.fleet, (json.dumps(fleet, indent=1) + "\n").encode(), 0o644)


def ensure(paths, fleet: dict, registry, lead_id: str, urls: tuple[str, ...],
           lead_mode: str, intermediate_sha256: str) -> LeadState:
    """Bring fleet.json's roster and lead list up to date for this start,
    and return this lead's state. One write at most, then the registry's
    mirror. Raises RosterError on a malformed roster (nothing is written)."""
    if not urls:
        raise ValueError("a lead needs at least one URL")
    fleet = dict(fleet)
    roster = roster_of(fleet)
    held_epoch = _epoch_of(fleet)
    legacy = registry.legacy_epoch()
    migrated_from = legacy if "lead_list" not in fleet else None
    base = max(held_epoch, legacy)
    founding = roster is None
    if roster is None:
        roster = [{"lead_id": lead_id, "role": "active", "urls": list(urls),
                   "intermediate_sha256": intermediate_sha256}]
    me = next((e for e in roster if e["lead_id"] == lead_id), None)
    if me is None:
        role = "unlisted"
    else:
        role = me["role"]
        if role == "active":
            # This lead's own facts are always the running ones.
            me["urls"] = list(urls)
            me["intermediate_sha256"] = intermediate_sha256
    superseded = fleet.get("superseded") if isinstance(fleet.get("superseded"), dict) else None
    held = _held_list(fleet)
    endpoints = held
    publishes = role == "active" and superseded is None
    if publishes:
        fresh = list_for(roster, lead_mode, 1)
        assert fresh is not None
        # A new epoch when the content changed, and when the registry's
        # mirror is ahead of fleet.json (this lead ran an older release in
        # between, which may have published that number with other content).
        if held is None or _content(held) != _content(fresh) or base > held.epoch:
            endpoints = _with_epoch(fresh, base + 1)
    if endpoints is None:
        # A standby, retired or unlisted lead that never published: it still
        # needs a list to point probes at; the roster's, never a new epoch.
        endpoints = list_for(roster, lead_mode, max(base, 1)) or protocol.LeadEndpoints(
            epoch=max(base, 1), current=urls[0], urls=tuple(urls[:16]), lead_mode=lead_mode)
    if endpoints.epoch > EPOCH_MAX:
        raise RosterError()
    new = dict(fleet, leads=roster, lead_list=protocol.encode(endpoints))
    if founding and publishes and "promoted_at" not in fleet:
        # A lead's first setup: its term begins with its first list.
        new["active_since"] = term_start(endpoints.epoch, None)
    if new != fleet:
        _write(paths, new)
    if publishes:
        registry.mirror_epoch(endpoints.epoch, urls, lead_mode)
    if migrated_from is not None:
        log.info("lead list epoch moved from the registry to fleet.json (it was %d; this "
                 "lead now publishes %d)", migrated_from, endpoints.epoch)
    unplanned = fleet.get("unplanned") if isinstance(fleet.get("unplanned"), dict) else None
    if unplanned is not None:
        # A lead taken out of the roster needs no confirmation any more.
        ids = {e["lead_id"] for e in roster}
        unplanned = dict(unplanned, unconfirmed=[
            i for i in unplanned.get("unconfirmed") or [] if i in ids])
    stepped = fleet.get("stepped_down") if isinstance(fleet.get("stepped_down"), dict) else None
    try:
        promoted = (protocol.parse_time(fleet["promoted_at"]).timestamp()
                    if isinstance(fleet.get("promoted_at"), str) else None)
    except ValueError:
        promoted = None
    return LeadState(active_since=active_since_of(new) if role == "active" else None,
                     lead_id=lead_id, role=role, endpoints=endpoints,
                     superseded=superseded, migrated_from=migrated_from,
                     roster_ids=frozenset(e["lead_id"] for e in roster), roster=roster,
                     unplanned=unplanned, stepped_down=stepped, promoted_at=promoted,
                     removed=fleet.get("removed") if isinstance(fleet.get("removed"), dict)
                     else None,
                     removed_ids=frozenset(str(r.get("lead_id")) for r in
                                           fleet.get("removed_leads") or []
                                           if isinstance(r, dict)))


def term_start(epoch: int, promoted_at: str | None) -> dict:
    """fleet.json's ``active_since``, written in the same write that makes a
    lead active: the lead list epoch its term begins at, and the
    ``promoted_at`` of that write (None at first setup), which binds it to
    this term: a later promote by a release that does not write it changes
    ``promoted_at``, and the record no longer counts (active_since_of)."""
    return {"epoch": int(epoch), "promoted_at": promoted_at}


def active_since_of(fleet: dict) -> int | None:
    """The epoch this lead's current term began at, or None: no record, a
    malformed one, or one from an earlier term (its ``promoted_at`` is not
    fleet.json's)."""
    rec = fleet.get("active_since")
    if not isinstance(rec, dict):
        return None
    epoch = rec.get("epoch")
    if type(epoch) is not int or not 1 <= epoch <= EPOCH_MAX:
        return None
    if rec.get("promoted_at") != fleet.get("promoted_at"):
        return None
    return epoch


def resolve_order(since: int, lead_id: str) -> tuple[int, str]:
    """Two active leads that each list the other retired (two leads serve:
    docs/fleet.md, "Two leads serve"): the one with the lower order steps
    down. A term that began at a lower epoch began earlier (a lead that
    took the role from another held a list naming that other active, so
    its own term begins above that one's); at equal epochs, the lower lead
    id. Both leads compute it from the same two fixed values, so exactly
    one is lower."""
    return (since, lead_id)


def rule_admits(state: LeadState, lead_id: str, since: int, their_epoch: int) -> bool:
    """Whether another lead's claim that its term began at ``since`` (its
    list at ``their_epoch``) may make this lead step down to it, a lead it
    lists retired (stepdown.verdict). Its term began at or below its own
    list; its list is at most RETIRED_AHEAD_MAX above this lead's (a lead
    that took the role from this one's lineage started from a list it
    knew, and moves above it only a few times); and it is not the lead this
    one took the role from without it and still awaits (that is the lead
    most likely lost, and its key with it). Within these, the claim is that
    lead's word: whoever holds its key can make it."""
    if since < 1 or since > their_epoch:
        return False
    if their_epoch - state.endpoints.epoch > RETIRED_AHEAD_MAX:
        return False
    return lead_id not in ((state.unplanned or {}).get("unconfirmed") or [])


def url_key(url: str) -> str:
    """A lead URL as it is compared, never as it is stored or published:
    scheme and host lowercased, the default port (443) dropped, no trailing
    ``/``. So ``https://Lead.example:443/`` and ``https://lead.example``
    are the same lead address."""
    try:
        parts = urlsplit(str(url))
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return str(url).rstrip("/").lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port in (None, 443) else f"{host}:{port}"
    return f"{parts.scheme.lower()}://{netloc}{parts.path.rstrip('/')}"


def _urls_taken(roster: list[dict], urls) -> bool:
    have = {url_key(u) for e in roster for u in e["urls"]}
    return any(url_key(u) in have for u in urls)


def add_standby(paths, state: LeadState, registry, entry: dict, urls: tuple[str, ...],
                lead_mode: str) -> protocol.LeadEndpoints | None:
    """The active lead adds a standby to its roster (its intermediate was
    signed by the root and the standby fetched it) and publishes the list
    at the next epoch: the active lead's URLs first, then the standby's,
    both intermediates pinned. Written to fleet.json before anything
    changes in memory. None when this lead does not publish, the lead id
    or one of its URLs is already in the roster, or the write failed."""
    with state._lock:
        if not state.serving:
            return None
        read = statefile.read_object(paths.fleet)
        if not isinstance(read, dict):
            return None
        try:
            current = roster_of(read) or []
        except RosterError:
            return None
        if any(e["lead_id"] == entry["lead_id"] for e in current) or _urls_taken(
                current, entry["urls"]):
            return None
        new_roster = [*current, dict(entry, role="standby")]
        epoch = max(state.endpoints.epoch, registry.legacy_epoch()) + 1
        endpoints = list_for(new_roster, lead_mode, epoch)
        if endpoints is None or epoch > EPOCH_LIMIT:
            return None
        try:
            _write(paths, dict(read, leads=new_roster, lead_list=protocol.encode(endpoints)))
        except OSError as err:
            log.error("could not write fleet.json to add lead %s (%s); nothing changed",
                      entry["lead_id"], type(err).__name__)
            return None
        state.endpoints, state.roster = endpoints, new_roster
        state.roster_ids = frozenset(e["lead_id"] for e in new_roster)
        registry.mirror_epoch(epoch, urls, lead_mode)
        log.warning("added lead %s (%s) to the fleet as a standby; lead list epoch %d now "
                    "names its URLs after this lead's", entry["lead_id"],
                    ", ".join(entry["urls"]), epoch)
        return endpoints


def _terms_with(fleet: dict, until: str | None, handed_to: str | None,
                until_epoch: int | None = None) -> list[dict]:
    """fleet.json's ``terms`` and the current one: when each term of this lead
    began (None: at the fleet's setup) and ended, the lead it took the role
    from, and the one that has it from then on. The history copy knows by them
    that the role went straight from one lead to the next
    (fleet/copyhistory.py). The two epochs are those of the lead lists that
    began and ended the term. Both leads of a move record the same one, so it
    says which move it was, and no clock does."""
    return [*(fleet.get("terms") or []),
            {"since": fleet.get("promoted_at"), "until": until,
             "took_from": fleet.get("handover_from"), "handed_to": handed_to,
             "since_epoch": active_since_of(fleet), "until_epoch": until_epoch}]


def terms_of(fleet: dict) -> list[dict]:
    """The terms of this lead that fleet.json knows, oldest first; the one
    that still runs has no ``until``."""
    me = next((e for e in roster_of(fleet) or [] if e["lead_id"] == fleet.get("lead_id")), None)
    if me is not None and me["role"] == "active":
        return _terms_with(fleet, None, None)
    if "terms" in fleet or fleet.get("stepped_down") or not fleet.get("retired_at"):
        return fleet.get("terms") or []
    # It handed over on a release that kept no ``terms``: the last one.
    return _terms_with(fleet, fleet["retired_at"], None)


def handover(paths, state: LeadState, registry, new_lead_id: str,
             own_intermediate_pem: str, at: str) -> protocol.LeadEndpoints | None:
    """The active lead hands the role to ``new_lead_id`` (a standby, or a
    retired lead moving back): in one write of fleet.json it becomes
    ``retired`` (keeping its intermediate, now in its roster entry so the
    new lead can check it later), the caller ``active``, and the list goes
    to the next epoch with the caller's URLs as ``current``, this lead
    listed last. From then on this lead serves no probe.

    Idempotent: called again after it already handed over to that same
    lead (an answer lost on the way), it returns the list it published.
    None when this lead neither serves nor handed over to that lead, the
    caller is not a standby or retired lead of the roster, or fleet.json
    cannot be written (nothing changed)."""
    with state._lock:
        read = statefile.read_object(paths.fleet)
        if not isinstance(read, dict):
            return None
        try:
            current = roster_of(read) or []
        except RosterError:
            return None
        caller = next((e for e in current if e["lead_id"] == new_lead_id), None)
        if caller is None:
            return None
        if state.role == "retired" and caller["role"] == "active":
            return state.endpoints
        if not state.serving or caller["role"] not in ("standby", "retired"):
            return None
        new_roster = []
        for e in current:
            if e["lead_id"] == state.lead_id:
                e = dict(e, role="retired", intermediate_pem=own_intermediate_pem)
            elif e["lead_id"] == new_lead_id:
                e = dict(e, role="active")
            new_roster.append(e)
        epoch = max(state.endpoints.epoch, registry.legacy_epoch()) + 1
        endpoints = list_for(new_roster, state.endpoints.lead_mode, epoch)
        if endpoints is None or epoch > EPOCH_LIMIT:
            return None
        try:
            _write(paths, dict(read, leads=new_roster, lead_list=protocol.encode(endpoints),
                               retired_at=at, terms=_terms_with(read, at, new_lead_id, epoch)))
        except OSError as err:
            log.error("could not write fleet.json to hand the lead role over (%s); this "
                      "lead goes on serving", type(err).__name__)
            return None
        state.role, state.endpoints, state.roster = "retired", endpoints, new_roster
        state.roster_ids = frozenset(e["lead_id"] for e in new_roster)
        log.warning("handed the lead role to lead %s (%s): lead list epoch %d names it; this "
                    "lead is retired, serves no probe, and keeps its data and keys",
                    new_lead_id, ", ".join(caller["urls"]), epoch)
        return endpoints


def step_down(paths, state: LeadState, leads: list, lead_list: dict, by_lead: str,
              at: str, rule: dict | None = None, term: dict | None = None,
              began: int | None = None) -> bool:
    """This lead serves, and another lead of its roster answers that it is
    the active one with a newer list (it took the role while this one was
    away: `fleet lead promote --old-lead-gone`). This lead takes that
    roster and list, in which it is retired, and records ``stepped_down``:
    from then on it serves no probe, like a lead that handed over. True
    when it stepped down. Fails closed like supersede: it stops serving in
    memory even when fleet.json cannot be written.

    With ``rule`` (two active leads that each list the other retired, and
    this one's term began lower: stepdown.verdict): the same, to a lead
    this one lists retired, which is otherwise refused; ``rule`` (both
    terms' epochs) and ``term`` (what this lead did during its term,
    stepdown.term_list) are kept in the record, for `fleet status`.
    ``began``: the epoch at which the new lead says its term began. It goes
    in this lead's ``terms`` and decides nothing here."""
    with state._lock:
        # An active lead, serving or superseded (a probe already said it was
        # replaced: stepping down tells it by whom, and what it is now).
        if state.role != "active":
            return _refused(state, by_lead, "no_longer_active")
        try:
            new_list = protocol.decode(protocol.LeadEndpoints, lead_list)
            fresh = roster_of({"leads": leads}) or []
        except (protocol.ValidationError, RosterError):
            return _refused(state, by_lead, "unusable")
        me_there = next((e for e in fresh if e["lead_id"] == state.lead_id), None)
        # A newer list, or (whatever the epochs: this lead restored from an
        # older backup, or caught up by a probe above the new lead's) a
        # roster in which the new lead says this one is retired.
        replaced = (new_list.epoch > state.endpoints.epoch
                    or (me_there is not None and me_there["role"] == "retired"))
        # Never to a lead this one replaced (retired in its own roster): an
        # old lead whose epoch a probe pushed up must not take the role back
        # this way; it steps down to this one instead.
        theirs = next((e for e in state.roster if e["lead_id"] == by_lead), None)
        if rule is not None:
            # Only in the deadlock the rule is for: each lists the other
            # retired, this one's term began lower, and the other's claim
            # is within the bounds (rule_admits).
            theirs_since = int(rule.get("theirs") or 0)
            replaced = (me_there is not None and me_there["role"] == "retired"
                        and theirs is not None and theirs["role"] == "retired"
                        and state.active_since is not None
                        and rule_admits(state, by_lead, theirs_since, new_list.epoch)
                        and resolve_order(state.active_since, state.lead_id)
                        < resolve_order(theirs_since, by_lead))
        if not replaced:
            return _refused(state, by_lead, "not_replaced" if rule is None else "rule")
        if new_list.lead_id != by_lead:
            return _refused(state, by_lead, "list_not_its_own")
        if (theirs is None or by_lead not in state.roster_ids
                or by_lead == state.lead_id):
            return _refused(state, by_lead, "not_in_roster")
        if theirs["role"] == "retired" and rule is None:
            return _refused(state, by_lead, "retired_here")
        if not any(e["lead_id"] == by_lead and e["role"] == "active" for e in fresh):
            return _refused(state, by_lead, "not_active_there")
        if rule is not None:
            # The other lead's roster is its word. Every lead keeps its
            # intermediate for good (nothing renews it), so one that gives
            # a lead this one knows another pin is refused; and this lead
            # keeps its own entry as it holds it (its URLs and certificate),
            # taking only its new role.
            known = {e["lead_id"]: e for e in state.roster}
            if any(e["lead_id"] in known and e.get("intermediate_sha256")
                   != known[e["lead_id"]].get("intermediate_sha256") for e in fresh):
                return _refused(state, by_lead, "certificate_changed")
            mine = known.get(state.lead_id)
            if mine is not None:
                fresh = [dict(mine, role=e["role"]) if e["lead_id"] == state.lead_id else e
                         for e in fresh]
        if began is None or not 1 <= began <= new_list.epoch:
            began = new_list.epoch
        record = {"at": at, "epoch": new_list.epoch, "lead_id": by_lead,
                  "from_epoch": state.endpoints.epoch, "notice": "pending"}
        if rule is not None:
            record["rule"] = {"own": state.active_since, "theirs": int(rule["theirs"])}
        if term is not None:
            record["term"] = term
        me = next((e for e in fresh if e["lead_id"] == state.lead_id), None)
        read = statefile.read_object(paths.fleet)
        saved = False
        if isinstance(read, dict):
            try:
                out = dict(read, leads=fresh, lead_list=protocol.encode(new_list),
                           stepped_down=record, retired_at=at,
                           terms=_terms_with(read, at, by_lead, began))
                for gone in ("unplanned", "promoted_at", "handover_from", "superseded",
                             "active_since"):
                    out.pop(gone, None)
                _write(paths, out)
                saved = True
            except OSError as err:
                log.critical("could not record in fleet.json that this lead stepped down "
                             "(%s): it stops serving now", type(err).__name__)
        # Not on disk: refuse probes all the same (a restart serves again
        # until it asks the other leads, which it does at once).
        state.superseded = None if saved else dict(record, saved=False)
        state.role = me["role"] if me else "unlisted"
        state.endpoints, state.roster = new_list, fresh
        state.roster_ids = frozenset(e["lead_id"] for e in fresh)
        state.stepped_down, state.unplanned, state.active_since = record, None, None
        if rule is not None:
            log.error("lead %s also serves as this fleet's lead, and each lead lists the "
                      "other retired; its term began at lead list epoch %d, this lead's at "
                      "%d: this lead stepped down by itself, serves no probe, and keeps what "
                      "it received meanwhile (docs/fleet.md, \"Two leads serve\")",
                      by_lead, record["rule"]["theirs"], record["rule"]["own"])
        else:
            log.error("lead %s took the lead role while this lead was away (lead list epoch "
                      "%d, above this lead's): this lead stepped down, serves no probe, and "
                      "keeps what it received meanwhile (docs/fleet.md, \"When the lead is "
                      "lost\")", by_lead, new_list.epoch)
        return True


def note_notice(paths, state: LeadState, **fields) -> None:
    """After a step-down: how its notice to the new lead went (``notice``:
    ``pending`` until an answer, then ``confirmed``, ``not_awaited``, or
    ``older_release``; ``lead_gone`` when that lead left the roster first) and what became of this registry's digest
    (``digest``: ``sent``, ``kept``, ``not_kept``, ``too_many``,
    ``too_large``, ``not_taken``), in the step-down's record, in memory and
    in fleet.json. Best effort on disk: the next start retries a notice the
    file still says is pending, which costs one more notice."""
    with state._lock:
        if not state.stepped_down:
            return
        state.stepped_down = dict(state.stepped_down, **fields)
        read = statefile.read_object(paths.fleet)
        if not isinstance(read, dict) or not isinstance(read.get("stepped_down"), dict):
            return
        try:
            _write(paths, dict(read, stepped_down=dict(read["stepped_down"], **fields)))
        except OSError:
            pass


def notice_pending(state: LeadState) -> bool:
    """Whether this lead stepped down and has not had an answer to its
    notice yet (records of older releases have no ``notice``: never)."""
    return bool(state.stepped_down) and state.stepped_down.get("notice") == "pending"


#: Why step_down did not step down to a lead, as its log says it (once per
#: lead and reason). Static sentences: nothing from the answer or an
#: exception.
STEP_DOWN_REFUSED = {
    "no_longer_active": "this lead is no longer the active lead",
    "unusable": "its answer's roster or lead list did not validate",
    "not_replaced": "its list is not newer and its roster does not list this lead retired",
    "rule": "the rule does not make this lead step down to it (its claim is out of "
            "bounds, or this lead's term began later)",
    "list_not_its_own": "its lead list names another lead",
    "not_in_roster": "it is not another lead of this lead's roster",
    "retired_here": "this lead lists it retired (it replaced it)",
    "not_active_there": "its own roster does not list it active",
    "certificate_changed": "its roster gives a lead this one knows another signing "
                           "certificate, or none",
}


def _refused(state: LeadState, by_lead: str, why: str) -> bool:
    """step_down's refusal: logged once per lead and reason. Always False."""
    if _once(state, by_lead, -1000 - list(STEP_DOWN_REFUSED).index(why)):
        log.warning("not stepping down to lead %s: %s", by_lead, STEP_DOWN_REFUSED[why])
    return False


def awaits(state: LeadState, lead_id: str) -> bool:
    """Whether ``lead_id`` is a lead this one took the role from without it,
    not yet confirmed stepped down."""
    return bool(state.unplanned) and lead_id in (state.unplanned.get("unconfirmed") or [])


def confirm_stepped_down(paths, state: LeadState, lead_id: str,
                         pending: list | None = None) -> bool:
    """A lead this one took the role from without it says it stepped down:
    it is no longer awaited (fleet.json ``unplanned.unconfirmed``). The
    revocations it reports made after the copy (``pending``) are recorded
    beside, for the operator to apply."""
    with state._lock:
        if not awaits(state, lead_id):
            return False
        read = statefile.read_object(paths.fleet)
        if not isinstance(read, dict) or not isinstance(read.get("unplanned"), dict):
            return False
        left = [i for i in state.unplanned.get("unconfirmed") or [] if i != lead_id]
        record = dict(read["unplanned"], unconfirmed=left)
        if pending:
            listed = list(record.get("revocations_pending") or []) + list(pending)
            record["revocations_pending"] = listed[:256]
            record["revocations_not_listed"] = (int(record.get("revocations_not_listed") or 0)
                                                + max(len(listed) - 256, 0))
        try:
            _write(paths, dict(read, unplanned=record))
        except OSError:
            return False
        state.unplanned = dict(record)
        if (state.replaced_publishing or {}).get("lead_id") == lead_id:
            state.replaced_publishing = None  # that lead serves no more: not two leads
        log.warning("lead %s confirmed it stepped down%s", lead_id,
                    f"; it reports {len(pending)} revocation(s) made there after the copy, "
                    "not applied here (fleet nodes lists the commands)" if pending else "")
        return True


def make_standby(paths, lead_id: str) -> dict:
    """`smoking-pi fleet lead standby`, with the active lead stopped: a
    retired lead of the roster (one that handed over, or stepped down) is a
    standby again. The active lead publishes the list with it at its next
    start; the retired lead takes the new roster with its next registry
    copy. Returns its entry; raises RosterError (nothing written) for an
    unknown lead, one not retired, or one whose intermediate this lead does
    not hold (it could not check that lead's certificate)."""
    read = statefile.read_object(paths.fleet)
    if not isinstance(read, dict):
        raise RosterError()
    current = roster_of(read) or []
    entry = next((e for e in current if e["lead_id"] == lead_id), None)
    if entry is None or entry["role"] != "retired" or not entry.get("intermediate_pem"):
        raise RosterError()
    new_roster = [dict(e, role="standby") if e["lead_id"] == lead_id else e for e in current]
    held = _held_list(read)
    # A new epoch even though the list's URLs and pins may be the same (a
    # retired lead is listed and pinned last already): probes and the lead
    # itself see the change at once, as for any roster change. No new epoch
    # (none held, the list cannot be made, or at the limit): nothing changes,
    # never the role alone.
    fresh = (list_for(new_roster, held.lead_mode, held.epoch + 1)
             if held is not None and held.epoch + 1 <= EPOCH_LIMIT else None)
    if fresh is None:
        raise RosterError(NO_NEW_EPOCH)
    _write(paths, dict(read, leads=new_roster, lead_list=protocol.encode(fresh)))
    return entry


def rename_lead(paths, lead_id: str, name: str) -> dict:
    """`smoking-pi fleet lead name`, with the active lead stopped: give a
    lead of the roster a name (or another one). The lead list goes to the
    next epoch, its content otherwise the same (as make_standby): a standby
    takes a roster from its registry copy only with a newer list, or with a
    role changed at the same epoch, so without it a standby (of any release)
    would keep the old name. Returns the entry as it was; raises RosterError
    (nothing written) for an unknown lead, and RosterError(NO_NEW_EPOCH)
    when no new epoch can be made."""
    read = statefile.read_object(paths.fleet)
    if not isinstance(read, dict):
        raise RosterError()
    current = roster_of(read) or []
    entry = next((e for e in current if e["lead_id"] == lead_id), None)
    if entry is None:
        raise RosterError()
    new_roster = [dict(e, name=name) if e["lead_id"] == lead_id else e for e in current]
    held = _held_list(read)
    fresh = (list_for(new_roster, held.lead_mode, held.epoch + 1)
             if held is not None and held.epoch + 1 <= EPOCH_LIMIT else None)
    if fresh is None:
        raise RosterError(NO_NEW_EPOCH)
    _write(paths, dict(read, leads=new_roster, lead_list=protocol.encode(fresh)))
    return entry


def set_lead_urls(paths, lead_id: str, urls: list[str]) -> dict:
    """`smoking-pi fleet lead addresses`, with the active lead stopped:
    replace the URLs of a lead of the roster (this one, or a standby or
    retired lead). The lead list goes to the next epoch, as rename_lead:
    probes take it at their next heartbeat, a standby with its next registry
    copy. No certificate changes: probes and leads check a lead by its
    signing certificate (pinned in the list), never by its address. Returns
    the entry as it was; raises RosterError (nothing written) for an
    unknown lead or an address another lead of the roster has, and
    RosterError(NO_NEW_EPOCH) when no new epoch can be made."""
    read = statefile.read_object(paths.fleet)
    if not isinstance(read, dict):
        raise RosterError()
    current = roster_of(read) or []
    entry = next((e for e in current if e["lead_id"] == lead_id), None)
    if entry is None or _urls_taken([e for e in current if e["lead_id"] != lead_id], urls):
        raise RosterError()
    new_roster = [dict(e, urls=list(urls)) if e["lead_id"] == lead_id else e for e in current]
    held = _held_list(read)
    fresh = (list_for(new_roster, held.lead_mode, held.epoch + 1)
             if held is not None and held.epoch + 1 <= EPOCH_LIMIT else None)
    if fresh is None:
        raise RosterError(NO_NEW_EPOCH)
    _write(paths, dict(read, leads=new_roster, lead_list=protocol.encode(fresh)))
    return entry


@dataclass(frozen=True)
class OwnLeadUrls:
    """What a lead takes from FLEET_LEAD_URLS, its own addresses."""
    urls: tuple[str, ...]      # what it runs with: roster entry, certificate, workers
    taken: tuple[str, ...]     # those of the setting the roster gives to another lead
    problem: str | None        # said at every start and by `fleet status`; None if none


def others_url_keys(leads: list[dict], lead_id: str) -> set[str]:
    """The url_key of every address the roster gives to a lead other than
    ``lead_id``."""
    return {url_key(u) for e in leads if e["lead_id"] != lead_id for u in e["urls"]}


def own_lead_urls(fleet: dict, lead_id: str, urls: tuple[str, ...]) -> OwnLeadUrls:
    """What this lead takes as its own from FLEET_LEAD_URLS (``urls``).

    A lead's setting is its own addresses only. When it names an address
    the roster gives to another lead (by url_key; v2.66.0's `fleet join
    --self` wrote the whole lead list there), the lead would put that
    address in its roster entry and certificate, and skip that lead as
    "itself" in its step-down check and copy loop. Then:

    - the active, not replaced lead, whose roster is the fleet's: the
      setting is not used at all (a setting that names another lead's
      address is not a list of this lead's own), and the lead keeps its
      roster's own addresses, less any another lead also has. The command
      the problem names sets exactly those, so it drops none;
    - a lead missing from its roster (it serves no probe): the setting less
      those addresses, when anything is left; otherwise the setting as it
      is, and the problem says so;
    - a standby, a retired or replaced lead: the setting as it is. Its copy
      of the roster may be older than an address change the active lead
      made (`fleet lead addresses`), so it is not the judge; its certificate
      names its roster addresses anyway, and its copy loop never counts an
      address of another lead as its own (standby.copy_once). The problem
      is still said."""
    urls = tuple(urls)
    try:
        leads = roster_of(fleet) or []
    except RosterError:
        return OwnLeadUrls(urls, (), None)
    others = others_url_keys(leads, lead_id)
    taken = tuple(u for u in urls if url_key(u) in others)
    if not taken:
        return OwnLeadUrls(urls, (), None)
    said = ", ".join(taken)
    me = next((e for e in leads if e["lead_id"] == lead_id), None)
    if me is not None and me["role"] == "active" and not fleet.get("superseded"):
        mine = tuple(u for u in me["urls"] if url_key(u) not in others)
        if mine:
            return OwnLeadUrls(mine, taken, (
                f"FLEET_LEAD_URLS names {said}, which the fleet's roster gives to another "
                f"lead: the setting is ignored, and this lead serves under its roster's own "
                f"addresses, {', '.join(mine)}. Set them here: 'sudo smoking-pi fleet lead "
                f"addresses {','.join(mine)}' (on this lead it sets FLEET_LEAD_URLS too)"))
    if me is None:
        kept = tuple(u for u in urls if url_key(u) not in others)
        if kept:
            return OwnLeadUrls(kept, taken, (
                f"FLEET_LEAD_URLS names {said}, which the fleet's roster gives to another "
                f"lead: ignored, this lead (not in its roster) answers under "
                f"{', '.join(kept)}. Set its own addresses only: 'sudo smoking-pi config set "
                f"FLEET_LEAD_URLS {','.join(kept)}'"))
    what = ("lead missing from its roster" if me is None else "replaced lead"
            if fleet.get("superseded") else me["role"])
    if me is not None and me["role"] != "active":
        own_keys = [url_key(u) for u in me["urls"]]
        if [url_key(u) for u in urls] == own_keys:
            # Its setting is its roster entry: the address is in another
            # lead's entry too, which is that entry's fault (a v2.66.0 active
            # lead's, until it starts with this release), not this setting's.
            return OwnLeadUrls(urls, (), None)
        if all(url_key(u) in own_keys for u in taken):
            return OwnLeadUrls(urls, taken, (
                f"{said}, in FLEET_LEAD_URLS and in this lead's roster entry, is also in "
                f"another lead's entry of this lead's copy of the roster. That entry is "
                f"likely the one at fault (an active lead that v2.66.0's 'fleet join "
                f"--self' left listing this lead's addresses): it clears once that lead "
                f"starts with this release and this lead copies its roster again. As a "
                f"{what} this lead uses its setting as it is"))
    return OwnLeadUrls(urls, taken, (
        f"FLEET_LEAD_URLS names {said}, which this lead's copy of the roster gives to "
        f"another lead; as a {what} it uses the setting as it is. A lead's setting is its own addresses only: "
        f"'sudo smoking-pi config set FLEET_LEAD_URLS <its own addresses>'"))


def own_urls(fleet: dict, lead_id: str) -> list[str] | None:
    """This lead's URLs as its roster has them (None without a roster or an
    entry): what a lead that does not serve names in its certificate."""
    try:
        leads = roster_of(fleet) or []
    except RosterError:
        return None
    me = next((e for e in leads if e["lead_id"] == lead_id), None)
    return list(me["urls"]) if me and me["urls"] else None


def reported_lead(node: dict) -> str | None:
    """The ``lead_id`` of the list a registry node said it holds, in its
    last heartbeat (None: none said, or not readable)."""
    try:
        said = json.loads(node.get("last_heartbeat") or "{}").get("lead_id")
    except (ValueError, AttributeError):
        return None
    return said if isinstance(said, str) else None


def remove_lead(paths, lead_id: str, above: int = 0) -> dict:
    """`smoking-pi fleet lead remove`, with the active lead stopped: take a
    standby or retired lead out of the roster, and write the list without
    it at a new epoch: one above this lead's, or above ``above`` (the
    highest epoch at which a probe reported the removed lead's own list
    here: a lead that also served, docs/fleet.md "Two leads serve"), so
    that every probe holding one of its lists takes this one. Without a
    list held, or at the limit, the next start's ensure makes it as before.
    Returns the entry removed; raises RosterError (nothing written) for an
    unknown lead or the active one."""
    read = statefile.read_object(paths.fleet)
    if not isinstance(read, dict):
        raise RosterError()
    current = roster_of(read) or []
    gone = next((e for e in current if e["lead_id"] == lead_id), None)
    if gone is None or gone["role"] == "active":
        raise RosterError()
    # Kept, so that the removed lead, when it asks again, is told so (and
    # marks itself removed: mark_removed) rather than just refused.
    removed = [r for r in read.get("removed_leads") or [] if isinstance(r, dict)
               and r.get("lead_id") != lead_id][-63:]
    removed.append({"lead_id": lead_id, "at": _rfc(time.time())})
    left = [e for e in current if e["lead_id"] != lead_id]
    out = dict(read, leads=left, removed_leads=removed)
    held = _held_list(read)
    epoch = max(held.epoch, above) + 1 if held is not None else 0
    fresh = list_for(left, held.lead_mode, epoch) if held and epoch <= EPOCH_LIMIT else None
    if fresh is not None:
        out["lead_list"] = protocol.encode(fresh)
    _write(paths, out)
    return gone


def mark_removed(paths, state: "LeadState | None", by_lead: str | None, at: str) -> bool:
    """The active lead answered this lead ``lead_removed`` (over TLS pinned to
    its intermediate): record it in fleet.json, so that this Pi refuses to
    take any role from then on (fleet lead promote, with or without
    --old-lead-gone), across restarts. Its keys and data stay; `fleet lead
    leave` deletes its lead state."""
    read = statefile.read_object(paths.fleet)
    if not isinstance(read, dict) or isinstance(read.get("removed"), dict):
        return False
    try:
        _write(paths, dict(read, removed={"at": at, "by_lead": by_lead}))
    except OSError:
        return False
    if state is not None:
        state.removed = {"at": at, "by_lead": by_lead}
    log.error("the active lead says this lead was removed from the fleet: it takes no role "
              "any more (smoking-pi fleet lead leave turns it off and deletes its lead state)")
    return True


def adopt(paths, state: LeadState, leads: list, lead_list: dict) -> bool:
    """A standby takes the roster and lead list of its registry copy when
    the list is newer than the one it holds, so it points probes at the
    current lead, and learns whether it was removed (its role is then
    ``unlisted``), or that its role changed at the same epoch. Never on a
    lead that publishes. True when it changed."""
    with state._lock:
        if state.serving:
            return False
        try:
            new_list = protocol.decode(protocol.LeadEndpoints, lead_list)
            fresh = roster_of({"leads": leads}) or []
        except (protocol.ValidationError, RosterError):
            return False
        if new_list.epoch < state.endpoints.epoch:
            return False
        # The same epoch with another roster: a role changed and the list
        # did not (a retired lead made a standby again: `fleet lead
        # standby`; both are listed and pinned alike).
        roles = [(e["lead_id"], e["role"]) for e in fresh]
        if new_list.epoch == state.endpoints.epoch and roles == [
                (e["lead_id"], e["role"]) for e in state.roster]:
            return False
        read = statefile.read_object(paths.fleet)
        if not isinstance(read, dict):
            return False
        try:
            _write(paths, dict(read, leads=fresh, lead_list=protocol.encode(new_list)))
        except OSError:
            return False
        me = next((e for e in fresh if e["lead_id"] == state.lead_id), None)
        state.role = me["role"] if me else "unlisted"
        state.endpoints, state.roster = new_list, fresh
        state.roster_ids = frozenset(e["lead_id"] for e in fresh)
        return True


def _with_epoch(e: protocol.LeadEndpoints, epoch: int) -> protocol.LeadEndpoints:
    return protocol.LeadEndpoints(epoch=epoch, current=e.current, urls=e.urls,
                                  lead_mode=e.lead_mode, lead_id=e.lead_id,
                                  lead_intermediates=e.lead_intermediates)


def check(fleet: dict) -> None:
    """Raise RosterError when fleet.json's roster or lead list is there
    but cannot be used (absent is fine: the first start writes them)."""
    roster_of(fleet)
    _held_list(fleet)


#: How far above this lead's own epoch a probe's claim may be for the lead
#: to catch up with it. A legitimate gap is the number of list changes
#: (URLs, lead mode, roster) made after the backup this lead was restored
#: from: a handful. A larger claim is a bug or a hostile probe, and acting
#: on it would spend the epoch's range for nothing (it is never lowered).
#: A lead restored from an older backup still is brought up by a person:
#: `smoking-pi fleet lead catch-up` (fleet.admin catch_up_to).
CATCH_UP_MAX = 64
#: Never catch up into the last part of the range: the lead must always
#: have room left for its own changes.
EPOCH_LIMIT = EPOCH_MAX - 2**20
#: At most one catch-up per this many seconds. One is all a restored lead
#: needs (its list then sits above what every probe holds); without the
#: limit, a probe repeating a claim 64 ahead would move the epoch, rewrite
#: fleet.json and hand every probe a new list at each heartbeat.
CATCH_UP_EVERY = 600
#: How many times a lead that took the role without the old one (`fleet
#: lead promote --old-lead-gone`) publishes above that old lead's lists
#: (catch_up with ``retired``), per takeover. Kept in fleet.json
#: (``unplanned.moves_above``), written with the epoch it moves, so a
#: restart does not renew it. A lead that is really gone published a fixed
#: few lists after the copy this lead took over from (a copy is at most
#: about 10 minutes old when it dies): one move gets above the one most
#: probes hold, a second above another probe's later one, a third leaves
#: room. A replaced lead whose lists keep appearing above this lead's is
#: alive and serving: that is two leads, for a person, and no number of
#: moves settles it; past the budget this lead only counts and says so
#: (``replaced_publishing``). A new --old-lead-gone writes a new record,
#: so a new budget: bounded per person's action.
MOVES_ABOVE_MAX = 3
#: How far above this lead's epoch a list of the lead it replaced may be
#: for this lead to move above it (catch_up with ``retired``). That lead
#: published only the list changes made after the copy this lead took the
#: role from: a copy is at most about 10 minutes old (SNAPSHOT_SECONDS)
#: when its lead dies, and each change is a person's command (a rename, a
#: standby made or removed), so a few. 8 leaves room for an older copy. A
#: claim further above is not that: a broken or hostile probe, or a lead
#: that kept leading; it is refused like a restored backup's far claim
#: (counted, recorded with whose list, the doctor warns), spends no move
#: of the budget, and is not taken for two leads. `fleet lead catch-up`
#: is the way above it when a person knows better.
RETIRED_AHEAD_MAX = 8


def _rfc(t: float) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(int(t), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _moves(record: dict) -> int:
    """``unplanned.moves_above``: moves made above the replaced lead's
    lists since that takeover (absent: none; written by this release)."""
    moves = record.get("moves_above")
    return moves if type(moves) is int and moves >= 0 else 0


def _once(state: LeadState, node_id: str, seen: int) -> bool:
    key = (node_id, seen)
    if key in state._logged:
        return False
    if len(state._logged) > 10000:
        state._logged.clear()
    state._logged.add(key)
    return True


def catch_up(paths, state: LeadState, registry, seen: int, urls: tuple[str, ...],
             node_id: str = "?", now: float | None = None,
             retired: str | None = None) -> str:
    """A probe holds a list of this very lead with a higher epoch than this
    lead knows (it was restored from an older backup): publish the same
    list at ``seen + 1``, so the probe takes this lead's current one.

    With ``retired`` (a lead id): the probe's list is that retired lead's,
    at an epoch this lead's equals or is below (it published it before it
    knew it was replaced: `fleet lead promote --old-lead-gone`). The same
    move, the same limits; only the log says so. Never on a lead that does
    not serve: a lead that stepped down or was superseded meanwhile
    publishes nothing.

    Returns ``done`` (or nothing was needed), ``refused`` (the claim is
    more than CATCH_UP_MAX above this lead's epoch, or would reach
    EPOCH_LIMIT: logged once per node and epoch, counted and recorded in
    :meth:`LeadState.facts` for the doctor), ``later`` (a catch-up was made
    less than CATCH_UP_EVERY ago), ``spent`` (this lead already moved
    above the ``retired`` lead's lists MOVES_ABOVE_MAX times since it took
    the role from it: that lead still publishes, or a probe keeps claiming
    it does; recorded as ``replaced_publishing`` with the probes that
    reported it) or ``failed`` (fleet.json could not be read or written).
    For ``retired``, ``refused`` is a claim more than RETIRED_AHEAD_MAX
    above, which spends nothing. The file is written first and the list in memory
    replaced only after, so a disk error never leaves the lead publishing
    what it did not keep."""
    now = time.time() if now is None else now
    with state._lock:
        own = state.endpoints.epoch
        if seen < own or not state.serving:
            return "done"
        far = RETIRED_AHEAD_MAX if retired is not None else CATCH_UP_MAX
        if seen - own > far or seen + 1 > EPOCH_LIMIT:
            state.catch_up_refused += 1
            state.last_refused = {"at": _rfc(now), "node_id": node_id, "epoch": seen,
                                  "own": own, **({"lead_id": retired} if retired else {})}
            if not _once(state, node_id, seen):
                return "refused"
            if retired is not None:
                log.error("node %s holds retired lead %s's list at epoch %d (this lead's: "
                          "%d), %s; not acted on", node_id, retired, seen, own,
                          "too close to the end of the epoch range to go above it"
                          if seen + 1 > EPOCH_LIMIT else
                          f"more than {RETIRED_AHEAD_MAX} above: not a lead that is gone")
            else:
                log.error("node %s claims this lead's own list at epoch %d, %d above this "
                          "lead's %d: more than a restored backup's few list changes explain "
                          "(at most %d); not acted on. If this lead was restored from an old "
                          "backup: smoking-pi fleet lead catch-up", node_id, seen, seen - own,
                          own, CATCH_UP_MAX)
            return "refused"
        record = state.unplanned or {}
        if retired is not None and record.get("from_lead_id") != retired:
            return "done"  # not the lead this one took the role from (service._took_from)
        if retired is not None and _moves(record) >= MOVES_ABOVE_MAX:
            before = (state.replaced_publishing or {}).get("nodes") or []
            nodes = [*[n for n in before if n != node_id], node_id][-8:]
            state.replaced_publishing = {"at": _rfc(now), "node_id": node_id, "epoch": seen,
                                         "own": own, "lead_id": retired,
                                         "moves": _moves(record), "nodes": nodes}
            if _once(state, node_id, seen):
                log.error("node %s holds lead %s's list at epoch %d (this lead's: %d), and "
                          "this lead already published above that lead's lists %d time(s) "
                          "since it took the role from it: that lead still publishes, so two "
                          "leads serve this fleet; not acted on (docs/fleet.md, \"Two leads "
                          "serve\")", node_id, retired, seen, own, _moves(record))
            return "spent"
        whose = (f"retired lead {retired}'s list" if retired is not None
                 else "this lead's own list")
        # One limit per cause: a probe holding the replaced lead's list
        # never holds back the catch-up of a lead restored from a backup.
        last = state.last_retired_at if retired is not None else state.last_catch_up_at
        if last is not None and now - last < CATCH_UP_EVERY:
            if _once(state, node_id, seen):
                log.warning("node %s holds %s at epoch %d (this lead's: %d); this lead "
                            "caught up less than %d s ago and does not again before then",
                            node_id, whose, seen, own, CATCH_UP_EVERY)
            return "later"
        read = statefile.read_object(paths.fleet)
        if not isinstance(read, dict):
            return "failed"
        new = _with_epoch(state.endpoints, seen + 1)
        out = dict(read, lead_list=protocol.encode(new))
        if retired is not None:
            # The budget is spent in the same write as the epoch it moves.
            on_disk = read.get("unplanned")
            if not isinstance(on_disk, dict) or on_disk.get("from_lead_id") != retired:
                return "failed"
            moves = max(_moves(on_disk), _moves(record)) + 1
            out["unplanned"] = dict(on_disk, moves_above=moves)
        try:
            _write(paths, out)
        except OSError as err:
            log.error("could not write fleet.json to catch up with epoch %d (%s); the lead "
                      "keeps publishing epoch %d", seen, type(err).__name__, own)
            return "failed"
        state.endpoints = new
        if retired is not None:
            state.last_retired_at = now
            state.unplanned = dict(state.unplanned or {}, moves_above=moves)
        else:
            state.last_catch_up_at = now
        registry.mirror_epoch(new.epoch, urls, new.lead_mode)
        if retired is not None:
            log.warning("node %s held retired lead %s's list at epoch %d (published before "
                        "it knew it was replaced); this lead publishes its own at epoch %d",
                        node_id, retired, seen, new.epoch)
        else:
            log.warning("node %s held this lead's list at epoch %d, above this lead's own "
                        "(an older backup restored here?); publishing it again at epoch %d",
                        node_id, seen, new.epoch)
        return "done"


def above_stepped_down(paths, state: LeadState, registry, seen: int, urls: tuple[str, ...],
                       lead_id: str) -> bool:
    """A lead this one awaited said it stepped down, and that the last list
    it published was at ``seen`` (``published_epoch``): when that is not
    below this lead's own, publish this lead's list once at ``seen + 1``,
    so probes still holding that lead's list take this one's. Once per
    confirmed step-down (the caller confirms it in the same request, and a
    lead confirmed is awaited no more), so it spends no move of the budget
    (MOVES_ABOVE_MAX); bounded like a probe's report of a replaced lead's
    list (RETIRED_AHEAD_MAX above, never into EPOCH_LIMIT): further above
    is left to `fleet lead catch-up`. True when it moved."""
    with state._lock:
        own = state.endpoints.epoch
        if (not state.serving or seen < own or seen - own > RETIRED_AHEAD_MAX
                or seen + 1 > EPOCH_LIMIT):
            return False
        read = statefile.read_object(paths.fleet)
        if not isinstance(read, dict):
            return False
        new = _with_epoch(state.endpoints, seen + 1)
        try:
            _write(paths, dict(read, lead_list=protocol.encode(new)))
        except OSError as err:
            log.error("could not write fleet.json to publish above lead %s's last list (%s)",
                      lead_id, type(err).__name__)
            return False
        state.endpoints = new
        registry.mirror_epoch(new.epoch, urls, new.lead_mode)
        log.warning("lead %s stepped down after publishing lead list epoch %d; this lead "
                    "publishes its own at epoch %d, so probes holding that lead's list take "
                    "this one's", lead_id, seen, new.epoch)
        return True


def catch_up_to(paths, registry, lead_id: str, epoch: int, urls: tuple[str, ...]) -> int:
    """`smoking-pi fleet lead catch-up`: a person, with this lead's service
    stopped, sets the epoch this lead publishes to ``epoch`` (above what
    its probes hold). Only on the active, not superseded lead, only
    upwards, never into the last part of the range. Returns the new epoch;
    raises RosterError (nothing written) otherwise."""
    read = statefile.read_object(paths.fleet)
    if not isinstance(read, dict):
        raise RosterError()
    roster = roster_of(read) or []
    held = _held_list(read)
    me = next((e for e in roster if e["lead_id"] == lead_id), None)
    if (held is None or me is None or me["role"] != "active" or read.get("superseded")
            or epoch <= max(held.epoch, registry.legacy_epoch()) or epoch > EPOCH_LIMIT):
        raise RosterError()
    _write(paths, dict(read, lead_list=protocol.encode(_with_epoch(held, epoch))))
    registry.mirror_epoch(epoch, urls, held.lead_mode)
    log.warning("lead list epoch set to %d by a person (smoking-pi fleet lead catch-up)",
                epoch)
    return epoch


def supersede(paths, state: LeadState, epoch: int, by_lead: str, node_id: str,
              at: str) -> None:
    """Another lead of the roster published a newer list (a probe's
    heartbeat says so): this lead stops serving, for good, until a person
    acts. Recorded in fleet.json so a restart does not resume serving.

    Fails closed: the lead stops serving at once, whether or not the
    record reaches the disk. When it cannot (fleet.json unreadable, a disk
    error), the record says ``saved: false``, the log says so at the
    highest level, and the doctor fails on it all the same. After a
    restart such a lead serves again only until the next heartbeat of a
    probe holding the newer list, which supersedes it again; and a
    fleet.json that cannot be read keeps it from serving at all
    (``state_corrupt``)."""
    with state._lock:
        if state.superseded is not None:
            return
        record = {"at": at, "epoch": epoch, "lead_id": by_lead, "node_id": node_id}
        saved = False
        read = statefile.read_object(paths.fleet)
        if isinstance(read, dict):
            try:
                _write(paths, dict(read, superseded=record))
                saved = True
            except OSError as err:
                log.critical("could not record in fleet.json that this lead was replaced "
                             "(%s): it stops serving now, and a restart would serve again "
                             "until a probe says so again", type(err).__name__)
        else:
            log.critical("could not record that this lead was replaced: fleet.json is "
                         "unreadable (a restart will not serve on it either); it stops "
                         "serving now")
        state.superseded = dict(record, saved=saved) if not saved else record
        log.error("lead %s published lead list epoch %d, above this lead's %d (reported by "
                  "node %s): this lead was replaced and refuses every probe from now on",
                  by_lead, epoch, state.endpoints.epoch, node_id)
