"""The Fleet protocol between a node's agent and a lead: the one contract.

Standard library only. Every message is a frozen dataclass whose fields carry
a :class:`Spec`; :func:`decode` validates a received JSON object against it
strictly, :func:`encode` produces the JSON object to send, and
:func:`reference_markdown` writes the reference in docs/fleet-reference.md from the same
specs (a test fails when the two differ), so code and docs cannot drift.

Transport (HTTPS, JSON bodies, ``Content-Type: application/json``):

=========================  =====================  ============================
Route                      Authentication         Bodies
=========================  =====================  ============================
``GET  /fleet/root``       none; the node pins    → :class:`RootResponse`
                           the answer by the
                           join string's
                           fingerprint
``POST /fleet/enroll``     TLS (server verified   :class:`EnrollRequest` →
                           against the pinned     :class:`EnrollResponse`
                           root), join token
``POST /fleet/heartbeat``  mTLS                   :class:`HeartbeatRequest` →
                                                  :class:`HeartbeatResponse`
``POST /fleet/renew``      mTLS                   :class:`RenewRequest` →
                                                  :class:`RenewResponse`
``POST /fleet/leave``      mTLS                   :class:`LeaveRequest` →
                                                  :class:`LeaveResponse`
``POST /fleet/store/``     mTLS; then the node's  InfluxDB line protocol, as
``api/v2/write``           write token, checked   InfluxDB's own write call →
                           by InfluxDB            InfluxDB's answer, passed on
=========================  =====================  ============================

The store route is the data plane: :data:`STORE_WRITE_PATH`. It takes the
InfluxDB 2 write call a node's replication makes (``bucket`` and ``org`` in
the query, both this node's: its bucket id or name, the store's org id or
name; ``precision`` optional), only from an active node's certificate, and
passes the body untouched (gzip included) with the node's
``Authorization: Token`` to the lead's InfluxDB, whose status, body and
``Retry-After`` come back as they were. What the lead refuses itself comes
as an :class:`ErrorResponse` with :data:`STORE_REFUSED_HEADER` set to its
code: ``revoked`` (403) for a revoked or departed node, which must stop
replicating; ``unauthenticated`` (401) for a missing, unknown or expired
certificate; ``bad_request`` (400) for anything that is not this node's
write call; ``too_large`` (413) above :data:`MAX_STORE_BODY_BYTES`;
``unavailable`` (503, with ``retry_after``) when the store or its InfluxDB
cannot take writes now.

Any non-2xx answer carries an :class:`ErrorResponse`; :data:`ERROR_STATUS`
maps each error code to its HTTP status and :data:`ERROR_ACTION` says what
the agent does about it.

Compatibility rules (docs/fleet-reference.md, "Compatibility rules"):

* **Version negotiation is per request.** Every request carries
  ``protocol`` (the highest version the sender speaks) and ``protocol_min``
  (the lowest). The lead answers in :func:`negotiate`'s result, the highest
  version both speak, and says which in the response's ``protocol``; with no
  common version it answers ``protocol_unsupported`` with the range it
  speaks in ``supported_min``/``supported_max``. Nothing is stored, so a lead
  or an agent can be upgraded on its own.
* **Unknown fields are ignored**, at every level, by both sides: a newer peer
  may add an *optional* field without a version bump. Adding a required
  field, removing one, or changing a field's meaning or type is a new
  version.
* **Known fields are strict**: wrong type, out of range, malformed or missing
  (when required) rejects the whole message with ``bad_request``.
* **Open vocabularies** (``lead_mode``, ``role``, ``edition``, capability and
  profile names, error and directive ``type``/``code`` strings) accept any
  token matching :data:`TOKEN_PATTERN`; a value the receiver does not know
  is kept as-is and treated as "other". So ``lead_mode: "elected"`` needs no
  version bump.
* **Unknown directive types** are not applied. The agent reports each one in
  its next heartbeat's ``directive_results`` with status ``ignored``, and the
  lead decides (an older agent never guesses at a newer instruction). A
  directive of a known type whose arguments fail validation is reported
  ``invalid``; the other directives of the same response still apply.
* **A directive without a usable id** cannot be reported back: it is
  dropped (``HeartbeatResponse.malformed``, for the agent to log), and the
  rest of the response applies, ``revoked`` first. The lead never sends one.
* **Unknown error codes** are handled as ``internal`` (back off and retry).
* **Optional fields** may be omitted or ``null``; both mean absent. A
  required field is never ``null``.
* **Size**: a body above :data:`MAX_BODY_BYTES` is refused unread
  (``too_large``), by both sides.
* **Certificates**: every field that carries the sender's or the node's own
  certificate is a chain, leaf first (``cert_chain``). The exceptions are
  trust anchors, single self-standing certificates: ``RootResponse.root_pem``
  (the fleet root the node pins) and ``StoreDescriptor.ca_pem``.

Secrets (the join token, the store's write token) are :class:`Secret`
values: their ``repr`` and ``str`` are redacted, :func:`redacted` replaces
them in a dict meant for a log, and only :func:`encode` reveals them, for
the wire. Private keys never enter a message at all.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import hmac
import ipaddress
import json
import re
import secrets
import typing
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

#: The versions this code speaks. A lead or agent answers any request whose
#: [protocol_min, protocol] range overlaps this one.
PROTOCOL_MIN = 1
PROTOCOL_MAX = 1

#: Open vocabulary values: lowercase ASCII, a letter first, at most 32
#: characters. Every pattern here is matched whole (re.fullmatch), in ASCII
#: mode: `$` alone would accept a trailing newline, and `\d` other scripts'
#: digits.
TOKEN_PATTERN = r"[a-z][a-z0-9_-]{0,31}"

#: Heartbeat pacing, in seconds. The lead chooses ``next_heartbeat`` within
#: [HEARTBEAT_MIN, HEARTBEAT_MAX]; an agent that cannot reach any lead backs
#: off from BACKOFF_MIN, doubling with +-20 % jitter, up to BACKOFF_MAX.
HEARTBEAT_DEFAULT = 60
HEARTBEAT_MIN = 10
HEARTBEAT_MAX = 3600
BACKOFF_MIN = 30
BACKOFF_MAX = 1800

#: A lead treats an instance id it has already seen replaced as a second
#: live copy of the node (docs/fleet.md, "Two installations, one node id").
#: How long it remembers the replaced one:
INSTANCE_MEMORY_SECONDS = 7 * 24 * 3600

#: The largest request or response body either side reads, in bytes.
MAX_BODY_BYTES = 256 * 1024

#: The store route (see the module docstring): the store's base URL in a
#: StoreDescriptor ends with STORE_PATH, and a node's agent forwards each
#: replication write to STORE_WRITE_PATH (InfluxDB's own write path under
#: it), with InfluxDB's query string and its ``Authorization: Token``.
STORE_PATH = "/fleet/store"
STORE_WRITE_PATH = STORE_PATH + "/api/v2/write"
#: Largest write body the store route takes (bytes as sent, gzip or not).
MAX_STORE_BODY_BYTES = 32 * 1024 * 1024
#: Set on every store-route answer the lead itself makes (an ErrorResponse
#: with this code); absent from an answer InfluxDB made. So a forwarder
#: tells "the lead refused" (stop on ``revoked``/``unauthenticated``, as
#: ERROR_ACTION says) from "InfluxDB answered" (passed on to the node's
#: replication as it came).
STORE_REFUSED_HEADER = "X-Fleet-Refused"

#: Client certificates last this long; the agent renews from 2/3 of it on.
CERT_LIFETIME_DAYS = 90

#: The join string's prefix, which is also its format version.
JOIN_PREFIX = "spfleet1_"
#: A lead join string: what `smoking-pi fleet lead token` prints for a
#: second lead (LeadJoinString). Its own prefix, so one is never mistaken
#: for the other.
LEAD_JOIN_PREFIX = "spfleetlead1_"
#: The routes between leads (docs/fleet-reference.md, "A standby lead").
LEAD_ENROLL_PATH = "/fleet/lead/enroll"
LEAD_SNAPSHOT_PATH = "/fleet/lead/snapshot"
LEAD_HANDOVER_PATH = "/fleet/lead/handover"
LEAD_STATE_PATH = "/fleet/lead/state"
LEAD_HISTORY_PATH = "/fleet/lead/history"
LEAD_HISTORY_COUNT_PATH = LEAD_HISTORY_PATH + "/count"
LEAD_HISTORY_POINTS_PATH = LEAD_HISTORY_PATH + "/points"

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII)
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", re.ASCII)
_HEX16 = r"[0-9a-f]{16}"
_SHA256 = r"[0-9a-f]{64}"
_ID = r"[A-Za-z0-9_-]{1,64}"
# A human name: letters, digits, space and . _ - ' ( ), 1 to 64 characters.
# A human name: letters and digits of any script (a site may well be
# "Zürich" or "Cocina de Mamá"), space and . _ - ' ( ), 1 to 64 characters,
# in NFC form. Not ASCII on purpose; every other pattern here is.
_NAME = re.compile(r"[\w .'()-]{1,64}")
_JOIN_TOKEN = r"[A-Za-z0-9_-]{32,128}"
_WRITE_TOKEN = r"[A-Za-z0-9_=+/-]{16,256}"
_PEM_CERT = re.compile(
    r"-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----\n?", re.ASCII)
_PEM_CSR = re.compile(
    r"-----BEGIN CERTIFICATE REQUEST-----\n[A-Za-z0-9+/=\n]+"
    r"-----END CERTIFICATE REQUEST-----\n?", re.ASCII)
_PEM_MAX = 8192


class ValidationError(ValueError):
    """A received message did not pass its schema.

    ``reasons`` are literal strings built from the schema's own field paths
    and fixed phrases, never from the received values or an exception's
    text, so they are safe to log and to return in a ``bad_request``.
    """

    def __init__(self, reasons: list[str] | tuple[str, ...]):
        self.reasons = tuple(reasons)
        super().__init__("; ".join(self.reasons))


class Secret:
    """A credential that must not reach a log, a ``repr`` or a status file.

    ``reveal()`` is the one way to read it; :func:`encode` calls it to put the
    value on the wire. Comparison is constant-time.

    It refuses to be pickled, which also makes ``copy.deepcopy`` and
    ``dataclasses.asdict`` fail on any message holding one: use
    :func:`encode` (wire) or :func:`redacted` (logs) instead, and
    ``dataclasses.replace`` to derive a message.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str):
        if not isinstance(value, str):
            raise TypeError("Secret takes a str")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret('<redacted>')"

    def __str__(self) -> str:
        return "<redacted>"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Secret):
            return NotImplemented
        return hmac.compare_digest(self._value.encode(), other._value.encode())

    def __hash__(self) -> int:
        return hash(Secret)

    def __reduce__(self):
        raise TypeError("a Secret is not pickled")


