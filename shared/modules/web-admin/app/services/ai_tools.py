"""Tool registry for the in-UI AI assistant.

Mirrors the SmokePing MCP server's tool surface (shared/modules/mcp-server)
so the web assistant and Claude Desktop behave the same way, but implemented
against web-admin's own backends:

- config-manager REST via the existing ConfigAPIGateway (target CRUD,
  system status)
- InfluxDB 2.x via influxdb-client (latency / loss / microcut queries); the
  microcut definition and the loss-event threshold come from the shared
  ``common`` package (common/microcuts.py, common/cadence.py), the same
  code the MCP server, the alerter and the reports read, so the two
  assistants cannot drift apart on what a microcut is; ``get_loss_events``
  answers through common/loss_events.py, ``diagnose_loss`` and
  ``get_incident_history`` through common/incident_answers.py, and
  ``get_notification_history`` through common/notification_ledger.py
  (the alerter's state volume, mounted read-only), the MCP server's own
  code paths

``TOOLS`` is the Anthropic ``tools`` schema list; ``execute_tool`` is the
dispatcher. Mutating tools are listed in ``MUTATING_TOOLS`` and are executed
only after explicit user confirmation (enforced by the /ai routes, which
never call execute_tool for them until the user approves).

There is deliberately no apply_config tool: the config-manager regenerates
the SmokePing configuration automatically on every target change.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import Any

from app.services import store
from app.services.config_api import ConfigAPIGateway, over_budget_message
from common import (
    cadence,
    incident_answers,
    loss_events,
    microcuts,
    notification_ledger,
    tsdb,
)

logger = logging.getLogger(__name__)

# One shared gateway (module-level, like app.routes.api.config_api)
gateway = ConfigAPIGateway()

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")

MAX_HOURS = 24 * 365

_TARGET_FIELDS = ("id", "name", "host", "title", "category", "probe", "is_active")
# What the target measures (docs/taxonomy.md), as config-manager resolved it;
# left out of a row that has none (an older config-manager).
_LABEL_FIELDS = ("service", "categories")

MUTATING_TOOLS = {"add_target", "remove_target", "toggle_target"}


# ---------------------------------------------------------------------------
# InfluxDB (lazy, mirrors mcp-server/backends.py)
# ---------------------------------------------------------------------------

DEFAULT_INFLUX_URL = "http://influxdb:8086"
DEFAULT_INFLUX_ORG = "smokeping"
DEFAULT_INFLUX_BUCKET = "smokeping"

_influx_client = None


def influx_bucket() -> str:
    return os.environ.get("INFLUX_BUCKET", DEFAULT_INFLUX_BUCKET)


def _get_query_api():
    global _influx_client
    if _influx_client is None:
        from influxdb_client import InfluxDBClient

        _influx_client = InfluxDBClient(
            url=os.environ.get("INFLUX_URL", DEFAULT_INFLUX_URL),
            token=os.environ.get("INFLUX_TOKEN", ""),
            org=os.environ.get("INFLUX_ORG", DEFAULT_INFLUX_ORG),
            timeout=60_000,
        )
    return _influx_client.query_api()


def query_influx(flux: str) -> list:
    """Run a Flux query and return a flat list of record dicts.

    Never reached on a host that keeps no database: ``execute_tool`` answers
    every tool that would come here before it runs (TSDB_TOOLS). The guard
    is repeated as a refusal rather than a 60 s timeout against a container
    that is not there, in case a new tool is added without its name.
    """
    if store.no_store():
        raise RuntimeError("no InfluxDB on this host: it keeps no store")
    tables = _get_query_api().query(flux)
    rows = []
    for table in tables:
        for record in table.records:
            rows.append(dict(record.values))
    return rows


def flux_str(value: str) -> str:
    """Quote a Flux string literal; reject injection-capable characters."""
    if not isinstance(value, str):
        raise ValueError("expected a string")
    if '"' in value or "\\" in value or any(ord(c) < 32 for c in value):
        raise ValueError(
            f"invalid characters in value {value!r}: double quotes, "
            "backslashes, and control characters are not allowed"
        )
    return f'"{value}"'


def _base_flux(measurements: list, hours: int) -> str:
    # The DNS wizard's adopted targets stay out, as in common.tsdb.base_flux:
    # many CDNs drop ICMP and would read as down, swamping these answers.
    predicate = " or ".join(f"r._measurement == {flux_str(m)}" for m in measurements)
    predicate = (f"({predicate}) and "
                 f"(not exists r.category or r.category != {flux_str('dns_wizard')})")
    return (
        f"from(bucket: {flux_str(influx_bucket())}) "
        f"|> range(start: -{int(hours)}h) "
        f"|> filter(fn: (r) => {predicate}) "
    )


# loss in latency/dns_latency is a 0..1 ratio (legacy points may exceed 1)
_CLAMP_LOSS_RATIO = (
    "|> map(fn: (r) => ({r with _value: "
    "if r._value > 1.0 then 1.0 "
    "else if r._value < 0.0 then 0.0 "
    "else r._value})) "
)


# ---------------------------------------------------------------------------
# Anthropic tool schemas
# ---------------------------------------------------------------------------

_HOURS_PROP = {
    "type": "integer",
    "description": "Lookback window in hours (default 24).",
}

TOOLS = [
    {
        "name": "list_targets",
        "description": (
            "List all SmokePing monitoring targets with id, name, host, "
            "title, category, probe, and active flag. Use this to see what "
            "is monitored or to find a target's exact name. `category` is "
            "the probe bucket; `service` and `categories` say what the "
            "target is, from the service vocabulary: video, audio, gaming, "
            "realtime_comms, messaging, social, web_search, web, ai_assistant, "
            "cloud_saas, software_update, cdn, dns, connectivity, "
            "ads_analytics, academic, or unknown (no rule labels it yet)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service_category": {
                    "type": "string",
                    "description": (
                        "Only the targets whose categories include this "
                        "vocabulary id (e.g. 'video'). Omit for all."
                    ),
                },
            },
        },
    },
    {
        "name": "add_target",
        "description": (
            "Add a new host to SmokePing monitoring. Requires user "
            "confirmation. The SmokePing configuration is regenerated "
            "automatically afterwards."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": (
                        "Unique identifier; must start with a letter and "
                        "contain only letters, digits, and underscores."
                    ),
                },
                "host": {
                    "type": "string",
                    "description": "IP address or hostname to monitor.",
                },
                "category": {
                    "type": "string",
                    "description": "Existing category name (default 'custom').",
                },
                "title": {
                    "type": "string",
                    "description": "Display title (defaults to the name).",
                },
                "probe": {
                    "type": "string",
                    "description": "Probe name (defaults to the default probe).",
                },
            },
            "required": ["name", "host"],
        },
    },
    {
        "name": "remove_target",
        "description": (
            "Permanently delete a monitoring target by exact name. Requires "
            "user confirmation. Historical time-series data is kept. To "
            "pause monitoring instead, use toggle_target."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact target name."}
            },
            "required": ["name"],
        },
    },
    {
        "name": "toggle_target",
        "description": (
            "Enable or disable monitoring for a target by exact name (flips "
            "its active state). Requires user confirmation."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact target name."}
            },
            "required": ["name"],
        },
    },
    {
        "name": "system_status",
        "description": (
            "Get health/status of the monitoring stack: config-manager "
            "health, database availability, target counts, and whether the "
            "SmokePing container is running."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_latency_stats",
        "description": (
            "Per-target latency and loss statistics over a time window: "
            "median_ms, p95_ms, avg_loss_pct for ICMP, DNS, HTTP (a HEAD "
            "request: connect, TLS and response headers, not comparable "
            "with a ping) and TCP connect "
            "targets."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Optional exact target name filter.",
                },
                "hours": _HOURS_PROP,
            },
        },
    },
    {
        "name": "get_loss_events",
        "description": (
            "Find packet loss in the window and its shape: `widespread` "
            "runs (most targets at once, the alerts' rule, with a `cause`; "
            "read this first), per-target `episodes`, `by_target` counts and "
            "the raw `events` (points that lost 1.5 pings' worth or more, "
            "newest first). A single lost ping is background on a healthy "
            "link (`background_points`), not an event. The same answer as "
            "the MCP tool get_loss_events."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "hours": _HOURS_PROP,
                "min_loss_pct": {
                    "type": "number",
                    "description": (
                        "Optional fixed loss percentage 0-100 for every target, "
                        "instead of the default: two or more lost pings. It "
                        "moves the events and episodes; `widespread` keeps the "
                        "alerts' own loss floor."
                    ),
                },
            },
        },
    },
    {
        "name": "diagnose_loss",
        "description": (
            "Say what each loss episode in the window was, with its evidence "
            "and how sure that is. Start here for 'what happened?', 'is it me "
            "or the internet?', 'why did the call drop last night?'. Every "
            "incident gets one class: probe_miss, local_wifi, local_link, "
            "monitor, destination, upstream or unclear, with detail, "
            "confidence, summary, evidence and against. Report the classes, "
            "not raw counts; use get_loss_events or get_microcut_stats only "
            "to go deeper into one incident."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "hours": {
                    "type": "integer",
                    "description": (
                        "Lookback window in hours (default 24, at most "
                        f"{incident_answers.DIAGNOSE_MAX_HOURS})."
                    ),
                },
            },
        },
    },
    {
        "name": "get_incident_history",
        "description": (
            "Past loss incidents, as diagnose_loss classified them, from the "
            "stored history: for 'what happened last month?', 'how often does "
            "the line cut out?', 'when was the last outage?'. The last ~30 "
            "minutes are never in it yet; for the last hours use "
            "diagnose_loss. 'stored_from' null means nothing is stored yet "
            "(the alerts service writes it): say so instead of 'no incidents'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": (
                        "Lookback in days (default 30, at most "
                        f"{incident_answers.HISTORY_MAX_DAYS})."
                    ),
                },
                "include_probe_miss": {
                    "type": "boolean",
                    "description": "Also list single-point probe misses.",
                },
            },
        },
    },
    {
        "name": "get_notification_history",
        "description": (
            "What the alerter told the user and what became of each message, "
            "from its 30-day notification ledger: for 'what did you tell me?', "
            "'did I get an alert about X?', 'what was held overnight?'. Newest "
            "first; each entry has kind, rule, targets, text (as sent), "
            "outcome (sent, handed, queued, held, failed, skipped-duplicate), "
            "decided/delivered times "
            "and delivered_in when a later summary carried it. "
            "'recorded_from' null means nothing is recorded yet: say so "
            "instead of 'nothing was sent'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": (
                        "Lookback in days (default 7, at most "
                        f"{notification_ledger.MAX_DAYS})."
                    ),
                },
                "kind": {
                    "type": "string",
                    "enum": list(notification_ledger.KINDS),
                    "description": "Only this kind of notification.",
                },
            },
        },
    },
    {
        "name": "get_microcut_stats",
        "description": (
            "CPE microcuts from the high-frequency cpe_latency measurement: "
            "'cuts' are runs of 10 s windows above the cut threshold "
            "(confirmed: two or more windows, or a window at 100%; possible: "
            "one isolated window), each with its duration; 'stats' carry the "
            "per-target floor (p50/p90 loss over every window). The gateway "
            "rate-limits ICMP, so most windows show some loss with nothing "
            "wrong: report cuts, and describe the floor with its p90, never as "
            "microcuts. When 'cuts' is empty there were no microcuts. "
            "'deaf' lists spans when this host's own Wi-Fi heard nothing: the "
            "probe saw 100% loss for a link it could not hear. They are not "
            "microcuts: say the monitor was deaf for that long and the line "
            "is unknown then, never that the line was cut."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"hours": _HOURS_PROP},
        },
    },
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _validate_hours(hours: Any) -> tuple:
    if hours is None:
        return 24, None
    try:
        h = int(hours)
    except (TypeError, ValueError):
        return None, f"Invalid hours value {hours!r}: must be an integer."
    if not 1 <= h <= MAX_HOURS:
        return None, f"hours must be between 1 and {MAX_HOURS} (got {h})."
    return h, None


def _slim_target(target: dict) -> dict:
    slim = {k: target.get(k) for k in _TARGET_FIELDS}
    slim.update({k: target[k] for k in _LABEL_FIELDS if target.get(k) is not None})
    return slim


def _fetch_targets() -> list:
    return gateway.get_all_targets_from_db().get("targets", [])


def _resolve_target(name: str) -> tuple:
    targets = _fetch_targets()
    for target in targets:
        if target.get("name") == name:
            return target, None
    return None, {
        "error": f"No monitoring target named '{name}' was found.",
        "available_targets": sorted(t.get("name") for t in targets if t.get("name")),
    }


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if value is not None else None


# ---------------------------------------------------------------------------
# Tool implementations (mirror mcp-server/server.py behavior)
# ---------------------------------------------------------------------------


def _list_targets(tool_input: dict) -> dict:
    rows = _fetch_targets()
    wanted = str((tool_input or {}).get("service_category") or "").strip().lower()
    if wanted:
        rows = [t for t in rows if wanted in (t.get("categories") or [])]
    targets = [_slim_target(t) for t in rows]
    result = {"total": len(targets), "targets": targets}
    if wanted:
        result["service_category"] = wanted
    return result


def _add_target(tool_input: dict) -> dict:
    name = tool_input.get("name")
    host = tool_input.get("host")
    category = tool_input.get("category") or "custom"
    if not isinstance(name, str) or not _NAME_RE.match(name or ""):
        return {
            "error": (
                f"Invalid target name {name!r}: names must start with a letter "
                "and contain only letters, digits, and underscores."
            )
        }
    if not isinstance(host, str) or not host.strip():
        return {"error": "host must be a non-empty IP address or hostname."}

    categories = gateway.get_categories_from_db().get("categories", [])
    cat = next((c for c in categories if c.get("name") == category), None)
    if cat is None:
        return {
            "error": f"Unknown category '{category}'.",
            "valid_categories": sorted(
                c.get("name") for c in categories if c.get("name")
            ),
        }

    probes = gateway.get_probes_from_db().get("probes", [])
    probe_name = tool_input.get("probe")
    if probe_name is not None:
        probe_row = next((p for p in probes if p.get("name") == probe_name), None)
        if probe_row is None:
            return {
                "error": f"Unknown probe '{probe_name}'.",
                "valid_probes": sorted(p.get("name") for p in probes if p.get("name")),
            }
    else:
        probe_row = next((p for p in probes if p.get("is_default")), None)
        if probe_row is None and probes:
            probe_row = probes[0]
        if probe_row is None:
            return {"error": "No probes are configured in the system."}

    result = gateway.create_target_in_db(
        {
            "name": name,
            "host": host.strip(),
            "title": tool_input.get("title") or name,
            "category_id": cat["id"],
            "probe_id": probe_row["id"],
        }
    )
    if result.get("refused") == "over_budget":
        return {"error": over_budget_message(result.get("numbers") or {})}
    # The assistant repeats the note to the person, so it must not claim a
    # reload config-manager did not confirm (an absent field is an older
    # config-manager, not a failure).
    if result.get("reloaded") is False:
        note = ("The target is saved, but SmokePing did not confirm the "
                "reload: it will not be measured until SmokePing is restarted.")
    else:
        note = ("SmokePing configuration was regenerated automatically; data "
                "for the new target appears within a few minutes.")
    return {
        "success": True,
        "target": _slim_target(result.get("target", {})),
        "note": note,
    }


def _remove_target(tool_input: dict) -> dict:
    target, err = _resolve_target(tool_input.get("name"))
    if err:
        return err
    result = gateway.delete_target_from_db(target["id"])
    return {
        "success": True,
        "message": result.get("message", "Target deleted."),
        "deleted": _slim_target(target),
    }


def _toggle_target(tool_input: dict) -> dict:
    target, err = _resolve_target(tool_input.get("name"))
    if err:
        return err
    result = gateway.toggle_target_in_db(target["id"])
    if result.get("refused") == "over_budget":
        return {"error": over_budget_message(result.get("numbers") or {})}
    return {
        "success": True,
        "message": result.get("message", "Target toggled."),
        "target": _slim_target(result.get("target", {})),
    }


def _system_status(_input: dict) -> dict:
    status = gateway.get_service_status()
    database = status.get("database", {}) or {}
    smokeping = status.get("smokeping", {}) or {}
    parts = [
        f"overall status: {status.get('status', 'unknown')}",
        f"database available: {database.get('available')}"
        + (
            f" ({database.get('target_count')} targets)"
            if database.get("target_count") is not None
            else ""
        ),
        f"smokeping container running: {smokeping.get('running')}",
    ]
    return {"status": status, "summary": "; ".join(parts)}


def _get_latency_stats(tool_input: dict) -> dict:
    hours, err = _validate_hours(tool_input.get("hours"))
    if err:
        return {"error": err}
    target = tool_input.get("target")

    try:
        target_filter = (
            f"|> filter(fn: (r) => r.target == {flux_str(target)}) " if target else ""
        )
        base = _base_flux(
            ["latency", "dns_latency", "http_latency", "tcp_latency"], hours
        )
    except ValueError:
        return {"error": "Invalid target name: quotes, backslashes and "
                         "control characters are not allowed."}

    group = '|> group(columns: ["target", "_measurement"]) '
    median_flux = (
        base + '|> filter(fn: (r) => r._field == "median") '
        + target_filter + group + "|> median()"
    )
    p95_flux = (
        base + '|> filter(fn: (r) => r._field == "median") '
        + target_filter + group + "|> quantile(q: 0.95)"
    )
    loss_flux = (
        base + '|> filter(fn: (r) => r._field == "loss") '
        + target_filter + _CLAMP_LOSS_RATIO + group + "|> mean()"
    )

    stats: dict = {}

    def _merge(rows: list, key: str, scale: float) -> None:
        for row in rows:
            value = row.get("_value")
            if value is None:
                continue
            k = (row.get("target"), row.get("_measurement"))
            entry = stats.setdefault(k, {"target": k[0], "measurement": k[1]})
            entry[key] = round(float(value) * scale, 3)

    _merge(query_influx(median_flux), "median_ms", 1000.0)
    _merge(query_influx(p95_flux), "p95_ms", 1000.0)
    _merge(query_influx(loss_flux), "avg_loss_pct", 100.0)

    results = sorted(
        stats.values(),
        key=lambda e: (e.get("target") or "", e.get("measurement") or ""),
    )
    out = {"window_hours": hours, "stats": results}
    if target and not results:
        out["note"] = (
            f"No data points found for target '{target}' in the last {hours}h. "
            "Check the exact name with list_targets."
        )
    return out


def _get_loss_events(tool_input: dict) -> dict:
    hours, err = _validate_hours(tool_input.get("hours"))
    if err:
        return {"error": err}
    raw = tool_input.get("min_loss_pct")
    threshold = None
    if raw is not None:
        try:
            threshold = float(raw)
        except (TypeError, ValueError):
            return {"error": f"Invalid min_loss_pct value {raw!r}."}
        if not 0 <= threshold <= 100:
            return {"error": "min_loss_pct must be between 0 and 100."}
    # The MCP server's answer (common.loss_events): widespread runs with the
    # reading of a total loss, per-target episodes and the counts. This tool
    # returned the 200 newest raw points before, and the chat read a week's
    # outage out of them on its own -- or never saw it.
    return loss_events.answer(query_influx, hours, threshold, _cadences())


def _cadences() -> dict:
    """Each target's step and pings; empty when the query fails -- the
    cadence refines the answer, it is never a reason to refuse one."""
    try:
        return cadence.by_target(query_influx(cadence.cadence_flux()))
    except Exception:  # influx client raises many exception types
        return {}


def _diagnose_loss(tool_input: dict) -> dict:
    hours, err = _validate_hours(tool_input.get("hours"))
    if err:
        return {"error": err}
    if hours > incident_answers.DIAGNOSE_MAX_HOURS:
        return {"error": "hours must be at most "
                f"{incident_answers.DIAGNOSE_MAX_HOURS} for a diagnosis."}
    return incident_answers.diagnose(query_influx, hours, _cadences())


def _get_incident_history(tool_input: dict) -> dict:
    raw = tool_input.get("days")
    if raw is None:
        raw = 30
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return {"error": f"Invalid days value {raw!r}: must be an integer."}
    if not 1 <= days <= incident_answers.HISTORY_MAX_DAYS:
        return {"error": "days must be between 1 and "
                f"{incident_answers.HISTORY_MAX_DAYS} (got {days})."}
    return incident_answers.history(query_influx, influx_bucket(), days,
                                    bool(tool_input.get("include_probe_miss")))


def _get_notification_history(tool_input: dict) -> dict:
    days, kind, problem = notification_ledger.validate(
        tool_input.get("days"), tool_input.get("kind"))
    if problem:
        return {"error": problem}
    return notification_ledger.answer(days, kind)


def _get_microcut_stats(tool_input: dict) -> dict:
    """Same definition as the MCP server's tool: cuts (runs of windows above
    ``MICROCUT_LOSS_PCT``, folded by common.microcuts), the per-target floor
    as p50/p90, and a note stating the floor when there were no cuts. Never
    "windows with any loss" -- on a rate-limited gateway that is 98% of them.
    """
    hours, err = _validate_hours(tool_input.get("hours"))
    if err:
        return {"error": err}

    threshold = microcuts.loss_pct()
    base = _base_flux(["cpe_latency"], hours)
    group = '|> group(columns: ["target", "protocol"]) '
    loss = '|> filter(fn: (r) => r._field == "loss") '
    windows_flux = base + loss + group + "|> count()"
    p50_flux = base + loss + group + "|> quantile(q: 0.5)"
    p90_flux = base + loss + group + "|> quantile(q: 0.9)"
    max_loss_flux = base + loss + group + "|> max()"
    median_jitter_flux = (
        base + '|> filter(fn: (r) => r._field == "jitter") ' + group + "|> median()"
    )
    cut_windows_flux = microcuts.cut_windows_flux(f"-{hours}h", threshold)

    stats: dict = {}

    def _merge(rows: list, key: str, cast) -> None:
        for row in rows:
            value = row.get("_value")
            if value is None:
                continue
            k = (row.get("target"), row.get("protocol"))
            entry = stats.setdefault(k, {"target": k[0], "protocol": k[1]})
            entry[key] = cast(value)

    def _pct(v: Any) -> float:
        return round(float(v), 2)

    _merge(query_influx(windows_flux), "windows", int)
    _merge(query_influx(p50_flux), "p50_loss_pct", _pct)
    _merge(query_influx(p90_flux), "p90_loss_pct", _pct)
    _merge(query_influx(max_loss_flux), "max_loss_pct", _pct)
    _merge(
        query_influx(median_jitter_flux),
        "median_jitter_ms",
        lambda v: round(float(v), 3),
    )
    cut_rows = query_influx(cut_windows_flux)
    # This host's deaf radio makes cuts the link did not (common.microcuts).
    # Optional: without the evidence every cut stays the link's.
    try:
        deaf_rows = query_influx(microcuts.uplink_flux(f"-{hours}h"))
    except Exception:  # influx client raises many exception types
        logger.warning("deaf-radio evidence query failed; every microcut counted as the link's", exc_info=True)
        deaf_rows = []
    attributed = microcuts.attribute(microcuts.fold_cuts(cut_rows), deaf_rows)
    truncated = len(cut_rows) >= microcuts.MAX_ROWS
    cut_rows = microcuts.link_windows(cut_rows, attributed)
    deaf = microcuts.deaf_spans(attributed)
    cuts = microcuts.link_cuts(attributed)
    for entry in stats.values():
        entry.setdefault("windows", 0)
        own = [
            c
            for c in cuts
            if c["target"] == entry["target"] and c["protocol"] == entry["protocol"]
        ]
        entry["cut_windows"] = sum(c["windows"] for c in own)
        entry["confirmed_cuts"] = sum(1 for c in own if c["confirmed"])
        entry["possible_cuts"] = sum(1 for c in own if not c["confirmed"])
    for cut in cuts:
        cut.pop("start_epoch", None)
    cuts.reverse()  # newest first, like the events

    worst_rows = sorted(
        cut_rows, key=lambda r: float(r.get("_value") or 0.0), reverse=True
    )[:5]
    result = {
        "window_hours": hours,
        "cut_loss_pct": threshold,
        "cuts": cuts,
        "truncated": truncated,
        "stats": sorted(
            stats.values(),
            key=lambda e: (e.get("target") or "", e.get("protocol") or ""),
        ),
        "worst_windows": [
            {
                "time": _iso(row.get("_time")),
                "target": row.get("target"),
                "protocol": row.get("protocol"),
                "loss_pct": round(float(row.get("_value", 0.0)), 2),
            }
            for row in worst_rows
        ],
    }
    if deaf:
        result["deaf"] = deaf
        result["deaf_note"] = microcuts.describe_deaf(deaf)
    if not cuts and stats:
        floor = ", ".join(
            f"{e['target']}/{e['protocol']} p50 {e.get('p50_loss_pct', 0):g}% / "
            f"p90 {e.get('p90_loss_pct', 0):g}%"
            for e in result["stats"]
        )
        lead = (
            f"No microcuts in the last {hours}h: every window above "
            f"{threshold:g}% loss fell while {result['deaf_note']}."
            if deaf else
            f"No window exceeded {threshold:g}% loss in the last {hours}h: no "
            "microcuts."
        )
        result["note"] = (
            f"{lead} The gateway's ICMP floor sat at {floor}; that is "
            "rate limiting, not a fault."
        )
    return result


#: The tools that answer from InfluxDB. On a probe that keeps no database
#: there is none here, so each says where this host's history is instead of
#: querying (app/services/store.py). A new tool that reads the time series
#: belongs in this set.
TSDB_TOOLS = {
    "get_latency_stats",
    "get_loss_events",
    "diagnose_loss",
    "get_incident_history",
    "get_microcut_stats",
}


_DISPATCH = {
    "list_targets": _list_targets,
    "add_target": _add_target,
    "remove_target": _remove_target,
    "toggle_target": _toggle_target,
    "system_status": _system_status,
    "get_latency_stats": _get_latency_stats,
    "get_loss_events": _get_loss_events,
    "get_microcut_stats": _get_microcut_stats,
    "diagnose_loss": _diagnose_loss,
    "get_incident_history": _get_incident_history,
    "get_notification_history": _get_notification_history,
}


def execute_tool(name: str, tool_input: dict | None) -> dict:
    """Run a tool and return its JSON-serializable result.

    Never raises: backend failures come back as {"error": ...} so the model
    can relay them to the user.
    """
    handler = _DISPATCH.get(name)
    if handler is None:
        return {"error": f"Unknown tool '{name}'."}
    # A probe that keeps no database: not an error, an answer that says
    # where the measurements are. No query is made from such a host.
    if name in TSDB_TOOLS and store.no_store():
        return store.tool_answer()
    try:
        return handler(tool_input or {})
    except Exception as exc:  # backend/network errors become tool errors
        # The result is shown to the model AND echoed to the browser in the
        # chat transcript, so the exception text (which can carry a URL or a
        # token) stays in the log.
        logger.error("AI tool %s failed", name, exc_info=True)
        # InfluxDB's query limits refusing: say so, and what to do -- a
        # static text chosen by the kind of refusal (common/tsdb.py).
        refusal = tsdb.query_limit_message(exc)
        if refusal:
            return {"error": refusal, "reason": "query_limit"}
        return {"error": f"Tool '{name}' failed; see web-admin log."}
