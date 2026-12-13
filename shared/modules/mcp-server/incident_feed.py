"""A minimal, stateless view of episode decisions for polling clients."""

from __future__ import annotations

import math
import os
import re
import time
from datetime import datetime, timezone

from common import notification_ledger as ledger

PAGE_SIZE = 50
KINDS = ("alert", "update", "recovery", "monitor")
OUTCOMES = ("sent", "handed", "held", "queued", "failed")


def _instant(value) -> str:
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("Invalid decision time")
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def _event(row: dict) -> dict | None:
    """Construct from allowed fields only, including on older installations."""
    kind, outcome = row.get("kind"), row.get("outcome")
    if row.get("rule") != "episode" or kind not in KINDS or outcome not in OUTCOMES:
        return None
    key, severity = row.get("key"), row.get("severity")
    if not (
        re.fullmatch(r"episode:[0-9]{1,18}", key or "")
        and re.fullmatch(r"[a-f0-9]{16}", row["id"])
        and severity in ("info", "warning", "critical")
    ):
        raise ValueError("Invalid episode decision")
    event = {
        "event_id": row["id"],
        "episode_id": key,
        "kind": kind,
        "severity": severity,
        "decided_at": _instant(row["decided_at"]),
        "silent": outcome == "held"
        or kind in ("monitor", "recovery")
        or (kind == "update" and severity != "critical"),
    }
    # These aggregate measurements are optional on old ledger entries.
    for name in ("affected", "reporting"):
        value = row.get(name)
        if type(value) is int and 0 <= value <= 1_000_000:
            event[name] = value
    loss = row.get("loss_pct")
    if type(loss) in (float, int) and 0 <= loss <= 100:
        event["loss_pct"] = loss
    return event


def page(cursor: str | None) -> dict:
    """Start at the tail by default. A cursor is exclusive and per reader."""
    state_file = os.environ.get("ALERT_STATE_FILE") or ledger.DEFAULT_STATE_FILE
    now = time.time()
    age = now - os.stat(state_file).st_mtime
    interval = int(os.environ.get("ALERT_INTERVAL") or 60)
    entries, skipped = ledger.read_in_append_order()
    # Compaction runs on writes. A quiet ledger can still hold older entries.
    entries = ledger.select(entries, ledger.RETAIN_DAYS, now=now)
    events = [event for row in entries if (event := _event(row)) is not None]
    if cursor is None:
        offset = len(events)
    elif cursor == "start":
        offset = 0
    else:
        for index, event in enumerate(events):
            if event["event_id"] == cursor:
                offset = index + 1
                break
        else:
            return {
                "error": "Unknown or expired cursor. Check for a gap before replay.",
                "reason": "cursor_not_found",
            }
    batch = events[offset : offset + PAGE_SIZE]
    end = offset + len(batch)
    return {
        "detector": "fresh" if -60 <= age <= max(300, 3 * interval) else "stale",
        "unreadable_lines": skipped,
        "events": batch,
        "next_cursor": events[end - 1]["event_id"] if end else "start",
        "has_more": end < len(events),
    }