# ---------------------------------------------------------------------------
# Field specs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Spec:
    """How one field is validated, and how the reference describes it."""

    kind: str
    doc: str
    required: bool = True
    of: Any = None            # "object": the dataclass; "list": the item Spec
    min: int | None = None    # "int": bounds; "list"/"chain": item counts
    max: int | None = None
    max_len: int | None = None
    pattern: str | None = None
    values: tuple[str, ...] = ()  # "token": the values known today
    secret: bool = False


def spec(kind: str, doc: str, absent: Any = (), **kw: Any) -> Any:
    """A dataclass field carrying its Spec. Optional fields default to None,
    optional lists to an empty tuple, or to ``absent`` (None) where an empty
    list and no answer mean different things."""
    s = Spec(kind, doc, **kw)
    default: Any = dataclasses.MISSING
    if not s.required:
        default = absent if kind in ("list", "chain") else None
    return field(default=default, metadata={"spec": s})


def _specs(cls: type) -> list[tuple[str, Spec]]:
    """The wire fields. A field without a Spec is local (never sent)."""
    return [(f.name, f.metadata["spec"]) for f in dataclasses.fields(cls)
            if "spec" in f.metadata]


def now_rfc3339() -> str:
    """The protocol's time format: UTC, seconds, ``Z``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def valid_uuid(value: str) -> bool:
    """A lowercase UUID, as the protocol writes ids."""
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _full(pattern: str, value: str) -> bool:
    return re.fullmatch(pattern, value, re.ASCII) is not None


def valid_name(value: str) -> bool:
    """See _NAME: any script's letters and digits, NFC, no outer spaces."""
    return (bool(_NAME.fullmatch(value)) and value.strip() == value
            and unicodedata.normalize("NFC", value) == value)


def valid_https_url(value: str) -> bool:
    """https://host[:port][/path], no credentials, query or fragment."""
    if not isinstance(value, str) or len(value) > 512 or any(c.isspace() for c in value):
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if port is not None and not 0 < port < 65536:
        return False
    host = parts.hostname
    if ":" in host or re.fullmatch(r"[0-9.]+", host, re.ASCII):
        # An address literal. As common/links.py: no zone id, nothing a
        # second machine cannot reach (link-local, unspecified, loopback is
        # allowed for a lead on the same host).
        if "%" in host:
            return False
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            return False
        return not (addr.is_link_local or addr.is_unspecified or addr.is_multicast)
    if len(host) > 253:
        return False
    labels = host.rstrip(".").split(".")
    return all(re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label, re.ASCII)
               for label in labels)


def _check(s: Spec, value: Any, path: str, out: list[str]) -> Any:
    """Validate one value; append reasons to ``out``; return the decoded value."""
    k = s.kind
    if k == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            out.append(f"{path}: must be an integer")
            return None
        if (s.min is not None and value < s.min) or (s.max is not None and value > s.max):
            out.append(f"{path}: out of range")
        return value
    if k == "bool":
        if not isinstance(value, bool):
            out.append(f"{path}: must be true or false")
        return value
    if k == "object":
        if not isinstance(value, dict):
            out.append(f"{path}: must be an object")
            return None
        return _decode_into(s.of, value, path, out)
    if k in ("list", "chain"):
        if not isinstance(value, list):
            out.append(f"{path}: must be a list")
            return ()
        if (s.min is not None and len(value) < s.min) or (s.max is not None and len(value) > s.max):
            out.append(f"{path}: wrong number of items")
        item = s.of if k == "list" else Spec("pem", "")
        return tuple(_check(item, v, f"{path}[{i}]", out) for i, v in enumerate(value))
    if not isinstance(value, str):
        out.append(f"{path}: must be a string")
        return None
    if s.max_len is not None and len(value) > s.max_len:
        out.append(f"{path}: too long")
        return None
    ok = True
    if k == "str":
        ok = s.pattern is None or _full(s.pattern, value)
    elif k == "secret":
        ok = s.pattern is None or _full(s.pattern, value)
        return Secret(value) if ok else out.append(f"{path}: malformed")
    elif k == "token":
        ok = _full(TOKEN_PATTERN, value)
    elif k == "uuid":
        ok = _UUID.fullmatch(value) is not None
    elif k == "time":
        ok = _TIME.fullmatch(value) is not None
        if ok:
            try:
                parse_time(value)
            except ValueError:
                ok = False
    elif k == "name":
        ok = valid_name(value)
    elif k == "https_url":
        ok = valid_https_url(value)
    elif k == "pem":
        ok = len(value) <= _PEM_MAX and _PEM_CERT.fullmatch(value) is not None
    elif k == "csr":
        ok = len(value) <= _PEM_MAX and _PEM_CSR.fullmatch(value) is not None
    elif k == "text":
        # No control (C0, DEL, C1: U+0085), format, line or paragraph
        # separator (U+2028/9): one log line stays one line.
        ok = not any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in value)
    else:  # pragma: no cover - a spec typo, caught by the tests
        raise AssertionError(f"unknown kind {k}")
    if not ok:
        out.append(f"{path}: malformed")
    return value


def _decode_into(cls: type, data: dict, path: str, out: list[str]) -> Any:
    kwargs: dict[str, Any] = {}
    for name, s in _specs(cls):
        where = f"{path}.{name}" if path else name
        if name not in data:
            if s.required:
                out.append(f"{where}: required")
            continue
        value = data[name]
        if value is None:
            # One rule for every optional field: omitted and null both mean
            # absent. A required field is never null.
            if s.required:
                out.append(f"{where}: must not be null")
            kwargs[name] = None
            continue
        kwargs[name] = _check(s, value, where, out)
    # Unknown keys in `data` are ignored on purpose (module docstring).
    if out:
        return None
    hook = getattr(cls, "_validate", None)
    obj = cls(**kwargs)
    if hook is not None:
        for reason in hook(obj):
            out.append(f"{path}: {reason}" if path else reason)
    return obj


def decode(cls: type, data: Any) -> Any:
    """A received JSON object (already parsed) as ``cls``, or ValidationError."""
    from_wire = getattr(cls, "from_wire", None)
    if from_wire is not None:
        return from_wire(data)
    if not isinstance(data, dict):
        raise ValidationError(["body: must be a JSON object"])
    out: list[str] = []
    obj = _decode_into(cls, data, "", out)
    if out:
        raise ValidationError(out)
    return obj


def decode_json(cls: type, text: str | bytes) -> Any:
    size = len(text.encode() if isinstance(text, str) else text)
    if size > MAX_BODY_BYTES:
        raise ValidationError(["body: too large"])
    try:
        data = json.loads(text)
    except (ValueError, UnicodeDecodeError):
        raise ValidationError(["body: not JSON"]) from None
    return decode(cls, data)


def _plain(value: Any, reveal: bool) -> Any:
    if isinstance(value, Secret):
        return value.reveal() if reveal else "<redacted>"
    if dataclasses.is_dataclass(value):
        return _as_dict(value, reveal)
    if isinstance(value, (list, tuple)):
        return [_plain(v, reveal) for v in value]
    return value


def _as_dict(obj: Any, reveal: bool) -> dict:
    specs = _specs(type(obj))
    if not specs:  # a local record (UnknownDirective, ...): no secret in it
        return {f.name: _plain(getattr(obj, f.name), reveal)
                for f in dataclasses.fields(obj)}
    out: dict[str, Any] = {}
    for name, s in specs:
        value = getattr(obj, name)
        if value is None and not s.required:
            continue
        out[name] = _plain(value, reveal)
    extra = getattr(obj, "_wire_extra", None)
    if extra is not None:
        out.update(extra(reveal))
    return out


def encode(obj: Any) -> dict:
    """The JSON object to send, secrets revealed. Never log it."""
    return _as_dict(obj, reveal=True)


def encode_json(obj: Any) -> str:
    return json.dumps(encode(obj), separators=(",", ":"), sort_keys=True)


def redacted(obj: Any) -> dict:
    """The same object with every Secret replaced: safe for a log."""
    return _as_dict(obj, reveal=False)


def negotiate(peer_min: int, peer_max: int,
              ours: tuple[int, int] = (PROTOCOL_MIN, PROTOCOL_MAX)) -> int | None:
    """The highest version both sides speak, or None."""
    low, high = max(peer_min, ours[0]), min(peer_max, ours[1])
    return high if low <= high else None


