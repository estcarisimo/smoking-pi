"""HTTPS to a lead, and one protocol exchange over it.

The transport is injected everywhere (:class:`Transport`): tests hand the
agent a fake one and nothing here opens a socket in a test. The real one,
:class:`HttpsTransport`, is :mod:`http.client` over an :class:`ssl.SSLContext`
whose only trust anchor is the pinned fleet root (never the system store),
with hostname checking on, presenting the node's chain for mTLS.

The one unverified request is ``GET /fleet/root`` during a join, before
anything is pinned: its answer is accepted only if its SHA-256 matches the
join string's (:func:`fleet.chain.pinned_root`), so an attacker on the path
can make a join fail, never succeed.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import socket
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from . import protocol


@dataclass(frozen=True)
class Tls:
    """How to talk to a lead. ``root`` None: unverified (the root fetch only).
    ``pins``: SHA-256 of the intermediates a lead's chain must carry one of
    (the lead list's ``lead_intermediates``); empty, any chain to the root."""

    root: Path | None
    chain: Path | None = None
    key: Path | None = None
    pins: tuple[str, ...] = ()


#: Why no HTTP answer came, as a literal kind (:func:`failure_kind`).
#: ``not_pinned``: the lead's chain reaches the fleet root, through an
#: intermediate the lead list does not pin (a retired or unknown lead).
#: ``foreign``: the peer's certificate does not lead to the fleet root at all
#: (self-signed, or another CA): not a lead of this fleet. ``certificate``:
#: any other failed check (expired, not yet valid: a lead with a wrong
#: clock looks like this). ``no_route``: no route to the host or network.
#: ``connect_timeout``: the TCP connection itself was not accepted in time;
#: ``timeout``: it was, and then the TLS handshake or the answer did not come
#: in time (a lead that hangs, or a paused container behind a proxy that
#: accepts the connection). ``network``: any other socket error.
FAILURE_KINDS = ("hostname", "certificate", "foreign", "tls", "timeout", "connect_timeout",
                 "refused", "dns", "local_credentials", "network", "no_route",
                 "not_pinned", "reset")
#: Nothing accepted a TCP connection at the address: no listener, no route,
#: or no answer to the connection attempt in time (`fleet lead promote
#: --old-lead-gone`: gone). A timeout after the connection was accepted is
#: not one of them: something is there.
NO_ANSWER_KINDS = ("connect_timeout", "refused", "no_route")
#: Any other failure does not say by itself whether a lead answered:
#: `fleet lead promote --old-lead-gone` then reads what the peer presents
#: (HttpsTransport.peer) and decides from that (promote.peer_category).

#: OpenSSL's X509_V_ERR_DEPTH_ZERO_SELF_SIGNED_CERT, SELF_SIGNED_CERT_IN_CHAIN,
#: UNABLE_TO_GET_ISSUER_CERT_LOCALLY, UNABLE_TO_VERIFY_LEAF_SIGNATURE and
#: UNABLE_TO_GET_ISSUER_CERT: the chain does not reach the trusted root.
_FOREIGN = (18, 19, 20, 21, 2)
#: errno values that mean no route to the address.
_NO_ROUTE = (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENETDOWN)

#: OpenSSL's X509_V_ERR_HOSTNAME_MISMATCH and X509_V_ERR_IP_ADDRESS_MISMATCH.
_NAME_MISMATCH = (62, 64)


class TransportError(Exception):
    """No HTTP answer: refused, timed out, TLS failed. ``reason`` is one of
    FAILURE_KINDS, chosen from the exception's class (and, for a failed
    certificate check, its numeric code), never its text."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def failure_kind(err: BaseException) -> str:
    """A literal from FAILURE_KINDS for a connection failure."""
    if isinstance(err, ssl.SSLCertVerificationError):
        code = getattr(err, "verify_code", None)
        if code in _NAME_MISMATCH:
            return "hostname"
        return "foreign" if code in _FOREIGN else "certificate"
    if isinstance(err, ssl.SSLError):
        return "tls"
    if isinstance(err, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(err, ConnectionRefusedError):
        return "refused"
    if isinstance(err, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
                        http.client.HTTPException)):
        return "reset"
    if isinstance(err, socket.gaierror):
        return "dns"
    if isinstance(err, OSError) and err.errno in _NO_ROUTE:
        return "no_route"
    return "network"


def _connect_kind(err: BaseException) -> str:
    """failure_kind for an error positively raised by the TCP connection
    attempt itself: a timeout there is ``connect_timeout``."""
    kind = failure_kind(err)
    return "connect_timeout" if kind == "timeout" else kind


def _later_kind(err: BaseException) -> str:
    """failure_kind for an error NOT known to come from the connection
    attempt: never one of NO_ANSWER_KINDS (something may be there), so a
    refused or unroutable established flow is ``reset`` or ``network``."""
    kind = failure_kind(err)
    if kind == "refused":
        return "reset"
    if kind in NO_ANSWER_KINDS:
        return "network"
    return kind


class Transport(Protocol):
    def request(self, method: str, url: str, body: bytes | None,
                tls: Tls) -> tuple[int, bytes]:
        """(HTTP status, at most MAX_BODY_BYTES + 1 bytes of body)."""


def context(tls: Tls) -> ssl.SSLContext:
    """The TLS client context. With a root: CERT_REQUIRED, hostname checked,
    that root the only CA (a missing or unreadable root file raises; there
    is no fallback to any other store). ``root=None`` (the join's root fetch
    alone) is the one way to an unverified context that is then trusted;
    :func:`unverified_context` only ever reads what a peer presents."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # CERT_REQUIRED + hostname check
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if tls.root is None:
        # The join's root fetch: nothing is pinned yet, and the answer is
        # checked against the join string's fingerprint (module docstring).
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    else:
        ctx.load_verify_locations(cafile=str(tls.root))
    if tls.chain is not None:
        ctx.load_cert_chain(certfile=str(tls.chain), keyfile=str(tls.key))
    return ctx


def unverified_context() -> ssl.SSLContext:
    """A client context that verifies nothing (TLS 1.2 and up, as every
    lead speaks): to READ the certificates a peer presents (Peer), never to
    trust what it answers. Nothing is sent over it. A peer that only speaks
    an older version yields no chain: "cannot tell"."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def chain_of(tls_end) -> tuple[bytes, ...]:
    """The certificates a peer presented (DER, leaf first), after a
    handshake with :func:`unverified_context` (an SSLSocket or SSLObject)."""
    try:
        return tuple(bytes(c) for c in tls_end.get_unverified_chain() or ())
    except (AttributeError, ValueError, ssl.SSLError):
        return ()


@dataclass(frozen=True)
class Peer:
    """What is at an address, read without trusting it (HttpsTransport.peer):
    ``chain`` (a TLS handshake completed; ``certs`` its certificates, DER),
    ``http`` (no TLS, but a plain HTTP server answered), or ``none``
    (nothing could be read: ``detail`` is the failure kind)."""

    kind: str
    certs: tuple = ()
    detail: str = ""


def chain_pinned(der_chain, pins) -> bool:
    """Whether an intermediate of a verified chain (DER, leaf first, the
    trust anchor last) is one of ``pins``. Pins name intermediates: the
    leaf and the root are never matched, so a root listed by mistake pins
    nothing, and a chain without an intermediate is never pinned."""
    chain = list(der_chain)
    return any(hashlib.sha256(bytes(der)).hexdigest() in pins for der in chain[1:-1])


def check_pins(sock, tls: Tls) -> None:
    """After the handshake: refuse a lead whose verified chain carries none
    of the pinned intermediates. Nothing to check without pins."""
    if not tls.pins:
        return
    try:
        chain = sock.get_verified_chain()
    except (AttributeError, ValueError, ssl.SSLError):
        raise TransportError("not_pinned") from None
    if not chain_pinned(chain or (), set(tls.pins)):
        raise TransportError("not_pinned")


class HttpsTransport:
    def __init__(self, timeout: float = 20.0, max_body: int = protocol.MAX_BODY_BYTES):
        self.timeout = timeout
        #: The most of an answer read (one byte more, so a caller sees it is
        #: over): protocol messages; a standby's registry copy is larger.
        self.max_body = max_body

    def peer(self, url: str) -> Peer:
        """Read what is at ``url`` without trusting it: a TLS handshake that
        verifies nothing, for the certificates presented; failing that, a
        plain HTTP request on a new connection. Sends no data over TLS."""
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port or 443
        try:
            raw = socket.create_connection((host, port), timeout=self.timeout)
        except OSError as err:
            return Peer("none", detail=_connect_kind(err))
        try:
            tls = unverified_context().wrap_socket(raw, server_hostname=host,
                                                   do_handshake_on_connect=False)
        except (OSError, ValueError, ssl.SSLError) as err:
            raw.close()
            return Peer("none", detail=_later_kind(err))
        try:
            tls.do_handshake()
            certs, kind = chain_of(tls), ""
        except (OSError, ssl.SSLError) as err:
            # A handshake can fail after the peer's certificates arrived (a
            # lead that wants a client certificate, over TLS 1.2): what was
            # presented is still read.
            certs, kind = chain_of(tls), _later_kind(err)
        finally:
            tls.close()
        if certs:
            return Peer("chain", certs)
        if not kind:
            return Peer("none", detail="no_certificates")
        try:
            with socket.create_connection((host, port), timeout=self.timeout) as plain:
                plain.sendall(b"HEAD / HTTP/1.0\r\nHost: " + host.encode("ascii", "ignore")
                              + b"\r\n\r\n")
                head = plain.recv(16)
        except OSError:
            return Peer("none", detail=kind)
        return Peer("http") if head.startswith(b"HTTP/") else Peer("none", detail=kind)

    def request(self, method: str, url: str, body: bytes | None,
                tls: Tls) -> tuple[int, bytes]:
        parts = urlsplit(url)
        try:
            ctx = context(tls)
            conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443,
                                               context=ctx, timeout=self.timeout)
        except (OSError, ValueError, ssl.SSLError):
            raise TransportError("local_credentials") from None
        headers = {"User-Agent": "smoking-pi-fleet-agent", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        # Fail safe: an error counts as the connection attempt's own (a
        # connect timeout is "gone" to the unplanned promote) only when this
        # positively saw the attempt raise it; anything else, including the
        # hook never being called, is an error after it.
        connect_failed: list[BaseException] = []

        def tcp(*args, **kwargs):
            try:
                return socket.create_connection(*args, **kwargs)
            except BaseException as err:
                connect_failed.append(err)
                raise

        conn._create_connection = tcp
        try:
            conn.connect()
            check_pins(conn.sock, tls)
            conn.request(method, parts.path or "/", body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read(self.max_body + 1)
        except (OSError, ssl.SSLError, http.client.HTTPException) as err:
            if connect_failed and connect_failed[-1] is err:
                kind = _connect_kind(err)
            else:
                kind = _later_kind(err)
            raise TransportError(kind) from None
        finally:
            conn.close()


class LeadError(Exception):
    """A non-2xx answer. ``code`` is the ErrorResponse's (``internal`` when
    the body was not one); ``body`` the decoded ErrorResponse, if any."""

    def __init__(self, status: int, body: protocol.ErrorResponse | None):
        self.status = status
        self.body = body
        self.code = body.code if body is not None else "internal"
        super().__init__(self.code)


class BadAnswer(Exception):
    """A 2xx answer that is not the message the route promises. ``reasons``
    are the protocol's literal validation reasons."""

    def __init__(self, reasons: tuple[str, ...]):
        self.reasons = tuple(reasons)
        super().__init__("; ".join(self.reasons))


def route_url(base: str, route: str) -> str:
    return base.rstrip("/") + route


def call(transport: Transport, base: str, method: str, route: str, message: Any,
         response_cls: type, tls: Tls) -> Any:
    """Send ``message`` (or nothing), return the decoded ``response_cls``.
    Raises TransportError, LeadError or BadAnswer."""
    body = protocol.encode_json(message).encode() if message is not None else None
    status, data = transport.request(method, route_url(base, route), body, tls)
    if len(data) > protocol.MAX_BODY_BYTES:
        raise BadAnswer(("body: too large",))
    if 200 <= status < 300:
        try:
            return protocol.decode_json(response_cls, data)
        except protocol.ValidationError as err:
            raise BadAnswer(err.reasons) from None
    try:
        error = protocol.decode_json(protocol.ErrorResponse, data)
    except protocol.ValidationError:
        error = None
    raise LeadError(status, error)
