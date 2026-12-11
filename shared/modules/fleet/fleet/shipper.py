"""The shipper: on a probe with no store (``MEASUREMENT_SINK=spool``), what
replaces the replication. It sends the spool the exporters write
(common/spool.py) to the lead, oldest row first, and forgets a row only
once the lead has stored it.

* **The same route, unchanged.** Each batch goes through the forwarder in
  this process (:meth:`fleet.forwarder.Forwarder.handle`), as the history
  seed's do: the node's certificate, the pinned root, the store failover,
  and the request InfluxDB's replication sends (``POST /api/v2/write``,
  ``Authorization: Token`` with the store's write token, gzip, a
  ``precision``). The lead's store route takes it as it takes the
  replication's: a lead of a release older than this one needs nothing new.
* **One answer, one fate.** The forwarder's answers are the replication's
  (docs/fleet-reference.md, "What happens to a write the lead does not
  take"), read here as:

  - **2xx**: stored on the lead. The rows are acknowledged and leave the
    spool (:meth:`common.spool.Spool.ack`).
  - **400 or 422 from the lead's InfluxDB** (the points themselves refused):
    a batch of several rows is sent again one row at a time, to find the
    row at fault; that row goes to the spool's dead letters
    (:meth:`~common.spool.Spool.dead_letter`), counted and kept, never
    deleted, and the rows after it go on.
  - **429** (HOLD) or **503**: kept, sent again after the ``Retry-After``
    the forwarder gives, doubling while it lasts (at most
    :data:`BACKOFF_MAX`). Under 429 come a lead with no route for this node
    (revoked, stopped, no store yet), a busy forwarder, and **the lead's
    InfluxDB refusing the store token (401, 403, 404)**: then the forwarder
    has already told the agent, whose next heartbeat reports no store, and
    the lead answers with a fresh token (``repoint_store``). A revoked or
    rotated token is neither a dead letter nor a tight loop: the rows wait,
    a retry a minute at most once the backoff has grown, and ``fleet
    status`` shows since when and why (:meth:`Shipper.facts`).
  - **anything else** (a network failure, 5xx, a refusal by the forwarder
    itself): kept, backed off the same way.

* **At least once.** A batch the lead stored whose answer was lost (the
  agent stopped, the connection cut) is sent again: every line carries its
  timestamp, and InfluxDB keeps one value per series, field and time, so it
  is stored once.
* **Verified through.** Every hour before ``min(oldest unacknowledged
  point, oldest dead letter, now - SETTLE)`` is on the lead: the heartbeat
  says so in the place a replicating node's counts go
  (:class:`SpoolVerifier`), with nothing to count. It moves back when a
  late export (``rrd2influx`` re-exporting from the RRDs) appends an old
  point, which is the truth.

One thread, the only one that writes the spool's sending side; the agent's
loop reads the spool through a connection of its own.
"""

from __future__ import annotations

import gzip
import io
import logging
import threading
import time
from pathlib import Path
from typing import Callable

from common.spool import Batch, Spool, Stats

from . import dataplane, protocol, reconcile
from .forwarder import Forwarder, Nowhere

log = logging.getLogger("fleet.shipper")

#: Raw line protocol per request, at most (the store takes up to
#: protocol.MAX_STORE_BODY_BYTES; a batch stays well under, gzip or not).
BATCH_RAW_BYTES = 1 << 20
GZIP_LEVEL = 6
#: Nothing to send: look again this soon.
IDLE_SECONDS = 5.0
#: No route (not enrolled, revoked, no store yet) or no token: look again.
NOWHERE_SECONDS = 60.0
BACKOFF_MIN = 5.0
BACKOFF_MAX = 600.0
#: The lead's InfluxDB refused the points themselves.
REJECTED = (400, 422)
#: The forwarder's own refusals of a request (a bug here, not the lead).
LOCAL_REFUSALS = (404, 405, 411, 413, 415, 501)
#: An hour is verified once its end is this far behind (the exporters
#: write a cycle's points up to about 15 minutes late).
SETTLE_SECONDS = reconcile.SETTLE_SECONDS


def _retry_after(reply) -> float | None:
    for k, v in reply.headers:
        if k.lower() == "retry-after" and v.isascii() and v.isdigit():
            return float(min(max(int(v), 1), 3600))
    return None


def _iso(ts: float | None) -> str | None:
    return None if ts is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts)))