def new_error_id() -> str:
    return secrets.token_hex(8)


def new_instance_id() -> str:
    """A fresh instance id: one per agent process start, never persisted."""
    return str(uuid.uuid4())


# ---------------------------------------------------------------------------
# Shared fields
# ---------------------------------------------------------------------------

def _protocol_field() -> Any:
    return spec("int", "Highest protocol version the sender speaks.", min=1, max=65535)


def _protocol_min_field() -> Any:
    return spec("int", "Lowest protocol version the sender speaks.", min=1, max=65535)


def _check_range(obj: Any) -> list[str]:
    return ["protocol_min: above protocol"] if obj.protocol_min > obj.protocol else []


# ---------------------------------------------------------------------------
# Join string
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class JoinString:
    """What ``smoking-pi fleet token`` prints on the lead and ``fleet join``
    takes on the node: ``spfleet1_`` + base64url (unpadded) of a compact JSON
    object with these fields. The token is single-use and short-lived; the
    lead stores only its SHA-256. ``root_sha256`` is the fingerprint the node
    pins the root certificate to before it trusts anything the lead says."""

    fleet_id: str = spec("uuid", "The fleet's id, created by `fleet init` on the lead.")
    lead_urls: tuple = spec(
        "list", "Where to enroll: the lead's base URLs, in order of preference.",
        of=Spec("https_url", ""), min=1, max=8)
    token: Secret = spec(
        "secret", "Single-use enrollment token (32-128 base64url characters).",
        pattern=_JOIN_TOKEN, max_len=128, secret=True)
    root_sha256: str = spec(
        "str", "SHA-256 of the fleet root certificate's DER, lowercase hex.",
        pattern=_SHA256)
    expires_at: str | None = spec(
        "time", "When the token expires (informative: the lead decides).",
        required=False)

    def to_string(self) -> str:
        raw = json.dumps(encode(self), separators=(",", ":"), sort_keys=True).encode()
        return JOIN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @classmethod
    def parse(cls, text: str) -> "JoinString":
        if not isinstance(text, str):
            raise ValidationError(["join string: must be text"])
        text = text.strip()
        if not text.startswith(JOIN_PREFIX):
            raise ValidationError(["join string: unknown format (expected spfleet1_...)"])
        body = text[len(JOIN_PREFIX):]
        if len(body) > 4096 or not _full(r"[A-Za-z0-9_-]+", body):
            raise ValidationError(["join string: malformed"])
        try:
            raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
            data = json.loads(raw)
        except (binascii.Error, ValueError, UnicodeDecodeError):
            raise ValidationError(["join string: malformed"]) from None
        return decode(cls, data)

    def __str__(self) -> str:  # a join string printed by accident stays secret
        return f"JoinString(fleet_id={self.fleet_id}, token=<redacted>)"


@dataclass(frozen=True, kw_only=True)
class LeadJoinString:
    """What ``smoking-pi fleet lead token`` prints on the active lead and
    ``fleet lead join`` takes on the host that becomes a standby lead:
    ``spfleetlead1_`` + base64url (unpadded) of a compact JSON object with
    these fields. Like a node's join string, single use and short-lived (the
    lead keeps its SHA-256 only), and it pins the fleet root."""

    fleet_id: str = spec("uuid", "The fleet's id.")
    lead_urls: tuple = spec(
        "list", "The active lead's base URLs, in order of preference.",
        of=Spec("https_url", ""), min=1, max=8)
    token: Secret = spec(
        "secret", "Single-use token (32-128 base64url characters).",
        pattern=_JOIN_TOKEN, max_len=128, secret=True)
    root_sha256: str = spec(
        "str", "SHA-256 of the fleet root certificate's DER, lowercase hex.",
        pattern=_SHA256)
    expires_at: str | None = spec(
        "time", "When the token expires (informative: the lead decides).",
        required=False)

    def to_string(self) -> str:
        raw = json.dumps(encode(self), separators=(",", ":"), sort_keys=True).encode()
        return LEAD_JOIN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @classmethod
    def parse(cls, text: str) -> "LeadJoinString":
        if not isinstance(text, str):
            raise ValidationError(["lead join string: must be text"])
        text = text.strip()
        if not text.startswith(LEAD_JOIN_PREFIX):
            raise ValidationError(["lead join string: unknown format (expected "
                                   "spfleetlead1_...)"])
        body = text[len(LEAD_JOIN_PREFIX):]
        if len(body) > 4096 or not _full(r"[A-Za-z0-9_-]+", body):
            raise ValidationError(["lead join string: malformed"])
        try:
            raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
            data = json.loads(raw)
        except (binascii.Error, ValueError, UnicodeDecodeError):
            raise ValidationError(["lead join string: malformed"]) from None
        return decode(cls, data)

    def __str__(self) -> str:
        return f"LeadJoinString(fleet_id={self.fleet_id}, token=<redacted>)"


# ---------------------------------------------------------------------------
# Pieces
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class LeadEndpoints:
    """Where the leads are. Agents never assume a single lead: they hold this
    list, send to ``current``, try the others in order when it does not
    answer, and replace their copy only with a list of a higher ``epoch``.
    A lead change (mode 2 move, mode 3 election) is a new epoch."""

    epoch: int = spec("int", "Version of this list; only a higher one replaces it.",
                      min=1, max=2**53)
    current: str = spec("https_url", "The lead to send to now.")
    urls: tuple = spec("list", "Every lead endpoint, in order of preference; contains `current`.",
                       of=Spec("https_url", ""), min=1, max=16)
    lead_mode: str = spec(
        "token", "How the lead role is held (open: an unknown value means 'other').",
        values=("dedicated", "node", "elected"))
    lead_id: str | None = spec(
        "uuid", "The lead `current` belongs to: its id in the fleet's lead roster. An agent "
        "reports it back in its heartbeats (`HeartbeatRequest.lead_id`).", required=False)
    lead_intermediates: tuple = spec(
        "list", "SHA-256 (DER, lowercase hex) of the intermediate of every lead in `urls`. "
        "When present, the agent talks only to a lead whose TLS chain carries one of them; "
        "absent or empty, any lead whose chain reaches the fleet root.",
        of=Spec("str", "", pattern=_SHA256), required=False, max=16)

    def _validate(self) -> list[str]:
        return [] if self.current in self.urls else ["current: not in urls"]


@dataclass(frozen=True, kw_only=True)
class StoreDescriptor:
    """Where a node replicates (InfluxDB 2 native replication) and with what.

    The write token is scoped to this node's bucket only, write-only, and is
    shown by InfluxDB 2.9 only when created: this message is the one place
    it travels, and the node keeps it in ``store-token`` (layout.py)."""

    store_id: str = spec("uuid", "Identifies this store; a different id means repoint.")
    url: str = spec("https_url", "The store's InfluxDB base URL (TLS, fleet CA or `ca_pem`).")
    org_id: str = spec("str", "Remote organization ID (16 hex).", pattern=_HEX16)
    bucket_id: str = spec("str", "This node's bucket on the store (16 hex).", pattern=_HEX16)
    bucket_name: str = spec("str", "Its name, `node-<node_id>`, for display.",
                            pattern=r"^node-[0-9a-f-]{36}$")
    write_token: Secret = spec("secret", "Write-only token for that bucket alone.",
                               pattern=_WRITE_TOKEN, max_len=256, secret=True)
    ca_pem: str = spec("pem", "The certificate that anchors the store's TLS chain.")
    max_queue_bytes: int | None = spec(
        "int", "Replication queue size the node should set (InfluxDB --max-queue-bytes).",
        required=False, min=1 << 20, max=1 << 40)


@dataclass(frozen=True, kw_only=True)
class DoctorSummary:
    """The last `smoking-pi doctor --live` on the node, counted."""

    ok: int = spec("int", "Checks that passed.", min=0, max=10000)
    warn: int = spec("int", "Checks that warned.", min=0, max=10000)
    fail: int = spec("int", "Checks that failed.", min=0, max=10000)
    skipped: int = spec("int", "Checks skipped.", min=0, max=10000)
    at: str = spec("time", "When the doctor ran.")


@dataclass(frozen=True, kw_only=True)
class Freshness:
    """"Is it measuring": what the node's targets last produced."""

    state: str = spec("token", "Overall answer.", values=("measuring", "stale", "unknown"))
    targets: int = spec("int", "Targets in the generated configuration.", min=0, max=100000)
    stale: int = spec("int", "Of those, how many produced nothing for two steps.",
                      min=0, max=100000)
    newest_age_seconds: int | None = spec(
        "int", "Age of the newest measurement.", required=False,
        min=0, max=2**31)


@dataclass(frozen=True, kw_only=True)
class Uplink:
    """The interface the node measures through."""

    interface: str = spec("str", "Interface name.", pattern=r"^[A-Za-z0-9._@:-]{1,32}$")
    kind: str = spec("token", "Link type.", values=("wifi", "ethernet", "other"))


