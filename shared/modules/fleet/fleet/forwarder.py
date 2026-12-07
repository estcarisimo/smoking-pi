"""The forwarder: the node's InfluxDB replicates to it, it sends to the lead.

InfluxDB's replication speaks plain HTTP or server-verified HTTPS, with a
bucket token and no client certificate, and trusts only the CAs it was
started with. Rather than change the node's ``influxdb`` service (a CA
file, an ``SSL_CERT_FILE``, a restart), its remote points at this small
listener inside the ``fleet-agent`` container, on the compose network
(``http://fleet-agent:8186``; nothing publishes the port). Each write the
replication sends is passed to the lead's store route over the agent's own
mutual TLS (the node certificate, the pinned fleet root).

What InfluxDB 2.9.1's replication sends (captured on the staging Pi,
2026-11-28T23:56Z)::

    POST /api/v2/write?bucket=<remoteBucketID>&org=<remoteOrgID> HTTP/1.1
    User-Agent: influxdb-oss-replication/ (linux) Sha/ Date/
    Transfer-Encoding: chunked
    Accept: application/json
    Authorization: Token <the node's write token>
    Content-Encoding: gzip
    Content-Type: text/plain
    Accept-Encoding: gzip

and how each part is handled:

* only ``POST /api/v2/write`` is accepted; anything else is 404 or 405;
* the body comes **chunked, with no Content-Length**, and the lead takes
  only a sized one. So a chunked body is read whole into memory (at most
  MAX_CHUNKED_BYTES, 16 MiB, for one; SPOOL_BUDGET_BYTES, 24 MiB, for all
  at once; within CHUNKED_DEADLINE), then sent with its length. An empty
  body is answered 204 here: there is nothing to store. One POST is one queued local write (InfluxDB's
  ``queue_management.go``: one ``Write`` per scanned entry, no batching),
  tens of KiB for a Pi. A sized body (the seed's) streams through in 64 KiB
  pieces, never held whole. The bytes are never changed (gzip included);
* ``Authorization`` goes through as received (the store checks the node's
  write token). ``bucket`` and ``org`` arrive as ids, as the replication
  was set up; they are replaced anyway by this node's store's, from the
  descriptor, and ``precision`` is passed on only when present;
* ``Accept-Encoding: gzip`` is not passed on: the lead answers plain, and
  the answer goes back without a ``Content-Encoding``;
* every answer has a stated fate (docs/fleet-reference.md, "What happens to a write
  the lead does not take"). InfluxDB's replication honors ``Retry-After``
  **only on 429** (``writer.go``: ``case http.StatusTooManyRequests``);
  every other non-204 answer gets its own backoff, every 3-4 s at first
  (measured), and with ``dropNonRetryableData`` on, a **400 is dropped**
  (that one queued write is skipped). So:

  - to keep a write queued and slow the retries, the forwarder answers
    **429 with Retry-After** (HOLD): when there is nowhere to send, when it
    is busy, for the lead's own refusals other than ``unavailable`` and
    ``internal`` (``revoked`` and ``unauthenticated`` also make the agent
    heartbeat at once), and for InfluxDB-on-the-lead's 401/403/404 (the
    token or bucket gone; the agent asks the lead for a new token). A 503
    with Retry-After from the lead becomes a 429 with the same Retry-After;
  - the lead's InfluxDB's 400 and 422 (the points themselves rejected) go
    back as **400**, which InfluxDB drops: that write is missing from the
    lead's copy, never from the node, counted and shown, rather than
    blocking every later write forever;
  - anything else (204, 5xx, ``internal``) goes back as it came;
* the stores are tried in the agent's lead order (``store_targets``), and
  one that refuses the connection or the TLS handshake is skipped (at most
  CONNECT_TIMEOUT each, CONNECT_BUDGET in all; then the read waits up to
  UPSTREAM_TIMEOUT). Once a body has started toward one, it is not replayed
  to another: a write cut midway is answered by closing the connection,
  which InfluxDB records as ``latestResponseCode 0`` (a network failure)
  and retries, as it would without the forwarder;
* a request turned away here (404, 405, 411, 413, 415, 501) or held because
  it is busy is counted, and `fleet status` shows it: a local refusal
  InfluxDB keeps retrying is never invisible.

The listener serves at most MAX_CONNECTIONS connections at once; one more
is closed before a thread is made for it. It runs in a thread of the agent
process, and nothing it does can block or crash the heartbeat loop: it
holds no lock the loop waits on, it reads the route through a callable that
returns an immutable snapshot, and every error in a request ends that
request only.
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import logging
import os
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Protocol
from urllib.parse import parse_qs, urlencode, urlsplit

from . import protocol, transport
from .transport import Tls, TransportError

log = logging.getLogger("fleet")

WRITE_PATH = "/api/v2/write"
#: The largest write passed on, the store route's own limit. InfluxDB's
#: replication batches are far smaller; a larger body is answered 413.
MAX_BODY_BYTES = protocol.MAX_STORE_BODY_BYTES
#: Pieces the body is streamed in.
CHUNK_BYTES = 64 << 10
#: The largest answer body passed back (an InfluxDB error is a short JSON).
MAX_REPLY_BYTES = 64 << 10
#: Writes in flight at once; one more is answered 429 Retry-After: 5.
MAX_CONCURRENT = 4
#: How the forwarder asks InfluxDB to keep a write queued and come back:
#: 429 with Retry-After. InfluxDB 2.9's replication honors Retry-After on
#: 429 only (replications/remotewrite/writer.go, ``case
#: http.StatusTooManyRequests``); any other non-204 answer, 503 included,
#: gets its own backoff (every 3-4 s at first, measured on the staging Pi
#: 2026-11-28T23:56Z; a 429 was waited out, 2026-11-29T00:12Z) and the
#: Retry-After is ignored. 429 is never dropped.
HOLD = 429
#: InfluxDB's replication sends its body chunked, with no Content-Length
#: (captured on the staging Pi, 2026-11-28T23:56Z); the lead takes only a
#: sized body. So a chunked
#: body is read whole, in memory, before it is sent: at most MAX_CHUNKED_BYTES
#: for one write and SPOOL_BUDGET_BYTES for all of them at once (one more
#: is answered HOLD, Retry-After: 5). A replication sends one queued write
#: at a time, each one local write as InfluxDB took it
#: (replications/internal/queue_management.go, one ``Write`` per scanned
#: entry; no batch cap), so in practice this is one exporter cycle's
#: points, tens of KiB. The container stays read_only: nothing is spooled
#: to disk.
SPOOL_BUDGET_BYTES = 24 << 20
#: The largest chunked write taken: far above a replication write (one
#: local write, tens of KiB on a Pi) and below the lead's 32 MiB, because a
#: chunked body is held in memory in a container with no memory limit.
#: A larger one is refused (413), counted and shown; InfluxDB retries it
#: and it blocks the queue behind it (docs/fleet.md, "What `fleet status` shows on a probe", `turned away:`).
MAX_CHUNKED_BYTES = 16 << 20
#: A chunked body must arrive whole within this long (the lead's own
#: deadline for a body), whatever the pace of each read; trailers are at
#: most this many lines.
CHUNKED_DEADLINE = 120.0
MAX_TRAILER_LINES = 16
#: A body the forwarder refuses is still read to its end, so the refusal is
#: not lost to a reset (a socket closed over unread bytes sends RST): at
#: most this many bytes, within CHUNKED_DEADLINE (the listener's own timer
#: enforces it across every read). A larger body is closed unanswered,
#: counted as cut.
DRAIN_MAX_BYTES = 64 << 20
#: A chunk-size line longer than this is not HTTP.
_CHUNK_LINE = 1024
#: Seconds InfluxDB is asked to wait when there is nowhere to send.
RETRY_AFTER_NOWHERE = 60
RETRY_AFTER_BUSY = 5
#: The answers the forwarder makes itself to a request it does not take
#: (counted as ``local_refused`` and shown in `fleet status`).
LOCAL_REFUSALS = (404, 405, 411, 413, 415, 501)
#: The lead's own refusals that mean "this node may not write".
STOP_CODES = ("revoked", "unauthenticated")
#: The lead's refusals passed on to InfluxDB as they came (it retries them).
PASS_CODES = ("unavailable", "internal")
#: Every other refusal is held: InfluxDB gets HOLD (429) with this Retry-After
#: and keeps the write queued. ``bad_request`` is the shortest: the lead
#: also answers it for a body cut short in transit, which the next try
#: fixes; a real rejection (a write that is not this node's) then shows in
#: `fleet status` and costs one try in this many seconds, never data.
RETRY_AFTER_HELD = {"revoked": 60, "unauthenticated": 60, "bad_request": 15,
                    "too_large": 60}
#: Waiting for the lead's answer: longer than the lead's own wait on its
#: InfluxDB (30 s), so the lead's answer, not our timeout, decides.
UPSTREAM_TIMEOUT = 45.0
#: Opening a connection (TCP and TLS) to one lead, and to all of them in
#: turn: a lead that drops packets costs this, not the read timeout, and
#: never holds a slot for long.
CONNECT_TIMEOUT = 8.0
CONNECT_BUDGET = 20.0
#: Connections the listener serves at once; one more is closed unanswered
#: (counted, logged, and recorded as answered 0), so no flood of
#: connections makes threads. Every answer closes its connection
#: (``Connection: close``): InfluxDB 2.9's replication opens a new
#: connection for each queued write and leaves it open after the answer,
#: and a kept-alive connection would hold a thread here for CLIENT_TIMEOUT.
#: That is what stalled a probe for hours from 2026-11-30 21:15 UTC
#: (docs/fleet-reference.md, "The forwarder's connections"): with the cap
#: at 16 and kept-alive connections, more than 16 queued writes meant each
#: drain got 16 through, the next was closed unanswered, and InfluxDB, which
#: rewinds its queue when any write of a drain fails, sent the same writes
#: again, forever.
MAX_CONNECTIONS = 64
#: InfluxDB's own answers (no X-Fleet-Refused) that say this node's token
#: or bucket is gone on the lead: held (429, 60 s) like the lead's refusals,
#: and the agent asks the lead for a fresh token (it stops reporting the
#: store, which makes the lead issue one; the update is in place).
UPSTREAM_HELD = (401, 403, 404)
RETRY_AFTER_UPSTREAM = 60
#: InfluxDB's own answers that reject the points themselves (malformed, or
#: a partial write whose valid points are already stored): retrying cannot
#: help and, held, would block every later write behind it. They go back
#: as 400, which the replication (dropNonRetryableData on) drops: that one
#: batch is missing from the lead's copy, never from the node, and it is
#: counted and shown.
UPSTREAM_REJECTED = (400, 422)
CLIENT_TIMEOUT = 30.0
_PRECISIONS = ("ns", "us", "ms", "s")
_PASS_HEADERS = ("Authorization", "Content-Type", "Content-Encoding")
_ENCODINGS = ("", "identity", "gzip")


@dataclass(frozen=True)
class Route:
    """Where writes go now: store base URLs in order, the TLS to use, and
    the store's org and bucket (the only ones a write may reach)."""

    targets: tuple[str, ...]
    tls: Tls
    org_id: str
    bucket_id: str


