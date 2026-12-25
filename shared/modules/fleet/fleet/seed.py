"""The history seed: copy what the node measured before it joined (or while
it was out of a fleet) to its bucket on the store.

InfluxDB replication only carries writes made after it exists (spike 3c),
so a lead that wants the history sends ``start_seed`` with a time range.
The seed reads the node's bucket one window at a time (WINDOW_SECONDS),
as it is stored, turns the annotated CSV into line protocol (integers keep
their ``i``), one line per point, and sends it in gzip batches of at most
BATCH_RAW_BYTES through the forwarder (the same mTLS, the same store route,
the same failover as the replication). Memory is one batch and HELD_VALUES.
The query and the encoder are also what one lead reads another's history
with (fleet/history.py).

* **Paced.** Bytes on the wire are limited to the smaller of the
  directive's ``max_bytes_per_second`` and FLEET_SEED_KIBPS (default 64
  KiB/s): the seed waits after each batch for as long as its bytes take at
  that rate. Measurements never wait on it.
* **Resumable.** ``seed.json`` (in the agent's volume, no secret) holds the
  window reached (``cursor``); after a restart the seed starts again from
  it. A window cut midway is sent again from its start: a point written
  twice is one point (same series, same time), so overlap costs bytes,
  never duplicates; the same goes for the seed overlapping the replication.
* **Rejected points.** A batch the lead's InfluxDB rejects as content (400;
  422 is a partial write whose valid points are stored) is skipped,
  counted (``rejected_batches``) and logged with an error id; the copy
  goes on.
* **States**: ``pending`` (accepted, waiting for a store), ``running``,
  ``paused`` (no store applied, the store unreachable, or the node's
  InfluxDB not answering: it resumes by itself), ``done``, ``failed`` (the
  store or InfluxDB refused something a retry cannot fix; ``error_id``
  points at the log line).
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator

from . import protocol, statefile
from .forwarder import Forwarder, Nowhere
from .nodeinflux import Influx, InfluxError
from .layout import NodePaths

log = logging.getLogger("fleet")

WINDOW_SECONDS = 3600
#: One POST's uncompressed size (gzip makes it several times smaller): far
#: under the store route's cap (protocol.MAX_STORE_BODY_BYTES, 32 MiB) and
#: short enough that the lead's 10-30 s wait on its InfluxDB never matters.
BATCH_RAW_BYTES = 512 << 10
assert BATCH_RAW_BYTES * 16 <= protocol.MAX_STORE_BODY_BYTES
READ_BYTES = 64 << 10
#: A store or InfluxDB failure that may pass is retried this often...
RETRY_SECONDS = 60
#: ...and this many times in a row before the seed is ``failed``.
MAX_TRANSIENT = 30
#: Waiting for something outside (a busy or absent store) without a
#: Retry-After: from RETRY_SECONDS, doubling, up to this.
MAX_BACKOFF_SECONDS = 900
STATES = ("pending", "running", "paused", "done", "failed")
#: Field values held while a point's values, which come in one table per
#: field, are put on one line: about four times a Pi's hour. Past it, what is
#: held goes out, and the rest of a point goes on a line of its own, which
#: InfluxDB joins to it again.
HELD_VALUES = 100_000
_TIME = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?Z", re.ASCII)


# ---------------------------------------------------------------------------
# Annotated CSV -> line protocol, streaming
# ---------------------------------------------------------------------------


class QueryFailed(Exception):
    """InfluxDB failed the query after it began to answer: what came before
    is not the whole window."""


# A backslash stays as it is in both: InfluxDB takes one before any other
# character as itself, so a doubled one would be another series.


def _esc_key(v: str) -> str:
    return v.replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ ")


def _esc_measurement(v: str) -> str:
    return v.replace(",", "\\,").replace(" ", "\\ ")


def _esc_str(v: str) -> str:
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def rfc3339_ns(value: str) -> int:
    """Flux's RFC3339Nano time as integer nanoseconds, exactly."""
    m = _TIME.fullmatch(value)
    if not m:
        raise ValueError("not an RFC 3339 UTC time")
    secs = int(datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
               .replace(tzinfo=timezone.utc).timestamp())
    frac = (m.group(2) or "").ljust(9, "0")
    return secs * 1_000_000_000 + int(frac or 0)


def _field(kind: str, value: str) -> str | None:
    if kind == "long":
        return value + "i"
    if kind == "unsignedLong":
        return value + "u"
    if kind == "double":
        return None if value.lower() in ("nan", "+inf", "-inf", "inf") else value
    if kind == "boolean":
        return value
    # InfluxDB writes a line break in a CSV field as CR LF (any other CR it
    # leaves out).
    return _esc_str(value.replace("\r\n", "\n"))


