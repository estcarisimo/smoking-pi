"""The lead's node directory: what the lead's Grafana needs to show the
fleet (docs/fleet.md, "Seeing the fleet").

Names, sites, states and data states live in the lead's registry (SQLite);
measurements live in InfluxDB buckets named by node id. Grafana reads only
InfluxDB, so the lead writes a small directory into a bucket of its own
(:data:`BUCKET`) on the same InfluxDB, with the operator token it already
holds for the store. No plugin, no new port, and the directory keeps its
own history (when a node went silent, when its queue filled).

Four measurements, all tagged with ``node_id`` (the bucket is by node id;
names are fields, so a rename never starts a new series):

``fleet_node``, every :data:`NODE_SECONDS` for every node of the registry
(and the lead itself when it measures): what ``smoking-pi fleet nodes``
shows, plus ``entry`` (``<bucket>|<name> · <site>``, what the dashboards'
node pickers split into value and text; empty when the lead holds no data
for the node), ``data_text`` (one phrase for the DATA column: ``queue
full``, ``seeding 42 %``…) and ``newest_point`` (the newest ICMP
measurement in the node's bucket, Unix seconds). A label set with
``smoking-pi fleet label`` shows at the next write, within a minute.

``fleet_quality``, every :data:`QUALITY_SECONDS` for every node whose data
is on this lead: ``latency`` (seconds: the median, across its ICMP targets,
of each target's latest median), ``loss`` (0-1: their mean) and
``targets``. One bounded query per node (the last :data:`QUALITY_WINDOW`,
``last()``), so the Nodes view reads one small bucket instead of every
node's. A node with nothing in the window is asked again a minute later.

``fleet_category``, with it: the same per category of targets (the
InfluxDB tag's vocabulary: ``topsites``, ``netflix``, ``dns``…), for the
Compare view's category panels.

``fleet_target``, every :data:`TARGET_SECONDS` (every 5 minutes while a
node has none): one point per node and target it measured in the last two
hours, tagged ``layer`` (the measurement: ``latency``, ``tcp_latency``,
``http_latency``, ``dns_latency``), ``target`` and ``category``, with
``measured`` and, when the exporter knew it, the probe's ``step``: who
measures what, for the Compare view's pickers and its "who measures this
target" table.

Runs on its own thread, apart from the lead's status: a slow or hung
InfluxDB never makes a serving lead look unhealthy. A failed round is
logged by type and retried a minute later. Nothing here runs on a node,
or on a lead whose store is not ready (ClickHouse, InfluxDB away).
"""

from __future__ import annotations

import calendar
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .influx import Influx, InfluxError, InfluxUnreachable, http_sender
from .protocol import new_error_id

log = logging.getLogger("fleet.directory")

#: The directory's bucket on the lead's InfluxDB. Not ``node-…``: no node
#: can be named so, and `fleet delete-data` never deletes it.
BUCKET = "fleet"

#: How often each measurement is written (seconds).
NODE_SECONDS = 60
QUALITY_SECONDS = 300
TARGET_SECONDS = 3600

#: A node whose newest ICMP point is older than the quality window is
#: looked up again over this many days, at most once per FRESHNESS_RECHECK.
FRESHNESS_LOOKBACK_DAYS = 7
FRESHNESS_RECHECK = 1800

#: A query answer is read up to this size (a node's targets, a few
#: hundred rows); a longer one is a failure, never a shorter answer.
QUERY_MAX_BYTES = 2 * 1024 * 1024

#: The measurements whose targets fleet_target lists. Its ``layer`` tag is
#: the measurement's own name: what the Compare view's Layer picker sends
#: and what its queries filter ``_measurement`` on.
LAYERS = ("latency", "tcp_latency", "http_latency", "dns_latency")

#: How far back a node's newest measurements are looked for. A 300 s step,
#: the exporter's cycle and the replication's delay put a node's newest
#: point on the lead up to about 15 minutes in the past: twice that, so a
#: late point still counts.
QUALITY_WINDOW = "30m"