class Shipper:
    def __init__(self, path: str, forwarder: Forwarder, token_path: Path,
                 clock: Callable[[], float] = time.time):
        self.path = path
        self.forwarder = forwarder
        self.token_path = token_path
        self.clock = clock
        self._spool: Spool | None = None  # the shipping thread's connection
        self._reader: Spool | None = None  # the agent loop's connection
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.backoff = 0.0
        #: After a refused batch of several rows: rows up to this id go one
        #: at a time, to find the one at fault.
        self.single_until = 0
        self.last_answer: int | None = None
        self.last_answer_at: float | None = None
        self.last_error: str | None = None
        #: Since when the head of the spool has not moved (None while it moves).
        self.held_since: float | None = None
        self.acked_batches = 0
        self.acked_lines = 0
        self.sent_bytes = 0
        self.dead_letters = 0
        self._said: str | None = None
        #: The spool's refusal count the lead last heard of (None: not yet
        #: looked), and the count the heartbeat being sent carries.
        self._refused_told: int | None = None
        self._refused_sending: int | None = None

    # -- the shipping thread ---------------------------------------------------

    def spool(self) -> Spool:
        if self._spool is None:
            self._spool = Spool(self.path)
        return self._spool

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                wait = self.step()
            except Exception:  # noqa: BLE001 -- the thread must outlive any one batch
                error_id = protocol.new_error_id()
                log.exception("shipping the spool failed (error id %s); trying again", error_id)
                wait = self._held(None, f"an error on this node (error id {error_id})")
            self._stop.wait(wait)

    def stop(self) -> None:
        self._stop.set()

    def _next(self) -> list[Batch]:
        rows = self.spool().peek(BATCH_RAW_BYTES)
        if not rows:
            return []
        if rows[0].id <= self.single_until:
            return rows[:1]
        same = []
        for row in rows:
            if row.precision != rows[0].precision:
                break
            same.append(row)
        return same

    def step(self) -> float:
        """Send the next batch, if any; returns how long to wait."""
        route = self.forwarder.route()
        if isinstance(route, Nowhere):
            if self.spool().peek(1):
                return self._held(None, route.why, NOWHERE_SECONDS)
            return NOWHERE_SECONDS
        rows = self._next()
        if not rows:
            self._moved()
            return IDLE_SECONDS
        try:
            token = self.token_path.read_text().strip()
        except OSError:
            return self._held(None, "the store's write token is not on this node",
                              NOWHERE_SECONDS)
        body = gzip.compress(b"\n".join(r.body for r in rows), GZIP_LEVEL)
        headers = {"Content-Length": str(len(body)), "Content-Encoding": "gzip",
                   "Content-Type": "text/plain; charset=utf-8",
                   "Authorization": "Token " + token}
        reply = self.forwarder.handle(
            "POST", f"/api/v2/write?precision={rows[0].precision}", headers,
            io.BytesIO(body).read)
        return self._answer(rows, reply, len(body))

    def _answer(self, rows: list[Batch], reply, size: int) -> float:
        now = self.clock()
        status = 0 if reply.abort else reply.status
        with self._lock:
            self.last_answer, self.last_answer_at = status, now
        if 200 <= status < 300:
            self.spool().ack([r.id for r in rows])
            with self._lock:
                self.acked_batches += len(rows)
                self.acked_lines += sum(r.lines for r in rows)
                self.sent_bytes += size
            self._moved()
            return 0.0
        upstream = reply.upstream_status
        if upstream in REJECTED or (status in REJECTED and upstream is None) or status == 413:
            if len(rows) > 1:
                self.single_until = rows[-1].id
                log.info("the store refused a batch of %d rows (%d); sending them one at a "
                         "time to find the one at fault", len(rows), upstream or status)
                return 0.0
            return self._dead(rows[0], upstream or status)
        if upstream in (401, 403, 404):
            why = (f"the lead's InfluxDB refused this node's store token or bucket "
                   f"({upstream}); the agent asks the lead for a new one")
        elif status == 429:
            why = "the store asked to wait: " + _reason(reply)
        elif status == 0:
            why = "the store could not be reached"
        elif status in LOCAL_REFUSALS:
            why = f"the forwarder refused the request ({status}): " + _reason(reply)
        else:
            why = f"the store answered {status}"
        return self._held(status, why, _retry_after(reply))

    def _dead(self, row: Batch, status: int) -> float:
        error_id = protocol.new_error_id()
        self.spool().dead_letter([row.id], status)
        with self._lock:
            self.dead_letters += 1
        log.warning("the store refused %d points of the spool as invalid (%d, error id %s): "
                    "kept on this node as a dead letter, and the rest goes on", row.lines,
                    status, error_id)
        return 0.0

    def _held(self, status: int | None, why: str, retry_after: float | None = None) -> float:
        now = self.clock()
        with self._lock:
            if self.held_since is None:
                self.held_since = now
            self.last_error = why
            if status is not None:
                self.last_answer, self.last_answer_at = status, now
        self.backoff = min(max(self.backoff * 2, BACKOFF_MIN), BACKOFF_MAX)
        if why != self._said:
            log.warning("the spool waits: %s", why)
            self._said = why
        return max(self.backoff, retry_after or 0.0)

    def _moved(self) -> None:
        with self._lock:
            if self.held_since is not None and self._said is not None:
                log.info("the spool moves again")
            self.held_since, self.last_error = None, None
        self.backoff, self._said = 0.0, None

    # -- the agent loop (its own connection) ----------------------------------------

    def stats(self) -> Stats:
        if self._reader is None:
            self._reader = Spool(self.path)
        return self._reader.stats()

    def replication_state(self, store_id: str) -> protocol.ReplicationState:
        """The heartbeat's ``replication``, from the spool: what a lead reads
        of a replicating node's queue, so its views need nothing new."""
        st = self.stats()
        with self._lock:
            answer, error, held = self.last_answer, self.last_error, self.held_since
        if self._refused_told is None:
            self._refused_told = st.refused_writes  # refusals before this start are old news
        refused_seen = st.refused_writes > self._refused_told
        self._refused_sending = st.refused_writes
        # Stalled as a replication is (fleet/dataplane.py): rows waiting, the
        # head not moving for STALL_SECONDS; a short hold is not one.
        stalled = (st.pending_bytes and held is not None
                   and self.clock() - held >= dataplane.STALL_SECONDS)
        if answer is None:
            answer = 204 if st.pending_bytes == 0 else 0
        return protocol.ReplicationState(
            store_id=store_id, remaining_bytes=st.pending_bytes,
            latest_response_code=answer if 0 <= answer <= 599 else 0,
            latest_error=(error or None) and error[:512],
            queue_full_seen=refused_seen,
            queue_full_last_at=_iso(st.last_refused),
            max_queue_bytes=self.stats_max_bytes(),
            stalled_since=_iso(held) if stalled else None)

    def acknowledged(self) -> None:
        """The heartbeat built by :meth:`replication_state` was answered:
        the refusals it reported reached the lead (until then each heartbeat
        says so again, as a replication's full queue does)."""
        if self._refused_sending is not None:
            self._refused_told = self._refused_sending

    def stats_max_bytes(self) -> int:
        if self._reader is None:
            self._reader = Spool(self.path)
        return self._reader.max_bytes

    def facts(self) -> dict:
        """What `fleet status` shows of the spool (no secret)."""
        st = self.stats()
        with self._lock:
            return {"path": self.path, "pending_batches": st.batches,
                    "pending_lines": st.lines, "pending_bytes": st.pending_bytes,
                    "held_bytes": st.bytes, "oldest_point": _iso(st.oldest_point),
                    "dead_batches": st.dead_batches, "dead_lines": st.dead_lines,
                    "refused_writes": st.refused_writes,
                    "last_refused": _iso(st.last_refused),
                    "acked_batches": self.acked_batches, "acked_lines": self.acked_lines,
                    "sent_bytes": self.sent_bytes, "last_answer": self.last_answer,
                    "last_answer_at": _iso(self.last_answer_at),
                    "held_since": _iso(self.held_since), "waiting_because": self.last_error}


