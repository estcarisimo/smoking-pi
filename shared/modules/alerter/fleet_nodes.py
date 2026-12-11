"""On a fleet's lead: alerting for the probes that cannot alert for
themselves.

A probe with no store (``MEASUREMENT_SINK=spool``) runs no InfluxDB, so no
alerter of its own: its points reach the lead's InfluxDB through its spool
(fleet/shipper.py), into the bucket ``node-<id>``. Its fleet agent says so
in every heartbeat (capability ``alerts_by_lead``), and the lead writes it
into its directory (``fleet_node.alerts_by_lead`` in the ``fleet`` bucket,
fleet/directory.py). This module reads that, and for each such node:

* **The same verdict.** The whole alerting pipeline runs again, as a
  child process of this alerter (``main.py --once --node``), with the
  node's bucket, a state file of its own (``nodes/<id>/state.json`` beside
  this alerter's: episodes, open signals, outbox, ledger, recurring
  windows) and its name on every message (``ALERT_NODE_LABEL``). The rules
  and thresholds are this installation's: the same injected loss gives the
  verdict the node's own alerter would. Links go to the lead's per-node
  Fleet dashboards (``common.links``, light-probe mode).
* **Only for nodes that asked.** A node that runs its own alerter (role
  ``all`` or ``probe``, any node of an older release) never says
  ``alerts_by_lead``, so it is never alerted for twice; the lead itself
  never (``is_lead``). A lead of an older release writes no such field,
  and an older node never sends it: nothing new happens.
* **Late data is not news.** The lead reads a probe's points behind its
  shipper: seconds normally, hours after an outage. A node whose newest
  point is older than :data:`BEHIND_S` is not judged at all (an empty
  window there is shipping, not loss). The rules look at their last
  minutes only, so hours-old loss that arrives later is never alerted; it
  is in the node's charts and history on the lead.
* **A probe that stops sending is the alert.** Behind for
  :data:`SILENT_ALERT_S` (the lead's own "no new data", fleet/directory.py)
  is told once, as this installation's message; its end is told when the
  node's points are current again, with how long they were missing.

Not here (named, not done): the weekly summary and the incident history
are this installation's only; mutes are by target name, shared by every
node (a mute of ``google`` mutes it on every probe the lead alerts for);
``OPENCLAW_WEEKLY=agent`` is the lead's own weekly only.

Nothing runs unless this installation is a lead (profile ``fleet-lead``):
on any other, not even the query.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

import clock
import flux
import state

log = logging.getLogger("alerter.fleet_nodes")

#: The lead's directory bucket (fleet/directory.py BUCKET).
DIRECTORY_BUCKET = "fleet"
#: A node whose newest point is older than this is behind its shipper: not
#: judged (three 300 s steps: what any alert window spans, AGENTS.md).
BEHIND_S = 900
#: Behind this long is told: the lead's "no new data" (DATA_SILENT_SECONDS).
SILENT_ALERT_S = 1800
#: How far back the directory is read: it is written every minute.
DIRECTORY_LOOKBACK = "-15m"
#: One node's run, at most (a cycle takes seconds).
RUN_TIMEOUT_S = 50
NODE_ENV = "ALERT_NODE_LABEL"
_NODE_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_FIELDS = ("alerts_by_lead", "bucket", "label", "state", "is_lead", "newest_point")


def is_lead(env=os.environ) -> bool:
    """Whether this installation runs a fleet lead (its profiles)."""
    profiles = (env.get("COMPOSE_PROFILES") or "").replace(" ", "").split(",")
    return "fleet-lead" in profiles


def directory_flux() -> str:
    fields = " or ".join(f'r._field == "{f}"' for f in _FIELDS)
    return (f'from(bucket: {flux.flux_str(DIRECTORY_BUCKET)}) '
            f'|> range(start: {DIRECTORY_LOOKBACK}) '
            f'|> filter(fn: (r) => r._measurement == "fleet_node" and ({fields})) '
            '|> last() |> keep(columns: ["node_id", "_field", "_value"])')


def by_node(rows: list[dict]) -> list[dict]:
    """One dict per node from the directory's rows, one row per field (a
    pivot in Flux refuses fields of different types in one table)."""
    nodes: dict[str, dict] = {}
    for row in rows:
        node = nodes.setdefault(str(row.get("node_id") or ""), {"node_id": row.get("node_id")})
        if "_field" in row:
            node[row["_field"]] = row.get("_value")
        else:
            node.update(row)
    return list(nodes.values())


def eligible(rows: list[dict]) -> list[dict]:
    """The nodes this lead alerts for, from the directory's rows."""
    out = []
    for row in rows:
        node_id = str(row.get("node_id") or "")
        if (row.get("alerts_by_lead") is True and row.get("is_lead") is not True
                and _NODE_ID.match(node_id) and row.get("bucket") == f"node-{node_id}"
                and row.get("state") in ("active", "silent")):
            newest = row.get("newest_point")
            out.append({"node_id": node_id, "bucket": row["bucket"],
                        "label": str(row.get("label") or node_id[:8]),
                        "newest": float(newest) if isinstance(newest, (int, float))
                        and not isinstance(newest, bool) else None})
    return sorted(out, key=lambda n: n["node_id"])


