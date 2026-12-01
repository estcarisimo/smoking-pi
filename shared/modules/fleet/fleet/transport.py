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
#: ``network``: any other socket error.
FAILURE_KINDS = ("hostname", "certificate", "foreign", "tls", "timeout", "refused", "dns",
                 "local_credentials", "network", "no_route", "not_pinned", "reset")
#: Nothing answered at the address: no listener, no route, no answer in
#: time (`fleet lead promote --old-lead-gone`: gone).
NO_ANSWER_KINDS = ("timeout", "refused", "no_route")
#: Something answered that is provably not a lead of this fleet: no TLS at
#: all (plain HTTP, a captive portal), or a certificate outside its root.
NOT_A_LEAD_KINDS = ("tls", "foreign")
#: Nothing can be told from here: the name does not resolve (this Pi's
#: resolver may be the one broken), the connection was cut after it was
#: accepted, any other socket error. Every other kind is a lead of this
#: fleet answering (an HTTP status; a fleet certificate for another host,
#: another intermediate, or out of date).
UNSURE_KINDS = ("dns", "reset", "network")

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


class Transport(Protocol):
    def request(self, method: str, url: str, body: bytes | None,
                tls: Tls) -> tuple[int, bytes]:
        """(HTTP status, at most MAX_BODY_BYTES + 1 bytes of body)."""


def context(tls: Tls) -> ssl.SSLContext:
    """The TLS client context. With a root: CERT_REQUIRED, hostname checked,
    that root the only CA (a missing or unreadable root file raises; there
    is no fallback to any other store). ``root=None`` (the join's root fetch
    alone) is the one way to an unverified context."""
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
        try:
            conn.connect()
            check_pins(conn.sock, tls)
            conn.request(method, parts.path or "/", body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read(self.max_body + 1)
        except (OSError, ssl.SSLError, http.client.HTTPException) as err:
            raise TransportError(failure_kind(err)) from None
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
