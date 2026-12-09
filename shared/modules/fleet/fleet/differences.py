"""What a lead that stepped down had that this lead does not (docs/fleet.md,
"Two leads serve").

A lead that steps down (fleet/stepdown.py) sends, with its ``stepped_down``
notice, every node of its registry as it stood then
(``LeadStateRequest.registry``). When this lead confirms that step-down
(the notice is authenticated by that lead's client certificate, and only a
lead this one awaits is heard: roster.awaits), it compares the digest with
its own registry and keeps what differs, in ``lead/differences.json``:

* ``unknown_here``: active there, unknown here (enrolled there while two
  leads served): such a probe is refused here and must join again;
* ``state_there``: revoked, or left, there; active here;
* ``named_there``: named, or filed under a site, differently there.

Nothing of it is ever applied: the digest is the other lead's word, and
whoever holds a retired lead's key could send any. It is shown (`fleet
status`, `fleet nodes`, the doctor) with the command that applies each, and
an entry goes by itself once this lead's registry agrees with it (the node
joined here, was revoked here, renamed here). `smoking-pi fleet lead
dismiss-differences` drops the rest; it touches no measurement.

Every value was validated on the way in (protocol.registry_entry: a UUID,
a state from a literal set, names that :func:`protocol.valid_name` takes)
and is validated again when read, so nothing else is ever printed. The
file is bounded: one record per lead of the roster (at most 16), each list
at most LIST_MAX entries, the count of any beyond kept.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
from typing import Iterable

from . import protocol, statefile
from .layout import LeadPaths

log = logging.getLogger("fleet")

#: Most entries of each kind one record keeps; the count of any beyond is
#: kept (``*_not_listed``).
LIST_MAX = 128
#: Most records kept (one per lead that stepped down; a roster has 16).
RECORDS_MAX = 16
KINDS = ("unknown_here", "state_there", "named_there")


def compare(registry, lead_id: str, at: str, entries: Iterable, malformed: int,
            refused: str | None, skip_state: Iterable[str] = ()) -> dict:
    """The record for one lead that stepped down: its digest (``entries``,
    already validated) against this registry. ``skip_state``: node ids
    whose revocation is already pending here another way (the step-down's
    own revocation list), not listed twice."""
    here = {n["node_id"]: n for n in registry.nodes()}
    skip = set(skip_state)
    found: dict[str, list] = {k: [] for k in KINDS}
    seen = 0
    for e in entries:
        seen += 1
        mine = here.get(e.node_id)
        if mine is None:
            if e.state == "active":
                found["unknown_here"].append({"node_id": e.node_id, "node_name": e.node_name,
                                              "site_name": e.site_name})
            continue
        if (e.state in ("revoked", "left") and mine["state"] == "active"
                and e.node_id not in skip):
            found["state_there"].append({"node_id": e.node_id, "node_name": mine["node_name"],
                                         "state": e.state})
        if mine["state"] == "active" and (
                e.node_name != mine["node_name"]
                or (e.site_name is not None and e.site_name != mine.get("site_name"))):
            found["named_there"].append({"node_id": e.node_id, "node_name": e.node_name,
                                         "site_name": e.site_name,
                                         "here_name": mine["node_name"],
                                         "here_site": mine.get("site_name")})
    out: dict = {"lead_id": lead_id, "at": at, "nodes": seen, "malformed": int(malformed),
                 "refused": refused}
    for k in KINDS:
        out[k] = found[k][:LIST_MAX]
        out[k + "_not_listed"] = max(len(found[k]) - LIST_MAX, 0)
    return out


@contextlib.contextmanager
def _locked(paths: LeadPaths):
    """One writer at a time: the lead's service (keep) and `fleet lead
    dismiss-differences` (dismiss, run in the same volume) both read, change
    and write the file; without it one could lose the other's record."""
    lock = paths.differences.with_name(paths.differences.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _read(paths: LeadPaths) -> dict:
    data = statefile.read_object(paths.differences)
    if not isinstance(data, dict) or not isinstance(data.get("leads"), dict):
        return {"leads": {}}
    return data


def keep(paths: LeadPaths, record: dict) -> None:
    """Write one lead's record (replacing that lead's earlier one). Never
    raises: a disk error is logged and the record is lost (the step-down
    record on the other lead still lists its term)."""
    try:
        with _locked(paths):
            data = _read(paths)
            leads = {k: v for k, v in data["leads"].items() if protocol.valid_uuid(k)
                     and isinstance(v, dict) and k != record["lead_id"]}
            leads[record["lead_id"]] = record
            if len(leads) > RECORDS_MAX:
                newest = sorted(leads.items(), key=lambda kv: str(kv[1].get("at") or ""))
                leads = dict(newest[-RECORDS_MAX:])
            statefile.write_object(paths.differences, {"leads": leads})
    except OSError as err:
        log.error("could not keep what lead %s had that this lead does not (%s)",
                  record["lead_id"], type(err).__name__)


def _valid_entry(kind: str, e) -> bool:
    if not isinstance(e, dict) or not protocol.valid_uuid(e.get("node_id")):
        return False
    names = [e.get("node_name")]
    if kind == "named_there":
        names += [e.get("here_name")]
    for n in names:
        if not isinstance(n, str) or not protocol.valid_name(n):
            return False
    for k in ("site_name", "here_site"):
        v = e.get(k)
        if v is not None and (not isinstance(v, str) or not protocol.valid_name(v)):
            return False
    return kind != "state_there" or e.get("state") in ("revoked", "left")


def pending(paths: LeadPaths, registry) -> list[dict]:
    """The records with what still differs: an entry this registry now
    agrees with is left out (the node is known here; is no longer active
    here; has the name and site the other lead gave it). A record with
    nothing left is left out. Every value validated again; one that is
    not is counted in ``malformed``, never returned."""
    here = {n["node_id"]: n for n in registry.nodes()}
    out = []
    for lead_id, rec in sorted(_read(paths)["leads"].items()):
        if not protocol.valid_uuid(lead_id) or not isinstance(rec, dict):
            continue
        malformed = rec.get("malformed") if type(rec.get("malformed")) is int else 0
        left: dict = {}
        for kind in KINDS:
            items = rec.get(kind) if isinstance(rec.get(kind), list) else []
            keep_ = []
            for e in items:
                if not _valid_entry(kind, e):
                    malformed += 1
                    continue
                mine = here.get(e["node_id"])
                if kind == "unknown_here" and mine is not None:
                    continue
                if kind != "unknown_here" and (mine is None or mine["state"] != "active"):
                    continue
                if kind == "named_there" and mine["node_name"] == e["node_name"] and (
                        e.get("site_name") is None
                        or e.get("site_name") == mine.get("site_name")):
                    continue
                keep_.append(e)
            left[kind] = keep_
            n = rec.get(kind + "_not_listed")
            left[kind + "_not_listed"] = n if type(n) is int and n >= 0 else 0
        refused = rec.get("refused") if rec.get("refused") in ("not_a_list", "too_many",
                                                              "none_sent") else None
        if not any(left[k] or left[k + "_not_listed"] for k in KINDS) and not malformed \
                and refused is None:
            continue
        at = rec.get("at") if isinstance(rec.get("at"), str) else None
        try:
            protocol.parse_time(at or "")
        except ValueError:
            at = None
        out.append(dict(left, lead_id=lead_id, at=at, malformed=malformed, refused=refused))
    return out


def kept_for(paths: LeadPaths, lead_id: str) -> bool:
    """Whether a record for that lead is on disk (its digest was compared)."""
    return lead_id in _read(paths)["leads"]


def dismiss(paths: LeadPaths, lead_id: str | None = None) -> int:
    """Drop the records (all, or one lead's). Returns how many went. Never
    touches the registry or a store."""
    with _locked(paths):
        leads = _read(paths)["leads"]
        gone = [k for k in leads if lead_id is None or k == lead_id]
        if not gone:
            return 0
        statefile.write_object(paths.differences,
                               {"leads": {k: v for k, v in leads.items() if k not in gone}})
    return len(gone)
