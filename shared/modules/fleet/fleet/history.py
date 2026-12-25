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
        names = {FLEET_BUCKET: ()}
        for node_id, row in registry.node_stores().items():
            since = row["gap_since"]
            if since is None and row["closed_at"] is not None:
                # It takes nothing more here: as Registry._open_gap will say
                # it when this lead has the role again.
                since = min(row["closed_at"],
                            registry.node(node_id)["last_seen"] or row["closed_at"])
            names[bucket_name(node_id)] = tuple(
                protocol.HistoryPeriod(since=reconcile._iso(a), until=reconcile._iso(b))
                for a, b in gaps_of(row)) + (() if since is None else (
                    protocol.HistoryPeriod(since=reconcile._iso(since)),))
        return {name: protocol.HistoryBucket(name=name, lacks=lacks)
                for name, lacks in names.items()}

    def hours(self, bucket: str) -> tuple[int, int] | None:
        """The hours of the bucket's first and last point; None without any."""
        def read() -> tuple[int, int] | None:
            edges = [self._edge(bucket, "first", "min"), self._edge(bucket, "last", "max")]
            return None if None in edges else (edges[0], edges[1])
        return self._read(read)

    def _edge(self, bucket: str, selector: str, of_series: str) -> int | None:
        rows = self.influx.query_rows(
            f"from(bucket: {json.dumps(bucket)}) |> range(start: 1970-01-01T00:00:00Z)"
            f' |> {selector}() |> keep(columns: ["_time"]) |> group()'
            f' |> {of_series}(column: "_time")', reconcile.COUNT_MAX_BYTES)
        return (reconcile.hour_floor(seed.rfc3339_ns(rows[0]["_time"]) // 10**9)
                if rows else None)

    def count(self, bucket: str, hour: int, folded: bool = True) -> dict[str, int]:
        """Field values per measurement in the hour, as a probe counts its own
        (``folded``: reconcile.parse_counts)."""
        rows = self._read(lambda: self.influx.query_rows(
            reconcile.count_flux(bucket, hour, hour + reconcile.WINDOW_SECONDS),
            reconcile.COUNT_MAX_BYTES))
        return reconcile.parse_counts(rows or [], hour, folded).get(hour, {})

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
