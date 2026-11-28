"""The lead's InfluxDB 2 client: the few management calls the store needs,
and the connection the store route streams a node's write through.

Standard library only (``http.client``). Two seams for the tests, which
never open a socket: :class:`Influx` sends every management call through
``send`` (method, path, JSON body) -> :class:`Answer`, and the store route
opens its upstream connection with ``connect()`` (an object with
``http.client.HTTPConnection``'s ``putrequest``/``putheader``/
``endheaders``/``send``/``getresponse``/``close``).

InfluxDB 2.9 hashes tokens: a token's string is in the answer that creates
it and nowhere else, ever (Fleet spike 3b). :meth:`Influx.create_write_token`
returns it as a :class:`~fleet.protocol.Secret` and the authorization's id;
the lead keeps the id, never the string.

No exception raised here carries what InfluxDB answered or the token:
:class:`InfluxError` subclasses are raised without a message, with the
HTTP status as an attribute (an int).
"""

from __future__ import annotations

import http.client
import json
import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from .protocol import Secret

#: Seconds for one management call (the store route sets its own).
TIMEOUT = 10

#: Bytes of an answer read at most (management answers are small; a write's
#: error body is a short JSON object).
MAX_ANSWER_BYTES = 256 * 1024

_HEX16 = re.compile(r"[0-9a-f]{16}", re.ASCII)


class InfluxError(Exception):
    """A management call failed. No message: ``status`` (0 = no answer)."""

    def __init__(self, status: int = 0):
        super().__init__()
        self.status = status


class InfluxUnreachable(InfluxError):
    """No answer: refused, timed out, name not resolved, TLS failure."""


class InfluxRefused(InfluxError):
    """An answer other than the one expected (401 bad token, 404, 5xx…)."""


@dataclass(frozen=True)
class Answer:
    status: int
    body: bytes


@dataclass(frozen=True)
class Bucket:
    id: str
    name: str
    #: Retention in seconds; 0 = forever.
    retention_seconds: int


def valid_id(value: Any) -> bool:
    """InfluxDB's ids: 16 lowercase hex characters."""
    return isinstance(value, str) and bool(_HEX16.fullmatch(value))


