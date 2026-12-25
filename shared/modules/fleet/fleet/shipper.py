"""The shipper: on a probe with no store (``MEASUREMENT_SINK=spool``), what
replaces the replication. It sends the spool the exporters write
(common/spool.py) to the lead, oldest row first, and forgets a row only
once the lead has stored it.

**A leftover spool is sent in store mode too** (``leftover=True``). A host
that goes back to a store of its own (``smoking-pi role probe --store
--leave-unsent``, or an InfluxDB that comes back before the spool drained)
leaves rows nobody would send: the lead keeps a hole until the host goes
no-store again, which nothing promises it ever will. So the agent runs a
second shipper beside the replication, over the same spool and the same
store route, until the spool is empty, and then idles
(:data:`LEFTOVER_IDLE_SECONDS` between looks, one ``stat`` when there is no
file). It never creates the spool: no file is an empty spool, as it is for
a probe whose first writer has not started yet. The two senders share the
forwarder's four slots and are held (429) past them, so the leftover costs
the replication at most a wait, never a write. The exporters write InfluxDB
in this mode, so the spool only shrinks, and the hole closes for good.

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
  - **400 or 422 from the lead's InfluxDB** (points refused as invalid), or
    **413** (a request too large for the route: good points, too many):
    the batch's lines are sent again in halves, and the halves of a half,
    until each refusal is one line (:meth:`Shipper._bisect`). The lines the
    lead stored are acknowledged; each line still refused alone goes to
    the spool's dead letters (:meth:`common.spool.Spool.settle`), counted
    and kept, never deleted, and the rows after it go on. A lead that
    refuses *every* line of a batch is not believed at once: the batch is
    held and sent again (:data:`DEAD_STREAK` tries, the wait doubling), and
    the wait is not reset when it goes to the dead letters at last. So a
    lead or proxy that refuses everything costs at most a batch every
    :data:`BACKOFF_MAX`, never the spool in minutes; one write whose
    points are all invalid (a field type conflict) still moves on.
  - **429** (HOLD) or **503**: kept, sent again after the ``Retry-After``
    the forwarder gives, the wait doubling while it lasts up to
    :data:`BACKOFF_MAX`. Under 429 come a lead with no route for this node
    (revoked, stopped, no store yet), a busy forwarder, and **the lead's
    InfluxDB refusing the store token (401, 403, 404)**: then the forwarder
    has already told the agent, whose next heartbeat reports no store, and
    the lead answers with a fresh token (``repoint_store``), which wakes
    this thread (:meth:`Shipper.wake`). A revoked or rotated token is
    neither a dead letter nor a tight loop: the rows wait, and ``fleet
    status`` shows since when and why (:meth:`Shipper.facts`).
  - **anything else** (a network failure, 5xx, a refusal by the forwarder
    itself): kept, backed off the same way.
  - **no route at all** (not enrolled, revoked, no store, no token file):
    kept, looked at again every minute, and not a stall: nothing is
    meant to move yet.

* **At least once.** A batch the lead stored whose answer was lost (the
  agent stopped, the connection cut) is sent again: every line carries its
  timestamp, and InfluxDB keeps one value per series, field and time, so it
  is stored once. The same holds for the halves of a split.
* **Verified through.** Every hour before ``min(oldest unacknowledged
  point, oldest dead letter, now - SETTLE)`` is on the lead: the heartbeat
  says so in the place a replicating node's counts go
  (:class:`SpoolVerifier`), with nothing to count. It moves back when a
  late export (``rrd2influx`` re-exporting from the RRDs) appends an old
  point, which is the truth.
* **A spool that cannot be read** (a damaged file, a failing disk) never
  stops the heartbeat or the status: they say so, with an error id.

One thread sends, the only one that writes the spool's sending side; the
agent's loop reads the spool through a connection of its own
(:meth:`Shipper.stats`, called from the loop's ``tick`` alone: a sqlite3
connection belongs to the thread that opened it).
"""

from __future__ import annotations