@dataclass(frozen=True, kw_only=True)
class Inventory:
    """What the node is, sent with every heartbeat."""

    node_name: str = spec("name", "The node's human name (FLEET_NODE_NAME).")
    site_name: str = spec("name", "The site's human name (FLEET_SITE_NAME).")
    version: str = spec("str", "Smoking Pi version.", pattern=r"^[0-9A-Za-z.+~-]{1,40}$")
    edition: str = spec("token", "Edition.", values=("basic", "standard", "pro"))
    profiles: tuple = spec("list", "Compose profiles enabled.", of=Spec("token", ""), max=64)
    capabilities: tuple = spec("list", "What the node can do (open vocabulary).",
                               of=Spec("token", ""), max=64,
                               values=("influxdb", "clickhouse", "replication", "seed",
                                       "reconcile", "alerts_by_lead"))
    doctor: DoctorSummary | None = spec("object", "Last doctor run.", of=DoctorSummary,
                                        required=False)
    measuring: Freshness | None = spec("object", "Measurement freshness.", of=Freshness,
                                       required=False)
    uplink: Uplink | None = spec("object", "Uplink interface.", of=Uplink,
                                 required=False)


@dataclass(frozen=True, kw_only=True)
class ReplicationState:
    """The node's replication as InfluxDB reports it, plus what the agent saw
    in the log. ``latest_response_code`` 0 means a network or TLS failure
    (InfluxDB's convention); a full queue drops the *newest* points, and only
    the log says so, hence ``queue_full_seen``."""

    store_id: str = spec("uuid", "The store this replication points at.")
    remaining_bytes: int = spec("int", "remainingBytesToBeSynced.", min=0, max=2**53)
    latest_response_code: int = spec("int", "Last HTTP status from the store (0: network).",
                                     min=0, max=599)
    latest_error: str | None = spec(
        "text", "Last error message InfluxDB recorded, truncated.", required=False, max_len=512)
    queue_full_seen: bool = spec("bool", "A 'queue is full' log line since the last heartbeat.")
    queue_full_last_at: str | None = spec("time", "When the last one was seen.",
                                          required=False)
    max_queue_bytes: int = spec("int", "The queue's size limit.", min=0, max=2**53)
    stalled_since: str | None = spec(
        "time", "Since when queued data has not moved (nothing reached the store); "
        "absent while the queue moves or is empty.", required=False)


@dataclass(frozen=True, kw_only=True)
class SeedProgress:
    """Copying pre-existing history to the store (replication only carries
    new writes)."""

    state: str = spec("token", "Where the seed is.",
                      values=("pending", "running", "done", "failed", "paused"))
    since: str = spec("time", "Oldest point to copy.")
    until: str = spec("time", "Newest point to copy (the replication's start).")
    cursor: str | None = spec("time", "Copied up to here.", required=False)
    bytes_sent: int = spec("int", "Bytes sent so far.", min=0, max=2**53)
    error_id: str | None = spec("str", "Set when state is failed: the node's log id.",
                                required=False, pattern=_HEX16)


#: A measurement name in a reconciliation count. A name InfluxDB accepts
#: but this does not (and any beyond the 63 largest of an hour) is counted
#: under :data:`OTHER_MEASUREMENTS`, which no real one can be named (a
#: leading underscore is InfluxDB's own).
MEASUREMENT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}"
OTHER_MEASUREMENTS = "_other"
_MEASUREMENT_OR_OTHER = MEASUREMENT_PATTERN + "|" + OTHER_MEASUREMENTS


@dataclass(frozen=True, kw_only=True)
class MeasurementCount:
    """How many field values one measurement holds in an hour."""

    m: str = spec("str", "Measurement name, or `_other` for the rest.",
                  pattern=_MEASUREMENT_OR_OTHER)
    n: int = spec("int", "Field values in the hour.", min=0, max=2**53)


@dataclass(frozen=True, kw_only=True)
class WindowDigest:
    """One hour of the node's bucket, counted (docs/fleet-reference.md,
    "Verifying the lead's copy")."""

    start: str = spec("time", "The hour's start (the hour is [start, start + 1 h)).")
    counts: tuple = spec("list", "Per measurement; measurements with nothing are absent.",
                         of=Spec("object", "", of=MeasurementCount), min=1, max=64)


@dataclass(frozen=True, kw_only=True)
class ReconcileReport:
    """Where verifying the lead's copy of this node stands, and the hours
    newly counted, for the lead to compare with its own copy. Sent once the
    lead asked for it (directive ``reconcile``)."""

    store_id: str = spec("uuid", "The store the copy is verified against.")
    since: str = spec("time", "Where the lead's copy is meant to start (the lead's `since`).")
    verified_through: str = spec(
        "time", "Every hour from `since` to this one is confirmed complete on the lead.")
    counted_through: str = spec("time", "Every hour before this one was counted here.")
    holes: int = spec("int", "Hours the lead lacks (being repaired, or unrepairable).",
                      min=0, max=2**31)
    unrepairable: int = spec("int", "Of those, hours that three repairs did not fill.",
                             min=0, max=2**31)
    oldest_hole: str | None = spec("time", "The oldest such hour's start.", required=False)
    hole_found_at: str | None = spec("time", "When the oldest hole still open was found.",
                                     required=False)
    digests: tuple = spec("list", "Hours counted since the last report, oldest first.",
                          of=Spec("object", "", of=WindowDigest), required=False, max=48)


@dataclass(frozen=True, kw_only=True)
class WindowVerdict:
    """The lead's answer about one hour a node counted."""

    start: str = spec("time", "The hour's start.")
    status: str = spec("token", "`complete`: the lead holds at least what the node counted, "
                       "for every measurement; `missing`: it holds less (the node sends the "
                       "hour again). Any other value: ask again later.",
                       values=("complete", "missing"))
    probe_total: int = spec("int", "The node's total for the hour, as counted (a verdict on "
                            "an older count is ignored).", min=0, max=2**53)
    lead_total: int | None = spec("int", "The lead's total for the hour.", required=False,
                                  min=0, max=2**53)


@dataclass(frozen=True, kw_only=True)
class DirectiveResult:
    """What the agent did with a directive of the previous response."""

    id: str = spec("str", "The directive's id.", pattern=_ID)
    status: str = spec("token", "Outcome.", values=("done", "failed", "ignored", "invalid"))
    error_id: str | None = spec("str", "For failed: the node's log id.", required=False, pattern=_HEX16)


# ---------------------------------------------------------------------------
# Directives (in a heartbeat response)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Revoked:
    """Stop: this node is no longer in the fleet. The agent deletes its
    replication and remote (a revoked node otherwise retries forever),
    stops heartbeating and keeps its local data. Overrides every other
    directive of the same response. Only a new join undoes it."""

    id: str = spec("str", "Directive id.", pattern=_ID)
    reason: str = spec("token", "Why (open).", values=("operator", "left"))

    TYPE: typing.ClassVar[str] = "revoked"


@dataclass(frozen=True, kw_only=True)
class RepointStore:
    """Replicate to this store from now on. The agent updates its remote and
    replication in place (never delete + create, which discards the queue)."""

    id: str = spec("str", "Directive id.", pattern=_ID)
    store: StoreDescriptor = spec("object", "The new store.", of=StoreDescriptor)

    TYPE: typing.ClassVar[str] = "repoint_store"


@dataclass(frozen=True, kw_only=True)
class SetLeadEndpoints:
    """A new lead list; applied only when its epoch is higher than held."""

    id: str = spec("str", "Directive id.", pattern=_ID)
    lead_endpoints: LeadEndpoints = spec("object", "The list.", of=LeadEndpoints)

    TYPE: typing.ClassVar[str] = "lead_endpoints"


@dataclass(frozen=True, kw_only=True)
class RenewNow:
    """Renew the client certificate now, whatever its age."""

    id: str = spec("str", "Directive id.", pattern=_ID)

    TYPE: typing.ClassVar[str] = "renew_now"


@dataclass(frozen=True, kw_only=True)
class StartSeed:
    """Copy local history in [since, until) to the store, at most
    ``max_bytes_per_second`` and within the measurement budget."""

    id: str = spec("str", "Directive id.", pattern=_ID)
    since: str = spec("time", "Oldest point.")
    until: str = spec("time", "Newest point.")
    max_bytes_per_second: int = spec("int", "Rate limit.", min=1024, max=1 << 30)

    TYPE: typing.ClassVar[str] = "start_seed"

    def _validate(self) -> list[str]:
        return [] if self.since < self.until else ["since: not before until"]


@dataclass(frozen=True, kw_only=True)
class Reconcile:
    """Verify this node's copy on the store from ``since`` on, hour by
    hour (the node sends its counts in ``HeartbeatRequest.reconcile``), and
    the lead's verdicts on hours counted before. Sent only to a node whose
    capabilities hold ``reconcile``. Hours the lead lacks are sent again
    through the store route, at most ``max_bytes_per_second``."""

    id: str = spec("str", "Directive id.", pattern=_ID)
    store_id: str = spec("uuid", "The store this is about (the node applies it only to "
                                 "the store it replicates to).")
    since: str = spec("time", "Where the lead's copy is meant to start (an hour's start).")
    max_bytes_per_second: int = spec("int", "Rate limit for repairs.", min=1024, max=1 << 30)
    verdicts: tuple = spec("list", "Verdicts on hours the node counted.",
                           of=Spec("object", "", of=WindowVerdict), required=False, max=64)
    earlier_elsewhere: bool = spec(
        "bool", "True: another lead led before `since` and has what the node measured then, "
        "which the node cannot send again. Absent: no such period, or an older release, "
        "which does not say. Added without a version bump.", required=False)

    TYPE: typing.ClassVar[str] = "reconcile"


#: Directive type -> class. A type not in here is unknown to this version.
DIRECTIVES: dict[str, type] = {c.TYPE: c for c in (Revoked, RepointStore, SetLeadEndpoints,
                                                    RenewNow, StartSeed, Reconcile)}


@dataclass(frozen=True)
class UnknownDirective:
    """A directive this version cannot apply: reported ``ignored``."""

    id: str
    type: str