def lines_of(chunks: Iterator[bytes]) -> Iterator[str]:
    """Text lines (with their newline) from byte chunks, decoded as UTF-8
    across chunk boundaries."""
    import codecs
    decoder = codecs.getincrementaldecoder("utf-8")()
    rest = ""
    for chunk in chunks:
        rest += decoder.decode(chunk)
        *done, rest = rest.split("\n")
        for line in done:
            yield line + "\n"
    rest += decoder.decode(b"", final=True)
    if rest:
        yield rest


def to_line_protocol(lines: Iterator[str]) -> Iterator[str]:
    """The annotated CSV of :func:`flux` (one table per series and field,
    tables of one schema under one header) to one line-protocol line per
    point. Raises :class:`QueryFailed` at InfluxDB's error table."""
    points: dict[tuple[str, int], list[str]] = {}
    times: dict[str, int] = {}
    held = 0
    types: list[str] = []
    group: list[str] = []
    header: list[str] | None = None
    for row in csv.reader(lines):
        if not any(row):
            header = None
        elif row[0] == "#datatype":
            types, header = row, None
        elif row[0] == "#group":
            group = row
        elif header is None:
            header, table = row, None
            if "_value" not in header:
                raise QueryFailed()
            value_at, time_at = header.index("_value"), header.index("_time")
            field_at, measurement_at = header.index("_field"), header.index("_measurement")
            tags = sorted((_esc_key(name), i) for i, name in enumerate(header)
                          if group[i] == "true" and not name.startswith("_"))
            kind = types[value_at]
        else:
            if row[2] != table:
                table = row[2]
                series = _esc_measurement(row[measurement_at]) + "".join(
                    f",{name}={_esc_key(row[i])}" for name, i in tags if row[i])
                field = _esc_key(row[field_at])
            value = _field(kind, row[value_at])
            if value is None:
                continue
            at = times.get(row[time_at])
            if at is None:
                at = times[row[time_at]] = rfc3339_ns(row[time_at])
            points.setdefault((series, at), []).append(f"{field}={value}")
            held += 1
            if held >= HELD_VALUES:
                yield from _joined(points)
                points, times, held = {}, {}, 0
    yield from _joined(points)


def _joined(points: dict[tuple[str, int], list[str]]) -> Iterator[str]:
    for (series, at), values in points.items():
        yield f"{series} {','.join(values)} {at}\n"


def flux(bucket: str, start: str, stop: str) -> str:
    """Every value of the window, as it is stored. No ``pivot``: it answers
    an empty text value as no value, and it holds the window in Flux's
    memory, where the storage engine streams this one."""
    return f"from(bucket: {json.dumps(bucket)}) |> range(start: {start}, stop: {stop})"


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Job:
    id: str
    since: str
    until: str
    rate: int
    state: str = "pending"
    cursor: str | None = None
    bytes_sent: int = 0
    error_id: str | None = None
    detail: str | None = None
    rejected_batches: int = 0

    def as_dict(self) -> dict:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, d: dict) -> "Job | None":
        try:
            job = cls(id=str(d["id"]), since=str(d["since"]), until=str(d["until"]),
                      rate=int(d["rate"]), state=str(d.get("state", "pending")),
                      cursor=d.get("cursor"), bytes_sent=int(d.get("bytes_sent", 0)),
                      error_id=d.get("error_id"), detail=d.get("detail"),
                      rejected_batches=int(d.get("rejected_batches", 0)))
            protocol.parse_time(job.since)
            protocol.parse_time(job.until)
            if job.cursor is not None:
                protocol.parse_time(str(job.cursor))
        except (KeyError, TypeError, ValueError):
            return None
        return job if job.state in STATES else None

    def progress(self) -> protocol.SeedProgress:
        return protocol.SeedProgress(state=self.state, since=self.since, until=self.until,
                                     cursor=self.cursor, bytes_sent=min(self.bytes_sent, 2**53),
                                     error_id=self.error_id if self.state == "failed" else None)


class _Failed(Exception):
    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


class _Later(Exception):
    """Try again later; ``paused`` says the seed waits for something outside."""

    def __init__(self, detail: str, paused: bool = True, retry_after: float | None = None):
        self.detail = detail
        self.paused = paused
        self.retry_after = retry_after
        super().__init__(detail)


