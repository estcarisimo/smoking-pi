"""The history a lead holds, read by another lead of its fleet one hour at a
time (docs/fleet-reference.md, "The history another lead reads").

Read only, and only what the fleet put here: each probe's bucket, whatever
became of the probe, and the ``fleet`` bucket. This host's own bucket is not
among them: its agent sends it to the lead that leads, like any probe's.

The lead that answers is a Pi that may be serving probes. So one read runs
at a time, for at most :data:`DUTY` of the wall time, and none while the host
is short of memory. A read is one hour of one bucket. The exception is the
two queries that find a bucket's first and last point, which the storage
engine answers per series without reading what lies between (30 and 105 ms
for 390 series over 52 weekly shards).
"""

from __future__ import annotations

import gzip
import http.client
import io
import json
import math
import threading
import time
from typing import Any, Callable

from . import protocol, reconcile, seed
from .directory import BUCKET as FLEET_BUCKET
from .nodeinflux import Influx, InfluxError
from .registry import only_copied
from .store import bucket_name, gaps_of

#: The share of the wall time reads may take.
DUTY = 0.5
#: A request waits here for its turn at most this long; past it, it is told
#: when to ask again. Under a client's 30 s wait for an answer.
MAX_HOLD_SECONDS = 10.0
#: What a refusal asks the caller to wait, in seconds.
BUSY_SECONDS = 5
AWAY_SECONDS = 30
NO_MEMORY_SECONDS = 60
#: The reason of the refusal of a bucket this lead does not have.
UNKNOWN_BUCKET = "bucket: not one of this lead's"


class Later(Exception):
    """Not now. ``why`` is a literal, for this lead's log."""

    def __init__(self, why: str, retry_after: int):
        self.why = why
        self.retry_after = retry_after
        super().__init__(why)


class TooLarge(Exception):
    """An hour of points over protocol.MAX_STORE_BODY_BYTES, compressed."""