#: Shown in the DATA column (docs/fleet-reference.md, "Seeing where each node stands").
DATA_TEXT = {"local": "local bucket", "unknown": "local (unconfirmed)",
             "replicating": "replicating", "token_sent": "token sent", "pending": "pending",
             "closed": "closed (kept)", "none": "-",
             # On the active lead, an active node with no open store here:
             # one can be given and is not yet (its next heartbeat does it;
             # a fault once it lasts: sends_nothing).
             "no_store": "NO STORE here yet",
             # ...and none can be given now: this lead's InfluxDB is away.
             "store_unavailable": "no store: the lead's InfluxDB is not available",
             # ...and it sends no data by design (no replication capability).
             "no_replication": "- (sends no data: no replication)",
             # The probe itself reports its queue does not move.
             "stalled": "STALLED: its queue does not move",
             # This lead sees nothing new from a probe that reports in: it
             # cannot tell why (a stuck data plane, or nothing measured).
             "no_new_data": "no new data",
             # `fleet nodes` while the lead's own view is not available.
             "unchecked": "replicating (not checked)"}

#: A node that reports in (its heartbeats arrive) while its newest point on
#: this lead is older than this is listed in the directory's facts
#: (``no_new_data``): `fleet nodes` shows "no new data", `fleet status` and
#: the doctor say so. The lead cannot tell why (a stuck data plane, or a
#: probe that measures nothing); only the probe's own report is a stall. Three exporter cycles: a healthy node's
#: newest point is at most about 15 minutes old (QUALITY_WINDOW's note), so
#: twice that.
DATA_SILENT_SECONDS = 1800

_BUCKET_RE = re.compile(r"node-[0-9a-f-]{36}|[A-Za-z0-9_.-]{1,64}", re.ASCII)

# The node buckets' queries. ``{bucket}`` is a bucket name this lead made
# (node-<uuid>) or its own INFLUX_BUCKET, checked against _BUCKET_RE.
#
# Types: Flux refuses to merge tables whose _value types differ ("schema
# collision": staging, 2026-11-29, a ``step`` int beside a ``median``
# float). Every query below that ungroups (``group()``) fields of more than
# one type first makes them one type (``toFloat()``), or drops ``_value``
# before it.
QUALITY_FLUX = """from(bucket: "{bucket}")
  |> range(start: -""" + QUALITY_WINDOW + """)
  |> filter(fn: (r) => r._measurement == "latency" and (r._field == "median" or r._field == "loss") and r.category != "dns_wizard")
  |> last()
  |> toFloat()
  |> group()
  |> keep(columns: ["_time", "_field", "_value", "target", "category"])"""

FRESHNESS_FLUX = """from(bucket: "{bucket}")
  |> range(start: -{days}d)
  |> filter(fn: (r) => r._measurement == "latency" and r._field == "median")
  |> last()
  |> keep(columns: ["_time"])
  |> group()
  |> max(column: "_time")"""

# Keyed on the median (always written); the probe's step rides along when
# the exporter knew it (rrd2influx writes ``step`` only then).
TARGETS_FLUX = """from(bucket: "{bucket}")
  |> range(start: -2h)
  |> filter(fn: (r) => (r._measurement == "latency" or r._measurement == "tcp_latency" or r._measurement == "http_latency" or r._measurement == "dns_latency") and (r._field == "median" or r._field == "step"))
  |> last()
  |> toFloat()
  |> group()
  |> keep(columns: ["_measurement", "_field", "_value", "target", "category"])"""


# ---------------------------------------------------------------------------
# Points
# ---------------------------------------------------------------------------


def _escape_key(text: str) -> str:
    return re.sub(r"([,= \\])", r"\\\1", text)


