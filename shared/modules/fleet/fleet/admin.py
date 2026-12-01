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
import datetime as dt
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

from . import pki, protocol, roster, settings, statefile
from . import store as store_mod
from .directory import DATA_TEXT as _DATA_TEXT
from .influx import InfluxError
from .layout import LeadPaths, lead_paths
from .lead import make_store, open_state, read_fleet
from .registry import TOKEN_TTL_DEFAULT, TOKEN_TTL_MAX, Registry
from .statefile import ABSENT, CORRUPT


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


def token(paths: LeadPaths, cfg: settings.Settings, ttl: int, name: str | None,
          site: str | None) -> tuple[str, dict]:
    """A join string (returned, never stored) and what to say about it."""
    for label, value in (("--name", name), ("--site", site)):
        if value is not None and not protocol.valid_name(value):
            raise Refusal(f"{label}: 1 to 64 letters, digits, spaces and . _ - ' ( )")
    fleet, ca, registry = _loaded(paths)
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


def data_state(node: dict, row: dict | None, store_id: str | None) -> str:
    """Where the node's data stands on this lead, one word (docs/fleet-reference.md,
    "Data: what the lead stores")."""
    if row is None:
        return "none"
    if row.get("closed_at") is not None or node["state"] in ("revoked", "left"):
        return "closed"
    if store_id and node.get("reported_store_id") == store_id:
        return "replicating"
    if row.get("auth_id"):
        return "token_sent"
    return "pending"


def node_view(node: dict, now: float, row: dict | None = None,
              store_id: str | None = None, silent: dict | None = None,
              checked: bool = True) -> dict:
    last = _report(node.get("last_heartbeat"))
    state = node["state"]
    stale = (state == "active" and node.get("last_seen") is not None
             and now - node["last_seen"] > 5 * protocol.HEARTBEAT_DEFAULT)
    replication = _report(node.get("replication"))
    seed = _report(node.get("seed_report"))
    data = data_state(node, row, store_id)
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
    when it does not answer or has no such bucket."""
    if view is None:
        view = {
            "node_id": cfg.node_id, "node_name": cfg.node_name, "name_set_by": "node",
            "site_id": None, "site_name": cfg.site_name, "site_set_by": "node",
            "state": None, "state_reason": None, "stale": False, "enrolled_at": None,
            "last_seen": None, "version": None, "edition": "pro", "lead_epoch": None,
            "cert_not_after": None,
            "instance_id": None, "last_heartbeat": None, "replication": None, "seed": None,
            "seed_requested": None}
    local = store.cfg.backend == "influxdb"
    bucket_id = store.local_bucket_id() if local else None
    view = dict(view, is_lead=True, data={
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


def nodes(paths: LeadPaths, cfg: settings.Settings,
          store: store_mod.Store | None = None) -> list[dict]:
    _fleet, ca, registry = _loaded(paths)
    store = store or make_store(cfg, ca, registry)
    silent = _silent_from_status(paths)
    return node_views(registry, cfg, store, silent if silent is not None else {},
                      checked=silent is not None)


def node_views(registry: Registry, cfg: settings.Settings,
               store: store_mod.Store, silent: dict | None = None,
               checked: bool = True) -> list[dict]:
    """Every node as `fleet nodes --json` shows it, this lead first when it
    measures (also what the lead's node directory writes: fleet/directory.py).
    ``silent``: the nodes that report in and send nothing (the directory's
    facts; in the serving lead, read from its store)."""
    now = time.time()
    rows = registry.node_stores()
    store_id = registry.store_id()
    if silent is None:
        facts = getattr(store, "directory_facts", None) or {}
        silent = {str(e.get("node_id")): e for e in facts.get("no_new_data") or []
                  if isinstance(e, dict)}
    views = [node_view(n, now, rows.get(n["node_id"]), store_id, silent, checked)
             for n in registry.nodes()]
    if store.lead_node_id:
        mine = [v for v in views if v["node_id"] == store.lead_node_id]
        others = [v for v in views if v["node_id"] != store.lead_node_id]
        views = [lead_view(mine[0] if mine else None, cfg, store)] + others
    return views




def nodes_text(views: list[dict], now: float) -> str:
    if not views:
        return "No nodes yet: smoking-pi fleet token prints a join string for one."
    rows = [("NODE", "NAME", "SITE", "STATE", "LAST SEEN", "VERSION", "DATA",
             "CERTIFICATE UNTIL")]
    labeled = False
    for v in views:
        state = (v["state"] or "not joined") + (" (silent)" if v["stale"] else "")
        if v.get("is_lead"):
            # As the Fleet views say it (fleet/directory.py state_text).
            state = "this lead" if v["state"] is None else f"{state} (this lead)"
        last = v["last_seen"]
        seen = _ago(protocol.parse_time(last).timestamp(), now) if last else "never"
        name = v["node_name"] + (" *" if v.get("name_set_by") == "operator" else "")
        site = v["site_name"] + (" *" if v.get("site_set_by") == "operator" else "")
        labeled = labeled or name.endswith(" *") or site.endswith(" *")
        data = _DATA_TEXT.get((v.get("data") or {}).get("state") or "none", "-")
        rows.append((v["node_id"][:8], name, site, state, seen, v["version"] or "?", data,
                     (v["cert_not_after"] or "-")[:10]))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    text = "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows)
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
    _fleet, ca, registry = _loaded(paths)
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
    _fleet, _ca, registry = _loaded(paths)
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


def catch_up(paths: LeadPaths, cfg: settings.Settings, confirm: str | None = None) -> dict:
    """`smoking-pi fleet lead catch-up`: probes hold a newer lead list than
    this lead's, more than the lead catches up with by itself (a lead
    restored from a backup older than many list changes: roster.CATCH_UP_MAX).
    Without ``confirm``: what would happen, nothing written. With
    ``confirm`` equal to the epoch it announced: the lead publishes that
    epoch, one above the highest any active probe reported. The command
    stops the lead's service first and starts it after."""
    fleet, _ca, registry = _loaded(paths)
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
    ahead = sorted(({"node_id": n["node_id"], "node_name": n["node_name"],
                     "lead_epoch": int(n["lead_epoch"])}
                    for n in registry.nodes()
                    if n.get("state") == "active" and (n.get("lead_epoch") or 0) > own),
                   key=lambda v: -v["lead_epoch"])
    if not ahead:
        raise Refusal(f"No active probe holds a newer lead list than this lead's (epoch {own}): "
                      "nothing to catch up with.")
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
    ``confirm`` equal to the node's id: its bucket is deleted."""
    _fleet, ca, registry = _loaded(paths)
    node = _one(registry, ref)
    if node["state"] == "active":
        raise Refusal(f"Node {node['node_id']} ({node['node_name']}) is active: its data "
                      "keeps arriving. Revoke it first (smoking-pi fleet revoke), or keep "
                      "its data.")
    row = registry.node_store(node["node_id"])
    if row is None:
        raise Refusal(f"Node {node['node_id']} ({node['node_name']}) has no data on this "
                      "lead's store.")
    about = {"node_id": node["node_id"], "node_name": node["node_name"],
             "bucket_name": row["bucket_name"], "bucket_id": row["bucket_id"],
             "deleted": False}
    if confirm is None:
        return about
    if confirm != node["node_id"]:
        raise Refusal("The confirmation is not this node's id; nothing was deleted.")
    store = make_store(cfg, ca, registry)
    if not store.ready():
        raise Refusal("This lead's InfluxDB does not answer (" + store.detail
                      + "); nothing was deleted.")
    try:
        outcome = store.delete_data(node["node_id"])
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