@dataclass(frozen=True)
class Nowhere:
    """Why there is no route (a literal sentence, sent in the 429's body)."""

    why: str


@dataclass(frozen=True)
class Reply:
    status: int
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes = b""
    #: Close the client connection without an answer (a network failure).
    abort: bool = False
    #: When the answer was held or rewritten: the status the store gave.
    upstream_status: int | None = None
    #: The request's body was read to its end (a chunked one, which the
    #: listener cannot measure itself): the connection may be kept.
    consumed: bool = False


ABORT = Reply(0, abort=True)


class _BodyCut(Exception):
    def __init__(self, held: int = 0):
        self.held = held


class _Busy(_BodyCut):
    pass


class _TooLarge(_BodyCut):
    pass


def store_targets(store_url: str, lead_order: list[str]) -> tuple[str, ...]:
    """The store URL first; then, when it lives under one of the leads'
    base URLs (a store served by a lead), the same path under each other
    lead, in the agent's lead order. A store elsewhere has no failover."""
    store_url = store_url.rstrip("/")
    out = [store_url]
    for base in lead_order:
        base = base.rstrip("/")
        if store_url == base or store_url.startswith(base + "/"):
            suffix = store_url[len(base):]
            for other in lead_order:
                candidate = other.rstrip("/") + suffix
                if candidate not in out:
                    out.append(candidate)
            break
    return tuple(out)