def _escape_string(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class Point:
    """One point in InfluxDB's line protocol (seconds). A field that is
    None is left out (InfluxDB has no null); a measurement with no field
    is not written at all."""

    def __init__(self, measurement: str):
        self.measurement = measurement
        self.tags: dict[str, str] = {}
        self.fields: dict[str, Any] = {}

    def tag(self, key: str, value: str) -> "Point":
        if value:
            self.tags[key] = value
        return self

    def field(self, key: str, value: Any) -> "Point":
        if value is not None and not (isinstance(value, float) and not math.isfinite(value)):
            self.fields[key] = value
        return self

    def line(self, at: int) -> str | None:
        if not self.fields:
            return None
        head = _escape_key(self.measurement) + "".join(
            f",{_escape_key(k)}={_escape_key(v)}" for k, v in sorted(self.tags.items()))
        parts = []
        for key, value in self.fields.items():
            if isinstance(value, bool):
                text = "true" if value else "false"
            elif isinstance(value, int):
                text = f"{value}i"
            elif isinstance(value, float):
                text = repr(value)
            else:
                text = '"' + _escape_string(str(value)) + '"'
            parts.append(f"{_escape_key(key)}={text}")
        return f"{head} {','.join(parts)} {at}"


# ---------------------------------------------------------------------------
# What a node's row says
# ---------------------------------------------------------------------------


def _epoch(text: Any) -> int | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, OverflowError):
        return None


def _rfc_epoch(text: Any) -> int | None:
    """RFC 3339 (InfluxDB's _time, with or without fractions) to Unix s."""
    if not isinstance(text, str) or len(text) < 20:
        return None
    return _epoch(text[:19] + "Z")


def state_word(view: dict) -> str:
    """active, silent (active, not heard from in five heartbeats), revoked,
    left, conflict, or not_joined (the lead itself, whose agent never
    joined: it measures all the same)."""
    state = view.get("state")
    if state is None:
        return "not_joined"
    if state == "active" and view.get("stale"):
        return "silent"
    return str(state)


def state_text(view: dict) -> str:
    """What the views show as a node's state: state_word, and for the lead's
    own installation "this lead" (its agent never joined) or e.g. "active
    (this lead)". Written by the lead so that no view relabels in Flux
    (a map that relabeled dropped the lead's row on InfluxDB 2.9.1:
    staging, 79e4b8f)."""
    word = state_word(view)
    if not view.get("is_lead"):
        return word
    return "this lead" if word == "not_joined" else f"{word} (this lead)"


def seed_progress(seed: dict | None) -> float | None:
    """0-1: how much of the history copy's range is on the lead."""
    if not seed:
        return None
    if seed.get("state") == "done":
        return 1.0
    since, until, cursor = (_epoch(seed.get(k)) for k in ("since", "until", "cursor"))
    if since is None or until is None or until <= since:
        return None
    if cursor is None:
        return 0.0
    return max(0.0, min(1.0, (cursor - since) / (until - since)))


def holes_text(view: dict) -> str:
    """", 3 h to repair" when the probe reports hours this lead lacks
    (fleet/reconcile.py), with how many could not be repaired; else ""."""
    rec = view.get("reconcile") or {}
    holes, bad = rec.get("holes"), rec.get("unrepairable")
    if not isinstance(holes, int) or isinstance(holes, bool) or holes <= 0:
        return ""
    return f", {holes} h to repair" + (f" ({bad} unrepairable)"
                                       if isinstance(bad, int) and bad > 0 else "")


def history_text(view: dict) -> str:
    """", history here starts 2027-01-15 08:50" for a probe with no store
    whose earlier history is on another lead; ", lacks 2027-01-10 08:00 to
    2027-01-15 08:50" when this lead led before too; else ""."""
    history = view.get("history") or {}
    starts, missing = history.get("starts"), history.get("missing") or []
    text = f", history here starts {_minute(starts)}" if starts else ""
    if missing:
        text += f", lacks {_minute(missing[0]['since'])} to {_minute(missing[0]['until'])}"
        text += f" and {len(missing) - 1} more" if len(missing) > 1 else ""
    return text


def verified_through(view: dict) -> str | None:
    """Up to when this lead's copy is verified. A probe with no store
    reports where its scope starts until an hour of it is settled: nothing
    is verified yet."""
    rec = view.get("reconcile") or {}
    through = rec.get("verified_through")
    if view.get("keeps_history") is False and through == rec.get("since"):
        return None
    return through