def behind(node: dict, now: float) -> bool:
    return node["newest"] is None or now - node["newest"] > BEHIND_S


def node_state_file(node_id: str) -> str:
    return str(Path(state.state_file()).parent / "nodes" / node_id / "state.json")


def node_env(node: dict, env=os.environ, grafana_base: str | None = None) -> dict:
    """The environment of a node's run: this alerter's, with the node's
    bucket, state and name, and links to its per-node Fleet views."""
    out = dict(env)
    out.update({"INFLUX_BUCKET": node["bucket"],
                "ALERT_STATE_FILE": node_state_file(node["node_id"]),
                NODE_ENV: node["label"],
                # common.links: a light probe's links go to the lead's
                # per-node dashboards (var-node=node-<id>).
                "SMOKING_PI_ROLE": "probe", "FLEET_NODE_ID": node["node_id"],
                "FLEET_LEAD_GRAFANA_URL": grafana_base or "",
                # This installation's own check-in, never a node's.
                "ALERT_DEADMAN_URL": ""})
    return out


def run_node(node: dict, env: dict) -> bool:
    """One cycle of the pipeline for ``node``, in a child process."""
    Path(env["ALERT_STATE_FILE"]).parent.mkdir(parents=True, exist_ok=True)
    main = Path(__file__).resolve().parent / "main.py"
    try:
        done = subprocess.run([sys.executable, str(main), "--once", "--node"], env=env,
                              timeout=RUN_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        log.error("the alerting cycle for node %s took over %d s; stopped", node["label"],
                  RUN_TIMEOUT_S)
        return False
    if done.returncode != 0:
        log.error("the alerting cycle for node %s failed (exit %d)", node["label"],
                  done.returncode)
    return done.returncode == 0


def silent_payload(node: dict, since: float | None, now: float) -> dict:
    when = clock.at(since, now) if since else "never"
    return {"type": "node", "rule": "node", "kind": "node_behind", "severity": "warning",
            "key": f"node_behind:{node['node_id']}", "target": None,
            "message": (f"🟠 Probe {node['label']}: no measurements since {when}\n"
                        "Its points have not reached this lead (the probe, its network or "
                        "its link to the lead). Alerts for it are paused until they do; "
                        "the probe keeps them in its spool meanwhile."),
            "node": {"id": node["node_id"], "label": node["label"]}}


def back_payload(node: dict, since: float | None, now: float) -> dict:
    gap = f" (missing since {clock.at(since, now)})" if since else ""
    return {"type": "node", "rule": "node", "kind": "node_back", "severity": "info",
            "key": f"node_behind:{node['node_id']}", "target": None, "silent": True,
            "message": (f"🟢 Probe {node['label']}: measurements arrive again{gap}\n"
                        "Its alerts resume. Loss from the missing hours is in its charts "
                        "on this lead, not alerted now."),
            "node": {"id": node["node_id"], "label": node["label"]}}


def track(current: dict, nodes: list[dict], now: float,
          deliver: Callable[[dict], None]) -> None:
    """The lead's own record of who is behind, and the one message each way."""
    book = current.setdefault("fleet_nodes", {})
    seen = set()
    for node in nodes:
        seen.add(node["node_id"])
        rec = book.setdefault(node["node_id"], {})
        if behind(node, now):
            # Counted from its newest point (a lead that restarts mid-outage
            # does not start over); from when this lead first saw it behind
            # when it has never sent one.
            rec.setdefault("behind_at", now)
            rec["since"] = node["newest"]
            age = now - (node["newest"] if node["newest"] is not None else rec["behind_at"])
            if not rec.get("told") and age >= SILENT_ALERT_S:
                deliver(silent_payload(node, node["newest"], now))
                rec["told"] = True
        else:
            if rec.get("told"):
                deliver(back_payload(node, rec.get("since"), now))
            book[node["node_id"]] = {}
    for node_id in list(book):
        if node_id not in seen:
            del book[node_id]  # left, revoked, or no longer asking: nothing to say


def step(query: Callable[[str], list[dict]], deliver: Callable[[dict, dict], None],
         now: float | None = None, env=os.environ,
         run: Callable[[dict, dict], bool] | None = None,
         grafana_base: Callable[[], str | None] | None = None) -> list[dict]:
    """After this installation's own cycle: the nodes' runs and the record
    of who is behind. Returns the nodes this lead alerts for."""
    if not is_lead(env):
        return []
    now = time.time() if now is None else now
    nodes = eligible(by_node(query(directory_flux())))
    if not nodes:
        return []
    current = state.load_state()
    track(current, nodes, now, lambda payload: deliver(current, payload))
    state.save_state(current)
    base = grafana_base() if grafana_base else None
    for node in nodes:
        if behind(node, now):
            log.info("node %s is behind its shipper (newest point %s): not judged",
                     node["label"], clock.at(node["newest"], now) if node["newest"] else
                     "none")
            continue
        (run or run_node)(node, node_env(node, env, base))
    return nodes