class Seeder:
    """Runs a job in its own thread (:meth:`run`); the agent's loop only
    calls :meth:`request` and :meth:`progress`, which never wait on it."""

    def __init__(self, paths: NodePaths, influx: Influx, forwarder: Forwarder,
                 max_rate: int, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], bool] | None = None):
        self.paths = paths
        self.influx = influx
        self.forwarder = forwarder
        self.max_rate = max_rate
        self.clock = clock
        self._stop = threading.Event()
        self.sleep = sleep or self._stop.wait  # returns True when stopping
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._job: Job | None = self._load()
        self._transient = 0
        self._waits = 0  # pauses in a row, for the backoff
        #: Verifying the lead's copy (fleet/reconcile.py): its work runs on
        #: this thread whenever no seed is under way, so the two never
        #: compete for the link. Set by the agent.
        self.reconciler = None

    # -- the job file ------------------------------------------------------------

    def _load(self) -> Job | None:
        data = statefile.read_object(self.paths.seed)
        return Job.from_dict(data) if isinstance(data, dict) else None

    def _save(self, job: Job) -> None:
        try:
            statefile.write_object(self.paths.seed, job.as_dict())
        except OSError as err:
            log.warning("cannot record the seed's progress (%s); it would restart from the "
                        "last recorded window", type(err).__name__)

    # -- what the agent calls ------------------------------------------------------

    def request(self, d: protocol.StartSeed) -> Job:
        """Accept a start_seed. The same range keeps its progress (a lead
        repeating itself, or a restart); a new range starts over."""
        rate = max(1024, min(d.max_bytes_per_second, self.max_rate))
        with self._lock:
            job = self._job
            if (job is not None and (job.since, job.until) == (d.since, d.until)
                    and job.state != "failed"):
                job.id, job.rate = d.id, rate
            else:
                job = Job(id=d.id, since=d.since, until=d.until, rate=rate)
                self._job = job
            self._save(job)
        self._wake.set()
        log.info("history seed %s to %s accepted, at most %d bytes/s", d.since, d.until, rate)
        return job

    def progress(self) -> protocol.SeedProgress | None:
        with self._lock:
            return self._job.progress() if self._job is not None else None

    def facts(self) -> dict | None:
        with self._lock:
            if self._job is None:
                return None
            j = self._job
            return {"state": j.state, "since": j.since, "until": j.until, "cursor": j.cursor,
                    "bytes_sent": j.bytes_sent, "rate": j.rate, "error_id": j.error_id,
                    "detail": j.detail, "rejected_batches": j.rejected_batches}

    def forget(self) -> None:
        with self._lock:
            self._job = None
        statefile.remove(self.paths.seed)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    # -- the work ----------------------------------------------------------------

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                delay = self.step()
            except Exception as err:  # the thread must not die silently
                error_id = protocol.new_error_id()
                log.error("seed: unexpected %s (error id %s); trying again later",
                          type(err).__name__, error_id)
                delay = RETRY_SECONDS
            self._wake.wait(delay)
            self._wake.clear()

    def _set(self, job: Job, state: str, detail: str | None = None,
             error_id: str | None = None, save: bool = True) -> None:
        with self._lock:
            changed = job.state != state
            job.state, job.detail, job.error_id = state, detail, error_id
        if save and changed:
            self._save(job)

    def wake(self) -> None:
        """Something to do now (a directive the agent just applied)."""
        self._wake.set()

    def step(self) -> float:
        """One window (or why not now); seconds until the next step. With
        no seed under way, the reconciler's step instead."""
        with self._lock:
            job = self._job
        if job is None or job.state in ("done", "failed"):
            if self.reconciler is not None:
                return self.reconciler.step()
            return 3600.0
        cursor = protocol.parse_time(job.cursor or job.since)
        until = protocol.parse_time(job.until)
        if cursor >= until:
            self._set(job, "done")
            log.info("history seed done: %d bytes sent", job.bytes_sent)
            # The reconciler's turn at once (it verifies what the seed sent).
            return 0.0 if self.reconciler is not None else 3600.0
        route = self.forwarder.route()
        if isinstance(route, Nowhere):
            self._set(job, "pending" if job.state == "pending" else "paused", route.why)
            return RETRY_SECONDS
        stop = min(cursor + timedelta(seconds=WINDOW_SECONDS), until)
        try:
            self._window(job, _iso(cursor), _iso(stop))
        except _Later as later:
            self._transient = 0 if later.paused else self._transient + 1
            if self._transient >= MAX_TRANSIENT:
                return self._fail(job, later.detail)
            self._set(job, "paused" if later.paused else "running", later.detail)
            if later.retry_after is not None:  # the store said how long
                return later.retry_after
            self._waits += 1
            return float(min(MAX_BACKOFF_SECONDS, RETRY_SECONDS * 2 ** (self._waits - 1)))
        except _Failed as failed:
            return self._fail(job, failed.detail)
        self._transient = self._waits = 0
        with self._lock:
            job.cursor = _iso(stop)
            job.state, job.detail = "running", None
        self._save(job)
        return 0.0

    def repair_window(self, start: int, stop: int, rate: int) -> int:
        """Send the node's points of [start, stop) again (fleet/reconcile.py):
        the seed's own path, paced at ``rate``. The bytes sent. Raises
        reconcile.Later (the store or InfluxDB is away: the hour waits) or
        reconcile.Refused (refused for good)."""
        from .reconcile import Later, Refused
        if isinstance(self.forwarder.route(), Nowhere):
            raise Later("no store can be reached now")
        job = Job(id="repair", since=_iso_ts(start), until=_iso_ts(stop), rate=rate,
                  state="running")
        try:
            self._window(job, job.since, job.until)
        except _Later as later:
            raise Later(later.detail) from None
        except _Failed as failed:
            raise Refused(failed.detail) from None
        return job.bytes_sent

    def _fail(self, job: Job, detail: str) -> float:
        error_id = protocol.new_error_id()
        log.error("history seed failed at %s: %s (error id %s)", job.cursor or job.since,
                  detail, error_id)
        self._set(job, "failed", detail, error_id)
        self._transient = 0
        return 3600.0

    def _window(self, job: Job, start: str, stop: str) -> None:
        with self._lock:
            if job.state == "pending" or job.state == "paused":
                job.state = "running"
        try:
            resp = self.influx.query_csv(flux(self.influx.bucket, start, stop))
        except InfluxError as err:
            if err.status in (400, 401, 403, 404, 422):
                raise _Failed(err.reason) from None
            raise _Later(err.reason) from None
        try:
            def chunks():
                while True:
                    try:
                        piece = resp.read(READ_BYTES)
                    except OSError:
                        raise _Later("the node's InfluxDB answer was cut",
                                     paused=False) from None
                    if not piece:
                        return
                    yield piece
            batch: list[str] = []
            size = 0
            for line in to_line_protocol(lines_of(chunks())):
                batch.append(line)
                size += len(line)
                if size >= BATCH_RAW_BYTES:
                    self._send(job, batch)
                    batch, size = [], 0
            if batch:
                self._send(job, batch)
        except QueryFailed:
            raise _Later("the node's InfluxDB failed the query", paused=False) from None
        finally:
            resp.close()

    def _send(self, job: Job, batch: list[str]) -> None:
        body = gzip.compress("".join(batch).encode(), 6)
        try:
            token = self.paths.store_token.read_text().strip()
        except OSError:
            raise _Later("the store's write token is not on this node") from None
        headers = {"Content-Length": str(len(body)), "Content-Encoding": "gzip",
                   "Content-Type": "text/plain; charset=utf-8",
                   "Authorization": "Token " + token}
        reply = self.forwarder.handle("POST", "/api/v2/write?precision=ns", headers,
                                      io.BytesIO(body).read)
        if reply.abort:
            raise _Later("the store could not be reached", paused=True)
        if reply.upstream_status in (401, 403, 404):
            raise _Failed(f"the lead's InfluxDB refused this node's token or bucket "
                          f"({reply.upstream_status})")
        if reply.upstream_status in (400, 422):
            error_id = protocol.new_error_id()
            log.warning("seed: the lead's InfluxDB rejected a batch of %d points as invalid "
                        "(%d, error id %s); the copy goes on without it", len(batch),
                        reply.upstream_status, error_id)
            with self._lock:
                job.rejected_batches += 1
                job.bytes_sent += len(body)
            return
        if reply.status in (429, 503):
            raise _Later(f"the store asked to wait ({reply.status})", paused=True,
                         retry_after=_retry_after(reply))
        if 500 <= reply.status:
            raise _Later(f"the store answered {reply.status}", paused=False)
        if not 200 <= reply.status < 300:
            raise _Failed(f"the store refused the history ({reply.status})")
        with self._lock:
            job.bytes_sent += len(body)
        if self.sleep(len(body) / job.rate):
            raise _Later("the agent is stopping", paused=True)


def _iso_ts(ts: int) -> str:
    return _iso(datetime.fromtimestamp(ts, timezone.utc))


def _retry_after(reply) -> float | None:
    for k, v in reply.headers:
        if k.lower() == "retry-after" and v.isascii() and v.isdigit():
            return float(min(max(int(v), 1), 3600))
    return None