def _minute(text: str) -> str:
    return text[:16].replace("T", " ")


def data_text(view: dict) -> str:
    """The DATA column in one phrase: a full queue and a history copy in
    progress say so before the data state does; hours this lead lacks, and
    history that is on another lead, are added to it."""
    return _data_phrase(view) + holes_text(view) + history_text(view)


def _data_phrase(view: dict) -> str:
    data = view.get("data") or {}
    state = data.get("state") or "none"
    replication = view.get("replication") or {}
    seed = view.get("seed") or {}
    if state in ("replicating", "token_sent") and replication.get("queue_full_seen"):
        return "queue full"
    if state in ("replicating", "token_sent") and seed.get("state") in (
            "pending", "running", "paused"):
        progress = seed_progress(seed)
        pct = "" if progress is None else f" {int(progress * 100)} %"
        return ("seed paused" if seed["state"] == "paused" else "seeding") + pct
    if state in ("replicating", "token_sent") and seed.get("state") == "failed":
        return DATA_TEXT[state] + ", seed failed"
    return DATA_TEXT.get(state, state)


def label(view: dict) -> str:
    name = str(view.get("node_name") or view.get("node_id") or "?")
    site = view.get("site_name")
    return f"{name} · {site}" if site else name


def bucket_of(view: dict) -> str | None:
    """The bucket holding this node's data on the lead, if any: its
    ``node-`` bucket (kept after revoke or leave), or the lead's own."""
    data = view.get("data") or {}
    name = data.get("bucket_name")
    if not name or data.get("state") in ("none",):
        return None
    if not _BUCKET_RE.fullmatch(str(name)):
        return None
    return str(name)


def sends_nothing(view: dict, newest: int | None, now: float) -> bool:
    """A probe that reports in (active, heartbeats fresh) and is meant to
    send data here (it was given a store), while its newest point on this
    lead is older than DATA_SILENT_SECONDS: what a stalled data plane looks
    like from the lead, whatever the probe's own report says. Not the lead
    itself, and not a node that joined less than that long ago."""
    if view.get("is_lead") or view.get("state") != "active" or view.get("stale"):
        return False
    if (view.get("data") or {}).get("state") not in ("replicating", "stalled", "no_new_data",
                                                      "token_sent", "unchecked", "no_store"):
        return False
    # Silence is counted from the latest of: its newest point here, when it
    # joined, and when this lead took the role (``data_since``: a lead that
    # was just promoted has every probe's data still on its way).
    since = max(_rfc_epoch(view.get("enrolled_at")) or 0,
                _rfc_epoch(view.get("data_since")) or 0, newest or 0)
    if not since:
        return False
    return now - since > DATA_SILENT_SECONDS


def node_point(view: dict, freshness: int | None) -> Point:
    rec = view.get("reconcile") or {}
    replication = view.get("replication") or {}
    seed = view.get("seed") or {}
    data = view.get("data") or {}
    bucket = bucket_of(view)
    return (Point("fleet_node").tag("node_id", str(view["node_id"]))
            .field("name", str(view.get("node_name") or ""))
            .field("site", str(view.get("site_name") or ""))
            .field("label", label(view))
            .field("entry", f"{bucket}|{label(view)}" if bucket else "")
            .field("bucket", bucket or "")
            .field("state", state_word(view))
            .field("state_text", state_text(view))
            .field("is_lead", bool(view.get("is_lead")))
            # The lead's alerter alerts for this node (alerter/fleet_nodes.py).
            .field("alerts_by_lead", bool(view.get("alerts_by_lead")))
            .field("last_seen", _epoch(view.get("last_seen")))
            .field("version", view.get("version") or None)
            .field("data_state", str(data.get("state") or "none"))
            .field("data_text", data_text(view))
            .field("queue_bytes", _int(replication.get("remaining_bytes")))
            .field("queue_max_bytes", _int(replication.get("max_queue_bytes")))
            .field("queue_full", bool(replication.get("queue_full_seen"))
                   if replication else None)
            .field("last_code", _int(replication.get("latest_response_code")))
            .field("seed_state", seed.get("state") or None)
            .field("seed_progress", seed_progress(seed))
            .field("newest_point", freshness)
            # Verifying the copy (fleet/reconcile.py): what the probe last reported.
            .field("verified_through", _rfc_epoch(verified_through(view)))
            .field("holes", _int(rec.get("holes"))))


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _float(text: Any) -> float | None:
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _summary(rows: list[dict[str, str]]) -> dict[str, Any]:
    medians = [v for r in rows if r.get("_field") == "median"
               for v in [_float(r.get("_value"))] if v is not None]
    losses = [v for r in rows if r.get("_field") == "loss"
              for v in [_float(r.get("_value"))] if v is not None]
    fields: dict[str, Any] = {"targets": len({r.get("target") for r in rows
                                              if _float(r.get("_value")) is not None})}
    if medians:
        fields["latency"] = _median(medians)
    if losses:
        fields["loss"] = sum(losses) / len(losses)
    return fields