@dataclass(frozen=True)
class InvalidDirective:
    """A directive with a usable id that cannot be applied: a known type
    whose arguments failed validation, or a malformed type. Reported
    ``invalid``; ``type`` is "" when the type itself was malformed."""

    id: str
    type: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class MalformedDirective:
    """A directive without a usable id: nothing can be reported back about
    it. Dropped from ``directives``; listed in the response's ``malformed``
    so the agent logs ``reasons`` (literal strings). The lead never sends
    one: it is a lead bug."""

    index: int
    reasons: tuple[str, ...]


def decode_directive(data: Any, index: int = 0) -> Any:
    """One directive object -> its class, UnknownDirective, InvalidDirective
    or MalformedDirective. Never raises: one bad directive must not cost the
    others (a ``revoked`` among them above all)."""
    if not isinstance(data, dict):
        return MalformedDirective(index, ("directive: must be an object",))
    did, dtype = data.get("id"), data.get("type")
    if not (isinstance(did, str) and _full(_ID, did)):
        return MalformedDirective(index, ("directive.id: malformed",))
    if not (isinstance(dtype, str) and _full(TOKEN_PATTERN, dtype)):
        return InvalidDirective(did, "", ("directive.type: malformed",))
    cls = DIRECTIVES.get(dtype)
    if cls is None:
        return UnknownDirective(did, dtype)
    try:
        return decode(cls, data)
    except ValidationError as err:
        return InvalidDirective(did, dtype, err.reasons)


def _directive_wire(d: Any, reveal: bool) -> dict:
    out = _as_dict(d, reveal)
    out["type"] = d.TYPE
    return out


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RootResponse:
    """``GET /fleet/root``: the root certificate. The node accepts it only if
    its DER's SHA-256 equals the join string's ``root_sha256``."""

    protocol: int = spec("int", "Version of this answer.", min=1, max=65535)
    protocol_min: int = _protocol_min_field()
    protocol_max: int = spec("int", "Highest version the lead speaks.", min=1, max=65535)
    root_pem: str = spec("pem", "The fleet root certificate.")


@dataclass(frozen=True, kw_only=True)
class Software:
    version: str = spec("str", "Smoking Pi version.", pattern=r"^[0-9A-Za-z.+~-]{1,40}$")
    edition: str = spec("token", "Edition.", values=("basic", "standard", "pro"))


@dataclass(frozen=True, kw_only=True)
class EnrollRequest:
    """``POST /fleet/enroll``. The CSR's key was generated on the node and
    never leaves it; the lead ignores the CSR's subject and issues a
    certificate for ``node_id`` (CN ``node-<id>``, SAN
    ``urn:smoking-pi:node:<id>``, EKU clientAuth)."""

    protocol: int = _protocol_field()
    protocol_min: int = _protocol_min_field()
    join_token: Secret = spec("secret", "The join string's token.", pattern=_JOIN_TOKEN,
                              max_len=128, secret=True)
    fleet_id: str = spec("uuid", "The fleet the join string names.")
    node_id: str = spec("uuid", "This installation's id (FLEET_NODE_ID).")
    instance_id: str = spec("uuid", "This agent process's id (see Heartbeat).")
    node_name: str = spec("name", "FLEET_NODE_NAME.")
    site_name: str = spec("name", "FLEET_SITE_NAME.")
    csr_pem: str = spec("csr", "P-256 certificate signing request.")
    software: Software = spec("object", "What the node runs.", of=Software)

    _validate = _check_range


@dataclass(frozen=True, kw_only=True)
class EnrollResponse:
    """The node stores ``cert_chain`` (leaf first, then the issuing
    intermediate: the trust anchor it pinned is the root, which a lead change
    never changes) and presents the whole chain on every mTLS request."""

    protocol: int = spec("int", "Version of this answer.", min=1, max=65535)
    fleet_id: str = spec("uuid", "The fleet.")
    node_id: str = spec("uuid", "Echoes the request.")
    site_id: str = spec("uuid", "The site the lead filed this node under.")
    cert_chain: tuple = spec("chain", "Client certificate, then its issuing intermediate(s).",
                             min=2, max=4)
    not_after: str = spec("time", "When the leaf expires.")
    lead_endpoints: LeadEndpoints = spec("object", "The lead list.", of=LeadEndpoints)
    heartbeat_interval: int = spec("int", "Seconds to the first heartbeat.",
                                   min=HEARTBEAT_MIN, max=HEARTBEAT_MAX)
    store: StoreDescriptor | None = spec(
        "object", "Where to replicate; null until the lead has a store.", of=StoreDescriptor,
        required=False)


@dataclass(frozen=True, kw_only=True)
class HeartbeatRequest:
    """``POST /fleet/heartbeat``, every ``next_heartbeat`` seconds.

    ``instance_id`` is random per agent process start and never stored: a
    restart is a new instance that replaces the old one, and an instance the
    lead saw replaced that speaks again means two live installations share
    this ``node_id`` (a backup restored onto a second machine): the lead
    answers ``duplicate_node`` to every instance until an operator resolves
    it. The agent never sends two heartbeats at once."""

    protocol: int = _protocol_field()
    protocol_min: int = _protocol_min_field()
    node_id: str = spec("uuid", "This installation's id.")
    instance_id: str = spec("uuid", "This agent process's id.")
    sent_at: str = spec("time", "When the agent sent it.")
    lead_epoch: int = spec("int", "Epoch of the lead list the agent holds.", min=0, max=2**53)
    lead_id: str | None = spec(
        "uuid", "`lead_id` of the lead list the agent holds; absent when that list has none.",
        required=False)
    store_id: str | None = spec("uuid", "Store the agent replicates to, if any.",
                                required=False)
    inventory: Inventory = spec("object", "What the node is.", of=Inventory)
    replication: ReplicationState | None = spec(
        "object", "Replication state; null when not replicating.", of=ReplicationState,
        required=False)
    seed: SeedProgress | None = spec("object", "History seed; null when none.",
                                     of=SeedProgress, required=False)
    reconcile: ReconcileReport | None = spec(
        "object", "Verifying the lead's copy; null until the lead asked for it.",
        of=ReconcileReport, required=False)
    directive_results: tuple = spec("list", "Outcomes of the previous response's directives.",
                                    of=Spec("object", "", of=DirectiveResult),
                                    required=False, max=64)

    _validate = _check_range


@dataclass(frozen=True, kw_only=True)
class LossEpisode:
    """What the lead knows of a shared loss episode on a probe that keeps no
    store, whose loss only the lead holds. A fact, not an order: the probe's
    path meter decides whether it traces, what (its own targets) and how
    much (its own hourly cap). Present without `since`, the lead watches and
    sees none now."""

    since: str | None = spec("time", "When the episode under way began; absent when there "
                             "is none.", required=False)


@dataclass(frozen=True, kw_only=True)
class HeartbeatResponse:
    protocol: int = spec("int", "Version of this answer.", min=1, max=65535)
    server_time: str = spec("time", "The lead's clock (the agent logs a skew over 60 s).")
    next_heartbeat: int = spec("int", "Seconds until the next heartbeat.",
                               min=HEARTBEAT_MIN, max=HEARTBEAT_MAX)
    directives: tuple = spec(
        "list", "Instructions, applied in order (types below); `revoked` overrides the "
        "rest. Read-only toward the node's configuration: none changes what or how the "
        "node measures. One without a usable `id` is dropped and logged by the agent "
        "(the lead never sends one); the others still apply.",
        of=Spec("object", "", of=dict), required=False, max=32)
    lead_alerts: bool | None = spec(
        "bool", "Whether this lead's alerter runs and alerts for the probes that keep no "
        "store (the ones whose inventory says `alerts_by_lead`); absent from a lead older "
        "than this field, which a probe reads as no.", required=False)
    loss_episode: LossEpisode | None = spec(
        "object", "The shared loss episode under way on this probe, for its path meter; only "
        "to a probe that says `alerts_by_lead`, from a lead whose alerter runs. Absent from "
        "a lead older than this field: the probe then traces no episode.",
        of=LossEpisode, required=False)
    # Local only (no Spec, never sent): directives from_wire() dropped.
    malformed: tuple = field(default=())

    @classmethod
    def from_wire(cls, data: Any) -> "HeartbeatResponse":
        """decode() for the envelope, decode_directive() for each directive.

        Raises ValidationError when the envelope is bad (no usable interval
        or time, or ``directives`` not a list of at most 32); never for one
        bad directive."""
        if not isinstance(data, dict):
            raise ValidationError(["body: must be a JSON object"])
        raw = data.get("directives", [])
        if raw is None:
            raw = []
        if not isinstance(raw, list) or len(raw) > 32:
            raise ValidationError(["directives: must be a list of at most 32"])
        envelope = decode(_HeartbeatEnvelope, {k: v for k, v in data.items()
                                               if k != "directives"})
        decoded = [decode_directive(d, i) for i, d in enumerate(raw)]
        return cls(protocol=envelope.protocol, server_time=envelope.server_time,
                   next_heartbeat=envelope.next_heartbeat,
                   lead_alerts=envelope.lead_alerts,
                   loss_episode=envelope.loss_episode,
                   directives=tuple(d for d in decoded
                                    if not isinstance(d, MalformedDirective)),
                   malformed=tuple(d for d in decoded if isinstance(d, MalformedDirective)))

    def _wire_extra(self, reveal: bool) -> dict:
        # Only directives this version can send; the local records of
        # received ones (Unknown/Invalid) go out as their id and type.
        out = []
        for d in self.directives:
            if type(d) in DIRECTIVES.values():
                out.append(_directive_wire(d, reveal))
            else:
                out.append({"id": d.id, "type": d.type})
        return {"directives": out}