class History:
    """What this lead's ``store`` holds, for the routes of fleet/service.py."""

    def __init__(self, store: Any, influx: Influx | None = None,
                 timer: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.store = store
        self.influx = influx or Influx(store.cfg.url, store.cfg.token, store.cfg.org,
                                       store.cfg.local_bucket)
        self.pace = reconcile.Pace(DUTY, timer)
        self.sleep = sleep
        self._turn = threading.Lock()

    def buckets(self) -> dict[str, protocol.HistoryBucket]:
        """Every bucket another lead may read, by name."""
        registry = self.store.registry
        out = {FLEET_BUCKET: protocol.HistoryBucket(name=FLEET_BUCKET)}
        for node_id, row in registry.node_stores().items():
            since = row["gap_since"]
            if since is None and row["closed_at"] is not None:
                # It takes nothing more here: as Registry._open_gap will say
                # it when this lead has the role again.
                since = min(row["closed_at"],
                            registry.node(node_id)["last_seen"] or row["closed_at"])
            lacks = tuple(
                protocol.HistoryPeriod(since=reconcile._iso(a), until=reconcile._iso(b))
                for a, b in gaps_of(row)) + (() if since is None else (
                    protocol.HistoryPeriod(since=reconcile._iso(since)),))
            joined, name = self._joined(node_id, row), bucket_name(node_id)
            out[name] = protocol.HistoryBucket(
                name=name, lacks=lacks,
                joined_at=None if joined is None else reconcile._iso(joined))
        return out

    def _joined(self, node_id: str, row: dict) -> int | None:
        """When the probe joined the fleet, if that was here and this lead was
        never sent what the probe measured before."""
        node, first = self.store.registry.node(node_id), self.store.registry.first_joined(node_id)
        # Its data was not deleted here since: the row tells of the whole time.
        whole = row["created_at"] - first < reconcile.WINDOW_SECONDS
        here = (node["enrolled_at"] <= first and not only_copied(row)
                and all(since > first for since, _ in gaps_of(row)))
        older = row["seed_sent_at"] is not None or node["seed_report"] is not None
        return first if whole and here and not older else None

    def hours(self, bucket: str) -> tuple[int, int] | None:
        """The hours of the bucket's first and last point; None without any."""
        def read() -> tuple[int, int] | None:
            edges = [self._edge(bucket, "first"), self._edge(bucket, "last")]
            return None if None in edges else (reconcile.hour_floor(edges[0]),
                                               reconcile.hour_floor(edges[1]))
        return self._read(read)

    def silences(self, bucket: str, since: int, until: int, over: int) -> list[tuple[int, int]]:
        """The parts of the period longer than ``over`` seconds in which the
        bucket has no point. Two queries for each ``over`` that has points,
        one for each silence."""
        out, at, unread = [], since, since
        while until - at > over:
            point = self._read(lambda: self._edge(bucket, "first", unread, until))
            if (until if point is None else point) - at > over:
                out.append((at, until if point is None else point))
            if point is None:
                break
            at = self._read(lambda: self._edge(bucket, "last", point,
                                               min(point + over + 1, until))) or point
            unread = at + 1
        return out

    def _edge(self, bucket: str, selector: str, since: int = 0,
              until: int | None = None) -> int | None:
        """The second of the bucket's ``first`` or ``last`` point."""
        stop = "" if until is None else f", stop: {reconcile._iso(until)}"
        rows = self.influx.query_rows(
            f"from(bucket: {json.dumps(bucket)}) |> range(start: {reconcile._iso(since)}{stop})"
            f' |> {selector}() |> keep(columns: ["_time"]) |> group()'
            f' |> {"min" if selector == "first" else "max"}(column: "_time")',
            reconcile.COUNT_MAX_BYTES)
        return seed.rfc3339_ns(rows[0]["_time"]) // 10**9 if rows else None

    def count(self, bucket: str, since: int, until: int | None = None,
              folded: bool = True) -> dict[str, int]:
        """Field values per measurement in the hour from ``since``, or in the
        part of it before ``until``, as a probe counts its own (``folded``:
        reconcile.parse_counts)."""
        rows = self._read(lambda: self.influx.query_rows(
            reconcile.count_flux(bucket, since, until or since + reconcile.WINDOW_SECONDS),
            reconcile.COUNT_MAX_BYTES))
        return reconcile.parse_counts(rows or [], since, folded).get(since, {})

    def points(self, bucket: str, hour: int) -> bytes:
        """The hour's points: gzip line protocol, in nanoseconds."""
        def read() -> bytes:
            out = io.BytesIO()
            with gzip.GzipFile(fileobj=out, mode="wb", compresslevel=6) as body:
                resp = self.influx.query_csv(seed.flux(
                    bucket, reconcile._iso(hour),
                    reconcile._iso(hour + reconcile.WINDOW_SECONDS)))
                try:
                    pieces = iter(lambda: resp.read(seed.READ_BYTES), b"")
                    for line in seed.to_line_protocol(seed.lines_of(pieces)):
                        body.write(line.encode())
                        if out.tell() > protocol.MAX_STORE_BODY_BYTES:
                            raise TooLarge()
                finally:
                    resp.close()
            return out.getvalue()
        return self._read(read) or gzip.compress(b"")

    def _read(self, query: Callable[[], Any]) -> Any:
        """``query``'s answer, in its turn; None when the bucket is not in
        InfluxDB (nothing of it is held here)."""
        if not self._turn.acquire(blocking=False):
            raise Later("another read is under way", BUSY_SECONDS)
        try:
            available = reconcile.available_memory()
            if available is not None and available < reconcile.MIN_AVAILABLE_BYTES:
                raise Later("the host is short of memory", NO_MEMORY_SECONDS)
            wait = self.pace.wait()
            if wait > MAX_HOLD_SECONDS:
                raise Later("the reads had their share of the time", math.ceil(wait))
            self.sleep(wait)
            try:
                return self.pace.measure(query)
            except InfluxError as err:
                if err.status == 404:
                    return None
                raise Later(err.reason, AWAY_SECONDS) from None
            except seed.QueryFailed:
                raise Later("InfluxDB failed the query", AWAY_SECONDS) from None
            except (OSError, http.client.HTTPException):
                raise Later("InfluxDB's answer was cut", AWAY_SECONDS) from None
        finally:
            self._turn.release()