def quality(rows: list[dict[str, str]]) -> tuple[dict[str, Any], int | None]:
    """(fleet_quality fields, newest point) from QUALITY_FLUX's rows."""
    newest = None
    for row in rows:
        at = _rfc_epoch(row.get("_time"))
        if at is not None and (newest is None or at > newest):
            newest = at
    return _summary(rows), newest


def by_category(rows: list[dict[str, str]]) -> dict[str, dict[str, Any]]:
    """category -> the same summary as fleet_quality, over its targets
    (the InfluxDB tag's vocabulary: topsites, netflix, dns...)."""
    groups: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        groups.setdefault(row.get("category") or "unknown", []).append(row)
    return {category: _summary(group) for category, group in sorted(groups.items())}


def target_points(node_id: str, rows: list[dict[str, str]]) -> list[Point]:
    """One fleet_target point per (layer, target) with a median in the
    rows; its step when a ``step`` row came with it."""
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        layer = row.get("_measurement", "")
        target = row.get("target") or ""
        if layer not in LAYERS or not target:
            continue
        entry = seen.setdefault((layer, target), {"category": row.get("category") or "unknown"})
        if row.get("_field") == "median":
            entry["median"] = True
        elif row.get("_field") == "step":
            step = _float(row.get("_value"))
            entry["step"] = int(step) if step is not None else None
    out = []
    for (layer, target), entry in sorted(seen.items()):
        if not entry.get("median"):
            continue
        out.append(Point("fleet_target").tag("node_id", node_id).tag("layer", layer)
                   .tag("target", target).tag("category", entry["category"])
                   .field("measured", True).field("step", entry.get("step")))
    return out


# ---------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------