@dataclass(frozen=True, kw_only=True)
class _HeartbeatEnvelope:
    protocol: int = spec("int", "", min=1, max=65535)
    server_time: str = spec("time", "")
    next_heartbeat: int = spec("int", "", min=HEARTBEAT_MIN, max=HEARTBEAT_MAX)
    lead_alerts: bool | None = spec("bool", "", required=False)
    loss_episode: LossEpisode | None = spec("object", "", of=LossEpisode, required=False)


@dataclass(frozen=True, kw_only=True)
class RenewRequest:
    """``POST /fleet/renew``, with the current certificate. The old one stays
    valid until it expires, so a lost response costs nothing."""

    protocol: int = _protocol_field()
    protocol_min: int = _protocol_min_field()
    node_id: str = spec("uuid", "This installation's id.")
    instance_id: str = spec("uuid", "This agent process's id.")
    csr_pem: str = spec("csr", "A new CSR (a new key, generated on the node).")

    _validate = _check_range


@dataclass(frozen=True, kw_only=True)
class RenewResponse:
    protocol: int = spec("int", "Version of this answer.", min=1, max=65535)
    cert_chain: tuple = spec("chain", "The new leaf, then its issuing intermediate(s).",
                             min=2, max=4)
    not_after: str = spec("time", "When the new leaf expires.")


@dataclass(frozen=True, kw_only=True)
class LeaveRequest:
    """``POST /fleet/leave``. The agent first waits (bounded) for the
    replication queue to drain, because deleting a replication discards its
    queue; it says whether it did."""

    protocol: int = _protocol_field()
    protocol_min: int = _protocol_min_field()
    node_id: str = spec("uuid", "This installation's id.")
    instance_id: str = spec("uuid", "This agent process's id.")
    drained: bool = spec("bool", "The queue reached 0 before the agent gave up waiting.")
    remaining_bytes: int = spec("int", "What was left when it stopped waiting.",
                                min=0, max=2**53)

    _validate = _check_range


@dataclass(frozen=True, kw_only=True)
class LeaveResponse:
    protocol: int = spec("int", "Version of this answer.", min=1, max=65535)
    state: str = spec("token", "The node's state on the lead now.", values=("left",))


@dataclass(frozen=True, kw_only=True)
class RosterEntry:
    """One lead of the fleet's roster, as a standby receives it (enrollment,
    registry copy). Public: no key, no token."""

    lead_id: str = spec("uuid", "The lead's id.")
    role: str = spec("token", "Its role (open).", values=("active", "standby", "retired"))
    urls: tuple = spec("list", "Its base URLs.", of=Spec("https_url", ""), min=1, max=8)
    intermediate_sha256: str = spec("str", "SHA-256 of its intermediate's DER.",
                                    pattern=_SHA256)
    intermediate_pem: str | None = spec("pem", "Its intermediate certificate.",
                                        required=False)
    name: str | None = spec("name", "Its name: given at `fleet lead join`, or later by "
                             "`fleet lead name`.", required=False)


@dataclass(frozen=True, kw_only=True)
class LeadEnrollRequest:
    """``POST /fleet/lead/enroll`` from a host becoming a standby lead, over
    TLS verified against the pinned root, with the lead join string's
    token. The CSR is for the standby's own intermediate: its key is made
    on the standby and never leaves it. Sent again, unchanged, until the
    answer is ``approved``: the token is spent only then. The active lead
    never signs it itself: a person approves it on the active lead
    (`smoking-pi fleet lead approve`), where the root key is (or is brought
    on stdin)."""

    protocol: int = _protocol_field()
    protocol_min: int = _protocol_min_field()
    join_token: Secret = spec("secret", "The lead join string's token.", pattern=_JOIN_TOKEN,
                              max_len=128, secret=True)
    fleet_id: str = spec("uuid", "The fleet the lead join string names.")
    lead_id: str = spec("uuid", "The new lead's id, made by it.")
    lead_name: str = spec("name", "Its name in the roster.")
    urls: tuple = spec("list", "Where probes would reach it (its FLEET_LEAD_URLS).",
                       of=Spec("https_url", ""), min=1, max=8)
    csr_pem: str = spec("csr", "P-256 request for its intermediate.")
    software: Software = spec("object", "What it runs.", of=Software)

    _validate = _check_range


@dataclass(frozen=True, kw_only=True)
class LeadEnrollResponse:
    """``pending``: nobody approved it yet; send the same request again
    after ``retry_after``. ``approved``: the intermediate the root signed,
    the roster with this lead in it as a standby, and the lead list (a new
    epoch) the active lead now hands its probes."""

    protocol: int = spec("int", "Version of this answer.", min=1, max=65535)
    fleet_id: str = spec("uuid", "The fleet.")
    lead_id: str = spec("uuid", "Echoes the request.")
    state: str = spec("token", "pending or approved.", values=("pending", "approved"))
    retry_after: int | None = spec("int", "pending: seconds before asking again.",
                                   required=False, min=1, max=3600)
    fleet_name: str | None = spec("name", "approved: the fleet's name.", required=False)
    intermediate_pem: str | None = spec("pem", "approved: this lead's intermediate.",
                                        required=False)
    leads: tuple = spec("list", "approved: the roster.", of=Spec("object", "", of=RosterEntry),
                        required=False, max=16)
    lead_endpoints: LeadEndpoints | None = spec(
        "object", "approved: the lead list now published.", of=LeadEndpoints, required=False)


@dataclass(frozen=True, kw_only=True)
class LeadHandoverRequest:
    """``POST /fleet/lead/handover``, over mTLS with the caller's lead
    client certificate: a standby (or a retired lead moving back) asks the
    active lead for the role. The answer is the final registry copy (the
    snapshot's JSON, with the new lead list): the active lead has retired
    by then. Sent again, the same request gets the same answer."""

    protocol: int = _protocol_field()
    protocol_min: int = _protocol_min_field()
    lead_id: str = spec("uuid", "The caller's lead id (its certificate names it too).")
    held_epoch: int = spec("int", "The epoch of the lead list the caller holds.",
                           min=0, max=2**53)

    _validate = _check_range


@dataclass(frozen=True, kw_only=True)
class RevokedNode:
    """A node an operator revoked on the lead that sends it."""

    node_id: str = spec("uuid", "The node.")
    revoked_at: str = spec("time", "When it was revoked there.")


#: The states a node of a registry can be in (fleet/registry.py STATES).
NODE_STATES = ("active", "revoked", "left", "conflict")
#: The most nodes a lead that steps down sends of its registry
#: (LeadStateRequest.registry): more would not fit in MAX_BODY_BYTES.
REGISTRY_DIGEST_MAX = 1024


@dataclass(frozen=True, kw_only=True)
class RegistryEntry:
    """One node of the registry of a lead that steps down, as it stood
    then. Display only: the lead that receives it applies nothing of it."""

    node_id: str = spec("uuid", "The node.")
    state: str = spec("token", "Its state there.", values=NODE_STATES)
    node_name: str = spec("name", "Its name there.")
    site_name: str = spec("name", "Its site's name there.", required=False)


@dataclass(frozen=True, kw_only=True)
class LeadStateRequest:
    """``POST /fleet/lead/state``, over mTLS with the caller's lead client
    certificate, to any lead of the roster: who leads, as that lead knows
    it. A lead that serves asks the others at start and every minute, so
    one that comes back after another took the role without it (`fleet
    lead promote --old-lead-gone`) steps down by itself; it then asks once
    more with ``stepped_down`` so the new lead stops warning about it."""

    protocol: int = _protocol_field()
    protocol_min: int = _protocol_min_field()
    lead_id: str = spec("uuid", "The caller's lead id (its certificate names it too).")
    held_epoch: int = spec("int", "The epoch of the lead list the caller holds.",
                           min=0, max=2**53)
    stepped_down: bool = spec("bool", "The caller has just stepped down (it was replaced "
                              "while away).")
    revoked: tuple = spec("list", "With stepped_down: the nodes an operator revoked on the "
                          "caller (the new lead applies those made after its copy; a "
                          "revocation only ever adds a restriction).",
                          of=Spec("object", "", of=RevokedNode), required=False, max=4096)
    published_epoch: int = spec(
        "int", "With stepped_down: the epoch of the last lead list the caller published "
        "before it stepped down. The lead it stepped down to publishes once above it (at "
        "most 8 above its own), so probes still holding the caller's list take its "
        "own. Added without a version bump.", min=1, max=2**53, required=False)
    registry: tuple = spec(
        "list", "With stepped_down: every node of the caller's registry, as it stood when "
        f"it stepped down (at most {REGISTRY_DIGEST_MAX}; none when it has more). The lead "
        "that receives it, when it confirms the step-down, compares it with its own and "
        "keeps the differences to show (`fleet status`, the doctor); it applies none. An "
        "entry that does not validate is dropped and counted, never stored or shown; a "
        "list of more entries is not looked at (said so). Added without a version bump: "
        "an older lead ignores it.",
        of=Spec("object", "", of=RegistryEntry), required=False, max=REGISTRY_DIGEST_MAX)
    # Local only (no Spec, never sent): what from_wire() dropped from ``registry``.
    registry_malformed: int = field(default=0)
    registry_refused: str | None = field(default=None)

    _validate = _check_range

    @classmethod
    def from_wire(cls, data: Any) -> "LeadStateRequest":
        """decode() for everything but ``registry``, whose entries are checked
        one by one: one that does not validate is dropped and counted
        (``registry_malformed``), the rest kept; a ``registry`` that is not a
        list, or has more than REGISTRY_DIGEST_MAX entries, is not looked at
        (``registry_refused``). Raises ValidationError only for the rest."""
        if not isinstance(data, dict):
            raise ValidationError(["body: must be a JSON object"])
        raw = data.get("registry")
        base = decode(_LeadStateEnvelope, {k: v for k, v in data.items() if k != "registry"})
        kept: list = []
        malformed, refused = 0, None
        if raw is None:
            pass
        elif not isinstance(raw, list):
            refused = "not_a_list"
        elif len(raw) > REGISTRY_DIGEST_MAX:
            refused = "too_many"
        else:
            for item in raw:
                entry = registry_entry(item)
                if entry is None:
                    malformed += 1
                else:
                    kept.append(entry)
        return cls(**{f.name: getattr(base, f.name) for f in dataclasses.fields(base)},
                   registry=tuple(kept), registry_malformed=malformed,
                   registry_refused=refused)


