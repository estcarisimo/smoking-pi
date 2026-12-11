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

**Two leads.** A fleet has an active lead and may have a standby, both
with the profile and both running an alerter. The gate between them is the
directory: only a *serving* lead writes ``fleet_node`` rows
(fleet/lead.py ``directory_loop`` stops the moment it no longer serves;
fleet/tests/test_directory.py pins it), and a node is alerted for only
from a row written in the last :data:`DIRECTORY_FRESH_S`. So a standby
never alerts for a probe, and after a failover the lead that handed the
role over stops within that bound, not after the 15 minutes its last rows
stay readable. What a failover does not carry: a node's alerting state
(its open episodes) lives on the lead that alerted. The new lead starts it
empty, so an episode open across the move is opened again there, once,
and the old lead never sends its end.

**The lead's own cycle never waits for a probe's.** The node runs are
started after this installation's own cycle and not waited for: each is a
child process left to finish its delivery (an ``OPENCLAW_PUSH=agent`` turn
takes minutes, and a child killed after the hand-over but before its state
is saved would send the same opening again next cycle). A node whose
previous run is still going is not started again; at most
:data:`MAX_RUNNING` run at once (the nodes waiting longest first); a run
past :data:`HARD_LIMIT_S`, longer than any delivery's own timeouts, is
stopped and logged. What the lead's own next cycle can wait for is one
directory query and starting the children: milliseconds, never a probe's
bucket or delivery.

Only the running service does this (``main.py`` without ``--once``): a
one-off ``--once`` by hand on a lead judges the lead alone, so it never
races the service's runs on a node's state file.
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
#: How far back the directory is read (it is written every minute).
DIRECTORY_LOOKBACK = "-5m"
#: A node row older than this was written by a lead that no longer serves
#: (or not at all lately): its node is not alerted for here. Two and a half
#: of the directory's minute rounds: one failed write is not a failover.
DIRECTORY_FRESH_S = 150
#: Node runs at once, at most (each a Python process on a small machine).
MAX_RUNNING = 2
#: A node's run is stopped past this: longer than any delivery can take
#: (notifier.py: the agent's turn, 150 s, and its HTTP timeout, 180 s).
HARD_LIMIT_S = 600
#: A node's record kept this long after its node stopped being listed (a
#: directory hiccup must not make it forget a "stopped" already told).
FORGET_S = 3600
NODE_ENV = "ALERT_NODE_LABEL"
#: Longest probe name on a message (templates.node_label).
LABEL_MAX = 64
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
            '|> last() |> keep(columns: ["node_id", "_field", "_value", "_time"])')


def by_node(rows: list[dict]) -> list[dict]:
    """One dict per node from the directory's rows, one row per field (a
    pivot in Flux refuses fields of different types in one table)."""
    nodes: dict[str, dict] = {}
    for row in rows:
        node = nodes.setdefault(str(row.get("node_id") or ""), {"node_id": row.get("node_id")})
        if "_field" in row:
            node[row["_field"]] = row.get("_value")
            at = row.get("_time")
            at = at.timestamp() if hasattr(at, "timestamp") else at
            if isinstance(at, (int, float)):
                node["written_at"] = max(at, node.get("written_at") or 0)
        else:
            node.update(row)
    return list(nodes.values())


def eligible(rows: list[dict], now: float) -> list[dict]:
    """The nodes this lead alerts for, from the directory's rows: only rows
    this lead wrote while serving (see "Two leads")."""
    out = []
    for row in rows:
        node_id = str(row.get("node_id") or "")
        written = row.get("written_at")
        if (isinstance(written, (int, float)) and now - written <= DIRECTORY_FRESH_S
                and row.get("alerts_by_lead") is True and row.get("is_lead") is not True
                and _NODE_ID.match(node_id) and row.get("bucket") == f"node-{node_id}"
                and row.get("state") in ("active", "silent")):
            newest = row.get("newest_point")
            out.append({"node_id": node_id, "bucket": row["bucket"],
                        "label": str(row.get("label") or node_id[:8])[:LABEL_MAX],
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


def spawn_node(node: dict, env: dict) -> subprocess.Popen:
    """Start one cycle of the pipeline for ``node``, in a child process."""
    Path(env["ALERT_STATE_FILE"]).parent.mkdir(parents=True, exist_ok=True)
    main = Path(__file__).resolve().parent / "main.py"
    return subprocess.Popen([sys.executable, str(main), "--once", "--node"], env=env)


#: node id -> (its running child, its label, when it started): this
#: process's own, so only the running service has any.
_running: dict[str, tuple] = {}


def reap(elapsed: Callable[[], float] = time.monotonic) -> None:
    """Forget the node runs that ended (a failed one logged); stop one past
    HARD_LIMIT_S."""
    for node_id, (proc, label, started) in list(_running.items()):
        code = proc.poll()
        if code is None and elapsed() - started > HARD_LIMIT_S:
            proc.kill()
            proc.wait()
            log.error("the alerting cycle for node %s ran over %d s; stopped", label,
                      HARD_LIMIT_S)
        elif code is None:
            continue
        elif code != 0:
            log.error("the alerting cycle for node %s failed (exit %d)", label, code)
        del _running[node_id]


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
        if node_id in seen:
            book[node_id].pop("absent_at", None)
            continue
        # Left, revoked, no longer asking, or its lead stopped serving:
        # nothing to say. Forgotten once absent for an hour, not at once.
        absent = book[node_id].setdefault("absent_at", now)
        if now - absent >= FORGET_S:
            del book[node_id]


def step(query: Callable[[str], list[dict]], deliver: Callable[[dict, dict], None],
         now: float | None = None, env=os.environ,
         spawn: Callable[[dict, dict], subprocess.Popen] | None = None,
         grafana_base: Callable[[], str | None] | None = None,
         elapsed: Callable[[], float] = time.monotonic) -> list[dict]:
    """After this installation's own cycle: the record of who is behind, and
    the nodes' runs started (not waited for). Returns the nodes this lead
    alerts for."""
    if not is_lead(env):
        return []
    now = time.time() if now is None else now
    reap(elapsed)
    nodes = eligible(by_node(query(directory_flux())), now)
    current = state.load_state()
    if not nodes and not current.get("fleet_nodes"):
        return []  # nothing to alert for, nothing recorded: nothing written
    track(current, nodes, now, lambda payload: deliver(current, payload))
    ran = current.setdefault("fleet_runs", {})
    listed = {n["node_id"] for n in nodes}
    for node_id in list(ran):
        if node_id not in listed:
            del ran[node_id]
    base = grafana_base() if grafana_base else None
    # The node waiting longest first: one MAX_RUNNING left out goes next.
    for node in sorted(nodes, key=lambda n: (ran.get(n["node_id"], 0.0), n["node_id"])):
        if behind(node, now):
            log.info("node %s is behind its shipper (newest point %s): not judged",
                     node["label"], clock.at(node["newest"], now) if node["newest"] else
                     "none")
            continue
        if node["node_id"] in _running:
            log.info("node %s: its previous cycle is still running", node["label"])
            continue
        if len(_running) >= MAX_RUNNING:
            log.info("node %s waits for the next cycle (%d probe cycles running)",
                     node["label"], len(_running))
            continue
        proc = (spawn or spawn_node)(node, node_env(node, env, base))
        _running[node["node_id"]] = (proc, node["label"], elapsed())
        ran[node["node_id"]] = now
    state.save_state(current)
    return nodes