import gzip
import io
import logging
import sqlite3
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
#: A leftover spool in store mode, with nothing in it: look again this
#: often. Nothing writes it here, so the only thing a look can find is a
#: dead letter a person requeued (``fleet.deadletters requeue``), and that
#: may wait a few minutes.
LEFTOVER_IDLE_SECONDS = 300.0
#: No route (not enrolled, revoked, no store yet) or no token: look again.
NOWHERE_SECONDS = 60.0
BACKOFF_MIN = 5.0
BACKOFF_MAX = 600.0
#: The lead's InfluxDB refused the points themselves.
REJECTED = (400, 422)
#: Tries of a batch whose every line the lead refuses before those lines
#: go to the dead letters.
DEAD_STREAK = 3
#: An hour is verified once its end is this far behind (the exporters
#: write a cycle's points up to about 15 minutes late).
SETTLE_SECONDS = reconcile.SETTLE_SECONDS
#: What a spool read raises on a damaged file or a failing disk.
READ_ERRORS = (sqlite3.Error, OSError)


def _retry_after(reply) -> float | None:
    for k, v in reply.headers:
        if k.lower() == "retry-after" and v.isascii() and v.isdigit():
            return float(min(max(int(v), 1), 3600))
    return None


def _iso(ts: float | None) -> str | None:
    return None if ts is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts)))


def _ok(reply) -> bool:
    return not reply.abort and 200 <= reply.status < 300


def _refused(reply) -> int | None:
    """The status when the lead refused the content or its size, else None."""
    if reply.abort:
        return None
    if reply.upstream_status in REJECTED:
        return reply.upstream_status
    if reply.status == 413:
        return 413
    return None


def _reason(reply) -> str:
    text = reply.body[:200].decode("utf-8", "replace") if reply.body else ""
    return text or str(reply.status)