@dataclass(frozen=True, kw_only=True)
class _LeadStateEnvelope:
    protocol: int = _protocol_field()
    protocol_min: int = _protocol_min_field()
    lead_id: str = spec("uuid", "")
    held_epoch: int = spec("int", "", min=0, max=2**53)
    stepped_down: bool = spec("bool", "")
    revoked: tuple = spec("list", "", of=Spec("object", "", of=RevokedNode), required=False,
                          max=4096)
    published_epoch: int = spec("int", "", min=1, max=2**53, required=False)

    _validate = _check_range


def registry_entry(item: Any) -> "RegistryEntry | None":
    """One received ``registry`` entry, or None when any of it does not
    validate (the id a lowercase UUID, the state one of NODE_STATES, the
    names :func:`valid_name`). Never raises."""
    if not isinstance(item, dict):
        return None
    out: list[str] = []
    entry = _decode_into(RegistryEntry, item, "", out)
    if out or entry is None or entry.state not in NODE_STATES:
        return None
    return entry


#: Entries of ``LeadStateResponse.no_store_probes``, at most.
NO_STORE_PROBES_MAX = 64


@dataclass(frozen=True, kw_only=True)
class NoStoreProbe:
    """A probe that cannot send its history to another lead."""

    node_id: str = spec("uuid", "The probe.")
    node_name: str = spec("name", "Its name on the answering lead.")
    keeps_history: bool = spec(
        "bool", "False: it keeps no measurements (capability `replication` without `seed`). "
        "Absent: the answering lead has no heartbeat from it and cannot tell.",
        required=False)


@dataclass(frozen=True, kw_only=True)
class LeadStateResponse:
    """What the answering lead knows: its role, whether it serves, the
    lead list it holds and its roster (intermediates included: no key)."""

    protocol: int = spec("int", "Version of this answer.", min=1, max=65535)
    lead_id: str = spec("uuid", "The answering lead.")
    role: str = spec("token", "Its role (open).", values=("active", "standby", "retired",
                                                         "unlisted"))
    serving: bool = spec("bool", "It serves probes now.")
    lead_endpoints: LeadEndpoints = spec("object", "The lead list it holds.",
                                         of=LeadEndpoints)
    leads: tuple = spec("list", "Its roster.", of=Spec("object", "", of=RosterEntry),
                        max=16)
    active_since_epoch: int = spec(
        "int", "Sent by an active lead that knows it: the lead list epoch at which its "
        "current term as the active lead began (its first setup, the planned move to it, "
        "or its `fleet lead promote --old-lead-gone`). Two active leads that each list the "
        "other retired compare it: the one whose term began lower (then, at equal epochs, "
        "the lower lead id) steps down. Absent: the comparison is not made (a lead of an "
        "older release, or whose term began before this field existed). Added without a "
        "version bump.", min=1, max=2**53, required=False)
    stepped_down_confirmed: bool = spec(
        "bool", "Answering a request with stepped_down: true when this lead took the role "
        "from the caller without it and now holds its step-down as confirmed (now or "
        "earlier); false when it does not (it was not waiting for the caller). Absent "
        "from an older release, which says nothing either way. Added without a version "
        "bump.", required=False)
    registry_kept: bool = spec(
        "bool", "With stepped_down_confirmed: whether this lead compared the caller's "
        "registry digest and keeps what differs (`fleet status`, DIFFERS). Added without a "
        "version bump.", required=False)
    no_store_probes: tuple = spec(
        "list", "From a lead that leads or led: its active probes whose history would not "
        "follow the lead role, since they keep no measurements to send again. `fleet lead "
        "promote` names them before it asks for the handover. Empty: none. Absent: an older "
        "release, which does not say. Added without a version bump.",
        of=Spec("object", "", of=NoStoreProbe), required=False, max=NO_STORE_PROBES_MAX,
        absent=None)
    no_store_probes_not_listed: int = spec(
        "int", "How many more there are, when the list is full.", min=1, max=2**31,
        required=False)


#: The buckets one lead reads of another: a probe's, and the fleet's own
#: (the node directory and the alerts, fleet/directory.py).
_HISTORY_BUCKET = r"fleet|node-" + _UUID.pattern


@dataclass(frozen=True, kw_only=True)
class LeadHistoryRequest:
    """``POST /fleet/lead/history``, over mTLS with the caller's lead client
    certificate, to a lead that leads or led: the buckets of the fleet's
    history it holds. Answered only to the lead that its operator named
    (``smoking-pi fleet lead share-history``)."""

    protocol: int = _protocol_field()
    protocol_min: int = _protocol_min_field()
    lead_id: str = spec("uuid", "The caller's lead id (its certificate names it too).")
    bucket: str | None = spec("str", "Only this bucket, with its first and last hour. Absent: "
                              "every bucket, without them (each costs two queries).",
                              pattern=_HISTORY_BUCKET, required=False)

    _validate = _check_range


@dataclass(frozen=True, kw_only=True)
class HistoryPeriod:
    """A period of a probe's history the answering lead does not hold,
    because another lead led then."""

    since: str = spec("time", "Its start: the probe's last report to the answering lead before "
                      "it, or a time before the probe joined.")
    until: str | None = spec("time", "Its end. Absent: the probe has not reported to the "
                             "answering lead since: it does not lead, or did not hear from it "
                             "yet.", required=False)


@dataclass(frozen=True, kw_only=True)
class HistoryBucket:
    """One bucket of the answering lead's history."""

    name: str = spec("str", "`node-<node id>`, whatever became of the probe, or `fleet`.",
                     pattern=_HISTORY_BUCKET)
    lacks: tuple = spec("list", "What the answering lead does not hold either.",
                        of=Spec("object", "", of=HistoryPeriod), required=False, max=256)
    joined_at: str | None = spec("time", "The probe joined the fleet then, at the answering lead, "
                                 "which was never sent anything it measured before. Absent: it is "
                                 "not so, or it is not known.", required=False)
    first_hour: str | None = spec("time", "Asked about this bucket: the hour of its first "
                                  "point. Absent: it holds none.", required=False)
    last_hour: str | None = spec("time", "The hour of its last point.", required=False)


@dataclass(frozen=True, kw_only=True)
class LeadTerm:
    """A time in which the answering lead led the fleet."""

    since: str | None = spec("time", "Its start. Absent: the fleet's setup.", required=False)
    until: str | None = spec("time", "Its end. Absent: it leads now.", required=False)
    took_from: str | None = spec("uuid", "The lead it took the role from. Absent: none, or it "
                                 "is not known.", required=False)
    handed_to: str | None = spec("uuid", "The lead it handed the role to, or stepped down for. "
                                 "Absent: none, or it is not known.", required=False)
    since_epoch: int | None = spec("int", "The epoch of the lead list that began it. The lead it "
                                   "took the role from has the same one as `until_epoch`. Absent: "
                                   "not known.", min=1, max=2**53, required=False)
    until_epoch: int | None = spec("int", "The epoch of the lead list that ended it. Absent: it "
                                   "leads now, or it is not known.", min=1, max=2**53,
                                   required=False)


@dataclass(frozen=True, kw_only=True)
class LeadHistoryResponse:
    """The buckets, the caller's to read one hour at a time."""

    protocol: int = spec("int", "Version of this answer.", min=1, max=65535)
    role: str = spec("token", "`active`, or `retired` for a lead that handed the role over (also "
                     "once it is a standby again): the probes write to these buckets no more.",
                     values=("active", "retired"))
    buckets: tuple = spec("list", "", of=Spec("object", "", of=HistoryBucket), max=1024)
    terms: tuple = spec("list", "The terms the answering lead has on record, oldest first. The "
                        "caller knows by them that no third lead led in between.",
                        of=Spec("object", "", of=LeadTerm), required=False, max=64)


@dataclass(frozen=True, kw_only=True)
class LeadHistoryHourRequest:
    """``POST /fleet/lead/history/count`` and ``POST /fleet/lead/history/points``:
    one hour of one bucket. The points come as gzip line protocol in
    nanoseconds, one line per point, at most 32 MiB of it."""

    protocol: int = _protocol_field()
    protocol_min: int = _protocol_min_field()
    lead_id: str = spec("uuid", "The caller's lead id (its certificate names it too).")
    bucket: str = spec("str", "The bucket.", pattern=_HISTORY_BUCKET)
    hour: str = spec("time", "The hour's start, on the hour (the hour is [hour, hour + 1 h)).")

    def _validate(self) -> list[str]:
        return _check_range(self) + (
            [] if self.hour.endswith(":00:00Z") else ["hour: must be on the hour"])