def _reason(reply) -> str:
    text = reply.body[:200].decode("utf-8", "replace") if reply.body else ""
    return text or str(reply.status)


class SpoolVerifier:
    """The heartbeat's ``reconcile`` for a probe with no store: the lead
    asks (directive ``reconcile``) as it asks a replicating node, and the
    answer is the spool's watermark, with no hour to count (module
    docstring, "Verified through"). Dead letters are holes the lead lacks
    for good (``unrepairable``)."""

    def __init__(self, stats: Callable[[], Stats], clock: Callable[[], float] = time.time):
        self._stats = stats
        self.clock = clock
        self.scope: tuple[str, int] | None = None  # (store id, since)

    def configure(self, d: protocol.Reconcile, applied_store_id: str | None) -> bool:
        if d.store_id != applied_store_id:
            return False
        self.scope = (d.store_id, reconcile.hour_ceil(protocol.parse_time(d.since).timestamp()))
        return True

    def note_queue(self, now: float, remaining: int | None) -> None:
        pass  # nothing to count: no queue to wait for

    def unsent(self, report) -> None:
        pass  # no digests to send again

    def watermark(self, st: Stats, since: int) -> int:
        now = self.clock()
        bounds = [now - SETTLE_SECONDS]
        if st.oldest_point is not None:
            bounds.append(st.oldest_point)
        if st.oldest_dead_point is not None:
            bounds.append(st.oldest_dead_point)
        return max(reconcile.hour_floor(min(bounds)), since)

    def report(self, applied_store_id: str | None) -> protocol.ReconcileReport | None:
        if self.scope is None or self.scope[0] != applied_store_id:
            return None
        store_id, since = self.scope
        st = self._stats()
        through = self.watermark(st, since)
        holes = 1 if st.dead_batches else 0
        return protocol.ReconcileReport(
            store_id=store_id, since=_iso(since), verified_through=_iso(through),
            counted_through=_iso(through), holes=holes, unrepairable=holes,
            oldest_hole=(_iso(reconcile.hour_floor(st.oldest_dead_point))
                         if st.oldest_dead_point is not None else None),
            digests=())

    def facts(self) -> dict | None:
        if self.scope is None:
            return None
        st = self._stats()
        store_id, since = self.scope
        return {"store_id": store_id, "since": _iso(since),
                "verified_through": _iso(self.watermark(st, since)),
                "counted_through": None, "spool": True,
                "dead_batches": st.dead_batches, "as_of": _iso(self.clock())}