class Shipper:
    def __init__(self, path: str, forwarder: Forwarder, token_path: Path,
                 clock: Callable[[], float] = time.time, leftover: bool = False):
        self.path = path
        self.forwarder = forwarder
        self.token_path = token_path
        self.clock = clock
        #: This host keeps a store of its own and this spool is what a
        #: stint without one left behind (module docstring).
        self.leftover = leftover
        self._spool: Spool | None = None  # the shipping thread's connection
        self._reader: Spool | None = None  # the agent loop's connection
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self.backoff = 0.0
        #: Tries in a row whose every line was refused.
        self.refuse_streak = 0
        self.last_answer: int | None = None
        self.last_answer_at: float | None = None
        self.last_error: str | None = None
        #: Since when rows have waited with a route to send them on (None
        #: while they move, or while there is nowhere to send them).
        self.held_since: float | None = None
        self.acked_rows = 0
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
                self._spool = None  # open it again: the file may have been the trouble
                wait = self._held(None, f"an error on this node (error id {error_id})")
            self._wake.wait(wait)
            self._wake.clear()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        """A store or token was just applied: try now, not after the wait."""
        self.backoff = 0.0
        self._wake.set()

    def _rows(self) -> list[Batch]:
        rows = self.spool().peek(BATCH_RAW_BYTES)
        same = []
        for row in rows:
            if row.precision != rows[0].precision:
                break
            same.append(row)
        return same

    def step(self) -> float:
        """Send the next batch, if any; returns how long to wait."""
        if self.leftover and not self.spool().peek(1):
            # The usual case in store mode: nothing was left over. No route
            # to ask about and nothing to say, so the replication's own
            # state is the only one `fleet status` shows.
            return LEFTOVER_IDLE_SECONDS
        route = self.forwarder.route()
        if isinstance(route, Nowhere):
            return self._nowhere(route.why)
        rows = self._rows()
        if not rows:
            self._moved()
            return IDLE_SECONDS
        try:
            token = self.token_path.read_text().strip()
        except OSError:
            return self._nowhere("the store's write token is not on this node")
        precision = rows[0].precision
        reply, size = self._post(precision, b"\n".join(r.body for r in rows), token)
        if _ok(reply):
            return self._stored(rows, [], size, reply)
        if _refused(reply) is None:
            return self._answer(reply)
        lines = [line for r in rows for line in r.body.split(b"\n")]
        hold, refused, taken, more = self._bisect(precision, lines, token, reply)
        size += more
        if hold is not None:
            return self._answer(hold)
        if refused and not taken:
            # Nothing of it was taken: perhaps the lead or a proxy, not the
            # points. Sent again before anything is kept apart, and the wait
            # is kept growing either way (module docstring).
            self.refuse_streak += 1
            if self.refuse_streak < DEAD_STREAK:
                return self._held(refused[0][1], f"the store refused every line of the "
                                  f"next batch ({refused[0][1]}); trying again before "
                                  "keeping them apart")
            self.refuse_streak = 0
            wait = self.backoff
            self._stored(rows, refused, size, reply)
            self.backoff = wait
            return wait
        self.refuse_streak = 0
        return self._stored(rows, refused, size, reply)

    def _post(self, precision: str, raw: bytes, token: str):
        body = gzip.compress(raw, GZIP_LEVEL)
        headers = {"Content-Length": str(len(body)), "Content-Encoding": "gzip",
                   "Content-Type": "text/plain; charset=utf-8",
                   "Authorization": "Token " + token}
        reply = self.forwarder.handle("POST", f"/api/v2/write?precision={precision}",
                                      headers, io.BytesIO(body).read)
        return reply, len(body)

    def _bisect(self, precision: str, lines: list[bytes], token: str, reply):
        """``lines`` were refused (``reply``) as content or as too large:
        send them again in halves until each refusal is a single line.
        Returns ``(hold, refused, taken, bytes)``: the first answer that is
        neither stored nor refused (the rows are then kept whole: a half
        sent twice is stored once), the lines still refused alone with
        their status, how many lines the lead stored, and the bytes sent.

        About 2·log2(n) requests to find one bad line among n. 413 is good
        data too big for the route (protocol.MAX_STORE_BODY_BYTES gzip): no
        writer comes near it (rrd2influx's largest write is 5,000 lines,
        about 0.4 MB raw), and halving sends it whole all the same."""
        status = _refused(reply)
        if len(lines) == 1:
            return None, [(lines[0], status)], 0, 0
        log.info("the store refused %d lines (%d); sending them again in halves to find "
                 "the ones at fault", len(lines), status)
        refused, taken, sent = [], 0, 0
        mid = len(lines) // 2
        for half in (lines[:mid], lines[mid:]):
            answer, n = self._post(precision, b"\n".join(half), token)
            sent += n
            if _ok(answer):
                taken += len(half)
                continue
            if _refused(answer) is None:
                return answer, [], taken, sent
            hold, bad, ok, n = self._bisect(precision, half, token, answer)
            sent += n
            taken += ok
            if hold is not None:
                return hold, [], taken, sent
            refused += bad
        return None, refused, taken, sent

    def _stored(self, rows: list[Batch], refused: list[tuple[bytes, int]], size: int,
                reply) -> float:
        now = self.clock()
        if refused:
            error_id = protocol.new_error_id()
            self.spool().settle([r.id for r in rows], rows[0].precision, refused)
            log.warning("the store refused %d line(s) of the spool as invalid (%s, error "
                        "id %s): kept on this node as dead letters, the rest stored",
                        len(refused), ", ".join(sorted({str(s) for _l, s in refused})),
                        error_id)
        else:
            self.spool().ack([r.id for r in rows])
        lines = sum(r.lines for r in rows) - len(refused)
        with self._lock:
            self.last_answer, self.last_answer_at = (refused[0][1] if refused
                                                     else reply.status), now
            self.acked_rows += len(rows)
            self.acked_lines += lines
            self.sent_bytes += size
            self.dead_letters += len(refused)
        self._moved()
        return 0.0

    def _answer(self, reply) -> float:
        status = 0 if reply.abort else reply.status
        upstream = reply.upstream_status
        if upstream in (401, 403, 404):
            why = (f"the lead's InfluxDB refused this node's store token or bucket "
                   f"({upstream}); the agent asks the lead for a new one")
        elif status == 429:
            why = "the store asked to wait: " + _reason(reply)
        elif status == 0:
            why = "the store could not be reached"
        elif status in (404, 405, 411, 415, 501):
            why = f"the forwarder refused the request ({status}): " + _reason(reply)
        else:
            why = f"the store answered {status}"
        return self._held(status, why, _retry_after(reply))

    def _held(self, status: int | None, why: str, retry_after: float | None = None) -> float:
        now = self.clock()
        with self._lock:
            if self.held_since is None:
                self.held_since = now
            self.last_error = why
            if status is not None:
                self.last_answer, self.last_answer_at = status, now
        self.backoff = min(max(self.backoff * 2, BACKOFF_MIN), BACKOFF_MAX)
        self._say(why)
        return max(self.backoff, retry_after or 0.0)

    def _nowhere(self, why: str) -> float:
        """Nowhere to send (not enrolled, revoked, no store or token): not a
        stall and no backoff to grow; :meth:`wake` cuts the wait short."""
        with self._lock:
            self.held_since = None
            self.last_error = why
        self.backoff = 0.0
        self._say(why)
        return NOWHERE_SECONDS

    def _say(self, why: str) -> None:
        if why != self._said:
            log.warning("the spool waits: %s", why)
            self._said = why

    def _moved(self) -> None:
        with self._lock:
            if self.held_since is not None and self._said is not None:
                log.info("the spool moves again")
            self.held_since, self.last_error = None, None
        self.backoff, self._said = 0.0, None

    # -- the agent loop (its own connection) ----------------------------------------

    def stats(self) -> Stats:
        """Raises what a damaged spool raises (READ_ERRORS); the callers
        below say so instead."""
        try:
            if self._reader is None:
                self._reader = Spool(self.path)
            return self._reader.stats()
        except READ_ERRORS:
            self._reader = None  # open it again next time
            raise

    def _unreadable(self) -> str:
        error_id = protocol.new_error_id()
        log.exception("the spool %s cannot be read (error id %s)", self.path, error_id)
        return f"the spool cannot be read (error id {error_id})"

    def replication_state(self, store_id: str) -> protocol.ReplicationState:
        """The heartbeat's ``replication``, from the spool: what a lead reads
        of a replicating node's queue, so its views need nothing new."""
        with self._lock:
            answer, error, held = self.last_answer, self.last_error, self.held_since
        try:
            st = self.stats()
            max_bytes = self._reader.max_bytes
        except READ_ERRORS:
            return protocol.ReplicationState(
                store_id=store_id, remaining_bytes=0, latest_response_code=0,
                latest_error=self._unreadable(), queue_full_seen=False,
                queue_full_last_at=None, max_queue_bytes=0, stalled_since=None)
        if self._refused_told is None:
            self._refused_told = st.refused_writes  # refusals before this start are old news
        refused_seen = st.refused_writes > self._refused_told
        self._refused_sending = st.refused_writes
        if answer is None:
            answer = 204 if st.pending_bytes == 0 else 0
        return protocol.ReplicationState(
            store_id=store_id, remaining_bytes=st.pending_bytes,
            latest_response_code=answer if 0 <= answer <= 599 else 0,
            latest_error=(error or None) and error[:512],
            queue_full_seen=refused_seen,
            queue_full_last_at=_iso(st.last_refused),
            max_queue_bytes=max_bytes,
            stalled_since=_iso(held) if self._stalled(st, held) else None)

    def _stalled(self, st: Stats, held: float | None) -> bool:
        """Stalled as a replication is (fleet/dataplane.py): rows waiting with
        somewhere to go, the head not moving for STALL_SECONDS."""
        return bool(st.pending_bytes and held is not None
                    and self.clock() - held >= dataplane.STALL_SECONDS)

    def acknowledged(self) -> None:
        """The heartbeat built by :meth:`replication_state` was answered:
        the refusals it reported reached the lead (until then each heartbeat
        says so again, as a replication's full queue does)."""
        if self._refused_sending is not None:
            self._refused_told = self._refused_sending

    def facts(self) -> dict:
        """What `fleet status` shows of the spool (no secret). ``leftover``
        says this host keeps a store of its own and these rows are what a
        stint without one left: its measurements go to InfluxDB, and this
        is only the tail of them still on their way to the lead."""
        with self._lock:
            out = {"path": self.path, "acked_rows": self.acked_rows,
                   "acked_lines": self.acked_lines, "sent_bytes": self.sent_bytes,
                   "dead_letters_now": self.dead_letters,
                   "last_answer": self.last_answer,
                   "last_answer_at": _iso(self.last_answer_at),
                   "held_since": _iso(self.held_since), "waiting_because": self.last_error}
            if self.leftover:
                out["leftover"] = True
            held = self.held_since
        try:
            st = self.stats()
            max_bytes = self._reader.max_bytes
        except READ_ERRORS:
            out["error"] = self._unreadable()
            return out
        out.update({"pending_rows": st.batches, "pending_lines": st.lines,
                    "pending_bytes": st.pending_bytes, "held_bytes": st.bytes,
                    "max_bytes": max_bytes, "oldest_point": _iso(st.oldest_point),
                    "dead_rows": st.dead_batches, "dead_lines": st.dead_lines,
                    "dead_hours": st.dead_hours,
                    "oldest_dead_point": _iso(st.oldest_dead_point),
                    "refused_writes": st.refused_writes,
                    "last_refused": _iso(st.last_refused),
                    "stalled_since": _iso(held) if self._stalled(st, held) else None})
        return out