def _json_reply(status: int, message: str, retry_after: int | None = None) -> Reply:
    headers = [("Content-Type", "application/json")]
    if retry_after is not None:
        headers.append(("Retry-After", str(retry_after)))
    code = {404: "not found", 405: "method not allowed", 411: "length required",
            413: "request too large", 415: "unsupported media type",
            429: "unavailable", 501: "not implemented",
            503: "unavailable"}.get(status, "invalid")
    return Reply(status, tuple(headers), json.dumps({"code": code, "message": message}).encode())


# ---------------------------------------------------------------------------
# Upstream: one HTTPS connection to a store, opened before the body is read
# ---------------------------------------------------------------------------


class Conn(Protocol):
    def putrequest(self, method: str, url: str, skip_host: bool = False,
                   skip_accept_encoding: bool = False) -> None: ...
    def putheader(self, header: str, *values: str) -> None: ...
    def endheaders(self) -> None: ...
    def send(self, data: bytes) -> None: ...
    def getresponse(self) -> http.client.HTTPResponse: ...
    def close(self) -> None: ...


class Upstream(Protocol):
    def connect(self, base_url: str, tls: Tls) -> tuple[Conn, str]:
        """An open connection (TCP + TLS done) and the base path. Raises
        TransportError when the store cannot be reached."""


class HttpsUpstream:
    """http.client over the agent's mTLS context (transport.context): the
    pinned root as the only trust anchor, hostname checked, the node's
    chain presented. The context is rebuilt when a file changes (renewal)."""

    def __init__(self, timeout: float = UPSTREAM_TIMEOUT,
                 connect_timeout: float = CONNECT_TIMEOUT):
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self._lock = threading.Lock()
        self._cached: tuple[tuple, ssl.SSLContext] | None = None

    def _context(self, tls: Tls) -> ssl.SSLContext:
        def stamp(p):
            try:
                return (str(p), os.stat(p).st_mtime_ns) if p is not None else None
            except OSError:
                return (str(p), None)
        key = (stamp(tls.root), stamp(tls.chain), stamp(tls.key))
        with self._lock:
            if self._cached is not None and self._cached[0] == key:
                return self._cached[1]
        ctx = transport.context(tls)
        with self._lock:
            self._cached = (key, ctx)
        return ctx

    def connect(self, base_url: str, tls: Tls) -> tuple[Conn, str]:
        parts = urlsplit(base_url)
        try:
            ctx = self._context(tls)
            conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443,
                                               context=ctx, timeout=self.connect_timeout)
        except (OSError, ValueError, ssl.SSLError):
            raise TransportError("local_credentials") from None
        try:
            conn.connect()
            conn.sock.settimeout(self.timeout)
            transport.check_pins(conn.sock, tls)
        except TransportError:
            conn.close()
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException) as err:
            conn.close()
            raise TransportError(transport.failure_kind(err)) from None
        return conn, parts.path.rstrip("/")