def _read_key_from_stdin() -> bytes:
    data = sys.stdin.buffer.read(16 * 1024)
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


def remove_root_key(paths: LeadPaths, offered: bytes) -> str:
    """Delete the root key from the volume, but only when ``offered`` (the
    copy the operator kept) is the same key: never delete the last copy."""
    _fleet, ca, _registry = _loaded(paths)
    if not paths.root_key.exists():
        return "The root key was already offline."
    if not pki.root_key_matches(ca, offered):
        raise Refusal("The key offered is not this fleet's root key; nothing was removed.")
    paths.root_key.unlink()
    return "The root key is no longer on this lead. Keep the exported copy safe and offline."


def restore_root_key(paths: LeadPaths, offered: bytes) -> str:
    _fleet, ca, _registry = _loaded(paths)
    if not pki.root_key_matches(ca, offered):
        raise Refusal("The key offered is not this fleet's root key; nothing was written.")
    pki.write_private(paths.root_key, offered)
    return "The root key is back on this lead (mode 0600)."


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
    cu = sub.add_parser("catch-up")
    cu.add_argument("--confirm")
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
            print(json.dumps(views, indent=1) if args.json else nodes_text(views, time.time()))
        elif args.command == "revoke":
            print(revoke(paths, args.node, cfg))
        elif args.command == "label":
            print(label(paths, args.node, args.name, args.site, args.reset, cfg))
        elif args.command == "catch-up":
            print(json.dumps(catch_up(paths, cfg, args.confirm)))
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
