"""Verifying the lead's copy of a probe, and repairing its holes
(docs/fleet-reference.md, "Verifying the lead's copy").

InfluxDB's replication can leave a hole in the lead's copy while the probe
still holds the points: a full queue drops the newest writes, a batch the
lead answers 400 is dropped (``dropNonRetryableData``), and nothing written
while the replication did not exist is ever sent. This finds those holes
and fills them.

* **Counted, not shipped twice.** Each hour of the probe's bucket is
  counted per measurement (:func:`count_flux`, one query per hour: a bare
  ``count()`` the storage engine answers per series, so a query's cost and
  memory stay those of one hour); the counts go to the lead in the heartbeat
  (``ReconcileReport.digests``); the lead counts the same hours in the
  node's bucket (fleet/audit.py) and answers per hour, ``complete`` (it
  holds at least as much of every measurement) or ``missing``.
* **Settled hours only.** An hour is counted once its end is
  :data:`SETTLE_SECONDS` before a moment the replication queue was seen
  drained (:data:`DRAINED_BYTES` or less): whatever was written for it has
  gone through the queue by then (delivered, or dropped). Replication lag
  and late exporter writes are never called a hole. The last
  :data:`RECHECK_HOURS` are counted again every :data:`RECHECK_SECONDS`
  (hour by hour, paced), so
  points written into an hour already verified reopen it.
* **The watermark.** ``verified_through``: every hour from ``since`` to it
  is confirmed complete by the lead. Only hours past it are counted again,
  so the cost is per new hour, never per month of history.
* **Paced.** Count queries take at most :data:`DUTY` of the wall time
  (:class:`Pace`: after a query that took d seconds, the next starts no
  sooner than d / DUTY after it began), on the probe and on the lead alike:
  the first pass over a month, the recount and the repairs' counts all
  draw on that one budget. A Pi under load takes longer, never harder.
* **Repair** is the seed's path (fleet/seed.py ``Seeder._window``), on the
  seed's thread after the seed itself, one hour at a time, paced, and only
  while the replication queue is drained: it never competes with live
  replication. A repaired hour is counted again and judged again; after
  :data:`MAX_REPAIRS` tries it is ``unrepairable`` (shown; tried again once
  a day).
* **The probe is the authority on what is missing, never on what the lead
  may keep.** "Complete" means the lead holds at least what the probe holds:
  a probe that lost its disk sees its hours complete, and the lead keeps its
  history. Nothing here deletes or expires anything, anywhere.

The ledger (``reconcile.json`` in the agent's volume, no secret) makes all
of it resumable.

**Test-only timings.** :func:`load_timings` reads ``FLEET_TEST_RECONCILE_*``
from the environment so a staging acceptance resolves in minutes instead of
hours (docs/fleet-reference.md never lists them: they are not settings, and
a node running with any of them logs a warning at start).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass, fields, replace
from typing import Callable, Mapping

from . import protocol, statefile
from .layout import NodePaths

log = logging.getLogger("fleet")

WINDOW_SECONDS = 3600
#: An hour is settled this long after its end, if the queue drained since.
#: The exporters write a cycle's points up to about 15 minutes late.
SETTLE_SECONDS = 1800
#: The replication queue counts as drained at or below this (InfluxDB keeps
#: a few bytes of an empty queue).
DRAINED_BYTES = 64 << 10
#: Counting and repairs wait for a queue seen drained this recently (a
#: point written late with an old timestamp is in flight while it waits).
REPAIR_DRAINED_SECONDS = 600
#: Hours counted and not yet answered, at most (counting waits beyond).
MAX_OUTSTANDING = 96
#: Hours in one heartbeat, at most (protocol: ReconcileReport.digests).
MAX_DIGESTS = 48
#: An hour sent without a verdict is sent again after this long.
RESEND_SECONDS = 900
#: The last this-many hours are counted again every RECHECK_SECONDS (one
#: query per hour, paced like the rest).
RECHECK_HOURS = 24
RECHECK_SECONDS = 12 * 3600
#: Tries per hour before it is ``unrepairable``, and how often one is
#: tried again after that.
MAX_REPAIRS = 3
UNREPAIRABLE_RETRY_SECONDS = 86400
#: Waits of the reconciler's step.
IDLE_SECONDS = 300.0
RETRY_SECONDS = 60.0
BETWEEN_QUERIES_SECONDS = 5.0
#: The share of wall time count queries may take (:class:`Pace`).
DUTY = 0.05
#: No count query while the host has less memory available than this
#: (MemAvailable in /proc/meminfo): verifying must never be what tips a Pi
#: that is short of memory over.
MIN_AVAILABLE_BYTES = 256 << 20
#: A one-hour count slower than this means the host is struggling: counting
#: stops for SUSPEND_SECONDS (logged, shown). On a loaded staging Pi 4 one
#: hour (397 series, 25 k values) took 0.6 s, pushed down, 113 KB of Flux
#: memory: 5 s is about 8 times that. The client gives up on a
#: query that answers nothing within 30 s anyway (fleet/nodeinflux.py).
SLOW_STOP_SECONDS = 5.0
SUSPEND_SECONDS = 6 * 3600
#: Measurements per hour sent by name; the rest are summed as ``_other``.
MAX_NAMED = 63
#: A count answer larger than this is a failure, never a shorter answer.
COUNT_MAX_BYTES = 4 << 20

_NAME = re.compile(protocol.MEASUREMENT_PATTERN, re.ASCII)


# ---------------------------------------------------------------------------
# Timings, and their test-only overrides
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Timings:
    settle: float = SETTLE_SECONDS
    recheck_hours: int = RECHECK_HOURS
    recheck_seconds: float = RECHECK_SECONDS
    duty: float = DUTY
    pause: float = BETWEEN_QUERIES_SECONDS
    max_repairs: int = MAX_REPAIRS
    unrepairable_retry: float = UNREPAIRABLE_RETRY_SECONDS
    resend: float = RESEND_SECONDS
    min_available: int = MIN_AVAILABLE_BYTES
    slow_stop: float = SLOW_STOP_SECONDS
    suspend: float = SUSPEND_SECONDS


DEFAULT_TIMINGS = Timings()
#: TEST ONLY, never a setting: ``FLEET_TEST_RECONCILE_<FIELD>`` (upper
#: case) overrides that field, so a staging acceptance runs in minutes.
TEST_ENV_PREFIX = "FLEET_TEST_RECONCILE_"
_TIMING_MIN = {"settle": 0, "recheck_hours": 1, "recheck_seconds": 1, "duty": 0.001,
               "pause": 0, "max_repairs": 1, "unrepairable_retry": 1, "resend": 1,
               "min_available": 0, "slow_stop": 1, "suspend": 1}


def load_timings(env: Mapping[str, str] | None = None) -> Timings:
    """The defaults, with any test-only override from the environment (a
    value that does not parse, or is out of range, is ignored, logged)."""
    env = os.environ if env is None else env
    changes: dict[str, float | int] = {}
    for f in fields(Timings):
        name = TEST_ENV_PREFIX + f.name.upper()
        raw = env.get(name)
        if raw is None or not raw.strip():
            continue
        try:
            value = (int if f.type in (int, "int") else float)(raw.strip())
        except ValueError:
            value = None
        if (value is None or not math.isfinite(value) or value < _TIMING_MIN[f.name]
                or (f.name == "duty" and value > 1)):
            log.warning("%s is not a valid value; ignored", name)
            continue
        changes[f.name] = value
    if not changes:
        return DEFAULT_TIMINGS
    log.warning("TEST-ONLY timing overrides for verifying the lead's copy are in effect "
                "(%s): never on a fleet that measures for real",
                ", ".join(f"{k}={v}" for k, v in sorted(changes.items())))
    return replace(DEFAULT_TIMINGS, **changes)


def available_memory() -> int | None:
    """The host's MemAvailable in bytes (a container sees the host's
    /proc/meminfo), or None when it cannot be read (no check then)."""
    return read_meminfo("/proc/meminfo")


def read_meminfo(path: str) -> int | None:
    """MemAvailable from a meminfo file, in bytes, or None."""
    try:
        with open(path, encoding="ascii") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


class Guard:
    """What keeps verifying from ever weighing on a Pi, on the probe and on
    the lead: the :class:`Pace`, no query while memory is short, and a stop
    for ``suspend`` seconds after one hour took ``slow_stop`` or more."""

    def __init__(self, t: "Timings", timer: Callable[[], float] = time.monotonic,
                 memory: Callable[[], int | None] | None = None):
        self.t = t
        self.timer = timer
        # Looked up at each call, so the tests' conftest can stand in for it.
        self.memory = memory if memory is not None else (lambda: available_memory())
        self.pace = Pace(t.duty, timer)
        self.suspended_until = -1e18
        self.why: str | None = None

    def wait(self) -> float:
        """Seconds before the next query may start (suspension, pace)."""
        return max(self.suspended_until - self.timer(), self.pace.wait(), 0.0)

    def short(self) -> str | None:
        """Why not to query now for lack of memory, or None."""
        avail = self.memory()
        if avail is not None and avail < self.t.min_available:
            return (f"waiting: the host has {avail >> 20} MiB of memory available, under "
                    f"{self.t.min_available >> 20} MiB")
        return None

    def measure(self, fn: Callable[[], object]):
        try:
            return self.pace.measure(fn)
        finally:
            took = self.pace.last or 0.0
            if took >= self.t.slow_stop:
                self.suspended_until = self.timer() + self.t.suspend
                self.why = (f"suspended for {self.t.suspend / 3600:g} h: counting one hour "
                            f"took {took:.0f} s")
                log.warning("verifying the lead's copy: counting one hour took %.0f s, the "
                            "host is struggling; counting stops for %g h", took,
                            self.t.suspend / 3600)

    def suspended(self) -> bool:
        if self.timer() < self.suspended_until:
            return True
        self.why = None
        return False


class Pace:
    """At most ``duty`` of the wall time in count queries: after a query
    that began at t and took d seconds, the next waits until t + d / duty.
    ``timer`` is monotonic (a test passes a fixed one: no wait)."""

    def __init__(self, duty: float, timer: Callable[[], float] = time.monotonic):
        self.duty = duty
        self.timer = timer
        self.not_before = 0.0
        self.last: float | None = None

    def wait(self) -> float:
        return max(0.0, self.not_before - self.timer())

    def measure(self, fn: Callable[[], object]):
        began = self.timer()
        try:
            return fn()
        finally:
            took = max(0.0, self.timer() - began)
            self.last = took
            self.not_before = began + took / self.duty


# ---------------------------------------------------------------------------
# Counting (the same on the probe and on the lead)
# ---------------------------------------------------------------------------


def count_flux(bucket: str, start: int, stop: int) -> str:
    """Field values per measurement in [start, stop) (always one hour).

    A bare ``range |> count()``: the storage engine counts each series
    (the bare-aggregate pushdown), so Flux holds one row per series, never
    the points; only those rows are grouped and summed. One hour per query
    keeps a query's memory and time bounded on a Pi (a 6-hour
    ``aggregateWindow`` took 22 s on one; docs/fleet-reference.md).
    ``count`` answers an integer whatever the field's type, so the series'
    tables merge after ``group``."""
    return (f"from(bucket: {json.dumps(bucket)})"
            f" |> range(start: {_iso(start)}, stop: {_iso(stop)})"
            " |> count()"
            ' |> group(columns: ["_measurement"])'
            " |> sum()"
            " |> group()"
            ' |> keep(columns: ["_measurement", "_value"])')


def parse_counts(rows: list[dict[str, str]], start: int,
                 folded: bool = True) -> dict[int, dict[str, int]]:
    """Rows of :func:`count_flux` for the hour ``start`` -> {start:
    {measurement: count}} ({} when it holds nothing), names folded
    (:func:`fold`) unless ``folded`` is False (the lead's side: it compares
    against whatever names the probe kept). Rows that do not parse are
    skipped."""
    out: dict[str, int] = {}
    for row in rows:
        try:
            n = int(row["_value"])
        except (KeyError, ValueError):
            continue
        name = row.get("_measurement") or ""
        if n > 0:
            out[name] = out.get(name, 0) + n
    if not out:
        return {}
    return {start: fold(out) if folded else out}


def fold(counts: dict[str, int]) -> dict[str, int]:
    """At most MAX_NAMED names the protocol carries, the largest; the rest
    (and any name it cannot carry) summed under ``_other``."""
    named = sorted(((m, n) for m, n in counts.items() if _NAME.fullmatch(m) and n > 0),
                   key=lambda mn: (-mn[1], mn[0]))
    out = dict(named[:MAX_NAMED])
    other = sum(n for m, n in counts.items() if n > 0 and m not in out)
    if other:
        out[protocol.OTHER_MEASUREMENTS] = other
    return out


def complete(probe: dict[str, int], lead: dict[str, int]) -> bool:
    """Whether the lead's counts cover the probe's: every named measurement
    at least as many, and ``_other`` covered by the lead's measurements the
    probe did not name."""
    other = probe.get(protocol.OTHER_MEASUREMENTS, 0)
    named = set(probe) - {protocol.OTHER_MEASUREMENTS}
    if any(lead.get(m, 0) < probe[m] for m in named):
        return False
    return sum(n for m, n in lead.items() if m not in named) >= other


def _iso(ts: int | float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts)))


def hour_floor(ts: float) -> int:
    return int(ts) // WINDOW_SECONDS * WINDOW_SECONDS


def hour_ceil(ts: float) -> int:
    return -(-int(ts) // WINDOW_SECONDS) * WINDOW_SECONDS


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------

#: A window's states: counted (sent or to send; awaiting a verdict),
#: verified, missing (to repair), unrepairable.
STATES = ("counted", "verified", "missing", "unrepairable")


class Ledger:
    """What is verified, what waits, what to repair. Pure: no I/O, no
    clock of its own; every method takes ``now``. ``windows`` holds only
    the hours not verified (counted, missing, unrepairable): an hour below
    ``cursor`` and absent from it is verified, and ``verified_through`` is
    the oldest of them (or ``cursor``). ``recent`` holds the counts of the
    verified hours of the last RECHECK_HOURS ({} for an empty hour), so a
    recheck can tell one that changed."""

    def __init__(self, store_id: str, since: int, rate: int,
                 t: Timings = DEFAULT_TIMINGS):
        self.t = t
        self.store_id = store_id
        self.since = since
        self.rate = rate
        self.cursor = since
        self.verified_through = since
        self.windows: dict[int, dict] = {}
        self.recent: dict[int, dict[str, int]] = {}
        self.rechecked_at = 0.0
        self.repaired = 0
        self.lead_more = 0
        self.repair_bytes = 0
        #: The recount under way: the next hour, and where it ends.
        self.recheck_pos: int | None = None
        self.recheck_hi = 0
        #: Count queries run, and the seconds they took (the Pi's cost).
        self.queries = 0
        self.query_seconds = 0.0

    # -- persistence --------------------------------------------------------

    def as_dict(self) -> dict:
        return {"store_id": self.store_id, "since": self.since, "rate": self.rate,
                "cursor": self.cursor, "verified_through": self.verified_through,
                "windows": {str(k): v for k, v in self.windows.items()},
                "recent": {str(k): v for k, v in self.recent.items()},
                "rechecked_at": self.rechecked_at, "repaired": self.repaired,
                "lead_more": self.lead_more, "repair_bytes": self.repair_bytes,
                "recheck_pos": self.recheck_pos, "recheck_hi": self.recheck_hi,
                "queries": self.queries, "query_seconds": round(self.query_seconds, 3)}

    @classmethod
    def from_dict(cls, d: dict, t: Timings = DEFAULT_TIMINGS) -> "Ledger | None":
        try:
            led = cls(str(d["store_id"]), int(d["since"]), int(d["rate"]), t)
            led.cursor = int(d["cursor"])
            led.verified_through = int(d["verified_through"])
            for k, v in dict(d.get("windows") or {}).items():
                w = dict(v)
                if w.get("s") == "verified":
                    continue  # an older file's verified hour: now implied
                if w.get("s") not in STATES or not isinstance(w.get("c"), dict):
                    return None
                w["c"] = {str(m): int(n) for m, n in w["c"].items()}
                led.windows[int(k)] = w
            led.recent = {int(k): {str(m): int(n) for m, n in dict(v).items()}
                          for k, v in dict(d.get("recent") or {}).items()}
            led.rechecked_at = float(d.get("rechecked_at") or 0)
            led.repaired = int(d.get("repaired") or 0)
            led.lead_more = int(d.get("lead_more") or 0)
            led.repair_bytes = int(d.get("repair_bytes") or 0)
            pos = d.get("recheck_pos")
            led.recheck_pos = None if pos is None else int(pos)
            led.recheck_hi = int(d.get("recheck_hi") or 0)
            led.queries = int(d.get("queries") or 0)
            led.query_seconds = float(d.get("query_seconds") or 0)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        if not (protocol.valid_uuid(led.store_id)
                and led.since <= led.verified_through <= led.cursor
                and all(led.since <= h < led.cursor for h in led.windows)):
            return None
        led.verified_through = min(led.windows, default=led.cursor)
        return led

    # -- the work -----------------------------------------------------------

    def outstanding(self) -> int:
        return sum(1 for w in self.windows.values() if w["s"] == "counted")

    def counted(self, start: int, stop: int, counts: dict[int, dict[str, int]],
                now: float) -> None:
        """Hours [start, stop) newly counted (the cursor's next span)."""
        for h in range(start, stop, WINDOW_SECONDS):
            c = counts.get(h) or {}
            if c:
                self.windows[h] = {"s": "counted", "c": c, "sent": None, "tries": 0}
            else:
                # Nothing here: the lead cannot lack any of it. Remembered
                # as empty, so a late point here is seen by the recheck.
                self.recent[h] = {}
        self.cursor = max(self.cursor, stop)
        self._advance(now)

    def recounted(self, start: int, stop: int, counts: dict[int, dict[str, int]],
                  now: float) -> list[int]:
        """Hours [start, stop) counted again (a recheck, or after a repair).
        A verified hour whose count changed is reopened (and the watermark
        moves back to it); a waiting one takes the new count. The hours
        reopened."""
        reopened = []
        for h in range(start, min(stop, self.cursor), WINDOW_SECONDS):
            c = counts.get(h) or {}
            w = self.windows.get(h)
            if w is None:  # verified
                before = self.recent.get(h)
                if before is None or c == before or not c:
                    continue  # unknown, the same, or nothing left here
                self.windows[h] = {"s": "counted", "c": c, "sent": None, "tries": 0}
                self.recent.pop(h, None)
                reopened.append(h)
            elif w["s"] in ("counted", "missing"):
                if not c:
                    del self.windows[h]
                    self.recent[h] = {}
                elif c != w.get("c"):
                    w.update(c=c, sent=None)
                    if w["s"] == "missing":
                        w["s"] = "counted"
        self._advance(now)
        return reopened

    def digests(self, now: float, limit: int = MAX_DIGESTS) -> list[tuple[int, dict]]:
        """Counted hours to send (never sent, or not answered within
        RESEND_SECONDS), oldest first; marked sent."""
        out = []
        for h in sorted(self.windows):
            w = self.windows[h]
            if w["s"] != "counted":
                continue
            if w.get("sent") is not None and now - w["sent"] < self.t.resend:
                continue
            w["sent"] = now
            out.append((h, dict(w["c"])))
            if len(out) >= limit:
                break
        return out

    def unsend(self, hours: list[int]) -> None:
        """A heartbeat that carried these hours failed: send them again."""
        for h in hours:
            w = self.windows.get(h)
            if w is not None and w["s"] == "counted":
                w["sent"] = None

    def verdict(self, start: int, status: str, probe_total: int,
                lead_total: int | None, now: float) -> str | None:
        """Apply the lead's verdict; what it changed the hour to, or None
        (an hour not waiting, a verdict on an older count, an unknown
        status: the hour is sent again later)."""
        w = self.windows.get(start)
        if w is None or w["s"] != "counted" or sum(w["c"].values()) != probe_total:
            return None
        if status == "complete":
            if w.get("tries"):
                self.repaired += 1
            if lead_total is not None and lead_total > probe_total:
                self.lead_more += 1
            self.recent[start] = w["c"]
            del self.windows[start]
            self._advance(now)
            return "verified"
        if status == "missing":
            w["found"] = w.get("found") or now
            if w.get("tries", 0) >= self.t.max_repairs:
                w["s"], w["retry"] = "unrepairable", now + self.t.unrepairable_retry
                return "unrepairable"
            w["s"] = "missing"
            return "missing"
        return None

    def next_repair(self, now: float) -> int | None:
        """The oldest hour to send again now, if any."""
        for h in sorted(self.windows):
            w = self.windows[h]
            if w["s"] == "missing" and w.get("tries", 0) >= self.t.max_repairs:
                # Sent max_repairs times without a verdict that it arrived
                # (its recount kept failing): rest a day, like a refusal.
                w["s"], w["retry"] = "unrepairable", now + self.t.unrepairable_retry
                continue
            if w["s"] == "missing":
                return h
            if w["s"] == "unrepairable" and now >= w.get("retry", 0):
                w["s"], w["tries"] = "missing", self.t.max_repairs - 1
                return h
        return None

    def repair_tried(self, start: int, sent_bytes: int) -> None:
        w = self.windows.get(start)
        if w is not None:
            w["tries"] = w.get("tries", 0) + 1
        self.repair_bytes += sent_bytes

    def repair_failed(self, start: int, now: float) -> None:
        """The store refused the hour for good (the seed's ``failed``)."""
        w = self.windows.get(start)
        if w is None:
            return
        w["tries"] = w.get("tries", 0) + 1
        if w["tries"] >= self.t.max_repairs:
            w["s"], w["retry"] = "unrepairable", now + self.t.unrepairable_retry

    def prune(self, now: float) -> None:
        horizon = hour_floor(now) - (self.t.recheck_hours + 1) * WINDOW_SECONDS
        for h in [h for h in self.recent if h < horizon]:
            del self.recent[h]

    def recheck_next(self, now: float, settled: int) -> int | None:
        """The next hour of the recount, starting one when it is due and
        something is settled to recount (one hour per query, paced)."""
        if self.recheck_pos is None:
            if now - self.rechecked_at < self.t.recheck_seconds:
                return None
            lo = max(self.since, hour_floor(now) - self.t.recheck_hours * WINDOW_SECONDS)
            hi = min(self.cursor, settled)
            if lo >= hi:
                return None  # nothing settled yet: the recount keeps its turn
            self.recheck_pos, self.recheck_hi = lo, hi
        if self.recheck_pos >= min(self.recheck_hi, self.cursor):
            self.recheck_pos, self.rechecked_at = None, now
            return None
        return self.recheck_pos

    def rechecked(self, hour: int, now: float) -> None:
        self.recheck_pos = hour + WINDOW_SECONDS
        if self.recheck_pos >= min(self.recheck_hi, self.cursor):
            self.recheck_pos, self.rechecked_at = None, now

    def _advance(self, now: float) -> None:
        self.verified_through = min(self.windows, default=self.cursor)
        self.prune(now)

    # -- what it says ---------------------------------------------------------

    def holes(self) -> list[tuple[int, dict]]:
        """Hours the lead was found to lack and that it has not yet
        confirmed: missing, unrepairable, and those sent again and waiting
        for the verdict on their new count (so the count does not drop to
        0 between a repair and its verdict)."""
        return sorted((h, w) for h, w in self.windows.items()
                      if w["s"] in ("missing", "unrepairable") or w.get("found"))

    def facts(self) -> dict:
        holes = self.holes()
        found = [w.get("found") for _h, w in holes if w.get("found")]
        return {"store_id": self.store_id, "since": _iso(self.since),
                "verified_through": _iso(self.verified_through),
                "counted_through": _iso(self.cursor),
                "waiting": self.outstanding(),
                "missing": sum(1 for _h, w in holes if w["s"] != "unrepairable"),
                "unrepairable": sum(1 for _h, w in holes if w["s"] == "unrepairable"),
                "oldest_hole": _iso(holes[0][0]) if holes else None,
                "hole_found_at": _iso(min(found)) if found else None,
                "repaired": self.repaired, "lead_more": self.lead_more,
                "repair_bytes": self.repair_bytes, "queries": self.queries,
                "query_seconds": round(self.query_seconds, 1)}


# ---------------------------------------------------------------------------
# The reconciler: the ledger, its file, and the work
# ---------------------------------------------------------------------------


class Later(Exception):
    """Try again later (the store or InfluxDB is away)."""


class Refused(Exception):
    """The store refused this hour for good."""


class Reconciler:
    """Its :meth:`step` runs on the seed's thread (after the seed);
    :meth:`configure`, :meth:`report`, :meth:`sent`, :meth:`note_queue` and
    :meth:`facts` on the agent's loop. They share one lock and never wait
    on InfluxDB or the lead.

    ``count(start, stop)`` counts the probe's hour [start, stop) (always
    one hour; {start: counts}, or {} when empty), paced by :class:`Pace`;
    ``send(start, stop, rate)`` sends the probe's points of that hour to
    the store and answers the bytes sent (raising :class:`Later` or
    :class:`Refused`). Both run only on the seed's thread."""

    def __init__(self, paths: NodePaths, count: Callable[[int, int], dict[int, dict[str, int]]],
                 send: Callable[[int, int, int], int], max_rate: int,
                 clock: Callable[[], float] = time.time,
                 wake: Callable[[], None] = lambda: None,
                 timings: Timings = DEFAULT_TIMINGS,
                 timer: Callable[[], float] = time.monotonic,
                 memory: Callable[[], int | None] | None = None):
        self.t = timings
        self.guard = Guard(timings, timer, memory)
        self.pace = self.guard.pace
        self.paths = paths
        self.count = count
        self.send = send
        self.max_rate = max_rate
        self.clock = clock
        self.wake = wake
        self._lock = threading.Lock()
        self.drained_at: float | None = None
        self.error: str | None = None
        self.ledger: Ledger | None = self._load()

    # -- the file -----------------------------------------------------------

    def _load(self) -> Ledger | None:
        data = statefile.read_object(self.paths.reconcile)
        if data == statefile.ABSENT:
            return None
        led = Ledger.from_dict(data, self.t) if isinstance(data, dict) else None
        if led is None:
            log.warning("the record of the copy's verification does not read; it starts "
                        "over when the lead next asks (every hour is counted again)")
        return led

    def _save(self) -> None:
        if self.ledger is None:
            return
        try:
            statefile.write_object(self.paths.reconcile, self.ledger.as_dict())
        except OSError as err:
            log.warning("cannot record the copy's verification (%s); it would count some "
                        "hours again", type(err).__name__)

    # -- the agent's loop -----------------------------------------------------

    def configure(self, d: protocol.Reconcile, applied_store_id: str | None) -> bool:
        """A ``reconcile`` directive: the scope (a new store or ``since``
        starts a new ledger) and the verdicts. False when it is not about
        the store this node replicates to (nothing applied)."""
        if d.store_id != applied_store_id:
            return False
        since = hour_ceil(protocol.parse_time(d.since).timestamp())
        rate = max(1024, min(d.max_bytes_per_second, self.max_rate))
        now = self.clock()
        changed: list[tuple[str, str]] = []
        with self._lock:
            led = self.ledger
            if led is None or (led.store_id, led.since) != (d.store_id, since):
                if led is not None:
                    log.info("verifying the copy on store %s from %s (a new scope: the hours "
                             "verified before are counted again)", d.store_id, _iso(since))
                else:
                    log.info("verifying the copy on store %s from %s", d.store_id,
                             _iso(since))
                led = self.ledger = Ledger(d.store_id, since, rate, self.t)
            led.rate = rate
            for v in d.verdicts:
                start = int(protocol.parse_time(v.start).timestamp())
                outcome = led.verdict(start, v.status, v.probe_total, v.lead_total, now)
                if outcome in ("missing", "unrepairable"):
                    changed.append((v.start, outcome))
            self._save()
        for hour, outcome in changed[:5]:
            if outcome == "missing":
                log.warning("the lead lacks points of hour %s: it is sent again", hour)
            else:
                log.warning("hour %s: the lead still lacks points after %d tries; it is "
                            "tried again once a day", hour, self.t.max_repairs)
        if changed:
            self.wake()
        return True

    def note_queue(self, now: float, remaining: int | None) -> None:
        """The replication's queue as the agent just saw it."""
        if remaining is not None and remaining <= DRAINED_BYTES:
            with self._lock:
                self.drained_at = now

    def report(self, applied_store_id: str | None) -> protocol.ReconcileReport | None:
        """The heartbeat's ``reconcile`` (hours to send marked sent), or
        None before the lead asked, or for another store."""
        now = self.clock()
        with self._lock:
            led = self.ledger
            if led is None or led.store_id != applied_store_id:
                return None
            digests = led.digests(now)
            facts = led.facts()
            if digests:
                self._save()
        return protocol.ReconcileReport(
            store_id=led.store_id, since=facts["since"],
            verified_through=facts["verified_through"],
            counted_through=facts["counted_through"],
            holes=facts["missing"] + facts["unrepairable"],
            unrepairable=facts["unrepairable"], oldest_hole=facts["oldest_hole"],
            hole_found_at=facts["hole_found_at"],
            digests=tuple(protocol.WindowDigest(
                start=_iso(h), counts=tuple(protocol.MeasurementCount(m=m, n=n)
                                            for m, n in sorted(c.items())))
                for h, c in digests))

    def unsent(self, report: protocol.ReconcileReport | None) -> None:
        """The heartbeat carrying ``report`` was not answered."""
        if report is None or not report.digests:
            return
        with self._lock:
            if self.ledger is not None:
                self.ledger.unsend([int(protocol.parse_time(d.start).timestamp())
                                    for d in report.digests])

    def facts(self) -> dict | None:
        with self._lock:
            if self.ledger is None:
                return None
            out = self.ledger.facts()
        out["error"] = self.error
        out["as_of"] = _iso(self.clock())
        return out

    # -- the seed's thread ------------------------------------------------------

    def settled_until(self, now: float) -> int:
        """Hours ending at or before this are settled (module docstring)."""
        with self._lock:
            drained = self.drained_at
        if drained is None:
            return 0
        return hour_floor(min(now, drained) - self.t.settle)

    def _count(self, led: Ledger, hour: int) -> dict[int, dict[str, int]]:
        """One hour counted, measured, paced and guarded (raises
        :class:`Later`)."""
        why = self.guard.short()
        if why is not None:
            raise Later(why)
        try:
            return self.guard.measure(lambda: self.count(hour, hour + WINDOW_SECONDS))
        finally:
            with self._lock:
                led.queries += 1
                led.query_seconds += self.pace.last or 0.0

    def _pause(self) -> float:
        return max(self.t.pause, self.guard.wait())

    def step(self) -> float:
        """One piece of work (at most one count query); seconds until the
        next. Called early (a wake), it waits out the pace first."""
        with self._lock:
            led = self.ledger
        if led is None:
            return 3600.0
        if self.guard.suspended():
            self.error = self.guard.why
            return max(min(self.guard.wait(), IDLE_SECONDS), 1.0)
        wait = self.guard.wait()
        if wait > 0:
            return max(wait, 1.0)
        now = self.clock()
        try:
            # Nothing is counted or sent unless the queue was seen drained
            # just now: a point written late with an old timestamp may still
            # be in the queue, and its hour, however old, is then in flight.
            with self._lock:
                drained = self.drained_at
            if drained is None:
                return IDLE_SECONDS
            if now - drained > REPAIR_DRAINED_SECONDS:
                return RETRY_SECONDS
            why = self.guard.short()
            if why is not None:
                raise Later(why)   # no repair's read, no count, while memory is short
            # A repair first: the hour, then its new count, for a verdict.
            with self._lock:
                start = led.next_repair(now)
            if start is not None:
                return self._repair(led, start, now)
            settled = self.settled_until(now)
            with self._lock:
                todo = led.cursor < settled and led.outstanding() < MAX_OUTSTANDING
                hour = led.cursor
            if todo:
                counts = self._count(led, hour)
                with self._lock:
                    if self.ledger is led and led.cursor == hour:
                        led.counted(hour, hour + WINDOW_SECONDS, counts, self.clock())
                        self._save()
                self.error = None
                return self._pause()
            with self._lock:
                hour = led.recheck_next(now, settled)
            if hour is not None:
                counts = self._count(led, hour)
                reopened: list[int] = []
                with self._lock:
                    if self.ledger is led:
                        reopened = led.recounted(hour, hour + WINDOW_SECONDS, counts,
                                                 self.clock())
                        led.rechecked(hour, now)
                        self._save()
                if reopened:
                    log.info("hour %s changed here since it was verified (late points): "
                             "sent to the lead again", _iso(hour))
                self.error = None
                return self._pause()
        except Later as later:
            self.error = self.guard.why if self.guard.suspended() else str(later)
            return min(max(RETRY_SECONDS, self.guard.wait()), IDLE_SECONDS)
        self.error = None   # nothing to do, nothing in the way
        return IDLE_SECONDS

    def _repair(self, led: Ledger, start: int, now: float) -> float:
        stop = start + WINDOW_SECONDS
        try:
            sent = self.send(start, stop, led.rate)
        except Refused as refused:
            error_id = protocol.new_error_id()
            log.error("repairing hour %s: the store refused it (%s, error id %s)",
                      _iso(start), refused, error_id)
            with self._lock:
                led.repair_failed(start, now)
                self._save()
            return self._pause()
        with self._lock:
            # The try is recorded before the count: a count that fails
            # (Later) must not let the hour be sent again for free.
            if self.ledger is led:
                led.repair_tried(start, sent)
                self._save()
        counts = self._count(led, start)
        with self._lock:
            if self.ledger is led:
                w = led.windows.get(start)
                if w is not None and w["s"] == "missing":
                    c = counts.get(start) or {}
                    if c:
                        w.update(s="counted", c=c, sent=None)
                    else:
                        del led.windows[start]
                        led.recent[start] = {}
                        led._advance(now)
                self._save()
        log.info("hour %s sent to the lead again (%d bytes); its count goes to the lead "
                 "for a verdict", _iso(start), sent)
        return self._pause()