# ---------------------------------------------------------------------------
# The forwarding itself, without any socket of its own (tests drive it)
# ---------------------------------------------------------------------------


@dataclass
class Stats:
    """What `fleet status` shows about the forwarder (no secret)."""

    forwarded: int = 0
    refused: int = 0
    unreachable: int = 0
    #: The lead's answer (its HTTP status) to the last write that reached it.
    last_lead_status: int | None = None
    last_at: float | None = None
    last_store: str | None = None
    #: Per store URL (one per address of the lead in the current route),
    #: when it last answered a write, since the agent started (in memory
    #: only): `fleet status` tells an address that stopped answering from
    #: one that has not answered here since the agent started.
    store_answered_at: dict[str, float] = field(default_factory=dict)
    #: Writes in a row that got through to no address (none could be
    #: reached, or the one reached cut the write); 0 once one is answered.
    #: `fleet status` calls the lead unreachable only after a few.
    unreachable_streak: int = 0
    #: The lead's last own refusal (X-Fleet-Refused) and when.
    last_refused: str | None = None
    last_refused_at: float | None = None
    #: When the lead last took a write (a 2xx without a refusal): a refusal
    #: older than this is past, and `fleet status` shows it as recovered.
    last_accepted_at: float | None = None
    #: InfluxDB-on-the-lead's last held answer (UPSTREAM_HELD) and when.
    upstream_refused: int | None = None
    upstream_refused_at: float | None = None
    #: Batches the lead's InfluxDB rejected as content (UPSTREAM_REJECTED).
    rejected: int = 0
    rejected_last_at: float | None = None
    #: Writes InfluxDB (the node's) stopped sending mid-body, or sent with a
    #: chunked framing that could not be read, and when the last one was.
    cut_by_influxdb: int = 0
    last_cut_at: float | None = None
    #: When no lead could be reached, or a write to one was cut, last.
    last_unreachable_at: float | None = None
    #: What the forwarder answered this node's InfluxDB last (0: closed the
    #: connection without an answer), and when.
    last_answer: int | None = None
    last_answer_at: float | None = None
    #: Requests the forwarder turned away itself (LOCAL_REFUSALS), the last
    #: status and when; and writes asked to come back because it was busy.
    local_refused: int = 0
    last_local_status: int | None = None
    last_local_at: float | None = None
    busy: int = 0
    #: Connections closed unanswered because MAX_CONNECTIONS were open.
    saturated: int = 0
    last_saturated_at: float | None = None
    #: Bodies read and discarded so a refusal reaches InfluxDB intact (a
    #: socket closed with unread bytes is reset, and the answer lost).
    drained: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def as_dict(self) -> dict:
        with self.lock:
            return {"forwarded": self.forwarded, "refused": self.refused,
                    "unreachable": self.unreachable, "last_lead_status": self.last_lead_status,
                    "last_at": self.last_at, "last_store": self.last_store,
                    "store_answered_at": dict(self.store_answered_at),
                    "unreachable_streak": self.unreachable_streak,
                    "last_refused": self.last_refused,
                    "last_refused_at": self.last_refused_at,
                    "last_accepted_at": self.last_accepted_at,
                    "upstream_refused": self.upstream_refused,
                    "upstream_refused_at": self.upstream_refused_at,
                    "rejected": self.rejected, "rejected_last_at": self.rejected_last_at,
                    "cut_by_influxdb": self.cut_by_influxdb,
                    "last_cut_at": self.last_cut_at,
                    "last_unreachable_at": self.last_unreachable_at,
                    "last_answer": self.last_answer, "last_answer_at": self.last_answer_at,
                    "local_refused": self.local_refused,
                    "last_local_status": self.last_local_status,
                    "last_local_at": self.last_local_at, "busy": self.busy,
                    "saturated": self.saturated, "last_saturated_at": self.last_saturated_at,
                    "drained": self.drained}


