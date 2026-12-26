"""The lead's HTTP service: the routes of :mod:`fleet.protocol`, as WSGI.

``GET /fleet/root`` and ``POST /fleet/enroll`` need no client certificate
(enrollment is authenticated by the join token); heartbeat, renew and leave
need one: verified against the fleet root in the TLS handshake (gunicorn,
``ssl.CERT_OPTIONAL``, see :mod:`fleet.server`), then looked up here, on
every request, by its SHA-256 in the registry, where revocation lives.

The store route (:meth:`LeadService.store_write`) is the data plane: a
node's replication writes, forwarded by its agent over the same mTLS,
passed on to the lead's InfluxDB (:mod:`fleet.store`).

Every answer that is not 2xx is a protocol ``ErrorResponse`` (except what
InfluxDB answers on the store route, passed on as it came) whose message
is the code's fixed sentence (``protocol.error``); what went wrong is logged
under the response's ``error_id``, as a literal string. Nothing a node sent
is echoed into a log except ids the protocol validated, and the join token
only ever exists here as a ``Secret``.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import logging
import math
import re
import secrets
import socket
import sqlite3
import threading
import time
import zlib
from dataclasses import dataclass, replace
from typing import Any, Callable
from urllib.parse import parse_qs

from cryptography import x509

from . import differences, pki, protocol, reconcile, roster, settings, statefile, stepdown
from . import registry as registry_mod
from .history import UNKNOWN_BUCKET, History, Later, TooLarge
from .registry import Registry
from .store import Store
from .transport import HttpsTransport, Transport

log = logging.getLogger("fleet.lead")

#: The lead nudges a node to renew (``renew_now``) when the certificate it
#: presents has less than this left; the agent renews on its own from 2/3
#: of the lifetime (30 days left), so this is the backstop.
RENEW_NUDGE = dt.timedelta(days=20)

_REASONS = {200: "OK", 204: "No Content", 400: "Bad Request", 401: "Unauthorized",
            403: "Forbidden", 404: "Not Found", 409: "Conflict", 413: "Content Too Large",
            421: "Misdirected Request", 422: "Unprocessable Entity",
            429: "Too Many Requests", 500: "Internal Server Error",
            502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout"}

#: Store writes passed to InfluxDB at once; one more is answered
#: ``unavailable`` (retried by the node), so writes never take every thread
#: the heartbeats need.
STORE_CONCURRENCY = 4
#: Reading the node's body: at most this many seconds waiting for the next
#: bytes, and this many for the whole body. gunicorn's gthread worker reads
#: from a blocking socket with no timeout, so without these a node that
#: sends its headers and stalls would hold a STORE_CONCURRENCY slot (and a
#: thread) until the lead restarts. (InfluxDB's side: store.WRITE_TIMEOUT.)
STORE_READ_TIMEOUT = 15
STORE_BODY_DEADLINE = 120
#: What a store refusal of each kind asks the node to wait, seconds.
STORE_RETRY_AFTER = {"busy": 5, "influx": 10, "stalled": 10, "no_store": 300,
                     "not_lead": 60}
#: The most a gzip body may inflate to (InfluxDB is not relied on to bound
#: it); counted as the body streams through, never held in memory.
MAX_STORE_DECODED_BYTES = 256 * 1024 * 1024
#: Bytes read from the node, and sent on, at a time.
STORE_CHUNK = 64 * 1024
#: The answer headers of InfluxDB passed back to the node (the replication
#: reads the status, and Retry-After on 429/503).
STORE_PASSED_HEADERS = ("Content-Type", "Retry-After", "X-Platform-Error-Code",
                        "X-Influxdb-Version", "X-Influxdb-Build")
#: A refusal of one kind for one node is logged once per this many seconds
#: (a revoked node's replication retries several times a second).
STORE_LOG_EVERY = 60
#: What a lead reads of the history is logged once per this long per bucket.
HISTORY_LOG_EVERY = 3600
#: How long a lead goes by what the fleet's leads told it of each other.
LEADS_FRESH_SECONDS = 30
_PRECISIONS = ("ns", "us", "ms", "s")
_AUTH = re.compile(r"Token [A-Za-z0-9_=+/.-]{16,256}", re.ASCII)
_QUERY_KEYS = {"bucket", "org", "orgID", "precision"}


class Refused(Exception):
    """An error answer: (code, literal detail for the log, protocol extras)."""

    def __init__(self, code: str, detail: str, **extra: Any):
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.extra = extra


def peer_cert_der(environ: dict) -> bytes | None:
    """The client certificate the TLS handshake verified, DER, or None.

    gunicorn puts the connection's socket in the environ; with
    ``CERT_OPTIONAL`` a client may present none (enrollment)."""
    sock = environ.get("gunicorn.socket")
    getpeercert = getattr(sock, "getpeercert", None)
    if getpeercert is None:
        return None
    try:
        der = getpeercert(binary_form=True)
    except (ValueError, OSError):
        return None
    return der or None


class _Inflation:
    """Counts what a gzip stream inflates to, chunk by chunk, holding at
    most STORE_CHUNK of the output; members after the first counted too.
    ``valid`` turns False on bytes that are not gzip (InfluxDB then refuses
    the write itself)."""

    def __init__(self):
        self._d = zlib.decompressobj(wbits=31)
        self.total = 0
        self.valid = True

    def feed(self, chunk: bytes) -> None:
        data = chunk
        try:
            while data and self.total <= MAX_STORE_DECODED_BYTES:
                out = self._d.decompress(data, STORE_CHUNK)
                self.total += len(out)
                if self._d.unconsumed_tail:
                    data = self._d.unconsumed_tail
                elif self._d.eof:
                    data = self._d.unused_data
                    self._d = zlib.decompressobj(wbits=31)
                else:
                    data = b""
        except zlib.error:
            self.valid = False


#: The revocations a returning old lead reports that are listed (fleet.json
#: ``unplanned.revocations_pending``); the count of any beyond is kept.
PENDING_MAX = 256
#: How long after a takeover a certificate the old lead issued may be adopted:
#: the longest life of a node certificate (CERT_LIFETIME_DAYS). One issued
#: before the takeover has expired by then, and every probe that reported
#: meanwhile renewed here; a certificate offered later can only be new.
ADOPT_WINDOW = protocol.CERT_LIFETIME_DAYS * 86400
#: The longest span (not_before to not_after) of a certificate adopted: the
#: node lifetime, and a day for clocks.
CERT_SPAN_MAX = (protocol.CERT_LIFETIME_DAYS + 1) * 86400


def adoption_facts(lead_state, registry, intermediate_sha256: str, now: float) -> dict | None:
    """Whether adoption is still open on this lead, until when, and why it
    closed (`fleet status`, `fleet nodes`, the doctor). None when this lead
    never took the role over."""
    taken = lead_state.promoted_at
    if taken is None or lead_state.role != "active":
        return None
    until = taken + ADOPT_WINDOW
    waiting = registry.active_without_cert_from(intermediate_sha256, taken)
    if now >= until:
        state, why = "closed", "its window ended"
    elif not waiting:
        state, why = "closed", "every active probe renewed here"
    else:
        state, why = "open", f"{len(waiting)} active probe(s) not yet renewed here"
    return {"state": state, "until": pki.rfc3339(dt.datetime.fromtimestamp(
        int(until), dt.timezone.utc)), "why": why}


def directive_id() -> str:
    return "d-" + secrets.token_hex(6)


@dataclass
class Fleet:
    fleet_id: str
    lead_id: str
    name: str


#: How often a standby asks again while its request waits for a person.
LEAD_POLL_SECONDS = 10
#: The registry copy's format (docs/fleet-reference.md, "A standby lead"),
#: and the most the active lead sends (the standby takes no more).
SNAPSHOT_VERSION = 1
SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024


def roster_entry(e: dict) -> protocol.RosterEntry:
    return protocol.RosterEntry(
        lead_id=e["lead_id"], role=e["role"], urls=tuple(e["urls"]),
        intermediate_sha256=e["intermediate_sha256"],
        intermediate_pem=e.get("intermediate_pem"), name=e.get("name"))


class LeadService:
    """The WSGI application. Built once per process from the loaded CA, the
    registry and this lead's place in its fleet (:class:`roster.LeadState`:
    its role and the lead list, fixed at start except for the two changes a
    heartbeat can make, fleet/roster.py: catching up with an epoch a probe
    holds, and being superseded). A change of FLEET_LEAD_URLS or
    FLEET_LEAD_MODE recreates the container.

    A lead that is not serving (not the roster's active lead, or
    superseded) answers ``GET /fleet/root`` and refuses everything else:
    ``not_current_lead`` (421) on the control routes, with the lead list to
    a client whose certificate the handshake verified, and ``unavailable``
    (503, ``Retry-After``) on the store route, which every agent since
    v2.56.0 keeps queued (docs/fleet-reference.md, "The lead roster and the
    epoch")."""

    def __init__(self, fleet: Fleet, ca: pki.CA, registry: Registry,
                 lead_state: roster.LeadState, lead_urls: tuple[str, ...], paths=None,
                 heartbeat_interval: int = protocol.HEARTBEAT_DEFAULT,
                 clock: Callable[[], float] = time.time, store: Store | None = None,
                 env: dict[str, str] | None = None):
        if not lead_urls:
            raise ValueError("a lead needs at least one URL")
        self.fleet = fleet
        self.ca = ca
        self.registry = registry
        self.lead = lead_state
        self.lead_urls = tuple(lead_urls)
        self.paths = paths
        self.clock = clock
        self.store = store
        self._store_slots = threading.BoundedSemaphore(STORE_CONCURRENCY)
        self._store_logged: dict[tuple[str, str], float] = {}
        self._ahead_logged: set[tuple] = set()
        self.monotonic = time.monotonic
        self.heartbeat_interval = heartbeat_interval
        self.intermediate_sha256 = pki.fingerprint(ca.intermediate)
        #: Answered in every heartbeat: whether this lead's alerter alerts
        #: for the probes that keep no store (settings.lead_alerts). Read
        #: from the environment once: a change of it recreates the container.
        self.lead_alerts = settings.lead_alerts(env)
        #: Whether another lead may read the history this one holds.
        self.shares_history = settings.shares_history(env)
        self.history = History(store) if store is not None else None
        self._history_logged: dict[tuple[str, str], float] = {}
        self.transport: Transport = HttpsTransport(timeout=stepdown.TIMEOUT_SECONDS)
        #: What the other leads said of who leads (stepdown.leads_now), since when.
        self._leads_said: dict[tuple, Any] = {}
        self._leads_asked_at = -math.inf
        self._leads_lock = threading.Lock()
        #: The loss episodes of those probes (fleet/episodes.py), set by the
        #: worker that reads them; None answers nothing about them.
        self.episodes: Any = None
        self.routes = {
            ("GET", "/fleet/root"): self.root,
            ("POST", "/fleet/enroll"): self.enroll,
            ("POST", "/fleet/heartbeat"): self.heartbeat,
            ("POST", "/fleet/renew"): self.renew,
            ("POST", "/fleet/leave"): self.leave,
            ("POST", protocol.LEAD_ENROLL_PATH): self.lead_enroll,
            ("GET", protocol.LEAD_SNAPSHOT_PATH): self.lead_snapshot,
            ("POST", protocol.LEAD_HANDOVER_PATH): self.lead_handover,
            ("POST", protocol.LEAD_STATE_PATH): self.lead_state_route,
            ("POST", protocol.LEAD_HISTORY_PATH): self.lead_history,
            ("POST", protocol.LEAD_HISTORY_COUNT_PATH): self.lead_history_count,
            ("POST", protocol.LEAD_HISTORY_POINTS_PATH): self.lead_history_points,
        }
        #: Also answered by a lead that does not serve.
        self.any_role = {"/fleet/root", protocol.LEAD_HANDOVER_PATH, protocol.LEAD_STATE_PATH,
                         protocol.LEAD_HISTORY_PATH, protocol.LEAD_HISTORY_COUNT_PATH,
                         protocol.LEAD_HISTORY_POINTS_PATH}

    # -- WSGI ---------------------------------------------------------------

    def __call__(self, environ: dict, start_response):
        method = environ.get("REQUEST_METHOD", "")
        path = environ.get("PATH_INFO", "")
        if path == protocol.STORE_WRITE_PATH:
            return self.store_write(environ, start_response)
        handler = self.routes.get((method, path))
        route = path if handler else "?"
        if handler is not None and path not in self.any_role and not self.lead.serving:
            handler = self.not_current
        version = protocol.PROTOCOL_MAX
        try:
            if handler is None:
                raise Refused("bad_request", "no such route or method")
            status, body = handler(environ)
        except Refused as r:
            version = r.extra.pop("_version", version)
            status, body = self._refuse(route, r, version)
        except registry_mod.RegistryRetired:
            # A request already past the dispatch when this lead handed its
            # role over: refused like every other now.
            status, body = self._refuse(route, Refused(
                "not_current_lead", "this lead handed its role over during the request",
                lead_endpoints=self.endpoints), version)
        except Exception:
            error_id = protocol.new_error_id()
            # The traceback goes to the lead's log only; the answer is the
            # fixed "internal" sentence with the id to find it.
            log.exception("%s: internal error (error_id %s)", route, error_id)
            status, body = protocol.error("internal", error_id=error_id)
        if isinstance(body, bytes):  # an hour of history
            payload = body
            kind = [("Content-Type", "text/plain; charset=utf-8"), ("Content-Encoding", "gzip")]
        else:
            payload = (json.dumps(body, separators=(",", ":"), sort_keys=True)
                       if isinstance(body, dict) else protocol.encode_json(body)).encode()
            kind = [("Content-Type", "application/json")]
        start_response(f"{status} {_REASONS.get(status, 'Error')}", kind + [
            ("Content-Length", str(len(payload))),
            ("Cache-Control", "no-store"),
        ])
        return [payload]

    def _refuse(self, route: str, r: Refused, version: int):
        status, body = protocol.error(r.code, protocol=version, **r.extra)
        level = logging.ERROR if status >= 500 else logging.WARNING
        log.log(level, "%s: %s, %s (error_id %s)", route, r.code, r.detail, body.error_id)
        return status, body

    # -- request reading ----------------------------------------------------

    def _request(self, environ: dict, cls: type) -> tuple[Any, int]:
        """The decoded request and the protocol version to answer in."""
        try:
            size = int(environ.get("CONTENT_LENGTH") or "")
        except ValueError:
            raise Refused("bad_request", "no Content-Length",
                          reasons=("body: length required",)) from None
        if size < 0:
            raise Refused("bad_request", "negative Content-Length",
                          reasons=("body: length required",))
        if size > protocol.MAX_BODY_BYTES:
            raise Refused("too_large", "body over the limit, not read")
        raw = environ["wsgi.input"].read(size)
        if len(raw) != size:
            raise Refused("bad_request", "body shorter than its Content-Length",
                          reasons=("body: truncated",))
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise Refused("bad_request", "body is not JSON", reasons=("body: not JSON",)) from None
        version = self._negotiate(data)
        try:
            return protocol.decode(cls, data), version
        except protocol.ValidationError as err:
            raise Refused("bad_request", "request did not pass the schema",
                          reasons=tuple(r[:200] for r in err.reasons[:32]),
                          _version=version) from None

    @staticmethod
    def _negotiate(data: Any) -> int:
        """The version to answer in, read before the full decode: a newer
        agent's request may not decode as this version's message."""
        if not isinstance(data, dict):
            raise Refused("bad_request", "body is not an object",
                          reasons=("body: must be a JSON object",))
        high, low = data.get("protocol"), data.get("protocol_min")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (high, low)):
            raise Refused("bad_request", "no protocol range",
                          reasons=("protocol: must be an integer",))
        version = protocol.negotiate(low, high)
        if version is None:
            raise Refused("protocol_unsupported", "no version in common",
                          supported_min=protocol.PROTOCOL_MIN,
                          supported_max=protocol.PROTOCOL_MAX)
        return version

    def _client(self, environ: dict, node_id: str, version: int):
        """The verified client certificate's registry record and the
        certificate, for ``node_id``; refuses ``unauthenticated`` otherwise.
        Revocation is the caller's: heartbeat answers it with a directive."""
        der = peer_cert_der(environ)
        if der is None:
            raise Refused("unauthenticated", "no client certificate", _version=version)
        record = self.registry.cert(pki.der_fingerprint(der))
        try:
            cert = x509.load_der_x509_certificate(der)
        except ValueError:
            raise Refused("unauthenticated", "client certificate unreadable",
                          _version=version) from None
        if record is None:
            record = self._adopt(cert, node_id)
        if record is None and self._another_leads(cert, node_id):
            # Issued by another lead of this roster, which this lead has no
            # record of (that lead renewed it while this one was away, or
            # leads now): not this lead's to refuse. Where the lead is, as
            # to any probe this lead does not serve; never 'unauthenticated',
            # which would stop the probe for hours (fleet/agent.py).
            raise Refused("not_current_lead", "client certificate issued by another lead "
                          "of this roster", lead_endpoints=self.endpoints, _version=version)
        if record is None:
            raise Refused("unauthenticated", "client certificate not issued here",
                          _version=version)
        if record.node_id != node_id or pki.node_id_of(cert) != node_id:
            raise Refused("unauthenticated", "client certificate is another node's",
                          _version=version)
        if record.not_after <= self.clock():
            raise Refused("unauthenticated", "client certificate expired", _version=version)
        return record, cert

    def _another_leads(self, cert: x509.Certificate, node_id: str) -> bool:
        """Whether ``cert`` is a node certificate for ``node_id``, unexpired,
        issued during this lead's own term (after its ``promoted_at``; any
        time for a lead that never took the role over) by the intermediate
        of another lead of this roster, itself issued by this fleet's root:
        another lead was issuing while this one led, so two leads served.
        One issued at or before (an old lead's: _adopt's side of the same
        boundary, which takes one issued at or before the takeover) is
        refused 'unauthenticated' as before when not adopted: that node
        joins again. Never for a node this lead holds revoked, left or in
        conflict: that node is refused as before, whoever issued its
        certificate."""
        if pki.node_id_of(cert) != node_id or pki.not_after(cert).timestamp() <= self.clock():
            return False
        issued = (cert.not_valid_before_utc + pki.BACKDATE).timestamp()
        if issued <= (self.lead.promoted_at or 0):
            return False
        node = self.registry.node(node_id)
        if node is not None and node["state"] != "active":
            # Revoked, left, or in conflict (two installations) here: refused
            # as before, whoever issued its certificate. Only a node this lead
            # holds active, or does not know, is pointed to the lead.
            return False
        for e in self.lead.roster:
            if e["lead_id"] == self.lead.lead_id or not e.get("intermediate_pem"):
                continue
            try:
                inter = pki.load_cert(e["intermediate_pem"])
            except ValueError:
                continue
            if pki.verify_issued_by(inter, self.ca.root) and pki.verify_issued_by(cert, inter):
                return True
        return False

    def _adopt(self, cert: x509.Certificate, node_id: str):
        """A certificate this lead has no record of, issued by a retired lead
        of the roster after the registry copy this lead took the role from
        (`fleet lead promote --old-lead-gone`; or, after a planned move, a
        renewal the old lead signed in its last seconds). Taken in, and its
        node marked adopted, only when: its node id is the one asked for,
        known here and active (not revoked or left, as of the copy); it was
        issued by the intermediate the roster holds for a retired lead,
        itself issued by this fleet's root; and it has not expired. The
        heartbeat then asks the probe to renew from this lead. Anything
        else: None (refused; an unknown probe joins again)."""
        if self.lead.role != "active" or pki.node_id_of(cert) != node_id:
            return None
        now = self.clock()
        if pki.not_after(cert).timestamp() <= now:
            return None
        # Bounded (whoever holds a retired lead's key chooses a certificate's
        # dates): only a renewal the old lead could have made before this
        # lead took the role, of an ordinary lifetime, while such a
        # certificate can still be in use (ADOPT_WINDOW after the takeover),
        # and once per node: never once it renewed here or was adopted.
        taken = self.lead.promoted_at
        if taken is None or now >= taken + ADOPT_WINDOW:
            return None
        # Its issuing time: not_before, plus the backdate pki gives every
        # certificate for clocks.
        if (cert.not_valid_before_utc + pki.BACKDATE).timestamp() > taken:
            return None
        if (pki.not_after(cert) - cert.not_valid_before_utc).total_seconds() > CERT_SPAN_MAX:
            return None
        if (node_id in self.registry.adopted()
                or self.registry.has_cert_from(node_id, self.intermediate_sha256, taken)):
            return None
        node = self.registry.node(node_id)
        if node is None or node["state"] != "active":
            return None
        for e in self.lead.roster:
            if e["role"] != "retired" or not e.get("intermediate_pem"):
                continue
            try:
                inter = pki.load_cert(e["intermediate_pem"])
            except ValueError:
                continue
            if not (pki.verify_issued_by(inter, self.ca.root)
                    and pki.verify_issued_by(cert, inter)):
                continue
            fp = pki.fingerprint(cert)
            if not self.registry.adopt_cert(
                    node_id, fp, format(cert.serial_number, "x"), pki.fingerprint(inter),
                    int(cert.not_valid_before_utc.timestamp()),
                    int(pki.not_after(cert).timestamp())):
                return None
            log.warning("adopted node %s: its certificate was issued by lead %s after the "
                        "registry copy this lead took the role from; asking it to renew "
                        "here", node_id, e["lead_id"])
            return self.registry.cert(fp)
        return None

    def _renewed_by_newer_lead(self, environ: dict, req: protocol.HeartbeatRequest) -> bool:
        """A certificate this lead has no record of, issued by the
        intermediate of the roster lead whose list (newer than this lead's)
        the probe holds: that lead took the role and renewed it. Only then
        does an unknown certificate's claim count (it supersedes)."""
        if (req.lead_id is None or req.lead_id == self.lead.lead_id
                or req.lead_epoch <= self.endpoints.epoch):
            return False
        entry = next((e for e in self.lead.roster if e["lead_id"] == req.lead_id
                      and e.get("intermediate_pem")), None)
        der = peer_cert_der(environ)
        if entry is None or der is None:
            return False
        try:
            cert = x509.load_der_x509_certificate(der)
            inter = pki.load_cert(entry["intermediate_pem"])
        except ValueError:
            return False
        return (pki.node_id_of(cert) == req.node_id and pki.verify_issued_by(inter, self.ca.root)
                and pki.verify_issued_by(cert, inter))

    def _now(self) -> dt.datetime:
        return dt.datetime.fromtimestamp(int(self.clock()), dt.timezone.utc)

    def _server_time(self) -> str:
        return pki.rfc3339(self._now())

    # -- routes -------------------------------------------------------------

    @property
    def endpoints(self) -> protocol.LeadEndpoints:
        return self.lead.endpoints

    def not_current(self, environ: dict):
        """Every probe route of a lead that does not serve: where the lead
        is, to a client whose certificate chains to the fleet root (the
        handshake checked it); without a certificate, only the refusal."""
        why = ("superseded by a newer lead list" if self.lead.superseded
               else f"this lead's role is {self.lead.role}")
        if peer_cert_der(environ) is None:
            raise Refused("not_current_lead", why)
        raise Refused("not_current_lead", why, lead_endpoints=self.endpoints)

    def _ahead(self, req: protocol.HeartbeatRequest) -> None:
        """The probe holds a list with a higher epoch than this lead's.
        Its own list, from an older copy of this lead (a backup restored
        here): publish ours above it. Another lead's of this fleet's
        roster: this lead was replaced, and stops serving. Anything else
        (an agent older than the roster, which does not say whose list it
        holds, a lead this roster does not know, or a retired lead this
        one did not take the role from: see _took_from): nothing changes,
        logged once per node and epoch, and counted for the doctor."""
        if req.lead_id is not None and req.lead_id == self.lead.lead_id:
            if self.paths is not None:
                # It logs and counts what it does not do (roster.catch_up).
                roster.catch_up(self.paths, self.lead, self.registry, req.lead_epoch,
                                self.lead_urls, req.node_id, self.clock())
                return
        elif self.paths is not None and self._took_from(req.lead_id):
            # A list the lead this one took the role from without it
            # published before it knew (fleet lead promote --old-lead-gone),
            # newer than this lead's: this lead publishes its own above it.
            roster.catch_up(self.paths, self.lead, self.registry, req.lead_epoch,
                            self.lead_urls, req.node_id, self.clock(), retired=req.lead_id)
            return
        elif (req.lead_id is not None and req.lead_id in self.lead.roster_ids
              and not self._retired_here(req.lead_id) and self.paths is not None):
            roster.supersede(self.paths, self.lead, req.lead_epoch, req.lead_id,
                             req.node_id, self._server_time())
            raise Refused("not_current_lead", "superseded by a newer lead list",
                          lead_endpoints=self.endpoints)
        key = (req.node_id, req.lead_epoch)
        if key not in self._ahead_logged:
            if len(self._ahead_logged) > 10000:
                self._ahead_logged.clear()
            self._ahead_logged.add(key)
            source = ("an agent that does not say whose list" if req.lead_id is None
                      else f"lead {req.lead_id}, retired in this roster but not the lead this "
                      "one took the role from without it" if self._retired_here(req.lead_id)
                      else "a lead this fleet's roster does not list")
            log.warning("node %s holds lead list epoch %d, above this lead's %d, from %s; "
                        "nothing changes (docs/fleet.md, \"The doctor's Fleet warnings\")",
                        req.node_id, req.lead_epoch, self.endpoints.epoch, source)

    def _retired_here(self, lead_id: str | None) -> bool:
        return any(e["lead_id"] == lead_id and e["role"] == "retired"
                   for e in self.lead.roster)

    def _took_from(self, lead_id: str | None) -> bool:
        """Whether this lead took the role from ``lead_id`` without it
        (fleet.json ``unplanned.from_lead_id``, written by `fleet lead
        promote --old-lead-gone`, kept across restarts) and still lists it
        retired. The one case where that lead's lists may sit at or above
        this lead's epoch for a reason this lead knows: they were published
        before it learned it was replaced.

        Only this record counts, not ``handover_from``, which a planned
        move writes too. The record narrows who may move; it does not by
        itself stop two serving leads from moving above each other in
        turn: takeovers both ways (each --old-lead-gone from the other)
        leave each lead with a record naming the other. What bounds it is
        the record's budget (roster.MOVES_ABOVE_MAX moves per takeover,
        kept in fleet.json with each move): past it, this lead only counts
        and reports that the lead it replaced still publishes."""
        return (lead_id is not None and self._retired_here(lead_id)
                and (self.lead.unplanned or {}).get("from_lead_id") == lead_id)

    def _beside(self, req: protocol.HeartbeatRequest) -> None:
        """The probe holds a list at this lead's epoch that is not this
        lead's: its ``lead_id`` (the lead ``current`` belongs to, which every
        lead list names) is another lead's. Probes take only a higher epoch,
        so without a move here it would keep that list until the next one.

        The lead this one took the role from without it (_took_from)
        published it before it knew it was replaced (`fleet lead promote
        --old-lead-gone` minted the same epoch): this lead publishes its own
        list at the next epoch, which the probe then takes (roster.catch_up:
        once, at most one per CATCH_UP_EVERY, never into EPOCH_LIMIT). Any
        other lead (a standby here, another retired one, a removed or
        unknown one): nothing changes, logged once per node, epoch and lead,
        and counted in the status (``nodes_other_list``) for the doctor. A
        lead that does not serve never gets here (the route answers 421
        first), so a returning old lead never moves the epoch this way."""
        if self.paths is not None and self._took_from(req.lead_id):
            roster.catch_up(self.paths, self.lead, self.registry, req.lead_epoch,
                            self.lead_urls, req.node_id, self.clock(), retired=req.lead_id)
            return
        key = (req.node_id, req.lead_epoch, req.lead_id)
        if key not in self._ahead_logged:
            if len(self._ahead_logged) > 10000:
                self._ahead_logged.clear()
            self._ahead_logged.add(key)
            log.warning("node %s holds lead list epoch %d, this lead's, but lead %s's, not this "
                        "lead's; nothing changes (docs/fleet.md, \"The doctor's Fleet "
                        "warnings\")", req.node_id, req.lead_epoch, req.lead_id)

    def root(self, environ: dict):
        return 200, protocol.RootResponse(
            protocol=protocol.PROTOCOL_MAX, protocol_min=protocol.PROTOCOL_MIN,
            protocol_max=protocol.PROTOCOL_MAX, root_pem=pki.cert_pem(self.ca.root))

    def enroll(self, environ: dict):
        source = str(environ.get("REMOTE_ADDR") or "unknown")
        req, version = self._request(environ, protocol.EnrollRequest)
        if req.fleet_id != self.fleet.fleet_id:
            self._invalid_token(source, version, "join string for another fleet")
        issued: list[x509.Certificate] = []

        def issue():
            csr = pki.load_node_csr(req.csr_pem, req.node_id)
            leaf = self.ca.sign_node(csr, req.node_id)
            issued.append(leaf)
            return (pki.fingerprint(leaf), format(leaf.serial_number, "x"),
                    self.intermediate_sha256, int(pki.not_after(leaf).timestamp()))

        try:
            code, row = self.registry.enroll(
                req.join_token.reveal(), req.node_id, req.instance_id, req.node_name,
                req.site_name, req.software.version, req.software.edition, issue)
        except pki.CsrRejected as err:
            raise Refused("bad_request", "certificate request refused",
                          reasons=tuple(f"csr_pem: {r}" for r in err.reasons),
                          _version=version) from None
        if code == "token_invalid":
            self._invalid_token(source, version, "unknown, used or expired join token")
        if code == "node_exists":
            raise Refused("node_exists", f"node {req.node_id} is already enrolled",
                          _version=version)
        leaf = issued[0]
        log.info("enrolled node %s in site %s (certificate until %s)", req.node_id,
                 row["site_id"], pki.rfc3339(pki.not_after(leaf)))
        return 200, protocol.EnrollResponse(
            protocol=version, fleet_id=self.fleet.fleet_id, node_id=req.node_id,
            site_id=row["site_id"], cert_chain=self.ca.chain(leaf),
            not_after=pki.rfc3339(pki.not_after(leaf)), lead_endpoints=self.endpoints,
            heartbeat_interval=self.heartbeat_interval,
            # Null for the lead itself (its data is its local bucket), for
            # a lead without a store, or when InfluxDB fails right now (a
            # heartbeat brings it later).
            store=self.store.for_enroll(req.node_id) if self.store else None)

    # -- a second lead (docs/fleet-reference.md, "A standby lead") -------------

    def lead_enroll(self, environ: dict):
        """A host becoming a standby asks, with a lead join token, for its
        intermediate. ``pending`` until a person approved it on this lead
        (`smoking-pi fleet lead approve`, where the root key signs it);
        then this lead adds it to the roster, publishes the list at the next
        epoch, spends the token and answers ``approved``."""
        source = str(environ.get("REMOTE_ADDR") or "unknown")
        req, version = self._request(environ, protocol.LeadEnrollRequest)
        if req.fleet_id != self.fleet.fleet_id:
            self._invalid_token(source, version, "lead join string for another fleet")
        # The token first: nothing the caller sent is parsed further, and
        # nothing about the roster is said, without a valid one (an invalid
        # one counts against its address like a node's).
        if not self.registry.lead_token_usable(req.join_token.reveal()):
            self._invalid_token(source, version, "unknown, used or expired lead join token")
        try:
            pki.load_intermediate_csr(req.csr_pem, self.fleet.fleet_id, req.lead_id)
        except pki.CsrRejected as err:
            raise Refused("bad_request", "intermediate request refused",
                          reasons=tuple(f"csr_pem: {r}" for r in err.reasons),
                          _version=version) from None
        code, row = self.registry.lead_request(req.join_token.reveal(), req.lead_id,
                                               req.lead_name, list(req.urls), req.csr_pem)
        if code != "ok":
            self._invalid_token(source, version, "unknown, used or expired lead join token")
        known = next((e for e in self.lead.roster if e["lead_id"] == req.lead_id), None)
        if known is None and roster._urls_taken(self.lead.roster, req.urls):
            raise Refused("lead_exists", "a lead of the roster already has one of these URLs",
                          _version=version)
        if row["state"] not in ("approved", "done"):
            if known is not None:
                raise Refused("lead_exists", f"lead {req.lead_id} is already in the roster",
                              _version=version)
            log.info("lead %s (%s) asks to join as a standby; waiting for a person: "
                     "smoking-pi fleet lead approve", req.lead_id, req.lead_name)
            return 200, protocol.LeadEnrollResponse(
                protocol=version, fleet_id=self.fleet.fleet_id, lead_id=req.lead_id,
                state="pending", retry_after=LEAD_POLL_SECONDS)
        inter = pki.load_cert(row["cert_pem"])
        sha = pki.fingerprint(inter)
        if not pki.verify_issued_by(inter, self.ca.root):
            raise Refused("internal", "approved intermediate not signed by this root")
        if known is not None and known["intermediate_sha256"] != sha:
            raise Refused("lead_exists", f"lead {req.lead_id} is in the roster with another "
                          "intermediate", _version=version)
        if known is None and row["state"] == "done":
            # Fetched before, and no longer in the roster: removed since. A
            # replayed request never brings a removed lead back.
            self._invalid_token(source, version, "lead join token of a removed lead")
        if known is None:
            entry = {"lead_id": req.lead_id, "urls": list(req.urls),
                     "intermediate_sha256": sha, "intermediate_pem": row["cert_pem"],
                     "name": req.lead_name}
            if roster.add_standby(self.paths, self.lead, self.registry, entry,
                                  self.lead_urls, self.endpoints.lead_mode) is None:
                raise Refused("unavailable", "the roster could not take the new lead now",
                              retry_after=LEAD_POLL_SECONDS, _version=version)
        self.registry.finish_lead(req.join_token.reveal(), req.lead_id)
        return 200, protocol.LeadEnrollResponse(
            protocol=version, fleet_id=self.fleet.fleet_id, lead_id=req.lead_id,
            state="approved", fleet_name=self.fleet.name or None,
            intermediate_pem=row["cert_pem"],
            leads=tuple(roster_entry(e) for e in self.lead.roster),
            lead_endpoints=self.endpoints)

    def _lead_client(self, environ: dict, roles: tuple[str, ...]) -> tuple[str, dict]:
        """(lead id, roster entry) of a lead client certificate the handshake
        verified, naming a lead of this roster in one of ``roles``, issued by
        that entry's intermediate, unexpired; Refused otherwise."""
        cert, lead_id = self._lead_cert(environ)
        return str(lead_id), self._listed(cert, lead_id, roles, self.lead.roster)

    @staticmethod
    def _lead_cert(environ: dict) -> tuple[x509.Certificate, str | None]:
        """The client certificate the handshake verified, and the lead it
        names."""
        der = peer_cert_der(environ)
        if der is None:
            raise Refused("unauthenticated", "lead route without a client certificate")
        try:
            cert = x509.load_der_x509_certificate(der)
        except ValueError:
            raise Refused("unauthenticated", "client certificate unreadable") from None
        return cert, pki.lead_id_of(cert)

    def _listed(self, cert: x509.Certificate, lead_id: str | None, roles: tuple[str, ...],
                leads: list[dict]) -> dict:
        """The entry of ``leads`` that ``cert`` is for (_lead_client)."""
        if lead_id and lead_id in self.lead.removed_ids and not any(
                e["lead_id"] == lead_id for e in leads):
            # Taken out by `fleet lead remove`: said so, so that it marks
            # itself removed (roster.mark_removed) and takes no role.
            raise Refused("lead_removed", f"lead {lead_id} was removed from this roster")
        entry = next((e for e in leads if lead_id and e["lead_id"] == lead_id
                      and e["role"] in roles and e.get("intermediate_pem")), None)
        if entry is None:
            raise Refused("unauthenticated", f"lead route for a lead that is not one of "
                          f"{'/'.join(roles)} in this roster")
        try:
            inter = pki.load_cert(entry["intermediate_pem"])
        except ValueError:
            raise Refused("unauthenticated", "the roster's intermediate is unreadable") from None
        if (not pki.verify_issued_by(cert, inter)
                or pki.not_after(cert).timestamp() <= self.clock()):
            raise Refused("unauthenticated", f"lead {lead_id}: certificate not issued by its "
                          "intermediate, or expired")
        return entry

    def _snapshot_body(self, extra: dict | None = None, reg: dict | None = None) -> dict:
        body = {
            "snapshot": SNAPSHOT_VERSION, "fleet_id": self.fleet.fleet_id,
            "fleet_name": self.fleet.name, "taken_at": self._server_time(),
            "lead_list": protocol.encode(self.endpoints),
            "leads": self._roster_out(),
            "registry": reg if reg is not None else self.registry.snapshot(),
        }
        body.update(extra or {})
        size = len(json.dumps(body, separators=(",", ":")))
        if size > SNAPSHOT_MAX_BYTES:
            # Never sent cut: the standby says why it has no copy.
            raise Refused("too_large", f"registry copy of {size} bytes, over the "
                          f"{SNAPSHOT_MAX_BYTES} a standby takes")
        return body

    def _roster_out(self) -> list[dict]:
        """The roster as other leads receive it. This lead's own entry
        carries its intermediate: a lead that takes the role without it can
        then check the certificates it signed (LeadService._adopt)."""
        return [dict(e, intermediate_pem=pki.cert_pem(self.ca.intermediate))
                if e["lead_id"] == self.lead.lead_id else dict(e) for e in self.lead.roster]

    def lead_snapshot(self, environ: dict):
        """A standby's copy of the registry, over mTLS with its lead client
        certificate: only a lead of the roster in role ``standby``, only a
        certificate its own intermediate issued, unexpired. What is in it:
        Registry.snapshot (no token, no store facts), the roster and the
        lead list. Never a key."""
        lead_id, _entry = self._lead_client(environ, ("standby",))
        self.registry.lead_snapshot_taken(lead_id)
        return 200, self._snapshot_body()

    def lead_handover(self, environ: dict):
        """A standby (or a retired lead moving back) takes the lead role
        (`smoking-pi fleet lead promote` on it). This lead retires in one
        write (roster.handover), closes its stores (the write tokens go, the
        buckets and data stay), and answers the final registry copy with
        the new lead list. The same request again, after it handed over to
        that lead, gets the same kind of answer (a lost answer is fetched
        again); anything else, once retired, is refused like every probe
        route of a lead that does not serve."""
        req, version = self._request(environ, protocol.LeadHandoverRequest)
        lead_id, _entry = self._lead_client(environ, ("standby", "retired", "active"))
        if lead_id != req.lead_id:
            raise Refused("unauthenticated", "handover: the certificate names another lead",
                          _version=version)
        endpoints = roster.handover(self.paths, self.lead, self.registry, lead_id,
                                    pki.cert_pem(self.ca.intermediate), self._server_time())
        if endpoints is None:
            if not self.lead.serving:
                raise Refused("not_current_lead", "handover asked of a lead that does not "
                              "serve", lead_endpoints=self.endpoints, _version=version)
            raise Refused("lead_exists", f"handover to lead {lead_id}: not a standby or "
                          "retired lead of this roster, or fleet.json could not be written",
                          _version=version)
        # The final copy first, in the same transaction that marks the
        # registry retired: what an enrollment, renewal or revocation in
        # flight committed is in it; anything later is refused
        # (RegistryRetired). Then, on every answer (the first or a repeated
        # one), the stores close: idempotent, and after the mark, so a store
        # an enrollment opened just before is closed too.
        try:
            final = self.registry.retire_and_snapshot()
            closed = self.registry.close_all_stores()
        except sqlite3.OperationalError:
            # A slow writer holds the registry (SQLite's own wait ran out):
            # this lead has retired already; the same request again finishes.
            raise Refused("unavailable", "handover: the registry was busy; ask again",
                          retry_after=10, _version=version) from None
        if closed:
            log.warning("retired: %d probe store(s) closed here (their data stays; the write "
                        "tokens are deleted)", closed)
        return 200, self._snapshot_body({"handover": {
            "epoch": endpoints.epoch, "from_lead_id": self.lead.lead_id,
            "retired_at": self._server_time()}}, final)

    def lead_state_route(self, environ: dict):
        """``POST /fleet/lead/state``: who leads, as this lead knows it, to a
        lead of its roster (any role) over mTLS with that lead's client
        certificate. A lead that took the role without the caller learns
        here, when the caller says so, that it stepped down."""
        req, version = self._request(environ, protocol.LeadStateRequest)
        lead_id, _entry = self._lead_client(environ, ("active", "standby", "retired"))
        if lead_id != req.lead_id:
            raise Refused("unauthenticated", "state: the certificate names another lead",
                          _version=version)
        confirmed = kept = None
        if req.stepped_down and self.paths is not None:
            if roster.awaits(self.lead, lead_id):
                pending = self._old_revocations(lead_id, req.revoked or ())
                if req.registry or req.registry_malformed or req.registry_refused:
                    self._differences(lead_id, req, [p["node_id"] for p in pending])
                if roster.confirm_stepped_down(self.paths, self.lead, lead_id, pending) and \
                        req.published_epoch is not None:
                    roster.above_stepped_down(self.paths, self.lead, self.registry,
                                              req.published_epoch, self.lead_urls, lead_id)
            # Said back, so the caller stops sending it (stepdown.retry_notice):
            # confirmed now or earlier, or never awaited here. Nothing in the
            # answer changes this lead.
            record = self.lead.unplanned or {}
            confirmed = (record.get("from_lead_id") == lead_id
                         and lead_id not in (record.get("unconfirmed") or []))
            kept = confirmed and differences.kept_for(self.paths, lead_id)
        active = self.lead.role == "active"
        left_behind = self._left_behind()
        return 200, protocol.LeadStateResponse(
            protocol=version, lead_id=self.lead.lead_id, role=self.lead.role,
            serving=self.lead.serving, lead_endpoints=self.endpoints,
            leads=tuple(roster_entry(e) for e in self._roster_out()),
            active_since_epoch=self.lead.active_since if active else None,
            stepped_down_confirmed=confirmed, registry_kept=kept,
            no_store_probes=left_behind and left_behind[:protocol.NO_STORE_PROBES_MAX],
            no_store_probes_not_listed=max(
                0, len(left_behind or ()) - protocol.NO_STORE_PROBES_MAX) or None)

    def _left_behind(self) -> tuple | None:
        """The active probes whose history another lead could not get from
        them; None on a lead whose registry is not the fleet's (a standby's)."""
        if self.lead.role not in ("active", "retired"):
            return None
        own = self.store.own_node_id if self.store is not None else None
        left = [protocol.NoStoreProbe(node_id=n["node_id"], node_name=n["node_name"],
                                      keeps_history=kept)
                for n in self.registry.nodes()
                if n["state"] == "active" and n["node_id"] != own
                and (kept := registry_mod.keeps_history(n)) is not True]
        # The known ones first: what is cut off a long list is the rest.
        return tuple(sorted(left, key=lambda p: p.keeps_history is None))

    def _history_request(self, environ: dict, cls: type):
        """A request for this lead's history, the caller's right to it, and
        the bucket asked about: read only, for a lead of this fleet, and
        only while this lead's operator shares it."""
        req, version = self._request(environ, cls)
        cert, lead_id = self._lead_cert(environ)
        if lead_id != req.lead_id:
            raise Refused("unauthenticated", "history: the certificate names another lead, or "
                          "none", _version=version)
        # A lead that handed over keeps its records and its buckets when it is
        # made a standby again.
        if self.lead.role != "active" and not self.registry.retired():
            raise Refused("not_current_lead", "history asked of a lead that never led",
                          lead_endpoints=self.endpoints, _version=version)
        if not self.shares_history:
            raise Refused("history_not_shared", f"history asked by lead {lead_id}: "
                          "FLEET_LEAD_SHARE_HISTORY is off", _version=version)
        self._listed(cert, lead_id, ("active", "standby", "retired"),
                     self._fleet_leads(lead_id, version))
        if self.store is None or not self.store.ready():
            raise Refused("unavailable", "history: this lead's InfluxDB is not available",
                          retry_after=STORE_RETRY_AFTER["influx"], _version=version)
        buckets = self.history.buckets()
        if req.bucket is not None:
            if req.bucket not in buckets:
                raise Refused("bad_request", "history: a bucket this lead does not have",
                              reasons=(UNKNOWN_BUCKET,), _version=version)
            self._history_log(lead_id, req.bucket)
        return req, version, buckets

    def _fleet_leads(self, caller: str, version: int) -> list[dict]:
        """The fleet's leads, to decide whether ``caller`` may read this one's
        history (stepdown.leads_now): a lead removed since this one last heard
        of the fleet reads nothing here, and one that joined since reads it."""
        if self.lead.role == "active" and not self.lead.serving:
            raise Refused("leads_unconfirmed", "history: another lead has the role, and this one "
                          "has not stepped down yet", retry_after=LEADS_FRESH_SECONDS,
                          _version=version)
        with self._leads_lock:
            if self.monotonic() - self._leads_asked_at >= LEADS_FRESH_SECONDS:
                self._leads_said, self._leads_asked_at = {}, self.monotonic()
            try:
                return stepdown.leads_now(self.paths, self.lead, self.ca, self.transport, caller,
                                          self._leads_said)
            except stepdown.LeadsUnknown as err:
                why = err.args[0]
        raise Refused("leads_unconfirmed", f"history asked by lead {caller}, which cannot be "
                      f"confirmed: {why} (docs/fleet-reference.md, \"The history another lead "
                      "reads\")", retry_after=LEADS_FRESH_SECONDS, _version=version)

    def _history_log(self, lead_id: str, bucket: str) -> None:
        now, key = self.monotonic(), (lead_id, bucket)
        if now - self._history_logged.get(key, -HISTORY_LOG_EVERY) >= HISTORY_LOG_EVERY:
            self._history_logged[key] = now
            log.info("lead %s reads the history in %s (logged at most once an hour)", lead_id,
                     bucket)

    @staticmethod
    def _history(read: Callable[[], Any], version: int) -> Any:
        try:
            return read()
        except Later as later:
            raise Refused("unavailable", f"history: {later.why}",
                          retry_after=later.retry_after, _version=version) from None
        except TooLarge:
            raise Refused("too_large", "history: an hour over the limit",
                          _version=version) from None

    def lead_history(self, environ: dict):
        """``POST /fleet/lead/history``: the buckets this lead holds of the
        fleet's history, or one of them with its first and last hour."""
        req, version, buckets = self._history_request(environ, protocol.LeadHistoryRequest)
        listed = list(buckets.values())
        if req.bucket is not None:
            hours = self._history(lambda: self.history.hours(req.bucket), version)
            listed = [replace(buckets[req.bucket], **{} if hours is None else {
                "first_hour": reconcile._iso(hours[0]),
                "last_hour": reconcile._iso(hours[1])})]
        return 200, protocol.LeadHistoryResponse(
            protocol=version, role="active" if self.lead.serving else "retired",
            buckets=tuple(listed), terms=tuple(
                protocol.LeadTerm(**t) for t in roster.terms_of(
                    statefile.read_object(self.paths.fleet))[-64:]))

    def lead_history_count(self, environ: dict):
        req, version, _ = self._history_request(environ, protocol.LeadHistoryHourRequest)
        hour = int(protocol.parse_time(req.hour).timestamp())
        counts = self._history(lambda: self.history.count(req.bucket, hour), version)
        return 200, protocol.LeadHistoryCount(protocol=version, counts=tuple(
            protocol.MeasurementCount(m=m, n=n) for m, n in sorted(counts.items())))

    def lead_history_points(self, environ: dict):
        req, version, _ = self._history_request(environ, protocol.LeadHistoryHourRequest)
        hour = int(protocol.parse_time(req.hour).timestamp())
        return 200, self._history(lambda: self.history.points(req.bucket, hour), version)

    def _differences(self, lead_id: str, req, pending_ids: list[str]) -> None:
        """What the lead that stepped down had that this one does not, from
        its registry digest: kept to show, never applied
        (fleet/differences.py). Its pending revocations are not listed
        twice."""
        rec = differences.compare(self.registry, lead_id, self._server_time(),
                                  req.registry, req.registry_malformed,
                                  req.registry_refused, skip_state=pending_ids)
        differences.keep(self.paths, rec)
        counts = {k: len(rec[k]) + rec[k + "_not_listed"] for k in differences.KINDS}
        if any(counts.values()) or rec["malformed"] or rec["refused"]:
            log.warning("lead %s stepped down and had what this lead does not: %d probe(s) "
                        "unknown here (they must join again), %d revoked or left there but "
                        "active here, %d named differently there; %d entr%s not shown "
                        "(malformed)%s. Nothing of it is applied: smoking-pi fleet status "
                        "lists them with the commands", lead_id, counts["unknown_here"],
                        counts["state_there"], counts["named_there"], rec["malformed"],
                        "y" if rec["malformed"] == 1 else "ies",
                        "; its registry was not looked at (more entries than "
                        f"{protocol.REGISTRY_DIGEST_MAX}, or not a list)"
                        if rec["refused"] else "")

    def _old_revocations(self, lead_id: str, revoked) -> list[dict]:
        """The old lead (replaced without it, now stepped down) sends the
        nodes an operator revoked on it. Those revoked after the records this
        lead took the role from, and still active here, are recorded as
        PENDING: never applied by themselves (whoever holds the old lead's
        key could claim every probe revoked, and a revocation cannot be
        undone but by a new join). The operator applies them with `fleet
        revoke`; `fleet nodes`, `fleet status` and the doctor list the exact
        lines. Returns them (node id, name, when it was revoked there)."""
        as_of = (self.lead.unplanned or {}).get("as_of")
        try:
            since = protocol.parse_time(as_of).timestamp() if as_of else None
        except ValueError:
            since = None
        applied = []
        for r in revoked:
            try:
                when = protocol.parse_time(r.revoked_at).timestamp()
            except ValueError:
                continue
            if since is not None and when <= since:
                continue
            node = self.registry.node(r.node_id)
            if node is None or node["state"] != "active":
                continue
            applied.append({"node_id": r.node_id, "node_name": node["node_name"],
                            "revoked_at": r.revoked_at})
            log.warning("lead %s reports node %s (%s) revoked there at %s, after the records "
                        "this lead took the role from; it is still active here: smoking-pi "
                        "fleet revoke %s applies it", lead_id, r.node_id, node["node_name"],
                        r.revoked_at, r.node_id)
        if len(applied) > PENDING_MAX:
            log.warning("lead %s reports %d revocation(s) made after the copy; the first %d "
                        "are listed, %d more are not", lead_id, len(applied), PENDING_MAX,
                        len(applied) - PENDING_MAX)
        return applied

    def _invalid_token(self, source: str, version: int, detail: str):
        """Refuse an invalid token: token_invalid, or rate_limited once this
        source sent LOCKOUT_PER_SOURCE of them in the window. Only invalid
        tokens are ever throttled; the token is always looked up first."""
        self.registry.record_failure(source)
        count, wait = self.registry.failures_from(source)
        if count == registry_mod.LOCKOUT_PER_SOURCE:
            log.warning("enrollment: %s sent %d invalid join tokens in %d minutes; its "
                        "invalid tokens are answered rate_limited until the window slides "
                        "(a valid token still enrolls)", source, count,
                        registry_mod.LOCKOUT_WINDOW // 60)
        if count >= registry_mod.LOCKOUT_PER_SOURCE:
            raise Refused("rate_limited", detail + ", source throttled",
                          retry_after=min(wait, 86400), _version=version)
        raise Refused("token_invalid", detail, _version=version)

    def heartbeat(self, environ: dict):
        req, version = self._request(environ, protocol.HeartbeatRequest)
        try:
            record, cert = self._client(environ, req.node_id, version)
        except Refused as r:
            if (r.code in ("unauthenticated", "not_current_lead")
                    and self._renewed_by_newer_lead(environ, req)):
                # A probe the lead that replaced this one renewed: it holds
                # that lead's newer list. This lead stops serving (421).
                self._ahead(req)
            raise
        node = self.registry.node(req.node_id)
        if node is None:  # pragma: no cover - a cert row always has its node
            raise Refused("unauthenticated", "certificate for an unknown node", _version=version)
        if record.revoked or node["state"] in ("revoked", "left"):
            reason = "left" if node["state"] == "left" else "operator"
            log.info("heartbeat from revoked node %s: told to stop", req.node_id)
            return 200, protocol.HeartbeatResponse(
                protocol=version, server_time=self._server_time(),
                next_heartbeat=protocol.HEARTBEAT_MAX, lead_alerts=self.lead_alerts,
                directives=(protocol.Revoked(id=directive_id(), reason=reason),))
        if req.lead_epoch > self.endpoints.epoch:
            self._ahead(req)
        elif (req.lead_epoch == self.endpoints.epoch and req.lead_id is not None
              and req.lead_id != self.lead.lead_id):
            self._beside(req)
        if self.registry.claim_instance(req.node_id, req.instance_id) != "ok":
            raise Refused("duplicate_node", f"node {req.node_id}: a replaced instance spoke "
                          "again, two installations share this node id", _version=version)
        inv = req.inventory
        summary = protocol.redacted(req)
        if isinstance(summary.get("reconcile"), dict):
            # The counts go to the reconcile table (store.py), not into the
            # node's last report: where it stands is enough there.
            summary["reconcile"].pop("digests", None)
        if not self.registry.heartbeat(
                req.node_id, node_name=inv.node_name, site_name=inv.site_name,
                version=inv.version, edition=inv.edition, lead_epoch=req.lead_epoch,
                summary=summary, store_id=req.store_id,
                replication=summary.get("replication"), seed=summary.get("seed")):
            # Revoked (or left) between the checks above and this write.
            now = self.registry.node(req.node_id) or {}
            return 200, protocol.HeartbeatResponse(
                protocol=version, server_time=self._server_time(),
                next_heartbeat=protocol.HEARTBEAT_MAX, lead_alerts=self.lead_alerts,
                directives=(protocol.Revoked(
                    id=directive_id(),
                    reason="left" if now.get("state") == "left" else "operator"),))
        directives: list[Any] = []
        if req.lead_epoch < self.endpoints.epoch:
            directives.append(protocol.SetLeadEndpoints(id=directive_id(),
                                                        lead_endpoints=self.endpoints))
        if (pki.not_after(cert) - self._now() < RENEW_NUDGE
                or record.issuer != self.intermediate_sha256):
            # Near expiry, or issued by another lead's intermediate (the
            # role moved): a certificate from this lead's own.
            directives.append(protocol.RenewNow(id=directive_id()))
        if self.store is not None:
            directives.extend(self.store.on_heartbeat(req.node_id, req, directive_id,
                                                      node.get("reported_store_id")))
        return 200, protocol.HeartbeatResponse(
            protocol=version, server_time=self._server_time(),
            next_heartbeat=self.heartbeat_interval, lead_alerts=self.lead_alerts,
            loss_episode=self._loss_episode(req), directives=tuple(directives))

    def _loss_episode(self, req: protocol.HeartbeatRequest) -> protocol.LossEpisode | None:
        """Only to a probe this lead's alerter judges; said even when there
        is none, so the probe can tell a lead that watches from one that
        does not know how to, or has not read them yet since it started."""
        if (self.episodes is None or not self.episodes.ready or not self.lead_alerts
                or "alerts_by_lead" not in req.inventory.capabilities):
            return None
        return protocol.LossEpisode(since=self.episodes.since(req.node_id))

    def renew(self, environ: dict):
        req, version = self._request(environ, protocol.RenewRequest)
        record, cert = self._client(environ, req.node_id, version)
        node = self.registry.node(req.node_id)
        if record.revoked or node is None or node["state"] in ("revoked", "left"):
            raise Refused("revoked", f"renew from revoked node {req.node_id}", _version=version)
        if self.registry.claim_instance(req.node_id, req.instance_id) != "ok":
            raise Refused("duplicate_node", f"node {req.node_id}: renew from a second "
                          "installation", _version=version)
        try:
            csr = pki.load_node_csr(req.csr_pem, req.node_id)
        except pki.CsrRejected as err:
            raise Refused("bad_request", "certificate request refused",
                          reasons=tuple(f"csr_pem: {r}" for r in err.reasons),
                          _version=version) from None
        if pki.same_public_key(csr.public_key(), cert.public_key()):
            raise Refused("bad_request", "renewal reuses the current key",
                          reasons=("csr_pem: must be for a new key",), _version=version)
        leaf = self.ca.sign_node(csr, req.node_id)
        if not self.registry.add_cert(req.node_id, pki.fingerprint(leaf),
                                      format(leaf.serial_number, "x"), self.intermediate_sha256,
                                      int(pki.not_after(leaf).timestamp()),
                                      presented=record.fingerprint):
            # Revoked between the checks above and this write: the
            # certificate just signed is never recorded, so never valid here.
            raise Refused("revoked", f"renew from node {req.node_id}, revoked meanwhile",
                          _version=version)
        self.registry.seen(req.node_id)
        log.info("renewed node %s (certificate until %s)", req.node_id,
                 pki.rfc3339(pki.not_after(leaf)))
        return 200, protocol.RenewResponse(protocol=version, cert_chain=self.ca.chain(leaf),
                                           not_after=pki.rfc3339(pki.not_after(leaf)))

    def leave(self, environ: dict):
        req, version = self._request(environ, protocol.LeaveRequest)
        der = peer_cert_der(environ)
        record = self.registry.cert(pki.der_fingerprint(der)) if der else None
        node = self.registry.node(req.node_id)
        if (record is not None and node is not None and record.node_id == req.node_id
                and node["state"] == "left"):
            # Asked again (the first answer was lost): the same answer.
            return 200, protocol.LeaveResponse(protocol=version, state="left")
        record, _cert = self._client(environ, req.node_id, version)
        if record.revoked or node is None or node["state"] == "revoked":
            raise Refused("revoked", f"leave from revoked node {req.node_id}", _version=version)
        if self.registry.claim_instance(req.node_id, req.instance_id) != "ok":
            raise Refused("duplicate_node", f"node {req.node_id}: leave from a second "
                          "installation", _version=version)
        if not self.registry.set_state(req.node_id, "left",
                                       "drained" if req.drained else "not_drained"):
            raise Refused("revoked", f"leave from node {req.node_id}, revoked meanwhile",
                          _version=version)
        log.info("node %s left the fleet (queue drained: %s, %d bytes left)", req.node_id,
                 "yes" if req.drained else "no", req.remaining_bytes)
        if self.store is not None:
            self.store.close(req.node_id)
        return 200, protocol.LeaveResponse(protocol=version, state="left")

    # -- the store route -----------------------------------------------------

    def store_write(self, environ: dict, start_response):
        """``POST /fleet/store/api/v2/write``: one replication write of the
        node whose certificate this is, into its own bucket, passed to the
        lead's InfluxDB. Everything is checked before a byte of the body is
        read; the body then streams through untouched."""
        who: dict = {}
        try:
            target, headers, length = self._store_admit(environ, who)
            if not self._store_slots.acquire(blocking=False):
                raise Refused("unavailable", "store writes at their limit",
                              retry_after=STORE_RETRY_AFTER["busy"])
            try:
                status, out_headers, body = self._store_forward(
                    environ, target, headers, length)
            finally:
                self._store_slots.release()
        except Refused as r:
            status, body_obj = protocol.error(r.code, **r.extra)
            self._store_log(who.get("node_id", "?"), r, body_obj.error_id)
            body = protocol.encode_json(body_obj).encode()
            out_headers = [("Content-Type", "application/json"),
                           (protocol.STORE_REFUSED_HEADER, r.code)]
            if r.extra.get("retry_after"):
                out_headers.append(("Retry-After", str(r.extra["retry_after"])))
        except Exception:
            error_id = protocol.new_error_id()
            log.exception("store write: internal error (error_id %s)", error_id)
            status, body_obj = protocol.error("internal", error_id=error_id)
            body = protocol.encode_json(body_obj).encode()
            out_headers = [("Content-Type", "application/json"),
                           (protocol.STORE_REFUSED_HEADER, "internal")]
        if status != 204:
            out_headers.append(("Content-Length", str(len(body))))
        out_headers.append(("Cache-Control", "no-store"))
        start_response(f"{status} {_REASONS.get(status, 'Status')}", out_headers)
        return [body] if status != 204 else []

    def _store_log(self, node_id: str, r: Refused, error_id: str) -> None:
        """A refusal, logged once per STORE_LOG_EVERY per (node, code)."""
        now = time.monotonic()
        key = (node_id, r.code)
        if now - self._store_logged.get(key, -STORE_LOG_EVERY) < STORE_LOG_EVERY:
            return
        if len(self._store_logged) > 10000:
            self._store_logged.clear()
        self._store_logged[key] = now
        log.warning("store write from node %s: %s, %s (error_id %s; the same refusal for "
                    "this node is logged at most once a minute)", node_id, r.code, r.detail,
                    error_id)

    def _store_admit(self, environ: dict, who: dict) -> tuple[str, dict, int]:
        """(InfluxDB path and query, headers to send, body length), or
        Refused. ``who["node_id"]`` is set once the certificate names one."""
        if environ.get("REQUEST_METHOD") != "POST":
            raise Refused("bad_request", "store route: not POST",
                          reasons=("method: POST only",))
        if not self.lead.serving:
            # 503 with Retry-After, not 421: every agent since v2.56.0 holds
            # it (a 429 to its InfluxDB), so the write stays queued.
            raise Refused("unavailable", "store write to a lead that does not serve",
                          retry_after=STORE_RETRY_AFTER["not_lead"])
        der = peer_cert_der(environ)
        if der is None:
            raise Refused("unauthenticated", "store write without a client certificate")
        record = self.registry.cert(pki.der_fingerprint(der))
        if record is None:
            raise Refused("unauthenticated", "store write with a certificate not issued here")
        node_id = who["node_id"] = record.node_id
        node = self.registry.node(node_id)
        if record.revoked or node is None or node["state"] in ("revoked", "left"):
            raise Refused("revoked", f"store write from revoked or departed node {node_id}")
        if node["state"] != "active":
            raise Refused("revoked", f"store write from node {node_id} in state conflict")
        if record.not_after <= self.clock():
            raise Refused("unauthenticated", f"store write from node {node_id} with an "
                          "expired certificate")
        store = self.store
        if store is None or not store.configured or store.is_lead_self(node_id):
            raise Refused("unavailable", f"store write from node {node_id}: this lead has "
                          "no store for it", retry_after=STORE_RETRY_AFTER["no_store"])
        row = self.registry.node_store(node_id)
        if row is None or not row.get("auth_id"):
            raise Refused("unavailable", f"store write from node {node_id}: its bucket or "
                          "token is not ready", retry_after=STORE_RETRY_AFTER["no_store"])
        try:
            query = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True,
                             strict_parsing=True, max_num_fields=8)
        except ValueError:
            raise Refused("bad_request", "store write: unreadable query",
                          reasons=("query: unreadable",)) from None
        reasons = []
        if not set(query) <= _QUERY_KEYS or any(len(v) != 1 for v in query.values()):
            reasons.append("query: bucket, org (or orgID) and precision, once each")
        org = (query.get("orgID") or query.get("org") or [""])[0]
        if "org" in query and "orgID" in query:
            reasons.append("query: org or orgID, not both")
        if org not in (row["org_id"], store.cfg.org):
            reasons.append("query: org is not this store's")
        if (query.get("bucket") or [""])[0] not in (row["bucket_id"], row["bucket_name"]):
            reasons.append("query: bucket is not this node's")
        asked = (query.get("precision") or [""])[0]
        # The literal from the list, never the request's own string.
        precision = next((p for p in _PRECISIONS if p == asked), "")
        if asked and not precision:
            reasons.append("query: precision is one of ns, us, ms, s")
        auth = environ.get("HTTP_AUTHORIZATION", "")
        if not _AUTH.fullmatch(auth):
            reasons.append("Authorization: Token and the node's write token")
        encoding = environ.get("HTTP_CONTENT_ENCODING", "").strip().lower()
        if encoding not in ("", "identity", "gzip"):
            reasons.append("Content-Encoding: gzip or none")
        try:
            length = int(environ.get("CONTENT_LENGTH") or "")
        except ValueError:
            length = -1
        if length < 0:
            reasons.append("Content-Length: required")
        if reasons:
            raise Refused("bad_request", f"store write from node {node_id} refused: "
                          + "; ".join(reasons), reasons=tuple(reasons))
        if length > protocol.MAX_STORE_BODY_BYTES:
            raise Refused("too_large", f"store write from node {node_id} over the limit")
        # The query sent on is built here from the registry's ids, never
        # copied from the request.
        target = (f"/api/v2/write?org={row['org_id']}&bucket={row['bucket_id']}"
                  + (f"&precision={precision}" if precision else ""))
        headers = {"Authorization": auth, "Content-Length": str(length),
                   "Content-Type": (environ.get("CONTENT_TYPE")
                                    or "text/plain; charset=utf-8")[:100],
                   "User-Agent": (environ.get("HTTP_USER_AGENT") or "fleet-lead")[:100]}
        if encoding == "gzip":
            headers["Content-Encoding"] = "gzip"
        return target, headers, length

    def _store_forward(self, environ: dict, target: str, headers: dict,
                       length: int) -> tuple[int, list, bytes]:
        """Stream the body to InfluxDB and return its answer. Refused
        ``unavailable`` when InfluxDB cannot be reached or the node's body
        stalls (the node retries), ``too_large`` when a gzip body inflates
        past MAX_STORE_DECODED_BYTES, ``bad_request`` when it is shorter
        than its Content-Length. Any refusal after the first byte went to
        InfluxDB closes that connection before the body is complete, so
        InfluxDB writes nothing of it."""
        source = environ["wsgi.input"]
        client = environ.get("gunicorn.socket")
        timeouts = hasattr(client, "settimeout") and hasattr(client, "gettimeout")
        prior = client.gettimeout() if timeouts else None
        inflate = _Inflation() if headers.get("Content-Encoding") == "gzip" else None
        deadline = self.monotonic() + STORE_BODY_DEADLINE
        conn = self.store.connect()
        try:
            try:
                conn.putrequest("POST", target, skip_accept_encoding=True)
                for name, value in headers.items():
                    conn.putheader(name, value)
                conn.endheaders()
            except (OSError, http.client.HTTPException):
                raise Refused("unavailable", "store write: InfluxDB did not answer",
                              retry_after=STORE_RETRY_AFTER["influx"]) from None
            left = length
            while left > 0:
                remaining = deadline - self.monotonic()
                if remaining <= 0:
                    raise Refused("unavailable", "store write: the node's body took longer "
                                  f"than {STORE_BODY_DEADLINE} s",
                                  retry_after=STORE_RETRY_AFTER["stalled"])
                if timeouts:
                    client.settimeout(min(STORE_READ_TIMEOUT, remaining))
                try:
                    chunk = source.read(min(STORE_CHUNK, left))
                except (socket.timeout, TimeoutError, OSError):
                    raise Refused("unavailable", "store write: the node's body stalled",
                                  retry_after=STORE_RETRY_AFTER["stalled"]) from None
                if not chunk:
                    # The node went away mid-body.
                    raise Refused("bad_request", "store write: body shorter than its "
                                  "Content-Length", reasons=("body: truncated",))
                if inflate is not None:
                    inflate.feed(chunk)
                    if not inflate.valid:
                        inflate = None  # not gzip after all: InfluxDB says so
                    elif inflate.total > MAX_STORE_DECODED_BYTES:
                        raise Refused("too_large", "store write: gzip body inflates past "
                                      "the limit")
                try:
                    conn.send(chunk)
                except (OSError, http.client.HTTPException):
                    raise Refused("unavailable", "store write: InfluxDB did not answer",
                                  retry_after=STORE_RETRY_AFTER["influx"]) from None
                left -= len(chunk)
            try:
                resp = conn.getresponse()
                body = resp.read(256 * 1024)
            except (OSError, http.client.HTTPException):
                raise Refused("unavailable", "store write: InfluxDB did not answer",
                              retry_after=STORE_RETRY_AFTER["influx"]) from None
        finally:
            conn.close()
            if timeouts:
                try:
                    client.settimeout(prior)
                except OSError:
                    pass
        out = []
        for name in STORE_PASSED_HEADERS:
            value = resp.getheader(name)
            if value:
                out.append((name, value[:200]))
        return resp.status, out, body