class SpoolVerifier:
    """The heartbeat's ``reconcile`` for a probe with no store: the lead
    asks (directive ``reconcile``) as it asks a replicating node, and the
    answer is the spool's watermark, with no hour to count (module
    docstring, "Verified through"). Dead letters are holes the lead lacks
    for good (``unrepairable``), counted in hours as the lead reads them.

    ``unmet``: up to when a store asked for history this probe did not have
    (nodestate.unmet_until). A lead of v2.71.1 or older puts the scope's start
    before that all the same; it gets its scope back as it sent it, and
    `fleet status` here claims nothing from before."""

    def __init__(self, stats: Callable[[], Stats], clock: Callable[[], float] = time.time,
                 unmet: Callable[[str], str | None] = lambda _store_id: None):
        self._stats = stats
        self.clock = clock
        self._unmet = unmet
        self.scope: tuple[str, int] | None = None  # (store id, since)
        self.earlier_elsewhere = False

    def configure(self, d: protocol.Reconcile, applied_store_id: str | None) -> bool:
        if d.store_id != applied_store_id:
            return False
        self.scope = (d.store_id, reconcile.hour_ceil(protocol.parse_time(d.since).timestamp()))
        self.earlier_elsewhere = bool(d.earlier_elsewhere)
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
        """None (nothing said) until scoped, or while the spool cannot be read."""
        if self.scope is None or self.scope[0] != applied_store_id:
            return None
        store_id, since = self.scope
        try:
            st = self._stats()
        except READ_ERRORS:
            return None  # Shipper.replication_state says why
        through = self.watermark(st, since)
        return protocol.ReconcileReport(
            store_id=store_id, since=_iso(since), verified_through=_iso(through),
            counted_through=_iso(through), holes=st.dead_hours, unrepairable=st.dead_hours,
            oldest_hole=(_iso(reconcile.hour_floor(st.oldest_dead_point))
                         if st.oldest_dead_point is not None else None),
            digests=())

    def facts(self) -> dict | None:
        """The ``verified:`` line of `fleet status`, in the ledger's keys;
        ``verified_through`` null until the first hour of the scope settles.
        ``starts_late``: the lead says another lead has what came before."""
        if self.scope is None:
            return None
        store_id, since = self.scope
        unmet = self._unmet(store_id)
        if unmet is not None:
            since = max(since, reconcile.hour_ceil(protocol.parse_time(unmet).timestamp()))
        out = {"store_id": store_id, "since": _iso(since), "spool": True,
               "starts_late": self.earlier_elsewhere,
               "as_of": _iso(self.clock()), "counted_through": None, "missing": 0}
        try:
            st = self._stats()
        except READ_ERRORS:
            out.update(verified_through=None, unrepairable=0,
                       error="the spool cannot be read")
            return out
        through = self.watermark(st, since)
        out.update(verified_through=_iso(through) if through > since else None,
                   unrepairable=st.dead_hours,
                   oldest_hole=(_iso(reconcile.hour_floor(st.oldest_dead_point))
                                if st.oldest_dead_point is not None else None))
        return out