@dataclass
class Directory:
    """Writes the directory; :meth:`tick` runs on its own thread
    (:func:`fleet.lead.directory_loop`) every few seconds and does what is
    due. The node rows every NODE_SECONDS; each node's quality and targets
    on its own schedule: a node with nothing in the window is asked again
    within a minute (quality) or five (targets), so a node that just joined
    or just finished its history copy shows up at once, not at the next
    5-minute or hourly round."""

    store: Any
    views: Callable[[], list[dict]]
    influx: Influx | None = None
    clock: Callable[[], float] = time.time
    _bucket_ready: bool = False
    _next_nodes: float = 0.0
    _quality_due: dict[str, float] = field(default_factory=dict)
    _targets_due: dict[str, float] = field(default_factory=dict)
    _seed_state: dict[str, str | None] = field(default_factory=dict)
    _freshness: dict[str, tuple[int | None, float]] = field(default_factory=dict)
    #: (round, node id or "-") -> the error id logged when it began failing.
    _failing: dict[tuple[str, str], str] = field(default_factory=dict)
    _written_at: float | None = None
    #: node id -> its name and newest point, for the nodes that report in
    #: and send nothing new (DATA_SILENT_SECONDS).
    _silent: dict = field(default_factory=dict)
    #: node id -> what it reports of the hours this lead lacks.
    _holes: dict = field(default_factory=dict)
    _history: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.influx is None and self.store.configured:
            self.influx = Influx(http_sender(self.store.cfg.url, self.store.cfg.token,
                                             max_bytes=QUERY_MAX_BYTES))

    # -- failures: logged once when they start and once when they end ----------

    def _failed(self, round_: str, node_id: str, status: int) -> None:
        key = (round_, node_id)
        if key in self._failing:
            return
        error_id = new_error_id()
        self._failing[key] = error_id
        log.warning("node directory: the %s %s failed (InfluxDB answered %s); error id %s; "
                    "logged once until it works again", round_,
                    "write" if node_id == "-" else f"query for node {node_id}",
                    status, error_id)
        self._publish()

    def _worked(self, round_: str, node_id: str) -> None:
        error_id = self._failing.pop((round_, node_id), None)
        if error_id is not None:
            log.info("node directory: the %s %s works again (error id %s)", round_,
                     "write" if node_id == "-" else f"query for node {node_id}", error_id)
            self._publish()

    def facts(self) -> dict:
        """What `fleet status` shows about the directory (lead.store.directory)."""
        failing = sorted({r for r, _n in self._failing})
        return {"state": "failing" if failing else ("ok" if self._written_at else "starting"),
                "no_new_data": [dict(v, node_id=k) for k, v in sorted(self._silent.items())],
                # Probes that report hours this lead lacks (fleet/reconcile.py).
                "holes": [dict(v, node_id=k) for k, v in sorted(self._holes.items())],
                # Probes part of whose history is on another lead (history_text).
                "history": [dict(v, node_id=k) for k, v in sorted(self._history.items())],
                "failing": failing,
                "nodes_failing": len({n for _r, n in self._failing if n != "-"}),
                "error_ids": sorted(set(self._failing.values())),
                "written_at": int(self._written_at) if self._written_at else None}

    def _publish(self) -> None:
        # Read by the status thread through the store (Store.facts).
        self.store.directory_facts = self.facts()

    def ensure_bucket(self, org_id: str) -> None:
        """The ``fleet`` bucket, with the store's retention. Done at the
        first tick, seconds after the lead starts, so the views never ask
        a bucket that does not exist for long."""
        if self._bucket_ready:
            return
        bucket, _created = self.influx.ensure_bucket(org_id, BUCKET,
                                                     self.store.cfg.retention_seconds)
        if bucket.retention_seconds != self.store.cfg.retention_seconds:
            self.influx.set_retention(bucket.id, self.store.cfg.retention_seconds)
        self._bucket_ready = True

    def tick(self) -> None:
        """Write what is due. Only on a lead whose store is ready. A round
        stops at the first InfluxDB that does not answer (it would not
        answer the next node either) and is tried again a minute later;
        nothing is marked done until its points are written."""
        if self.influx is None or self.store.state != "ready":
            return
        now = self.clock()
        if now < self._next_nodes:
            return
        try:
            org_id = self.store.org_id()
            self.ensure_bucket(org_id)
            views = self.views()
            stamp = int(now)
            lines: list[str] = []
            done: list[tuple[dict, str, float]] = []
            for view in views:
                bucket = bucket_of(view)
                node_id = str(view["node_id"])
                if bucket is None:
                    continue
                seed = (view.get("seed") or {}).get("state")
                if seed != self._seed_state.get(node_id) and seed == "done":
                    # The history copy just finished: look again now.
                    self._quality_due.pop(node_id, None)
                    self._targets_due.pop(node_id, None)
                self._seed_state[node_id] = seed
                if now >= self._quality_due.get(node_id, 0.0):
                    found, more = self._quality(org_id, node_id, bucket, stamp, now)
                    lines += more
                    done.append((self._quality_due, node_id,
                                 now + (QUALITY_SECONDS if found else NODE_SECONDS)))
                if now >= self._targets_due.get(node_id, 0.0):
                    more = self._targets(org_id, node_id, bucket, stamp)
                    lines += more
                    done.append((self._targets_due, node_id,
                                 now + (TARGET_SECONDS if more else QUALITY_SECONDS)))
            silent = {}
            for view in views:
                fresh = self._freshness.get(str(view["node_id"]), (None, 0.0))[0]
                line = node_point(view, fresh).line(stamp)
                if line:
                    lines.append(line)
                if sends_nothing(view, fresh, now):
                    silent[str(view["node_id"])] = {
                        "node_name": view.get("node_name"),
                        "newest_point": int(fresh) if fresh else None}
            self._silent = silent
            self._holes = {
                str(view["node_id"]): {
                    "node_name": view.get("node_name"),
                    **{k: (view.get("reconcile") or {}).get(k) for k in (
                        "holes", "unrepairable", "oldest_hole", "hole_found_at",
                        "verified_through")}}
                for view in views if holes_text(view)}
            self._history = {
                view["node_id"]: dict(view["history"], node_name=view["node_name"])
                for view in views if view.get("history")}
            self.influx.write_lines(org_id, BUCKET, lines)
            for schedule, node_id, due in done:
                schedule[node_id] = due
            self._written_at = now
            self._worked("directory", "-")
        except InfluxError as err:
            # Looked up again next time (the bucket too); nothing above was
            # marked done, so the round is repeated in full.
            self._bucket_ready = False
            self._failed("directory", "-", err.status)
        self._publish()
        self._next_nodes = now + NODE_SECONDS

    def _query(self, org_id: str, flux: str, round_: str,
               node_id: str) -> list[dict[str, str]] | None:
        """Rows, or None when InfluxDB refused this one query (a bucket
        deleted meanwhile, a query it rejects): logged at WARNING with an
        error id when it starts failing, and shown in `fleet status`. An
        InfluxDB that does not answer ends the round (InfluxUnreachable is
        raised on)."""
        try:
            rows = self.influx.query(org_id, flux)
        except InfluxUnreachable:
            raise
        except InfluxError as err:
            self._failed(round_, node_id, err.status)
            return None
        self._worked(round_, node_id)
        return rows

    def _quality(self, org_id: str, node_id: str, bucket: str, stamp: int,
                 now: float) -> tuple[bool, list[str]]:
        """(whether the window had measurements, the lines to write)."""
        rows = self._query(org_id, QUALITY_FLUX.format(bucket=bucket), "quality", node_id)
        if rows is None:
            return False, []
        fields, newest = quality(rows)
        if newest is None:
            self._lookback(org_id, node_id, bucket, now)
        else:
            self._freshness[node_id] = (newest, now)
        point = Point("fleet_quality").tag("node_id", node_id)
        for key, value in fields.items():
            point.field(key, value)
        points = [point]
        for category, summary in by_category(rows).items():
            cpoint = Point("fleet_category").tag("node_id", node_id).tag("category", category)
            for key, value in summary.items():
                cpoint.field(key, value)
            points.append(cpoint)
        return newest is not None, [line for each in points
                                    if (line := each.line(stamp))]

    def _lookback(self, org_id: str, node_id: str, bucket: str, now: float) -> int | None:
        known, at = self._freshness.get(node_id, (None, 0.0))
        if at and now - at < FRESHNESS_RECHECK:
            return known
        rows = self._query(org_id, FRESHNESS_FLUX.format(bucket=bucket,
                                                         days=FRESHNESS_LOOKBACK_DAYS),
                           "freshness", node_id)
        newest = None
        for row in rows or []:
            at_row = _rfc_epoch(row.get("_time"))
            if at_row is not None and (newest is None or at_row > newest):
                newest = at_row
        if rows is not None:
            self._freshness[node_id] = (newest, now)
        return newest

    def _targets(self, org_id: str, node_id: str, bucket: str, stamp: int) -> list[str]:
        rows = self._query(org_id, TARGETS_FLUX.format(bucket=bucket), "targets", node_id)
        return [line for point in target_points(node_id, rows or [])
                if (line := point.line(stamp))]