@dataclass(frozen=True, kw_only=True)
class LeadHistoryCount:
    """How much the answering lead holds of the hour."""

    protocol: int = spec("int", "Version of this answer.", min=1, max=65535)
    counts: tuple = spec("list", "Per measurement; none: the hour is empty.",
                         of=Spec("object", "", of=MeasurementCount), max=64)


#: Error code -> HTTP status.
ERROR_STATUS: dict[str, int] = {
    "bad_request": 400,
    "protocol_unsupported": 400,
    "unauthenticated": 401,
    "token_invalid": 403,
    "revoked": 403,
    "node_exists": 409,
    "duplicate_node": 409,
    "lead_exists": 409,
    "lead_removed": 403,
    "history_not_shared": 403,
    "not_current_lead": 421,
    "too_large": 413,
    "rate_limited": 429,
    "internal": 500,
    "unavailable": 503,
}

#: Error code -> the fixed message a lead sends with it.
ERROR_MESSAGE: dict[str, str] = {
    "bad_request": "The request did not match the protocol.",
    "protocol_unsupported": "No protocol version in common.",
    "unauthenticated": "A valid client certificate is required.",
    "token_invalid": "The join token is unknown, used or expired.",
    "revoked": "This node is revoked.",
    "node_exists": "A node with this id is already enrolled.",
    "duplicate_node": "Two installations are using this node id.",
    "lead_exists": "That lead id or address is already one of this fleet's leads.",
    "lead_removed": "This lead was removed from the fleet's leads.",
    "history_not_shared": "This lead does not share its history with the lead that asks.",
    "not_current_lead": "This lead is not the current one.",
    "too_large": "The request body is too large.",
    "rate_limited": "Too many requests.",
    "internal": "The lead failed; see its log.",
    "unavailable": "The lead is not ready.",
}

#: Error code -> what the agent does. ``backoff``: retry the same lead with
#: backoff; ``next_lead``: try the next endpoint; ``stop``: stop sending,
#: stop replicating, report the state in `fleet status` and wait for a
#: person; ``renegotiate``: retry once within the advertised range, else
#: stop; ``fix_request``: a bug or a bad join string: stop and log.
ERROR_ACTION: dict[str, str] = {
    "bad_request": "fix_request",
    "protocol_unsupported": "renegotiate",
    "unauthenticated": "stop",
    "token_invalid": "stop",
    "revoked": "stop",
    "node_exists": "stop",
    "duplicate_node": "stop",
    "lead_exists": "stop",
    "lead_removed": "stop",
    "history_not_shared": "stop",
    "not_current_lead": "next_lead",
    "too_large": "fix_request",
    "rate_limited": "backoff",
    "internal": "backoff",
    "unavailable": "backoff",
}

@dataclass(frozen=True, kw_only=True)
class ErrorResponse:
    """Every non-2xx body. ``message`` is a fixed sentence chosen by
    ``code``, never derived from an exception; ``error_id`` finds the detail
    in the sender's log. The optional fields belong to specific codes."""

    protocol: int = spec("int", "Version of this answer.", min=1, max=65535)
    code: str = spec("token", "What went wrong (open; unknown = internal).",
                     values=tuple(ERROR_STATUS))
    message: str = spec("text", "A fixed, human sentence.", max_len=300)
    error_id: str = spec("str", "Find the detail in the sender's log.", pattern=_HEX16)
    reasons: tuple = spec("list", "bad_request: which fields failed (schema paths).",
                          of=Spec("text", "", max_len=200), required=False, max=32)
    supported_min: int | None = spec("int", "protocol_unsupported: lowest the lead speaks.",
                                     required=False, min=1, max=65535)
    supported_max: int | None = spec("int", "protocol_unsupported: highest the lead speaks.",
                                     required=False, min=1, max=65535)
    retry_after: int | None = spec("int", "rate_limited, unavailable: seconds to wait.",
                                   required=False, min=1, max=86400)
    lead_endpoints: LeadEndpoints | None = spec(
        "object", "not_current_lead: where the lead is.", of=LeadEndpoints, required=False)


def error(code: str, *, error_id: str | None = None, protocol: int = PROTOCOL_MAX,
          **extra: Any) -> tuple[int, ErrorResponse]:
    """(HTTP status, body) for a known code. The message is the code's fixed
    sentence; detail belongs in the log under ``error_id``."""
    if code not in ERROR_STATUS:
        raise KeyError(code)
    body = ErrorResponse(protocol=protocol, code=code, message=ERROR_MESSAGE[code],
                         error_id=error_id or new_error_id(), **extra)
    return ERROR_STATUS[code], body


def agent_action(code: str) -> str:
    """What the agent does about an error code; unknown codes are internal."""
    return ERROR_ACTION.get(code, ERROR_ACTION["internal"])


# ---------------------------------------------------------------------------
# The reference (docs/fleet.md)
# ---------------------------------------------------------------------------

#: The messages and objects the reference documents, in order.
REFERENCE: tuple[type, ...] = (
    JoinString, RootResponse, EnrollRequest, Software, EnrollResponse,
    LeadEndpoints, StoreDescriptor,
    HeartbeatRequest, Inventory, DoctorSummary, Freshness, Uplink, ReplicationState,
    SeedProgress, ReconcileReport, WindowDigest, MeasurementCount, DirectiveResult,
    HeartbeatResponse, LossEpisode,
    Revoked, RepointStore, SetLeadEndpoints, RenewNow, StartSeed, Reconcile, WindowVerdict,
    RenewRequest, RenewResponse, LeaveRequest, LeaveResponse,
    LeadJoinString, LeadEnrollRequest, LeadEnrollResponse, RosterEntry,
    LeadHandoverRequest, LeadStateRequest, RevokedNode, RegistryEntry, LeadStateResponse,
    NoStoreProbe, LeadHistoryRequest, LeadHistoryResponse, HistoryBucket, HistoryPeriod,
    LeadTerm,
    LeadHistoryHourRequest, LeadHistoryCount, ErrorResponse,
)

_KIND_TEXT = {
    "int": "integer", "bool": "boolean", "str": "string", "secret": "string, secret",
    "token": "token", "uuid": "UUID", "time": "time", "name": "name",
    "https_url": "https URL", "pem": "PEM certificate", "csr": "PEM CSR",
    "text": "string", "chain": "list of PEM certificates",
}


def _type_text(s: Spec) -> str:
    if s.kind == "object":
        return "object" if s.of is dict else f"`{s.of.__name__}`"
    if s.kind == "list":
        item = s.of
        inner = (f"`{item.of.__name__}`" if item.kind == "object" and item.of is not dict
                 else "object" if item.kind == "object" else _KIND_TEXT[item.kind])
        return f"list of {inner}"
    return _KIND_TEXT[s.kind]


def _bounds_text(s: Spec) -> str:
    parts = []
    if s.kind == "int" and (s.min is not None or s.max is not None):
        parts.append(f"{s.min if s.min is not None else ''}..{s.max if s.max is not None else ''}")
    if s.kind in ("list", "chain") and (s.min or s.max):
        parts.append(f"{s.min or 0}..{s.max} items")
    if s.max_len:
        parts.append(f"≤ {s.max_len} chars")
    if s.values:
        parts.append("known: " + ", ".join(f"`{v}`" for v in s.values))
    return "; ".join(parts)


def _doc(cls: type) -> str:
    text = (cls.__doc__ or "").strip()
    if text.startswith(cls.__name__ + "("):  # dataclass's generated docstring
        return ""
    return " ".join(text.split())


def reference_markdown() -> str:
    """The protocol reference, generated from the specs above."""
    lines = [
        f"Protocol versions spoken by this release: {PROTOCOL_MIN} to {PROTOCOL_MAX}.",
        "Types: *time* is UTC `YYYY-MM-DDTHH:MM:SSZ`; *token* is an open "
        f"vocabulary value matching `{TOKEN_PATTERN}` (whole, ASCII); *name* is 1 to 64 "
        "letters and digits of any script, spaces and `. _ - ' ( )`, in NFC form; "
        "*secret* never appears in a log, a status or `repr`. Optional fields may be "
        "omitted or null, both meaning absent; required fields are never null. Bodies "
        f"are at most {MAX_BODY_BYTES} bytes.",
        "",
    ]
    for cls in REFERENCE:
        title = cls.__name__
        if cls in DIRECTIVES.values():
            title += f" — directive `{cls.TYPE}`"
        lines += [f"#### {title}", ""]
        doc = _doc(cls)
        if doc:
            lines += [doc, ""]
        lines += ["| Field | Type | Required | Notes |", "| --- | --- | --- | --- |"]
        if cls in DIRECTIVES.values():
            lines.append(f"| `type` | token | yes | `{cls.TYPE}` |")
        for name, s in _specs(cls):
            req = "yes" if s.required else "no"
            notes = s.doc
            bounds = _bounds_text(s)
            if bounds:
                notes = f"{notes} ({bounds})" if notes else bounds
            lines.append(f"| `{name}` | {_type_text(s)} | {req} | {notes} |")
        lines.append("")
    lines += ["#### Error codes", "",
              "| Code | HTTP | Agent action | Message |", "| --- | --- | --- | --- |"]
    for code, status in ERROR_STATUS.items():
        lines.append(f"| `{code}` | {status} | {ERROR_ACTION[code]} | {ERROR_MESSAGE[code]} |")
    return "\n".join(lines).rstrip() + "\n"


if __name__ == "__main__":
    print(reference_markdown(), end="")