class Forwarder:
    def __init__(self, route: Callable[[], Route | Nowhere], upstream: Upstream | None = None,
                 clock: Callable[[], float] = time.time,
                 on_refused: Callable[[str], None] | None = None,
                 on_token_refused: Callable[[int], None] | None = None,
                 monotonic: Callable[[], float] = time.monotonic):
        self.route = route
        self.on_refused = on_refused or (lambda code: None)
        self.on_token_refused = on_token_refused or (lambda status: None)
        self.monotonic = monotonic
        self.upstream = upstream or HttpsUpstream()
        self.clock = clock
        self.stats = Stats()
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT)
        self._spooled = 0
        self._spool_lock = threading.Lock()
        self._said: dict[str, float] = {}
        self._said_lock = threading.Lock()

    def _say(self, kind: str, fmt: str, *args) -> None:
        now = self.clock()
        with self._said_lock:
            if kind in self._said and now - self._said[kind] < 3600:
                return
            if len(self._said) >= 64:
                self._said.clear()
            self._said[kind] = now
        log.warning(fmt, *args)

    def _count(self, **changes) -> None:
        with self.stats.lock:
            for k, v in changes.items():
                if k in ("forwarded", "refused", "unreachable", "unreachable_streak",
                         "rejected", "cut_by_influxdb",
                         "local_refused", "busy", "saturated", "drained"):
                    setattr(self.stats, k, getattr(self.stats, k) + v)
                else:
                    setattr(self.stats, k, v)

    def _local(self, status: int, message: str) -> Reply:
        """A request turned away here: counted and shown, never silent (a
        local refusal InfluxDB keeps retrying must be visible)."""
        self._count(local_refused=1, last_local_status=status, last_local_at=self.clock())
        self._say(f"local:{status}", "forwarder: a request from this node's InfluxDB was "
                  "turned away (%d): %s", status, message)
        return _json_reply(status, message)

    def saturated(self) -> None:
        """A connection closed unanswered: every slot was taken. Counted,
        logged (once an hour), and recorded as the last answer (0)."""
        self._count(saturated=1, last_saturated_at=self.clock(), last_answer=0,
                    last_answer_at=self.clock())
        self._say("saturated", "forwarder: %d connections were open at once, so one from "
                  "this node's InfluxDB was closed unanswered; InfluxDB retries it",
                  MAX_CONNECTIONS)

    def drain(self, readline, read, chunked: bool, length: int | None) -> bool:
        """Read and discard a request body the answer did not need (it was
        not read at all: a refusal before any of it), so the answer is not
        lost to a reset: at most DRAIN_MAX_BYTES, within CHUNKED_DEADLINE
        (the listener's timer enforces it, whatever each read does). False
        when it could not be (too large, cut, too slow)."""
        try:
            if chunked:
                deadline = self.monotonic() + CHUNKED_DEADLINE
                total = 0
                while True:
                    if self.monotonic() > deadline:
                        return False
                    line = readline(_CHUNK_LINE + 1)
                    if not line.endswith(b"\n"):
                        return False
                    size_text = line.split(b";", 1)[0].strip()
                    if not size_text or not all(c in b"0123456789abcdefABCDEF"
                                                for c in size_text):
                        return False
                    size = int(size_text, 16)
                    if size == 0:
                        for _ in range(MAX_TRAILER_LINES + 1):
                            t = readline(_CHUNK_LINE + 1)
                            if t in (b"\r\n", b"\n"):
                                self._count(drained=1)
                                return True
                            if not t.endswith(b"\n"):
                                return False
                        return False
                    total += size
                    if total > DRAIN_MAX_BYTES:
                        return False
                    left = size + 2  # the chunk and its CRLF
                    while left:
                        if self.monotonic() > deadline:
                            return False
                        piece = read(min(CHUNK_BYTES, left))
                        if not piece:
                            return False
                        left -= len(piece)
            if length is None or length > DRAIN_MAX_BYTES:
                return False
            left = length
            while left:
                piece = read(min(CHUNK_BYTES, left))
                if not piece:
                    return False
                left -= len(piece)
            self._count(drained=1)
            return True
        except OSError:
            return False

    def _take(self, n: int) -> bool:
        with self._spool_lock:
            if self._spooled + n > SPOOL_BUDGET_BYTES:
                return False
            self._spooled += n
            return True

    def _give(self, n: int) -> None:
        with self._spool_lock:
            self._spooled -= n

    def handle(self, method: str, target: str, headers, body) -> Reply:
        """One request (see :meth:`_handle`); what was answered is recorded."""
        reply = self._handle(method, target, headers, body)
        self._count(last_answer=0 if reply.abort else reply.status,
                    last_answer_at=self.clock())
        return reply

    def _handle(self, method: str, target: str, headers, body) -> Reply:
        """One request: ``target`` the request line's path and query,
        ``headers`` case-insensitive (http.client.HTTPMessage), ``body`` the
        request's body as a binary file (``read``, and ``readline`` for a
        chunked one), or a ``read(n)`` callable for a sized one."""
        read = body.read if hasattr(body, "read") else body
        readline = getattr(body, "readline", None)
        parts = urlsplit(target)
        if parts.path != WRITE_PATH:
            return self._local(404, "the fleet forwarder only accepts InfluxDB writes")
        if method != "POST":
            return self._local(405, "the fleet forwarder only accepts POST /api/v2/write")
        get_all = getattr(headers, "get_all", None)
        encodings = (get_all("Transfer-Encoding") if get_all else None) or (
            [headers["Transfer-Encoding"]] if headers.get("Transfer-Encoding") else [])
        if len(encodings) > 1:
            return self._local(501, "a write has one Transfer-Encoding")
        transfer = (encodings[0] if encodings else "").strip().lower()
        # Chunked wins over a Content-Length (RFC 9112, 6.3); anything else
        # but exactly "chunked" is not read.
        chunked = transfer == "chunked"
        if transfer and not chunked:
            return self._local(501, "a write is sized or chunked")
        length = None
        if not chunked:
            length_text = headers.get("Content-Length")
            if (length_text is None or not length_text.isascii()
                    or not length_text.isdigit()):
                return self._local(411, "a write must say its Content-Length or be chunked")
            length = int(length_text)
            if length > MAX_BODY_BYTES:
                return self._local(413, f"a write above {MAX_BODY_BYTES} bytes is not "
                                   "forwarded")
        elif readline is None:
            return self._local(411, "a chunked write needs a readable body")
        encoding = (headers.get("Content-Encoding") or "").strip().lower()
        if encoding not in _ENCODINGS:
            return self._local(415, "a write is plain or gzip")
        route = self.route()
        if isinstance(route, Nowhere):
            self._count(refused=1)
            self._say("nowhere:" + route.why, "forwarder: a write was kept queued in "
                      "InfluxDB (%d, retry in %d s): %s", HOLD, RETRY_AFTER_NOWHERE, route.why)
            return _json_reply(HOLD, "fleet agent: " + route.why + "; the data stays queued "
                               "on this node", RETRY_AFTER_NOWHERE)
        if not self._slots.acquire(blocking=False):
            self._count(busy=1)
            return _json_reply(HOLD, "fleet agent: busy, retry shortly", RETRY_AFTER_BUSY)
        held = 0
        try:
            if not chunked:
                if length == 0:  # nothing to store: done, without asking the lead
                    return Reply(204)
                return self._send(route, parts.query, headers, length, read)
            pieces: list[bytes] = []
            try:
                held = self._dechunk(readline, read, pieces)
            except _Busy as busy:
                # The rest of the body was read and discarded (_dechunk).
                held = busy.held
                self._count(busy=1)
                return dataclasses.replace(
                    _json_reply(HOLD, "fleet agent: busy, retry shortly", RETRY_AFTER_BUSY),
                    consumed=True)
            except _TooLarge as big:
                held = big.held
                return dataclasses.replace(
                    self._local(413, f"a chunked write above {MAX_CHUNKED_BYTES} bytes is "
                                "not forwarded"), consumed=True)
            except _BodyCut as cut:
                held = cut.held
                self._count(cut_by_influxdb=1, last_cut_at=self.clock())
                return ABORT
            if held == 0:  # an empty chunked body: nothing to store
                return Reply(204, consumed=True)
            feed = iter(pieces)
            reply = self._send(route, parts.query, headers, held,
                               lambda n: next(feed, b""))
            return dataclasses.replace(reply, consumed=True)
        finally:
            if held:
                self._give(held)
            self._slots.release()

    def _dechunk(self, readline, read, pieces: list[bytes]) -> int:
        """Read a chunked body whole into ``pieces`` (each at most
        CHUNK_BYTES), charged to the spool budget as the bytes arrive, within
        CHUNKED_DEADLINE; its size.

        When it has to be refused on the way (the spool budget is spent, or
        it is above MAX_CHUNKED_BYTES), what was kept is given back and the
        rest is still read, and discarded, to the body's end (at most
        DRAIN_MAX_BYTES): then _Busy or _TooLarge, and the refusal goes out
        over a fully read request. _BodyCut: it could not be read to its
        end (cut, malformed, too slow, or beyond DRAIN_MAX_BYTES)."""
        total = 0
        seen = 0
        refusal: type[_BodyCut] | None = None
        deadline = self.monotonic() + CHUNKED_DEADLINE

        def in_time():
            if self.monotonic() > deadline:
                raise _BodyCut(total)

        def refuse(kind: type[_BodyCut]) -> None:
            nonlocal total, refusal
            refusal = kind
            pieces.clear()
            self._give(total)
            total = 0
        try:
            while True:
                in_time()
                line = readline(_CHUNK_LINE + 1)
                if not line.endswith(b"\n") or len(line) > _CHUNK_LINE:
                    raise _BodyCut(total)
                size_text = line.split(b";", 1)[0].strip()
                if not size_text or not all(c in b"0123456789abcdefABCDEF"
                                            for c in size_text):
                    raise _BodyCut(total)
                size = int(size_text, 16)
                if size == 0:
                    for _ in range(MAX_TRAILER_LINES + 1):  # trailers, to the blank line
                        in_time()
                        t = readline(_CHUNK_LINE + 1)
                        if t in (b"\r\n", b"\n"):
                            if refusal is not None:
                                raise refusal(total)
                            return total
                        if not t.endswith(b"\n"):
                            raise _BodyCut(total)
                    raise _BodyCut(total)
                if refusal is None and total + size > MAX_CHUNKED_BYTES:
                    refuse(_TooLarge)
                left = size
                while left:
                    in_time()
                    piece = read(min(CHUNK_BYTES, left))
                    if not piece:
                        raise _BodyCut(total)
                    seen += len(piece)
                    if seen > DRAIN_MAX_BYTES:
                        raise _BodyCut(total)
                    left -= len(piece)
                    if refusal is None and not self._take(len(piece)):
                        refuse(_Busy)
                    if refusal is None:
                        total += len(piece)
                        pieces.append(piece)
                if read(2) != b"\r\n":
                    raise _BodyCut(total)
        except OSError:
            raise _BodyCut(total) from None

    def _send(self, route: Route, query: str, headers, length: int,
              body: Callable[[int], bytes]) -> Reply:
        conn = base_path = target = None
        budget = self.monotonic() + CONNECT_BUDGET
        for url in route.targets:
            if self.monotonic() >= budget:
                break
            try:
                conn, base_path = self.upstream.connect(url, route.tls)
                target = url
                break
            except TransportError as err:
                self._say(f"connect:{url}:{err.reason}",
                          "forwarder: store %s cannot be reached (%s)", url, err.reason)
        if conn is None:
            self._count(unreachable=1, unreachable_streak=1, last_unreachable_at=self.clock())
            return ABORT
        precision = (parse_qs(query).get("precision") or [""])[0]
        q = {"org": route.org_id, "bucket": route.bucket_id}
        if precision in _PRECISIONS:
            q["precision"] = precision
        try:
            conn.putrequest("POST", f"{base_path}{WRITE_PATH}?{urlencode(q)}")
            for name in _PASS_HEADERS:
                value = headers.get(name)
                if value is not None:
                    conn.putheader(name, value)
            conn.putheader("Content-Length", str(length))
            conn.putheader("User-Agent", "smoking-pi-fleet-forwarder")
            conn.endheaders()
            left = length
            while left:
                try:
                    piece = body(min(CHUNK_BYTES, left))
                except OSError:
                    piece = b""
                if not piece:  # InfluxDB (this node's) went away mid-body
                    self._count(cut_by_influxdb=1, last_cut_at=self.clock())
                    return ABORT
                conn.send(piece)
                left -= len(piece)
            resp = conn.getresponse()
            data = resp.read(MAX_REPLY_BYTES)
            out_headers = tuple((k, v) for k in ("Content-Type", "Retry-After")
                                if (v := resp.getheader(k)) is not None)
            now = self.clock()
            self._count(forwarded=1, last_lead_status=resp.status, last_at=now,
                        last_store=target)
            with self.stats.lock:
                # Only the current route's addresses: one the lead dropped
                # goes, so the record stays as small as the lead list.
                seen = {url: at for url, at in self.stats.store_answered_at.items()
                        if url in route.targets}
                seen[target] = now
                self.stats.store_answered_at = seen
                self.stats.unreachable_streak = 0
            refused = resp.getheader(protocol.STORE_REFUSED_HEADER)
            if refused is None and 200 <= resp.status < 300:
                self._count(last_accepted_at=self.clock())
            if refused is not None:
                code = refused if refused in protocol.ERROR_STATUS else "internal"
                self._count(last_refused=code, last_refused_at=self.clock())
                self._say(f"refused:{code}", "forwarder: the lead at %s refused this node's "
                          "writes ('%s', HTTP %d)", target, code, resp.status)
                if code not in PASS_CODES:
                    if code in STOP_CODES:
                        self.on_refused(code)
                    return _json_reply(HOLD, f"fleet agent: the lead refused this node's "
                                       f"writes ('{code}'); the data stays queued on this "
                                       "node", RETRY_AFTER_HELD.get(code, RETRY_AFTER_NOWHERE))
            if resp.status in UPSTREAM_HELD:
                self._count(upstream_refused=resp.status, upstream_refused_at=self.clock())
                self._say(f"upstream:{resp.status}", "forwarder: the lead's InfluxDB refused "
                          "this node's write token or bucket (HTTP %d); writes stay queued "
                          "and the agent asks the lead for a new token", resp.status)
                self.on_token_refused(resp.status)
                reply = _json_reply(HOLD, "fleet agent: the lead's InfluxDB refused this "
                                    f"node's token or bucket (HTTP {resp.status}); the data "
                                    "stays queued on this node until the lead sends a new "
                                    "token", RETRY_AFTER_UPSTREAM)
                return Reply(reply.status, reply.headers, reply.body,
                             upstream_status=resp.status)
            if resp.status in UPSTREAM_REJECTED:
                self._count(rejected=1, rejected_last_at=self.clock())
                self._say("rejected", "forwarder: the lead's InfluxDB rejected a batch of "
                          "this node's points as invalid (HTTP %d); InfluxDB skips that "
                          "batch for the lead's copy (it stays on this node)", resp.status)
                return Reply(400, out_headers, data, upstream_status=resp.status)
            if resp.status == 503 and resp.getheader("Retry-After") is not None:
                # 'unavailable' from the lead, or its InfluxDB busy: InfluxDB
                # honors Retry-After only on 429.
                return Reply(HOLD, out_headers, data, upstream_status=503)
            return Reply(resp.status, out_headers, data)
        except (OSError, ssl.SSLError, http.client.HTTPException) as err:
            self._count(unreachable=1, unreachable_streak=1, last_unreachable_at=self.clock())
            self._say(f"send:{target}:{transport.failure_kind(err)}",
                      "forwarder: a write to %s was cut (%s); InfluxDB retries it", target,
                      transport.failure_kind(err))
            return ABORT
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# The listener
# ---------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "smoking-pi-fleet-forwarder"
    sys_version = ""
    timeout = CLIENT_TIMEOUT
    forwarder: Forwarder  # set on the subclass serve() makes

    def _any(self) -> None:
        got = [0]
        # The body (and any drain of it) has CHUNKED_DEADLINE in all, enforced
        # here whatever each read does: the socket's own timeout restarts at
        # every byte, so a peer trickling one byte under it could otherwise
        # hold this thread for as long as it likes. Past the deadline a read
        # in progress is cut (the read side shut) and any later one refused.
        deadline = time.monotonic() + CHUNKED_DEADLINE
        reading = [False]

        def expire() -> None:
            if reading[0]:
                try:
                    self.connection.shutdown(socket.SHUT_RD)
                except OSError:
                    pass

        timer = threading.Timer(CHUNKED_DEADLINE, expire)
        timer.daemon = True
        timer.start()

        def guarded(fn, n: int) -> bytes:
            reading[0] = True  # before the check: a timer firing now cuts it
            try:
                if time.monotonic() > deadline:
                    raise TimeoutError("request body deadline")
                data = fn(n)
            finally:
                reading[0] = False
            got[0] += len(data)
            return data

        def read(n: int) -> bytes:
            return guarded(self.rfile.read, n)

        def readline(n: int) -> bytes:
            return guarded(self.rfile.readline, n)

        try:
            self._answer(read, readline, got)
        finally:
            timer.cancel()

    def _answer(self, read, readline, got) -> None:
        reader = type("Body", (), {"read": staticmethod(read),
                                   "readline": staticmethod(readline)})()
        reply = self.forwarder.handle(self.command, self.path, self.headers, reader)
        # One request per connection: InfluxDB's replication opens a new one
        # for every write and would leave this one idle, holding a thread
        # (MAX_CONNECTIONS). Closing after the answer frees it at once.
        self.close_connection = True
        if reply.abort:
            return
        declared = self.headers.get("Content-Length") or "0"
        chunked = (self.headers.get("Transfer-Encoding") or "").strip().lower() == "chunked"
        sized = (declared.isascii() and declared.isdigit()) and not chunked
        if not reply.consumed and not (sized and int(declared) == got[0]):
            # The body was not read (a refusal): read it now, so closing does
            # not reset the connection under the answer, which InfluxDB would
            # then never see.
            self.forwarder.drain(readline, read, chunked,
                                 int(declared) - got[0] if sized else None)
        self.send_response(reply.status)
        for k, v in reply.headers:
            self.send_header(k, v)
        if reply.status != 204:  # a 204 has no Content-Length (RFC 9110, 8.6)
            self.send_header("Content-Length", str(len(reply.body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if reply.status != 204:
            self.wfile.write(reply.body)

    do_POST = do_GET = do_PUT = do_DELETE = do_PATCH = do_HEAD = _any

    def log_message(self, format, *args):  # noqa: A002 - the stdlib's name
        pass  # one line per write would be the retry storm's log volume


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False

    def __init__(self, *args, **kwargs):
        self._conns = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._errors, self._errors_said = 0, -60.0
        self._errors_lock = threading.Lock()
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        # Before a thread exists: past MAX_CONNECTIONS the connection is
        # closed unanswered, and InfluxDB retries it.
        if not self._conns.acquire(blocking=False):
            forwarder = getattr(getattr(self, "RequestHandlerClass", None), "forwarder", None)
            if forwarder is not None:
                forwarder.saturated()
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._conns.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conns.release()

    def handle_error(self, request, client_address):
        # Counted, and said at most once a minute (64 connections at once
        # could otherwise flood the log).
        now = time.monotonic()
        with self._errors_lock:
            self._errors += 1
            if now - self._errors_said < 60:
                return
            count, self._errors, self._errors_said = self._errors, 0, now
        log.warning("forwarder: %d request(s) failed on their connection (connection "
                    "errors; InfluxDB retries them)", count)


def serve(forwarder: Forwarder, host: str = "0.0.0.0", port: int = 8186,
          stop: threading.Event | None = None) -> threading.Thread:
    """Listen in a daemon thread; ``stop`` shuts the listener down."""
    handler = type("BoundHandler", (Handler,), {"forwarder": forwarder})
    server = _Server((host, port), handler)
    thread = threading.Thread(target=server.serve_forever, name="fleet-forwarder",
                              kwargs={"poll_interval": 1.0}, daemon=True)
    thread.start()
    if stop is not None:
        def _watch():
            stop.wait()
            server.shutdown()
            server.server_close()
        threading.Thread(target=_watch, name="fleet-forwarder-stop", daemon=True).start()
    log.info("forwarder listening on port %d (the compose network only)", port)
    return thread