def split_url(url: str) -> tuple[str, str, int]:
    """(scheme, host, port) of an http(s) base URL; ValueError otherwise."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("not an http(s) URL")
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
        raise ValueError("a base URL: scheme, host and port only")
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def connector(url: str, timeout: float = TIMEOUT) -> Callable[[], http.client.HTTPConnection]:
    """A function opening a new connection to ``url`` (not yet connected)."""
    scheme, host, port = split_url(url)
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection

    def connect() -> http.client.HTTPConnection:
        return cls(host, port, timeout=timeout)

    return connect


def http_sender(url: str, token: Secret, timeout: float = TIMEOUT):
    """``send`` for :class:`Influx` over real HTTP(S)."""
    connect = connector(url, timeout)

    def send(method: str, path: str, body: dict | None) -> Answer:
        conn = connect()
        try:
            payload = None if body is None else json.dumps(body).encode()
            headers = {"Authorization": "Token " + token.reveal(),
                       "Accept": "application/json"}
            if payload is not None:
                headers["Content-Type"] = "application/json"
            try:
                conn.request(method, path, body=payload, headers=headers)
                resp = conn.getresponse()
                data = resp.read(MAX_ANSWER_BYTES)
            except (OSError, http.client.HTTPException):
                raise InfluxUnreachable() from None
            return Answer(resp.status, data)
        finally:
            conn.close()

    return send


def _json(answer: Answer) -> dict:
    try:
        data = json.loads(answer.body or b"{}")
    except ValueError:
        raise InfluxRefused(answer.status) from None
    if not isinstance(data, dict):
        raise InfluxRefused(answer.status)
    return data


def _retention(rules: Any) -> int:
    if not isinstance(rules, list):
        return 0
    for rule in rules:
        if isinstance(rule, dict) and rule.get("type") == "expire":
            seconds = rule.get("everySeconds")
            if isinstance(seconds, int) and seconds > 0:
                return seconds
    return 0


def _rules(retention_seconds: int) -> list[dict]:
    return ([{"type": "expire", "everySeconds": retention_seconds}]
            if retention_seconds > 0 else [])


class Influx:
    """The management calls, on an all-access (operator) token."""

    def __init__(self, send: Callable[[str, str, dict | None], Answer]):
        self.send = send

    def _call(self, method: str, path: str, body: dict | None, ok: tuple[int, ...]) -> Answer:
        answer = self.send(method, path, body)
        if answer.status not in ok:
            raise InfluxRefused(answer.status)
        return answer

    def org_id(self, name: str) -> str:
        data = _json(self._call("GET", "/api/v2/orgs?org=" + quote(name, safe=""), None,
                                (200,)))
        for org in data.get("orgs") or []:
            if isinstance(org, dict) and org.get("name") == name and valid_id(org.get("id")):
                return org["id"]
        raise InfluxRefused(404)

    def find_bucket(self, org_id: str, name: str) -> Bucket | None:
        answer = self.send("GET", f"/api/v2/buckets?orgID={org_id}&name="
                           + quote(name, safe=""), None)
        if answer.status == 404:
            return None
        if answer.status != 200:
            raise InfluxRefused(answer.status)
        for b in _json(answer).get("buckets") or []:
            if isinstance(b, dict) and b.get("name") == name and valid_id(b.get("id")):
                return Bucket(b["id"], name, _retention(b.get("retentionRules")))
        return None

    def ensure_bucket(self, org_id: str, name: str,
                      retention_seconds: int) -> tuple[Bucket, bool]:
        """(the bucket, whether this call created it). Safe against a
        concurrent creator: InfluxDB refuses a second bucket of the same
        name (422), and the one that exists is looked up."""
        found = self.find_bucket(org_id, name)
        if found is not None:
            return found, False
        answer = self.send("POST", "/api/v2/buckets",
                           {"orgID": org_id, "name": name,
                            "retentionRules": _rules(retention_seconds)})
        if answer.status in (200, 201):
            data = _json(answer)
            if not valid_id(data.get("id")):
                raise InfluxRefused(answer.status)
            return Bucket(data["id"], name, retention_seconds), True
        if answer.status in (409, 422):
            found = self.find_bucket(org_id, name)
            if found is not None:
                return found, False
        raise InfluxRefused(answer.status)

    def set_retention(self, bucket_id: str, retention_seconds: int) -> None:
        self._call("PATCH", f"/api/v2/buckets/{bucket_id}",
                   {"retentionRules": _rules(retention_seconds)}, (200,))

    def delete_bucket(self, bucket_id: str) -> bool:
        """True when deleted now, False when it was already gone."""
        return self._call("DELETE", f"/api/v2/buckets/{bucket_id}", None,
                          (204, 404)).status == 204

    def create_write_token(self, org_id: str, bucket_id: str,
                           description: str) -> tuple[str, Secret]:
        """(authorization id, token): write to this one bucket, nothing
        else (no read, no listing). The token is in this answer only."""
        data = _json(self._call("POST", "/api/v2/authorizations", {
            "orgID": org_id, "description": description,
            "permissions": [{"action": "write",
                             "resource": {"type": "buckets", "id": bucket_id,
                                          "orgID": org_id}}]}, (200, 201)))
        auth_id, token = data.get("id"), data.get("token")
        if not valid_id(auth_id) or not isinstance(token, str) or not token:
            raise InfluxRefused(201)
        return auth_id, Secret(token)

    def list_tokens(self, org_id: str) -> list[tuple[str, str]]:
        """(authorization id, description) of the org's authorizations;
        never the tokens (2.9 does not show them anyway)."""
        data = _json(self._call("GET", f"/api/v2/authorizations?orgID={org_id}", None,
                                (200,)))
        out = []
        for a in data.get("authorizations") or []:
            if isinstance(a, dict) and valid_id(a.get("id")):
                description = a.get("description")
                out.append((a["id"], description if isinstance(description, str) else ""))
        return out

    def delete_token(self, auth_id: str) -> bool:
        """True when deleted now, False when it was already gone."""
        return self._call("DELETE", f"/api/v2/authorizations/{auth_id}", None,
                          (204, 404)).status == 204
