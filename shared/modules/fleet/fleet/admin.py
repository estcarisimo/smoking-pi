"""The lead's administration: ``python -m fleet.admin <command>``.

Run by ``smoking-pi fleet init|token|nodes|label|revoke|delete-data|ca|lead catch-up``
(cli/lib/fleet.sh)
inside the fleet-lead container (``compose exec``, or ``compose run`` when
it is not running), because that is where the lead's volume and
``cryptography`` are. Not meant to be typed: the commands are the
interface.

Output contract: what the command prints for a person goes to stdout; the
one exception is ``token``, whose stdout is the join string alone (the
command prints it once and it is never stored) with everything else on
stderr. Exit 0 done, 1 refused (with a sentence on stderr), 2 usage.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization

from . import differences, pki, protocol, roster, settings, statefile
from . import store as store_mod
from .agent import software_version
from .directory import DATA_TEXT as _DATA_TEXT
from .directory import history_text, holes_text, verified_through
from .influx import InfluxError
from .layout import LeadPaths, lead_paths
from .lead import make_store, open_state, read_fleet, reader_facts
from .promote import plan as promote_plan
from .registry import (LEAD_PICKUP_SECONDS, LEAD_TOKEN_TTL_DEFAULT, TOKEN_TTL_DEFAULT,
                       TOKEN_TTL_MAX, Registry, RegistryRetired, keeps_history)
from .standby import StandbyFailed, valid_snapshot
from .statefile import ABSENT, CORRUPT
from .transport import HttpsTransport


class Refusal(Exception):
    """A refusal with the sentence to print."""


def _err(text: str) -> None:
    print(text, file=sys.stderr)


def _when(ts) -> str:
    if ts is None:
        return "never"
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _rfc(ts) -> str | None:
    return None if ts is None else pki.rfc3339(dt.datetime.fromtimestamp(int(ts),
                                                                          dt.timezone.utc))


def _ago(ts, now: float) -> str:
    if ts is None:
        return "never"
    s = max(0, int(now - ts))
    if s < 120:
        return f"{s} s ago"
    if s < 7200:
        return f"{s // 60} min ago"
    if s < 172800:
        return f"{s // 3600} h ago"
    return f"{s // 86400} d ago"


def _url_problems(cfg: settings.Settings) -> list[str]:
    return [p for p in cfg.problems if p.startswith("FLEET_LEAD_URLS")]


def _loaded(paths: LeadPaths):
    fleet = read_fleet(paths)
    if fleet == ABSENT:
        raise Refusal("No fleet is initialized on this lead: smoking-pi fleet init")
    if fleet == CORRUPT:
        raise Refusal("This lead's fleet.json is corrupt; nothing is changed until a person "
                      "looks at it (docs/fleet.md).")
    ca, registry, problem = open_state(paths)
    if problem is not None:
        raise Refusal("This lead's state is broken: " + problem + ".")
    return fleet, ca, registry


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


INIT_PREFIX = ".init-"


def remove_init_leftovers(paths: LeadPaths) -> int:
    """An init killed before its rename leaves its scratch directory, with a
    copy of a root key that belongs to no fleet: removed, and said."""
    removed = 0
    for leftover in sorted(paths.root.glob(INIT_PREFIX + "*")):
        if leftover.is_dir() and not leftover.is_symlink():
            shutil.rmtree(leftover, ignore_errors=True)
            removed += 1
    if removed:
        _err(f"Removed {removed} unfinished fleet creation(s) left by an interrupted "
             "'fleet init' (keys of a fleet that never existed).")
    return removed


def init(paths: LeadPaths, cfg: settings.Settings, name: str) -> dict:
    """Create the fleet: its id, the root, this lead's intermediate, the
    registry and the server certificate, then fleet.json, whose presence
    means "initialized". Built in a scratch directory and renamed into
    place, so an interrupted init leaves nothing half made."""
    if not protocol.valid_name(name):
        raise Refusal("The fleet name: 1 to 64 letters, digits, spaces and . _ - ' ( )")
    if _url_problems(cfg):
        # Each problem already names the setting (fleet/settings.py).
        raise Refusal("; ".join(_url_problems(cfg)))
    if not cfg.lead_urls:
        raise Refusal("A lead needs at least one URL nodes reach it at (FLEET_LEAD_URLS).")
    existing = read_fleet(paths)
    if existing == CORRUPT:
        raise Refusal("This lead's fleet.json is corrupt; no fleet is created over it.")
    if existing != ABSENT:
        raise Refusal(f"A fleet is already initialized here ({existing['fleet_id']}).")
    target = paths.fleet.parent
    if target.exists():
        raise Refusal(f"{target} exists without fleet.json: a person should look at it "
                      "before a new fleet is created over it.")
    paths.root.mkdir(parents=True, exist_ok=True)
    remove_init_leftovers(paths)
    scratch = Path(tempfile.mkdtemp(prefix=INIT_PREFIX, dir=paths.root))
    try:
        staged = LeadPaths(scratch)
        fleet_id, lead_id = str(uuid.uuid4()), str(uuid.uuid4())
        ca = pki.create(staged, fleet_id, lead_id)
        registry = Registry(staged.registry)
        registry.create()
        pki.ensure_server_cert(staged, ca, lead_id, pki.url_hosts(cfg.lead_urls))
        fleet = {"fleet_id": fleet_id, "lead_id": lead_id, "name": name,
                 "created_at": protocol.now_rfc3339()}
        # fleet.json with its roster (this lead, active) and the first lead
        # list (epoch 1): fleet/roster.py.
        roster.ensure(staged, fleet, registry, lead_id, tuple(cfg.lead_urls), cfg.lead_mode,
                      pki.fingerprint(ca.intermediate))
        os.rename(staged.fleet.parent, target)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return dict(fleet, root_sha256=ca.root_sha256)


# ---------------------------------------------------------------------------
# token
# ---------------------------------------------------------------------------


def parse_ttl(text: str) -> int:
    m = re.fullmatch(r"([0-9]{1,5})([smh]?)", text.strip(), re.ASCII)
    if not m:
        raise Refusal("--ttl: a number of minutes, or with a unit: 90s, 30m, 2h")
    n, unit = int(m.group(1)), m.group(2) or "m"
    seconds = n * {"s": 1, "m": 60, "h": 3600}[unit]
    if not 60 <= seconds <= TOKEN_TTL_MAX:
        raise Refusal("--ttl: from 1 minute to 24 hours")
    return seconds


def _own(cfg: settings.Settings, fleet: dict) -> settings.Settings:
    """``cfg`` with FLEET_LEAD_URLS as this lead takes it at start
    (lead.own_settings, roster.own_lead_urls): a join string or a catch-up
    names this lead's own addresses, never another lead's from the setting."""
    own = roster.own_lead_urls(fleet, str(fleet.get("lead_id", "")), tuple(cfg.lead_urls))
    if own.urls == tuple(cfg.lead_urls):
        return cfg
    return dataclasses.replace(cfg, lead_urls=own.urls)


def token(paths: LeadPaths, cfg: settings.Settings, ttl: int, name: str | None,
          site: str | None) -> tuple[str, dict]:
    """A join string (returned, never stored) and what to say about it."""
    for label, value in (("--name", name), ("--site", site)):
        if value is not None and not protocol.valid_name(value):
            raise Refusal(f"{label}: 1 to 64 letters, digits, spaces and . _ - ' ( )")
    fleet, ca, registry = _loaded(paths)
    _serving_roster(fleet)  # a node joins the active lead only
    cfg = _own(cfg, fleet)
    if not cfg.lead_urls:
        raise Refusal("FLEET_LEAD_URLS is empty: a join string must say where the lead is.")
    secret, record = registry.add_token(ttl, name, site)
    join = protocol.JoinString(
        fleet_id=fleet["fleet_id"], lead_urls=tuple(cfg.lead_urls[:8]),
        token=protocol.Secret(secret), root_sha256=ca.root_sha256,
        expires_at=_rfc(record.expires_at))
    return join.to_string(), {"expires_at": _rfc(record.expires_at), "node_name": name,
                              "site_name": site}


# ---------------------------------------------------------------------------
# nodes, revoke
# ---------------------------------------------------------------------------


def _report(text) -> dict | None:
    try:
        data = json.loads(text) if text else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _replicates(node: dict) -> bool:
    """Whether the node's last heartbeat here said it can replicate (True
    when this lead has none from it yet: it is given the benefit)."""
    last = _report(node.get("last_heartbeat"))
    caps = ((last or {}).get("inventory") or {}).get("capabilities")
    return not isinstance(caps, list) or "replication" in caps


def _capable(node: dict, capability: str) -> bool:
    """Whether the node's last heartbeat here listed ``capability`` (False
    when this lead has none from it yet)."""
    last = _report(node.get("last_heartbeat"))
    caps = ((last or {}).get("inventory") or {}).get("capabilities")
    return isinstance(caps, list) and capability in caps


def data_state(node: dict, row: dict | None, store_id: str | None,
               serving: bool = False, store_ready: bool = True) -> str:
    """Where the node's data stands on this lead, one word (docs/fleet-reference.md,
    "Data: what the lead stores"). ``serving``: this lead is the fleet's
    active one with a store. There, an active node without an open store
    (none, closed, or no token) is said for what it is: ``no_replication``
    (it sends no data by design:
    an older agent, a ClickHouse probe), ``store_unavailable`` (this lead's
    InfluxDB is not available now: no store can be given), or ``no_store``
    (one could be given and is not yet: its next heartbeat does it; a fault
    if it lasts)."""
    if serving and node["state"] == "active":
        no_token = row is None or row.get("closed_at") is not None or not row.get("auth_id")
        if no_token and not _replicates(node):
            return "no_replication"
        if no_token:
            return "no_store" if store_ready else "store_unavailable"
    if row is None:
        return "none"
    if row.get("closed_at") is not None or node["state"] in ("revoked", "left"):
        return "closed"
    if store_id and node.get("reported_store_id") == store_id:
        return "replicating"
    if row.get("auth_id"):
        return "token_sent"
    return "pending"


def history(node: dict, row: dict | None) -> dict | None:
    """The periods of a probe's history that are not on this lead (they are
    on the lead that led then), and ``starts``: where the copy here starts,
    when nothing from before the first period is here. None: none known."""
    gaps = store_mod.gaps_of(row or {})
    if not gaps:
        return None
    starts = None
    # The bucket was made by a move of the role, and nothing from before is here.
    if gaps[0][0] < row["created_at"] and gaps[0][0] <= node["first_joined"]:
        starts, gaps = gaps[0][1], gaps[1:]
    return {"starts": _rfc(starts),
            "missing": [{"since": _rfc(a), "until": _rfc(b)} for a, b in gaps]}


def node_view(node: dict, now: float, row: dict | None = None,
              store_id: str | None = None, silent: dict | None = None,
              checked: bool = True, serving: bool = False,
              store_ready: bool = True) -> dict:
    last = _report(node.get("last_heartbeat"))
    state = node["state"]
    stale = (state == "active" and node.get("last_seen") is not None
             and now - node["last_seen"] > 5 * protocol.HEARTBEAT_DEFAULT)
    replication = _report(node.get("replication"))
    seed = _report(node.get("seed_report"))
    data = data_state(node, row, store_id, serving, store_ready)
    stalled_since = (replication or {}).get("stalled_since")
    nothing = (silent or {}).get(node["node_id"])
    if data in ("replicating", "token_sent"):
        if stalled_since:
            data = "stalled"        # the probe says its queue does not move
        elif nothing:
            data = "no_new_data"    # this lead sees nothing new; it cannot tell why
        elif data == "replicating" and not checked:
            data = "unchecked"      # the lead's own view is not available now
    view = {
        "node_id": node["node_id"], "node_name": node["node_name"],
        "name_set_by": "operator" if node.get("name_by_operator") else "node",
        "site_id": node["site_id"], "site_name": node["site_name"],
        "site_set_by": "operator" if node.get("site_by_operator") else "node",
        "state": state, "state_reason": node.get("state_reason"), "stale": stale,
        "is_lead": False,
        "enrolled_at": _rfc(node["enrolled_at"]), "last_seen": _rfc(node.get("last_seen")),
        "version": node.get("version"), "edition": node.get("edition"),
        # Whether the lead alerts for this node (alerter/fleet_nodes.py):
        # only when its last heartbeat said so (a probe with no store).
        "alerts_by_lead": _capable(node, "alerts_by_lead"),
        "lead_epoch": node.get("lead_epoch"),
        "cert_not_after": _rfc(node.get("cert_not_after")),
        "instance_id": node["instance_id"], "last_heartbeat": last,
        "data": {
            "location": "bucket" if row else None,
            "state": data,
            "stalled_since": stalled_since,
            "newest_point": _rfc(nothing["newest_point"]) if nothing
            and nothing.get("newest_point") else None,
            "bucket_name": row["bucket_name"] if row else None,
            "bucket_id": row["bucket_id"] if row else None,
            "token_issued_at": _rfc(row.get("token_issued_at")) if row else None,
            "closed_at": _rfc(row.get("closed_at")) if row else None,
        },
        "replication": (dict(replication, reported_at=_rfc(node.get("replication_at")))
                        if replication else None),
        "seed": (dict(seed, reported_at=_rfc(node.get("seed_report_at"))) if seed else None),
        # Verifying this lead's copy: the probe's last report (fleet/reconcile.py);
        # null for a probe that does not verify (an older release, or not asked yet).
        "reconcile": (last or {}).get("reconcile") if isinstance(
            (last or {}).get("reconcile"), dict) else None,
        # False: a probe with no store (registry.keeps_history).
        "keeps_history": keeps_history(node),
        # What this lead's copy lacks because another lead led then and the
        # probe keeps no measurements to send again (Store._settle_gap).
        "history": history(node, row),
        "seed_requested": ({"since": _rfc(row["seed_since"]), "until": _rfc(row["seed_until"]),
                            "sent_at": _rfc(row["seed_sent_at"]),
                            "result": row.get("seed_result")}
                           if row and row.get("seed_sent_at") else None),
    }
    return view


def lead_view(view: dict | None, cfg: settings.Settings, store: store_mod.Store) -> dict:
    """The lead's own installation as a node (FLEET_LEAD_MODE=node): its
    data is its local bucket, not a copy. Built from its registry row when
    its agent joined this fleet; else from this host's settings, with
    ``state`` null (it is in no registry state: it never joined). The data
    is ``local`` only when InfluxDB confirms the bucket exists, ``unknown``
    when it does not answer or has no such bucket. Its version is the
    release this lead's service runs (SMOKING_PI_VERSION), which is current
    even when its own agent is stopped or not yet restarted after an
    upgrade; on a source checkout (``dev``), what its agent last reported,
    if anything. A lead whose agent never joined sends no heartbeat: its
    row had no version at all."""
    if view is None:
        view = {
            "node_id": cfg.node_id, "node_name": cfg.node_name, "name_set_by": "node",
            "site_id": None, "site_name": cfg.site_name, "site_set_by": "node",
            "state": None, "state_reason": None, "stale": False, "enrolled_at": None,
            "last_seen": None, "version": None, "edition": "pro", "lead_epoch": None,
            "cert_not_after": None,
            "instance_id": None, "last_heartbeat": None, "replication": None, "seed": None,
            "seed_requested": None, "reconcile": None, "history": None, "keeps_history": True}
    local = store.cfg.backend == "influxdb"
    bucket_id = store.local_bucket_id() if local else None
    running = software_version()
    version = running if running not in ("dev", "unknown") else (view.get("version") or running)
    view = dict(view, is_lead=True, version=version, data={
        "location": "local" if local else None,
        "state": ("local" if bucket_id else "unknown") if local else "none",
        "bucket_name": store.cfg.local_bucket if local else None,
        "bucket_id": bucket_id,
        "token_issued_at": None, "closed_at": None})
    return view


def _silent_from_status(paths: LeadPaths) -> dict | None:
    """The serving lead's directory facts (no_new_data), from its status
    file: this command runs in another process. None (unknown) when the
    file is missing, older than 5 minutes (the lead is not running), or the
    directory has not written yet."""
    read = statefile.read_object(paths.status)
    if not isinstance(read, dict) or time.time() - float(read.get("at") or 0) > 300:
        return None
    directory = ((read.get("lead") or {}).get("store") or {}).get("directory")
    if not isinstance(directory, dict) or directory.get("state") not in ("ok", "failing"):
        return None
    return {str(e.get("node_id")): e for e in directory.get("no_new_data") or []
            if isinstance(e, dict)}


def _store_state_from_status(paths: LeadPaths) -> str | None:
    """The serving lead's store state (``ready``, ``unreachable``...) from
    its status file, None when the lead is not running."""
    read = statefile.read_object(paths.status)
    if not isinstance(read, dict) or time.time() - float(read.get("at") or 0) > 300:
        return None
    state = ((read.get("lead") or {}).get("store") or {}).get("state")
    return state if isinstance(state, str) else None


def _unplanned_note(paths: LeadPaths) -> str | None:
    """On a lead that took the role without the old one: until every old
    lead confirmed it stepped down (or was removed), what that means for
    this list. And what was applied from the old lead when it did."""
    me = lead_self(paths)
    rec = me.get("unplanned")
    if me.get("role") != "active" or not isinstance(rec, dict):
        return None
    lines = []
    try:
        from types import SimpleNamespace

        from .service import adoption_facts
        _fleet, ca, registry = _loaded(paths)
        promoted = (protocol.parse_time(me["promoted_at"]).timestamp()
                    if me.get("promoted_at") else None)
        adoption = adoption_facts(SimpleNamespace(promoted_at=promoted, role="active"),
                                  registry, pki.fingerprint(ca.intermediate), time.time())
    except (Refusal, ValueError):
        adoption = None
    if adoption is not None:
        lines.append(f"Adoption of certificates the old lead issued: {adoption['state']} "
                     f"({adoption['why']}; it ends at {adoption['until']} at the latest).")
    if rec.get("unconfirmed"):
        lines.append(
            f"This lead took the role without the old lead at {rec.get('at')}, from records "
            f"as of {rec.get('as_of')}. A probe revoked on the old lead after that is active "
            "here: revoke it again. 'adopted' marks probes the old lead renewed after it. "
            "(Until the old lead says it stepped down, or 'smoking-pi fleet lead remove' "
            "takes it out.)")
    pending = pending_revocations(paths, rec)
    if pending:
        lines.append(f"The old lead reports {len(pending)} probe(s) revoked on it after the "
                     "records this lead took the role from, still active here. Not applied "
                     "by themselves (only you can tell whether the old lead's word is good); "
                     "to apply them:")
        lines += [f"  smoking-pi fleet revoke {a['node_id']}    # {a.get('node_name')}, "
                  f"revoked there at {a.get('revoked_at')}" for a in pending]
        more = int(rec.get("revocations_not_listed") or 0)
        if more:
            lines.append(f"  ({more} more reported, not shown: the list keeps "
                         "the first 256)")
        lines.append("  (An entry goes once its probe is revoked here; 'smoking-pi fleet "
                     "lead remove' of the old lead dismisses the whole list.)")
    return "\n".join(lines) or None


def pending_revocations(paths: LeadPaths, rec: dict | None = None) -> list[dict]:
    """The revocations a returning old lead reported (unplanned
    ``revocations_pending``) whose node is still active here. An entry goes
    once its node is revoked here (or left); the whole list goes when the
    old lead is taken out of the roster (`fleet lead remove`): that is how
    to dismiss it."""
    me = lead_self(paths) if rec is None else None
    if rec is None:
        rec = (me or {}).get("unplanned")
    listed = (rec or {}).get("revocations_pending") or []
    if not listed or not _old_lead_listed(paths, rec):
        return []
    try:
        _fleet, _ca, registry = _loaded(paths)
    except Refusal:
        return []
    return [a for a in listed if isinstance(a, dict)
            and (registry.node(str(a.get("node_id"))) or {}).get("state") == "active"]


def _old_lead_listed(paths: LeadPaths, rec: dict | None) -> bool:
    """Whether the lead this one took the role from is still in the roster."""
    fleet = read_fleet(paths)
    if not isinstance(fleet, dict):
        return False
    try:
        leads = roster.roster_of(fleet) or []
    except roster.RosterError:
        return False
    return any(e["lead_id"] == (rec or {}).get("from_lead_id") for e in leads)


def _retired_note(paths: LeadPaths) -> str | None:
    """On a lead that handed the role over: say so before its (frozen) list."""
    me = lead_self(paths)
    if me.get("role") != "retired":
        return None
    fleet = read_fleet(paths)
    try:
        held = roster._held_list(fleet) if isinstance(fleet, dict) else None
    except roster.RosterError:
        held = None
    where = f" The fleet's lead is at {held.current}." if held is not None else ""
    return (f"This lead was retired at {me.get('retired_at') or '?'} (fleet lead promote on "
            f"another Pi).{where} What follows is its record as of then; its probes' data up "
            "to then stays here.")


def nodes(paths: LeadPaths, cfg: settings.Settings,
          store: store_mod.Store | None = None) -> list[dict]:
    _fleet, ca, registry = _loaded(paths)
    store = store or make_store(cfg, ca, registry)
    silent = _silent_from_status(paths)
    me = lead_self(paths)
    return node_views(registry, cfg, store, silent if silent is not None else {},
                      checked=silent is not None,
                      serving=me.get("role") == "active" and not me.get("superseded"),
                      store_ready=_store_state_from_status(paths) == "ready")


def node_views(registry: Registry, cfg: settings.Settings,
               store: store_mod.Store, silent: dict | None = None,
               checked: bool = True, serving: bool = False,
               store_ready: bool | None = None) -> list[dict]:
    """Every node as `fleet nodes --json` shows it, this lead first when it
    measures (also what the lead's node directory writes: fleet/directory.py).
    ``silent``: the nodes that report in and send nothing (the directory's
    facts; in the serving lead, read from its store). ``serving``: this is
    the fleet's active lead (an active node with no open store here is then
    said for what it is: data_state). ``store_ready``: whether its store can
    give one now (by default, this process's store state)."""
    now = time.time()
    rows = registry.node_stores()
    store_id = registry.store_id()
    if silent is None:
        facts = getattr(store, "directory_facts", None) or {}
        silent = {str(e.get("node_id")): e for e in facts.get("no_new_data") or []
                  if isinstance(e, dict)}
    serving = serving and store.configured
    if store_ready is None:
        store_ready = store.state == "ready"
    # This Pi's own node is never given a store here (Store.is_lead_self):
    # never "no store" on it, in either lead mode. A dedicated lead's own
    # enrolled agent is a row with no data in the fleet, as its mode says.
    own = getattr(store, "own_node_id", None) or store.lead_node_id
    views = [node_view(n, now, rows.get(n["node_id"]), store_id, silent, checked,
                       serving and n["node_id"] != own, store_ready)
             for n in registry.nodes()]
    # Taken in after an unplanned promotion: their certificate came from the
    # old lead after the copy (LeadService._adopt).
    adopted = registry.adopted()
    for view in views:
        view["adopted_at"] = _rfc(adopted[view["node_id"]]) if view["node_id"] in adopted \
            else None
    since = getattr(store, "active_since", None)
    if since:
        # This lead took the role over then (fleet lead promote): a probe's
        # silence here counts from that moment, not from when it joined.
        for view in views:
            view["data_since"] = _rfc(since)
    if store.lead_node_id:
        mine = [v for v in views if v["node_id"] == store.lead_node_id]
        others = [v for v in views if v["node_id"] != store.lead_node_id]
        views = [lead_view(mine[0] if mine else None, cfg, store)] + others
    return views




def nodes_text(views: list[dict], now: float) -> str:
    if not views:
        return "No nodes yet: smoking-pi fleet token prints a join string for one."
    rows = [("NODE", "NAME", "SITE", "STATE", "LAST SEEN", "VERSION", "DATA",
             "VERIFIED TO", "CERTIFICATE UNTIL")]
    labeled = False
    for v in views:
        state = ((v["state"] or "not joined") + (" (silent)" if v["stale"] else "")
                 + (", adopted" if v.get("adopted_at") else ""))
        if v.get("is_lead"):
            # As the Fleet views say it (fleet/directory.py state_text).
            state = "this lead" if v["state"] is None else f"{state} (this lead)"
        last = v["last_seen"]
        seen = _ago(protocol.parse_time(last).timestamp(), now) if last else "never"
        name = v["node_name"] + (" *" if v.get("name_set_by") == "operator" else "")
        site = v["site_name"] + (" *" if v.get("site_set_by") == "operator" else "")
        labeled = labeled or name.endswith(" *") or site.endswith(" *")
        data = (_DATA_TEXT.get((v.get("data") or {}).get("state") or "none", "-")
                + holes_text(v) + history_text(v))
        verified = verified_through(v)
        verified = verified[:16].replace("T", " ") if isinstance(verified, str) else "-"
        rows.append((v["node_id"][:8], name, site, state, seen, v["version"] or "?", data,
                     verified, (v["cert_not_after"] or "-")[:10]))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    text = "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows)
    elsewhere = [v["node_name"] for v in views if v.get("history")]
    if elsewhere:
        whose = "its" if len(elsewhere) == 1 else "their"
        text += (f"\nHistory not here: {', '.join(elsewhere)} kept no measurements of {whose} "
                 "own when the lead role moved. 'smoking-pi fleet lead copy-history' brings over "
                 "what the lead that led then holds, and says why the rest stays on this record "
                 "(docs/fleet.md, \"Bringing the history over\").")
    if labeled:
        text += "\n* set on this lead (smoking-pi fleet label), whatever the node calls itself"
    return text


def _one(registry, ref: str) -> dict:
    found = registry.find(ref)
    if not found:
        raise Refusal(f"No node matches '{ref}' (its id, 8 or more of its first characters, "
                      "or its exact name: smoking-pi fleet nodes).")
    if len(found) > 1:
        raise Refusal(f"'{ref}' matches {len(found)} nodes; use more of the id.")
    return found[0]


def revoke(paths: LeadPaths, ref: str, cfg: settings.Settings | None = None) -> str:
    fleet, ca, registry = _loaded(paths)
    _serving_roster(fleet)  # only the active lead revokes: the others' records go nowhere
    node = _one(registry, ref)
    store = make_store(cfg or settings.load(), ca, registry)
    if node["state"] == "revoked":
        store.close(node["node_id"])  # a token a failed earlier attempt left
        return f"Node {node['node_id']} ({node['node_name']}) was already revoked."
    registry.set_state(node["node_id"], "revoked", "operator")
    store.close(node["node_id"])
    pending = registry.token_deletions()
    tail = ("" if not pending else " Its write token is deleted once InfluxDB answers "
            "(the lead retries every minute); its writes are refused meanwhile.")
    return (f"Revoked node {node['node_id']} ({node['node_name']}). Its writes to the store "
            "are refused from now on and its next heartbeat is told to stop; only a new "
            "join string brings it back. Its data stays on this lead (smoking-pi fleet "
            "delete-data removes it)." + tail)


def _is_own_installation(ref: str, cfg: settings.Settings) -> bool:
    """Whether ``ref`` names this lead's own installation as `fleet nodes`
    shows it: its id, 8 or more of its first characters, or its name."""
    own = (cfg.node_id or "").lower()
    if not own:
        return False
    low = ref.strip().lower()
    return (len(low) >= 8 and own.startswith(low)) or ref == (cfg.node_name or "")


def label(paths: LeadPaths, ref: str, name: str | None, site: str | None,
          reset: bool, cfg: settings.Settings | None = None) -> str:
    for flag, value in (("--name", name), ("--site", site)):
        if value is not None and not protocol.valid_name(value):
            raise Refusal(f"{flag}: 1 to 64 letters, digits, spaces and . _ - ' ( )")
    if name is None and site is None and not reset:
        raise Refusal("Say what to set: --name NAME, --site SITE, or --reset.")
    fleet, _ca, registry = _loaded(paths)
    _serving_roster(fleet)
    cfg = cfg or settings.load()
    if not registry.find(ref) and _is_own_installation(ref, cfg):
        # The lead's own row, when its agent never joined, is in no registry:
        # its name and site are this host's own settings, read by the
        # directory and `fleet nodes` alike (lead_view). By design, not a
        # label: the same names the host would join with.
        raise Refusal(
            "That is this lead's own installation: its name and site in the fleet are this "
            "host's own settings, not a label. Set them with: smoking-pi config set "
            "FLEET_NODE_NAME 'NAME' (and FLEET_SITE_NAME 'SITE').")
    node = _one(registry, ref)
    row = registry.set_labels(node["node_id"], name, site, reset)
    parts = []
    if reset:
        parts.append("the node's own name and site from its next heartbeat")
    if name is not None:
        parts.append(f"name '{row['node_name']}'")
    if site is not None:
        parts.append(f"site '{row['site_name']}'")
    return (f"Node {node['node_id']}: " + ", ".join(parts)
            + (". Set on this lead, they win over what the node proposes."
               if name is not None or site is not None else "."))


def dismiss_differences(paths: LeadPaths, ref: str | None, apply: bool = False) -> dict:
    """`smoking-pi fleet lead dismiss-differences [LEAD]`: drop what leads
    that stepped down had that this one does not (fleet/differences.py),
    once a person compared it: all of it, or one lead's (``ref``, a prefix
    of its id). Without ``apply``: what would go, nothing written. Never
    touches the registry, a store or any measurement."""
    _fleet, _ca, registry = _loaded(paths)
    pending = differences.pending(paths, registry)
    if ref is not None:
        if not re.fullmatch(r"[0-9a-f-]{4,36}", ref):
            raise Refusal("LEAD: the start of a lead id (4 or more of 0-9 a-f), as "
                          "'smoking-pi fleet status' prints it.")
        pending = [r for r in pending if r["lead_id"].startswith(ref)]
        if len({r["lead_id"] for r in pending}) > 1:
            raise Refusal("That matches more than one lead: give more of its id.")
    ids = [r["lead_id"] for r in pending]
    if not apply or not ids:
        return {"dismissed": 0, "leads": ids, "preview": not apply}
    try:
        gone = sum(differences.dismiss(paths, i) for i in ids)
    except OSError:
        raise Refusal("Could not write this lead's list of differences (the disk may be full "
                      "or read-only): nothing was dismissed. Nothing else is touched by this "
                      "command.") from None
    return {"dismissed": gone, "leads": ids, "preview": False}


def catch_up(paths: LeadPaths, cfg: settings.Settings, confirm: str | None = None) -> dict:
    """`smoking-pi fleet lead catch-up`: probes hold a newer lead list than
    this lead's, more than the lead catches up with by itself (a lead
    restored from a backup older than many list changes: roster.CATCH_UP_MAX).
    Without ``confirm``: what would happen, nothing written. With
    ``confirm`` equal to the epoch it announced: the lead publishes that
    epoch, one above the highest any active probe reported. The command
    stops the lead's service first and starts it after."""
    fleet, _ca, registry = _loaded(paths)
    cfg = _own(cfg, fleet)
    if not cfg.lead_urls:
        raise Refusal("FLEET_LEAD_URLS is empty: this lead serves no probe.")
    lead_id = str(fleet.get("lead_id", ""))
    try:
        roster_list = roster.roster_of(fleet) or []
        held = roster._held_list(fleet)
    except roster.RosterError:
        raise Refusal("This lead's fleet.json has an unusable lead roster or lead list; "
                      "nothing is changed (docs/fleet.md).") from None
    me = next((e for e in roster_list if e["lead_id"] == lead_id), None)
    if held is None or me is None:
        raise Refusal("This lead has not published a lead list yet: start it once "
                      "(smoking-pi up) and try again.")
    if me["role"] != "active" or fleet.get("superseded"):
        raise Refusal("This lead is not the fleet's serving lead (its role is "
                      f"{me['role']}{', replaced' if fleet.get('superseded') else ''}); "
                      "it does not publish a lead list.")
    own = max(held.epoch, registry.legacy_epoch())
    # Newer than this lead's, or at its very epoch but another lead's (a
    # lead that also served, or one removed: docs/fleet.md, "Two leads
    # serve"): one above the highest, every probe takes it.
    ahead = sorted(({"node_id": n["node_id"], "node_name": n["node_name"],
                     "lead_epoch": int(n["lead_epoch"])}
                    for n in registry.nodes()
                    if n.get("state") == "active" and (
                        (n.get("lead_epoch") or 0) > own
                        or ((n.get("lead_epoch") or 0) == own
                            and roster.reported_lead(n) not in (None, lead_id)))),
                   key=lambda v: -v["lead_epoch"])
    if not ahead:
        raise Refusal(f"No active probe holds a newer lead list than this lead's (epoch {own}), "
                      "or another lead's at that epoch: nothing to catch up with.")
    target = ahead[0]["lead_epoch"] + 1
    if target > roster.EPOCH_LIMIT:
        raise Refusal(f"A probe reported epoch {ahead[0]['lead_epoch']}, too close to the end "
                      f"of the range to go above it; look at that probe "
                      f"({ahead[0]['node_name']}) before anything else.")
    about = {"epoch": own, "target": target, "nodes": ahead, "done": False}
    if confirm is None:
        return about
    if confirm != str(target):
        raise Refusal("The probes' lead list epochs changed since this was shown; nothing "
                      "is changed. Run it again.")
    try:
        roster.catch_up_to(paths, registry, lead_id, target, tuple(cfg.lead_urls))
    except roster.RosterError:
        raise Refusal("This lead's state changed since this was shown; nothing is "
                      "changed. Run it again.") from None
    return dict(about, done=True)


def delete_data(paths: LeadPaths, cfg: settings.Settings, ref: str,
                confirm: str | None) -> dict:
    """Without ``confirm``: what would be deleted (nothing is). With
    ``confirm`` equal to the node's id: its bucket is deleted.

    On the active lead: only a node that is not active. On a retired lead
    (the role moved): its buckets are the copy frozen at the move, kept
    until a person deletes them; any node whose store here is closed, with
    the same confirmation. Refused on a standby (it holds no node data)."""
    fleet, ca, registry = _loaded(paths)
    frozen = lead_self(paths).get("role") == "retired"
    if not frozen:
        _serving_roster(fleet)
    node = _one(registry, ref)
    if not frozen and node["state"] == "active":
        raise Refusal(f"Node {node['node_id']} ({node['node_name']}) is active: its data "
                      "keeps arriving. Revoke it first (smoking-pi fleet revoke), or keep "
                      "its data.")
    row = registry.node_store(node["node_id"])
    if row is None:
        raise Refusal(f"Node {node['node_id']} ({node['node_name']}) has no data on this "
                      "lead's store.")
    about = {"node_id": node["node_id"], "node_name": node["node_name"],
             "bucket_name": row["bucket_name"], "bucket_id": row["bucket_id"],
             "deleted": False, "frozen": frozen,
             # A probe with no store has no copy of its own (None: not known).
             "keeps_history": keeps_history(node)}
    if confirm is None:
        return about
    if confirm != node["node_id"]:
        raise Refusal("The confirmation is not this node's id; nothing was deleted.")
    store = make_store(cfg, ca, registry)
    if not store.ready():
        raise Refusal("This lead's InfluxDB does not answer (" + store.detail
                      + "); nothing was deleted.")
    try:
        outcome = store.delete_data(node["node_id"], frozen)
    except InfluxError:
        raise Refusal("InfluxDB refused to delete the bucket; nothing was forgotten, try "
                      "again.") from None
    except store_mod.NotANodeBucket:
        raise Refusal("The registry names a bucket that is not this node's; nothing was "
                      "deleted.") from None
    if outcome == "active":
        raise Refusal(f"Node {node['node_id']} joined again meanwhile; nothing was deleted.")
    if outcome == "none":
        raise Refusal(f"Node {node['node_id']} has no data on this lead's store any more.")
    return dict(about, deleted=True)


# ---------------------------------------------------------------------------
# ca
# ---------------------------------------------------------------------------


def ca_status(paths: LeadPaths) -> dict:
    fleet, ca, _registry = _loaded(paths)
    return {
        "fleet_id": fleet["fleet_id"], "lead_id": fleet.get("lead_id"),
        "root_sha256": ca.root_sha256,
        "root_not_after": pki.rfc3339(pki.not_after(ca.root)),
        "root_key_online": paths.root_key.exists(),
        "intermediate_sha256": pki.fingerprint(ca.intermediate),
        "intermediate_not_after": pki.rfc3339(pki.not_after(ca.intermediate)),
    }


KEY_STDIN_MAX = 16 * 1024


def _read_key_from_stdin() -> bytes:
    """The key on stdin, refused empty or over the cap: a P-256 key is ~250
    bytes, and cutting a longer input would only hide that it is not one."""
    data = sys.stdin.buffer.read(KEY_STDIN_MAX + 1)
    if len(data) > KEY_STDIN_MAX:
        raise Refusal(f"More than {KEY_STDIN_MAX} bytes on standard input: not one key.")
    if not data.strip():
        raise Refusal("No key on standard input.")
    return data


def export_root_key(paths: LeadPaths) -> bytes:
    _fleet, ca, _registry = _loaded(paths)
    if not paths.root_key.exists():
        raise Refusal("The root key is not on this lead (it was taken offline).")
    data = paths.root_key.read_bytes()
    if not pki.root_key_matches(ca, data):
        raise Refusal("The root key file on this lead is not the root's; nothing exported.")
    return data


def _same_copy(stored: bytes, offered: bytes) -> bool:
    """Whether ``offered`` is ``stored`` byte for byte, but for line endings
    and blank space around it (a password manager or a pipe may store CRLF,
    or add a final newline)."""
    def canonical(data: bytes) -> bytes:
        return b"\n".join(line.rstrip() for line in data.strip().splitlines())
    return canonical(stored) == canonical(offered)


def remove_root_key(paths: LeadPaths, offered: bytes) -> str:
    """Delete the root key from the volume, but only when ``offered`` (the
    copy the operator kept) is the same key, and that copy is clean: the
    key's own lines and nothing else. A copy that carries more (a login
    banner or a warning caught in an SSH pipe before the key) still loads,
    but it is not what left the lead, so it is not trusted as the only one:
    never delete the last copy."""
    _fleet, ca, _registry = _loaded(paths)
    if not paths.root_key.exists():
        return "The root key was already offline."
    if not pki.root_key_matches(ca, offered):
        raise Refusal("The key offered is not this fleet's root key; nothing was removed.")
    if not _same_copy(paths.root_key.read_bytes(), offered):
        raise Refusal("The copy offered holds the root key, but with other text around it "
                      "(a login message or a warning caught in the pipe?). Store a clean "
                      "copy and offer it again; nothing was removed.")
    paths.root_key.unlink()
    return "The root key is no longer on this lead. Keep the exported copy safe and offline."


def restore_root_key(paths: LeadPaths, offered: bytes) -> str:
    """Put the root key back on THIS host's volume. Refused on a standby (or
    a lead out of the roster): it signs nothing, so the key there would only
    be one more copy to lose. An active or retired lead may hold it: after a
    move the root stays where the operator left it (docs/fleet.md, "Moving
    the lead")."""
    role = lead_self(paths).get("role")
    if role in ("standby", "unlisted"):
        raise Refusal(f"This lead is a {role}: it never holds the root key, which signs "
                      "only on the active lead ('smoking-pi fleet lead approve --root-key "
                      "FILE' there). Nothing was written.")
    _fleet, ca, _registry = _loaded(paths)
    if not pki.root_key_matches(ca, offered):
        raise Refusal("The key offered is not this fleet's root key; nothing was written.")
    # The key alone, whatever text came around it in the copy.
    pki.write_private(paths.root_key, pki.key_pem(pki.load_key(offered)))
    return "The root key is back on this lead (mode 0600)."


# ---------------------------------------------------------------------------
# A second lead: token, approve, remove, list (docs/fleet.md, "A second lead")
# ---------------------------------------------------------------------------


ROSTER_UNUSABLE = ("This lead's fleet.json has an unusable lead roster; nothing is changed "
                   "(docs/fleet.md).")


def _serving_roster(fleet: dict, need_roster: bool = False) -> list[dict]:
    """The roster of a lead that publishes; Refusal on any other.

    A fleet.json from before the roster (v2.59.0) is an active lead, and its
    first start on this release writes the roster (roster.ensure). Until
    then the node commands go on as before (an empty roster), and the lead
    commands (``need_roster``) refuse: they change the roster."""
    try:
        leads = roster.roster_of(fleet)
    except roster.RosterError:
        raise Refusal(ROSTER_UNUSABLE) from None
    if leads is None and not fleet.get("superseded"):
        if need_roster:
            raise Refusal("This lead has no lead roster yet: it was made by an older "
                          "release and has not started on this one. Start it once "
                          "('smoking-pi up'), then run this again. Nothing was changed.")
        return []  # before the roster (an older release made it): an active lead
    leads = leads or []
    me = next((e for e in leads if e["lead_id"] == fleet.get("lead_id")), None)
    if me is None or me["role"] != "active" or fleet.get("superseded"):
        try:
            held = roster._held_list(fleet)
        except roster.RosterError:
            held = None
        where = (f" (the lead this one knows of is at {held.current})"
                 if held is not None and me is not None and me["role"] != "active" else "")
        raise Refusal("This is not the fleet's active lead: run this on the active lead"
                      f"{where}; 'smoking-pi fleet lead list' says which it is. Nothing was "
                      "changed.")
    return leads


def lead_token(paths: LeadPaths, cfg: settings.Settings, ttl: int,
               name: str | None) -> tuple[str, dict]:
    """A lead join string (returned, never stored: only its SHA-256 is)."""
    if name is not None and not protocol.valid_name(name):
        raise Refusal("--name: 1 to 64 letters, digits, spaces and . _ - ' ( )")
    fleet, ca, registry = _loaded(paths)
    _serving_roster(fleet, need_roster=True)
    cfg = _own(cfg, fleet)
    if not cfg.lead_urls:
        raise Refusal("FLEET_LEAD_URLS is empty: a lead join string must say where this "
                      "lead is.")
    secret, record = registry.add_lead_token(ttl, name)
    join = protocol.LeadJoinString(
        fleet_id=fleet["fleet_id"], lead_urls=tuple(cfg.lead_urls[:8]),
        token=protocol.Secret(secret), root_sha256=ca.root_sha256,
        expires_at=_rfc(record["expires_at"]))
    return join.to_string(), {"expires_at": _rfc(record["expires_at"]), "name": name}


def _pending(registry: Registry, ref: str, exact_id: bool = False) -> dict:
    now = time.time()
    rows = [r for r in registry.lead_requests()
            if r["state"] == "pending" and r["expires_at"] >= now]
    ref = ref.strip()
    if exact_id:
        hits = [r for r in rows if r["lead_id"] == ref]
    else:
        hits = [r for r in rows if ref in (r["token_id"], r["lead_id"], r["lead_name"])
                or (len(ref) >= 8 and str(r["lead_id"]).startswith(ref.lower()))]
    if not hits:
        raise Refusal(f"No lead request named {ref} is waiting. The new lead asks first: "
                      "'smoking-pi fleet lead join' there, with a lead join string from "
                      "'smoking-pi fleet lead token' here; 'smoking-pi fleet lead list' shows "
                      "what is waiting.")
    if len(hits) > 1:
        raise Refusal(f"{len(hits)} lead requests match {ref}: use the lead id "
                      "('smoking-pi fleet lead list').")
    return hits[0]


def lead_approve(paths: LeadPaths, ref: str, confirm: str | None,
                 root_key: bytes | None = None) -> dict:
    """Without ``confirm``: the waiting request, nothing signed (the root key
    is not needed to look). With ``confirm`` = ``LEAD_ID:KEY_SHA256`` (what
    the command showed): the root signs exactly that lead's intermediate
    for exactly that key, with the root key on this lead or ``root_key``
    (the file `--root-key` streamed on stdin: held in memory for this call,
    never written, never logged). The running lead adds the new lead to the
    roster when it fetches the intermediate."""
    fleet, ca, registry = _loaded(paths)
    _serving_roster(fleet, need_roster=True)
    lead_id_given, _, key_given = (confirm or "").partition(":")
    row = _pending(registry, lead_id_given if confirm else ref, exact_id=confirm is not None)
    try:
        csr = pki.load_intermediate_csr(row["csr_pem"] or "", fleet["fleet_id"],
                                        row["lead_id"])
    except pki.CsrRejected:
        raise Refusal("The waiting request is not a valid request for this fleet; nothing "
                      "was signed.") from None
    about = {"token_id": row["token_id"], "lead_id": row["lead_id"],
             "lead_name": row["lead_name"], "urls": row["urls"],
             "requested_at": _rfc(row["requested_at"]),
             "key_sha256": pki.public_key_sha256(csr.public_key()),
             "root_key_online": paths.root_key.exists(), "approved": False}
    if confirm is None:
        return about
    if lead_id_given != row["lead_id"] or key_given != about["key_sha256"]:
        raise Refusal("The waiting request is not the one shown (another lead id or another "
                      "key); nothing was signed. Run it again and compare the key with the new "
                      "lead's screen.")
    if root_key is not None:
        if not pki.root_key_matches(ca, root_key):
            raise Refusal("The key offered is not this fleet's root key; nothing was signed.")
        key = pki.load_key(root_key)
    else:
        try:
            key = pki.load(paths, with_root_key=True).root_key
        except pki.CAError:
            raise Refusal("The root key on this lead is unreadable; nothing was signed.") \
                from None
        if key is None:
            raise Refusal("The root key is offline: bring it with --root-key FILE (it is "
                          "read from the file, used, and never written to this lead).")
    try:
        inter = pki.sign_intermediate(csr, ca.root, key, row["lead_id"])
    except pki.CsrRejected:
        raise Refusal("The request cannot be signed (not for this fleet, or the root "
                      "expires too soon); nothing was signed.") from None
    finally:
        key = None
    if not registry.approve_lead(row["token_id"], row["lead_id"], pki.cert_pem(inter)):
        raise Refusal("The request is no longer waiting (expired or already approved); "
                      "nothing was recorded.")
    return dict(about, approved=True, intermediate_sha256=pki.fingerprint(inter),
                intermediate_not_after=pki.rfc3339(pki.not_after(inter)))


def _roster_match(leads: list[dict], ref: str) -> dict:
    ref = ref.strip()
    hits = [e for e in leads if ref in (e["lead_id"], e.get("name"))
            or (len(ref) >= 8 and e["lead_id"].startswith(ref.lower()))]
    if not hits:
        raise Refusal(f"No lead named {ref} in this fleet's roster "
                      "('smoking-pi fleet lead list').")
    if len(hits) > 1:
        raise Refusal(f"{len(hits)} leads match {ref}: use the lead id.")
    return hits[0]


def lead_remove(paths: LeadPaths, ref: str, confirm: str | None) -> dict:
    """Take a standby (or retired lead) out of the roster: refused for the
    active lead. Without ``confirm``: what would go. With it (the lead id),
    with this lead's service stopped by the command: written to fleet.json;
    the lead publishes the list without it, at a new epoch, when it starts."""
    fleet, _ca, registry = _loaded(paths)
    entry = _roster_match(_serving_roster(fleet, need_roster=True), ref)
    if entry["role"] == "active":
        raise Refusal("That is the active lead (this one); it cannot be removed.")
    # Probes that reported the removed lead's own list here, at or above
    # this lead's epoch (it served too: docs/fleet.md, "Two leads serve"):
    # the new list goes above the highest, within CATCH_UP_MAX (a larger
    # claim is a probe to look at, and fleet lead catch-up is the way).
    try:
        own = roster._epoch_of(fleet)
    except roster.RosterError:
        own = 0
    theirs = [int(n.get("lead_epoch") or 0) for n in registry.nodes()
              if n.get("state") == "active" and roster.reported_lead(n) == entry["lead_id"]
              and own <= int(n.get("lead_epoch") or 0) <= own + roster.CATCH_UP_MAX]
    above = max(theirs, default=0)
    about = dict(roster.lead_about(entry), role=entry["role"], removed=False,
                 above=above or None, probes_on_its_list=len(theirs))
    if confirm is None:
        return about
    if confirm != entry["lead_id"]:
        raise Refusal("That is not the lead's id; nothing was removed.")
    try:
        roster.remove_lead(paths, entry["lead_id"], above)
    except roster.RosterError:
        raise Refusal("The roster changed; nothing was removed. Run it again.") from None
    return dict(about, removed=True)


def lead_standby(paths: LeadPaths, ref: str, confirm: str | None) -> dict:
    """Make a retired lead a standby again (after a planned move, or after
    it stepped down: docs/fleet.md, "When the lead is lost"). Without
    ``confirm``: what would change. With it (the lead id), with this lead's
    service stopped by the command: written to fleet.json; the lead
    publishes the list with it at its next start, and the retired lead takes
    the new roster at its next registry copy (within 10 minutes)."""
    fleet, _ca, _registry = _loaded(paths)
    entry = _roster_match(_serving_roster(fleet, need_roster=True), ref)
    if entry["role"] != "retired":
        raise Refusal(f"That lead is {entry['role']}: only a retired lead becomes a standby "
                      "again.")
    if not entry.get("intermediate_pem"):
        raise Refusal("This lead does not hold that lead's signing certificate, so it could "
                      "not check its copies. Let it step down first (start it: it asks this "
                      "lead, and says so), or remove it and join it again: 'smoking-pi fleet "
                      "lead remove', then 'smoking-pi fleet lead join' there.")
    about = dict(roster.lead_about(entry), standby=False)
    if confirm is None:
        return about
    if confirm != entry["lead_id"]:
        raise Refusal("That is not the lead's id; nothing was changed.")
    try:
        roster.make_standby(paths, entry["lead_id"])
    except roster.RosterError as err:
        if err.args == (roster.NO_NEW_EPOCH,):
            raise Refusal("This lead cannot publish a new lead list (it holds none, or its "
                          "epoch is at its limit), so the probes could not learn of the "
                          "change: nothing was changed.") from None
        raise Refusal("The roster changed; nothing was changed. Run it again.") from None
    return dict(about, standby=True)


def share_history(paths: LeadPaths, ref: str | None, now: float) -> dict:
    """Who may read the history this lead holds: ``reader``, None for nobody.
    With ``ref`` (LEAD_ID:KEY_SHA256, as `fleet lead copy-history` prints it
    on the lead that wants to read), also ``new``: that lead, with the
    ``value`` the command writes to FLEET_LEAD_SHARE_HISTORY. What this
    lead's list says of it is for the person to read, and decides nothing."""
    fleet, _ca, _registry = _loaded(paths)
    try:
        leads = roster.roster_of(fleet) or []
    except roster.RosterError:
        raise Refusal(ROSTER_UNUSABLE) from None
    reader = settings.history_reader()
    out = {"reader": None if reader is None else reader_facts(reader, leads, now)}
    if ref is None:
        return out
    if not has_led(fleet) and lead_self(paths)["role"] != "active":
        raise Refusal("This lead never had the role: it holds no history to share. Run this on "
                      "the lead that led ('smoking-pi fleet lead list').")
    value = f"{ref},{pki.rfc3339(dt.datetime.fromtimestamp(now, dt.timezone.utc))}"
    named = settings.history_reader({"FLEET_LEAD_SHARE_HISTORY": value})
    if named is None:
        raise Refusal("A name is not enough to say who may read: it takes the lead's id and the "
                      "SHA-256 of its key, as LEAD_ID:KEY_SHA256. On the lead that wants to "
                      "read, 'smoking-pi fleet lead copy-history' prints both, in the command "
                      "to run here.")
    if named.lead_id == fleet.get("lead_id"):
        raise Refusal("That is this lead. Name the one that wants to read its history.")
    removed = {r.get("lead_id") for r in fleet.get("removed_leads") or [] if isinstance(r, dict)}
    now_reads = out["reader"]
    replaces = (now_reads["described"] if now_reads and not now_reads["ended"]
                and now_reads["lead_id"] != named.lead_id else None)
    return dict(out, new=dict(reader_facts(named, leads, now), value=value, replaces=replaces,
                              removed=named.lead_id in removed))


#: What roster.lead_label shows for a lead without a name: never a name, so
#: two leads never print alike in `fleet lead list`.
_LABEL_LIKE = re.compile(r"lead [0-9a-f]{8}", re.IGNORECASE)


def lead_name(paths: LeadPaths, ref: str | None, new_name: str, apply: bool) -> dict:
    """Give a lead of the roster a name, or another one: ``ref`` (a name, a
    lead id or its first 8 characters), or this lead when None. Only on the
    active lead. Without ``apply``: what would change (every refusal comes
    here, before the command stops the lead service). With it, with this
    lead's service stopped by the command: written to fleet.json at the next
    lead list epoch, so standbys take the name with their next registry copy
    (fleet/roster.py rename_lead)."""
    fleet, _ca, _registry = _loaded(paths)
    leads = _serving_roster(fleet, need_roster=True)
    entry = (_roster_match(leads, ref) if ref is not None else
             next(e for e in leads if e["lead_id"] == fleet.get("lead_id")))
    if not protocol.valid_name(new_name):
        raise Refusal("A lead's name is 1 to 64 letters, digits, spaces and . _ - ' ( ), "
                      "without spaces at either end (as 'fleet lead join --name'). Nothing "
                      "was changed.")
    if _LABEL_LIKE.fullmatch(new_name):
        raise Refusal(f"{new_name} is how a lead without a name is shown: give it a name "
                      "that is not 'lead' and 8 characters of an id. Nothing was changed.")
    for other in leads:
        if other["lead_id"] == entry["lead_id"]:
            continue
        if (str(other.get("name") or "").casefold() == new_name.casefold()
                or (len(new_name) >= 8 and other["lead_id"].startswith(new_name.lower()))):
            raise Refusal(f"Another lead of this fleet is already called {new_name}, or its "
                          "id starts with it: commands could not tell them apart. Nothing "
                          "was changed.")
    about = dict(roster.lead_about(entry), role=entry["role"],
                 this_lead=entry["lead_id"] == fleet.get("lead_id"), new_name=new_name,
                 renamed=False)
    if entry.get("name") == new_name:
        return dict(about, unchanged=True)
    if not apply:
        return about
    try:
        roster.rename_lead(paths, entry["lead_id"], new_name)
    except roster.RosterError as err:
        if err.args == (roster.NO_NEW_EPOCH,):
            raise Refusal("This lead cannot publish a new lead list (it holds none, or its "
                          "epoch is at its limit), so the standbys could not learn the new "
                          "name: nothing was changed.") from None
        raise Refusal("The roster changed; nothing was changed. Run it again.") from None
    return dict(about, renamed=True)


#: The most URLs a lead has in the roster (protocol.RosterEntry.urls).
LEAD_URLS_MAX = 8
#: The most URLs the published lead list holds (protocol.LeadEndpoints.urls,
#: roster.list_for).
LEAD_LIST_URLS_MAX = 16


def _loopback(url: str) -> bool:
    """A lead URL that names the machine it is dialed from: a probe would
    reach itself (as the command's fleet_lead_url_problem warns at join)."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def lead_addresses(paths: LeadPaths, ref: str | None, urls: list[str], apply: bool) -> dict:
    """Replace the URLs of a lead of the roster: ``ref`` (a name, a lead id
    or its first 8 characters), or this lead when None. Only on the active
    lead, as `fleet lead name`, and without the root key: no certificate
    changes (a lead is checked by its signing certificate, pinned in the
    list, never by its address). Each URL is checked as `fleet lead join`
    checks a lead's (protocol.valid_https_url); none may be another lead's.
    Without ``apply``: what would change (every refusal comes here, before
    the command stops the lead service). With it, with this lead's service
    stopped by the command: written to fleet.json at the next lead list
    epoch (fleet/roster.py set_lead_urls); probes take the list at their
    next heartbeat, a standby at its next registry copy."""
    fleet, _ca, _registry = _loaded(paths)
    leads = _serving_roster(fleet, need_roster=True)
    entry = (_roster_match(leads, ref) if ref is not None else
             next(e for e in leads if e["lead_id"] == fleet.get("lead_id")))
    wanted: list[str] = []
    for url in urls:
        url = url.strip().rstrip("/")
        if not protocol.valid_https_url(url):
            raise Refusal("A lead's address is https://HOST:PORT, without credentials, a "
                          "query or spaces (checked as 'fleet lead join --url' checks it). "
                          "Nothing was changed.")
        if _loopback(url):
            raise Refusal(f"{url} is each probe itself, not a lead: give an address the "
                          "probes reach this lead at. Nothing was changed.")
        if roster.url_key(url) not in {roster.url_key(w) for w in wanted}:
            wanted.append(url)
    if not wanted:
        raise Refusal("Give at least one address. Nothing was changed.")
    if len(wanted) > LEAD_URLS_MAX:
        raise Refusal(f"A lead has at most {LEAD_URLS_MAX} addresses. Nothing was changed.")
    others = [e for e in leads if e["lead_id"] != entry["lead_id"]]
    if roster._urls_taken(others, wanted):
        raise Refusal("One of these addresses is another lead's: probes could not tell the "
                      "leads apart there. To move an address from one lead to another, "
                      "drop it from that lead first, wait for that lead's next copy of "
                      "this lead's records (10 minutes, with it running), then give it "
                      "here: a standby that still holds the address as its own skips it, "
                      "and would not reach this lead there. Nothing was changed.")
    this_lead = entry["lead_id"] == fleet.get("lead_id")
    keys = {roster.url_key(w) for w in wanted}
    about = dict(roster.lead_about(entry), role=entry["role"], this_lead=this_lead,
                 new_urls=wanted, changed=False,
                 dropped=[u for u in entry["urls"] if roster.url_key(u) not in keys])
    if [roster.url_key(u) for u in entry["urls"]] == [roster.url_key(w) for w in wanted]:
        return dict(about, unchanged=True)
    # The published list holds at most 16 URLs (roster.list_for): a change
    # that would push any lead's address out of it is refused, never cut.
    new_roster = [dict(e, urls=wanted) if e["lead_id"] == entry["lead_id"] else e
                  for e in leads]
    listed = roster.list_for(new_roster, "node", 1)
    every = {roster.url_key(u) for e in new_roster for u in e["urls"]}
    if listed is None or {roster.url_key(u) for u in listed.urls} != every:
        raise Refusal(f"The fleet's lead list holds at most {LEAD_LIST_URLS_MAX} addresses, "
                      "all leads together: with these, some lead's address would be left "
                      "out of it. Give fewer, or remove another lead's first. Nothing was "
                      "changed.")
    if not apply:
        return about
    try:
        roster.set_lead_urls(paths, entry["lead_id"], wanted)
    except roster.RosterError as err:
        if err.args == (roster.NO_NEW_EPOCH,):
            raise Refusal("This lead cannot publish a new lead list (it holds none, or its "
                          "epoch is at its limit), so the probes could not learn the new "
                          "addresses: nothing was changed.") from None
        raise Refusal("The roster changed; nothing was changed. Run it again.") from None
    return dict(about, changed=True)


#: fleet.json keys only a lead that held the lead role ever has: ``led_at``
#: (written at its first promotion, never removed) and the records a
#: tenure leaves, which a lead from before ``led_at`` has instead.
LED_KEYS = ("led_at", "promoted_at", "retired_at", "stepped_down", "unplanned",
            "handover_from", "superseded")


def has_led(fleet: dict) -> bool:
    """Whether this lead ever held the lead role (a standby promoted, then
    moved back or stepped down, and made a standby again): its volume then
    holds the signing key it issued probe certificates under and its
    records from then, which a retired lead keeps."""
    return any(fleet.get(k) for k in LED_KEYS)


def lead_self(paths: LeadPaths) -> dict:
    """What lead state this host's volume holds, read from fleet.json alone
    (no registry, no CA, no running service), for the commands that delete
    it. ``state``: ``none`` (no lead directory at all), ``partial`` (a lead
    directory without fleet.json), ``corrupt`` (fleet.json or its roster
    unreadable), or ``lead`` with ``role`` (this lead's roster role; a
    fleet.json from before the roster is an active lead), ``joined_as``
    (``standby`` only when `fleet lead join` made it) and ``has_led``
    (it held the lead role at some point: :func:`has_led`)."""
    if not paths.fleet.parent.exists():
        return {"state": "none"}
    read = read_fleet(paths)
    if read == ABSENT:
        return {"state": "partial"}
    if read == CORRUPT:
        return {"state": "corrupt"}
    try:
        leads = roster.roster_of(read)
    except roster.RosterError:
        return {"state": "corrupt"}
    me = next((e for e in leads or [] if e["lead_id"] == read.get("lead_id")), None)
    role = "active" if leads is None else (me["role"] if me else "unlisted")
    if isinstance(read.get("removed"), dict):
        role = "removed"
    return {"state": "lead", "fleet_id": read["fleet_id"], "role": role,
            "joined_as": read.get("joined_as"), "has_led": has_led(read),
            "name": (me or {}).get("name"),
            "superseded": bool(read.get("superseded")),
            "urls": list((me or {}).get("urls") or []),
            "retired_at": read.get("retired_at"), "promoted_at": read.get("promoted_at"),
            "unplanned": read.get("unplanned") if isinstance(read.get("unplanned"), dict)
            else None,
            "stepped_down": read.get("stepped_down")
            if isinstance(read.get("stepped_down"), dict) else None}


def lead_list(paths: LeadPaths) -> dict:
    """The roster as this lead knows it (on a standby: as of its last
    registry copy), the requests waiting, and how many active probes hold
    the current list."""
    fleet, ca, registry = _loaded(paths)
    try:
        leads = roster.roster_of(fleet) or []
        held = roster._held_list(fleet)
    except roster.RosterError:
        raise Refusal("This lead's fleet.json has an unusable lead roster.") from None
    me = fleet.get("lead_id")
    seen = {r["lead_id"]: r.get("snapshot_at") for r in registry.lead_requests()
            if r["state"] == "done"}
    out_leads = []
    for e in leads:
        until = None
        pem = e.get("intermediate_pem")
        if e["lead_id"] == me:
            until = pki.rfc3339(pki.not_after(ca.intermediate))
        elif pem:
            try:
                until = pki.rfc3339(pki.not_after(pki.load_cert(pem)))
            except ValueError:
                until = None
        out_leads.append({**roster.lead_about(e), "role": e["role"],
                          "this_lead": e["lead_id"] == me,
                          "intermediate_not_after": until,
                          "snapshot_at": _rfc(seen.get(e["lead_id"]))})
    epoch = held.epoch if held is not None else None
    probes = _probes_on_list(paths, fleet, leads, me, registry, epoch)
    now = time.time()
    waiting = [{"token_id": r["token_id"], "lead_id": r["lead_id"],
                "lead_name": r["lead_name"] or r["token_name"], "urls": r["urls"],
                "state": "token not used yet" if r["state"] == "open" else r["state"],
                "expires_at": _rfc(r["expires_at"])}
               for r in registry.lead_requests()
               if (r["state"] in ("open", "pending") and r["expires_at"] >= now)
               or (r["state"] == "approved"
                   and now - (r["approved_at"] or 0) <= LEAD_PICKUP_SECONDS)]
    return {"fleet_id": fleet["fleet_id"], "lead_id": me, "epoch": epoch,
            "superseded": fleet.get("superseded"), "leads": out_leads, "waiting": waiting,
            "probes": probes}


def _probes_on_list(paths: LeadPaths, fleet: dict, leads: list[dict], me, registry,
                    epoch: int | None) -> dict:
    """How many active probes hold the current lead list, and whose count
    it is. A probe reports the list it holds to the lead it heartbeats, so
    only the lead that serves it knows (``source: registry``). A standby's
    own registry is not the fleet's (empty, or frozen at when it last led),
    so a lead that serves no probe counts from its copy of the active
    lead's registry, at the list that copy carried, as of when it was taken
    (``source: copy``), or says it cannot count (``source: none``).

    Not serving: a standby; a retired lead (its registry frozen at its
    retirement); an active lead a probe reported replaced (superseded: its
    registry stopped hearing probes then); a lead removed from the roster.

    Only a copy at the very list this lead holds is counted from. Nothing
    deletes ``lead/snapshot.json``, so a Pi that copied as a standby, then
    led, then retired or became a standby again still has that old copy;
    but taking the role publishes a list above the copy's, and a lead's
    held list never goes down, so an old copy is always below it. A fresh
    copy is at the held list: ``roster.adopt`` takes the copy's list
    whenever it is not older."""
    mine = next((e for e in leads if e["lead_id"] == me), None)
    serving = (((mine is None and not leads) or (mine or {}).get("role") == "active")
               and not fleet.get("superseded") and not fleet.get("removed"))
    if serving:
        active = [n for n in registry.nodes() if n["state"] == "active"]
        return {"source": "registry", "active": len(active), "epoch": epoch, "as_of": None,
                "on_epoch": sum(1 for n in active if epoch is not None
                                and (n.get("lead_epoch") or 0) >= epoch)}
    snap = statefile.read_object(paths.snapshot)
    if not isinstance(snap, dict) or not valid_snapshot(snap, str(fleet["fleet_id"])):
        return {"source": "none", "active": 0, "on_epoch": 0, "epoch": None, "as_of": None}
    at = snap["lead_list"].get("epoch")
    if type(at) is not int or epoch is None or at != epoch:
        return {"source": "none", "active": 0, "on_epoch": 0, "epoch": None, "as_of": None}
    taken = snap.get("taken_at") if isinstance(snap.get("taken_at"), str) else None
    active = [n for n in snap["registry"]["nodes"]
              if isinstance(n, dict) and n.get("state") == "active"]
    return {"source": "copy", "active": len(active), "epoch": at, "as_of": taken,
            "on_epoch": sum(1 for n in active
                            if type(n.get("lead_epoch")) is int and n["lead_epoch"] >= at)}


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m fleet.admin")
    sub = p.add_subparsers(dest="command", required=True)
    i = sub.add_parser("init")
    i.add_argument("--name", default="fleet")
    t = sub.add_parser("token")
    t.add_argument("--name")
    t.add_argument("--site")
    t.add_argument("--ttl", default=str(TOKEN_TTL_DEFAULT // 60))
    n = sub.add_parser("nodes")
    n.add_argument("--json", action="store_true")
    r = sub.add_parser("revoke")
    r.add_argument("node")
    lb = sub.add_parser("label")
    lb.add_argument("node")
    lb.add_argument("--name")
    lb.add_argument("--site")
    lb.add_argument("--reset", action="store_true")
    dd = sub.add_parser("delete-data")
    dd.add_argument("node")
    dd.add_argument("--confirm")
    lt = sub.add_parser("lead-token")
    lt.add_argument("--name")
    lt.add_argument("--ttl", default=str(LEAD_TOKEN_TTL_DEFAULT // 60))
    la = sub.add_parser("lead-approve")
    la.add_argument("ref")
    la.add_argument("--confirm")
    la.add_argument("--root-key-stdin", action="store_true")
    lr = sub.add_parser("lead-remove")
    lr.add_argument("ref")
    lr.add_argument("--confirm")
    ls = sub.add_parser("lead-standby")
    ls.add_argument("ref")
    ls.add_argument("--confirm")
    sh = sub.add_parser("share-history")
    sh.add_argument("--with", dest="ref")
    ln = sub.add_parser("lead-name")
    ln.add_argument("new_name")
    ln.add_argument("--ref")
    ln.add_argument("--apply", action="store_true")
    lu = sub.add_parser("lead-addresses")
    lu.add_argument("urls", nargs="+")
    lu.add_argument("--ref")
    lu.add_argument("--apply", action="store_true")
    sub.add_parser("lead-list")
    sub.add_parser("lead-self")
    sub.add_parser("promote-plan")
    cu = sub.add_parser("catch-up")
    cu.add_argument("--confirm")
    dd_ = sub.add_parser("dismiss-differences")
    dd_.add_argument("--lead")
    dd_.add_argument("--apply", action="store_true")
    c = sub.add_parser("ca")
    c.add_argument("action", choices=("status", "export-root-key", "remove-root-key",
                                      "restore-root-key"))
    c.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    paths = lead_paths()
    cfg = settings.load()
    try:
        if args.command == "init":
            made = init(paths, cfg, args.name)
            print(json.dumps(made))
        elif args.command == "token":
            join, about = token(paths, cfg, parse_ttl(args.ttl), args.name, args.site)
            _err(json.dumps(about))
            print(join)
        elif args.command == "nodes":
            views = nodes(paths, cfg)
            if args.json:
                print(json.dumps(views, indent=1))
            else:
                note = _retired_note(paths) or _unplanned_note(paths)
                print((note + "\n" if note else "") + nodes_text(views, time.time()))
        elif args.command == "revoke":
            print(revoke(paths, args.node, cfg))
        elif args.command == "label":
            print(label(paths, args.node, args.name, args.site, args.reset, cfg))
        elif args.command == "lead-token":
            join, about = lead_token(paths, cfg, parse_ttl(args.ttl), args.name)
            _err(json.dumps(about))
            print(join)
        elif args.command == "lead-approve":
            offered = _read_key_from_stdin() if args.root_key_stdin else None
            try:
                print(json.dumps(lead_approve(paths, args.ref, args.confirm, offered)))
            finally:
                offered = None
        elif args.command == "lead-remove":
            print(json.dumps(lead_remove(paths, args.ref, args.confirm)))
        elif args.command == "lead-standby":
            print(json.dumps(lead_standby(paths, args.ref, args.confirm)))
        elif args.command == "share-history":
            print(json.dumps(share_history(paths, args.ref, time.time())))
        elif args.command == "lead-name":
            print(json.dumps(lead_name(paths, args.ref, args.new_name, args.apply)))
        elif args.command == "lead-addresses":
            urls = [u for arg in args.urls for u in arg.split(",") if u.strip()]
            print(json.dumps(lead_addresses(paths, args.ref, urls, args.apply)))
        elif args.command == "lead-self":
            print(json.dumps(lead_self(paths)))
        elif args.command == "promote-plan":
            try:
                print(json.dumps(promote_plan(paths, HttpsTransport(timeout=10))))
            except StandbyFailed as err:
                raise Refusal(err.message) from None
        elif args.command == "lead-list":
            print(json.dumps(lead_list(paths), indent=1))
        elif args.command == "catch-up":
            print(json.dumps(catch_up(paths, cfg, args.confirm)))
        elif args.command == "dismiss-differences":
            print(json.dumps(dismiss_differences(paths, args.lead, args.apply)))
        elif args.command == "delete-data":
            print(json.dumps(delete_data(paths, cfg, args.node, args.confirm)))
        elif args.action == "status":
            print(json.dumps(ca_status(paths), indent=1))
        elif args.action == "export-root-key":
            sys.stdout.buffer.write(export_root_key(paths))
        elif args.action == "remove-root-key":
            print(remove_root_key(paths, _read_key_from_stdin()))
        else:
            print(restore_root_key(paths, _read_key_from_stdin()))
    except Refusal as refusal:
        _err(str(refusal))
        return 1
    except RegistryRetired:
        _err("This lead handed its role over to another: its records take no change any "
             "more. Run this on the active lead ('smoking-pi fleet lead list' says which).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
