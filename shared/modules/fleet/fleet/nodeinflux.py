"""The node's own InfluxDB (the lead's is fleet/influx.py), over its HTTP
API: the replication's remote and replication objects, their state, and
the history the seed reads.

Only the agent's container talks to it (``INFLUX_URL``, the compose
network's ``http://influxdb:8086``), with the node's admin token
(``INFLUX_TOKEN``). Nothing here changes the ``influxdb`` service, its
configuration or its data: the objects it creates live in InfluxDB's own
metadata, and deleting them leaves every measurement where it was.

The HTTP client is injected (:class:`Http`): tests hand a fake one, and
nothing here opens a socket in a test. Errors are :class:`InfluxError`
with a literal ``reason``; neither a response body nor an exception's text
ever reaches one (they may echo a token).
"""

from __future__ import annotations

import http.client
import json
import socket
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urlsplit

from .protocol import Secret

#: The one name the agent gives its remote and its replication: how it
#: finds them again after a restart, and how it never touches anyone else's.
NAME = "smoking-pi-fleet"
#: The largest JSON answer read from InfluxDB's management API.
MAX_JSON_BYTES = 1 << 20
TIMEOUT_SECONDS = 30.0


class InfluxError(Exception):
    """The node's InfluxDB did not do what was asked. ``reason`` is literal;
    ``status`` the HTTP status (0: no answer)."""

    def __init__(self, reason: str, status: int = 0):
        self.reason = reason
        self.status = status
        super().__init__(reason)


class Response(Protocol):
    status: int

    def read(self, amt: int | None = None) -> bytes: ...

    def close(self) -> None: ...


class Http(Protocol):
    def open(self, method: str, url: str, headers: dict[str, str],
             body: bytes | None) -> Response:
        """Send the request; the response's body is read by the caller.
        Raises OSError (or http.client.HTTPException) when no answer came."""


class PlainHttp:
    """http.client to the node's InfluxDB (plain HTTP on the compose network,
    or HTTPS with the system's CAs if INFLUX_URL says so)."""

    def __init__(self, timeout: float = TIMEOUT_SECONDS):
        self.timeout = timeout

    def open(self, method: str, url: str, headers: dict[str, str],
             body: bytes | None) -> Response:
        parts = urlsplit(url)
        cls = (http.client.HTTPSConnection if parts.scheme == "https"
               else http.client.HTTPConnection)
        conn = cls(parts.hostname, parts.port, timeout=self.timeout)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
        except BaseException:
            conn.close()
            raise
        # Closing the response closes the connection with it.
        return _Owned(resp, conn)


class _Owned:
    def __init__(self, resp: http.client.HTTPResponse, conn: http.client.HTTPConnection):
        self._resp, self._conn = resp, conn
        self.status = resp.status

    def read(self, amt: int | None = None) -> bytes:
        return self._resp.read(amt)

    def readinto(self, b) -> int:
        return self._resp.readinto(b)

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        try:
            self._resp.close()
        finally:
            self._conn.close()


@dataclass(frozen=True)
class Replication:
    """InfluxDB's replication object, the fields the agent uses."""

    id: str
    remote_id: str
    local_bucket_id: str
    remote_bucket_id: str
    max_queue_bytes: int
    current_queue_bytes: int
    remaining_bytes: int
    latest_response_code: int
    latest_error: str | None
    drop_non_retryable: bool = False
    #: Whether InfluxDB said how much is left (``remainingBytesToBeSynced``);
    #: False is "unknown", never "empty".
    remaining_known: bool = True

    @classmethod
    def from_api(cls, d: dict) -> "Replication":
        # Every number is optional: a replication that never sent anything
        # has no latestResponseCode or latestErrorMessage; an absent number
        # reads 0, except "how much is left", which is kept unknown.
        def known(key: str) -> bool:
            v = d.get(key)
            return isinstance(v, int) and not isinstance(v, bool) and v >= 0

        def num(key: str) -> int:
            return d[key] if known(key) else 0
        err = d.get("latestErrorMessage")
        return cls(id=str(d.get("id", "")), remote_id=str(d.get("remoteID", "")),
                   local_bucket_id=str(d.get("localBucketID", "")),
                   remote_bucket_id=str(d.get("remoteBucketID", "")),
                   max_queue_bytes=num("maxQueueSizeBytes"),
                   current_queue_bytes=num("currentQueueSizeBytes"),
                   remaining_bytes=num("remainingBytesToBeSynced"),
                   latest_response_code=num("latestResponseCode"),
                   latest_error=err if isinstance(err, str) and err else None,
                   drop_non_retryable=d.get("dropNonRetryableData") is True,
                   remaining_known=known("remainingBytesToBeSynced"))


@dataclass(frozen=True)
class Remote:
    id: str
    remote_url: str
    remote_org_id: str

    @classmethod
    def from_api(cls, d: dict) -> "Remote":
        return cls(id=str(d.get("id", "")), remote_url=str(d.get("remoteURL", "")),
                   remote_org_id=str(d.get("remoteOrgID", "")))


class Influx:
    """The node's InfluxDB: ``base`` URL, admin ``token``, the measurement
    ``org`` and ``bucket`` by name (their ids are looked up once)."""

    def __init__(self, base: str, token: Secret, org: str, bucket: str,
                 http_client: Http | None = None):
        self.base = base.rstrip("/")
        self._token = token
        self.org = org
        self.bucket = bucket
        self.http = http_client or PlainHttp()
        self._org_id: str | None = None
        self._bucket_id: str | None = None

    # -- plumbing -----------------------------------------------------------------

    def _headers(self, json_body: bool = False) -> dict[str, str]:
        h = {"Authorization": "Token " + self._token.reveal(),
             "User-Agent": "smoking-pi-fleet-agent", "Accept": "application/json"}
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def open(self, method: str, path: str, query: dict[str, str] | None = None,
             body: Any = None, headers: dict[str, str] | None = None) -> Response:
        """A request whose body the caller streams. Raises InfluxError."""
        url = self.base + path + ("?" + urlencode(query) if query else "")
        data = None
        h = self._headers(json_body=body is not None and not isinstance(body, bytes))
        if headers:
            h.update(headers)
        if isinstance(body, bytes):
            data = body
        elif body is not None:
            data = json.dumps(body).encode()
        try:
            return self.http.open(method, url, h, data)
        except (OSError, http.client.HTTPException, socket.timeout):
            raise InfluxError("the node's InfluxDB did not answer") from None

    def call(self, method: str, path: str, query: dict[str, str] | None = None,
             body: Any = None) -> Any:
        """One management call; the decoded JSON answer (None when empty)."""
        resp = self.open(method, path, query, body)
        try:
            data = resp.read(MAX_JSON_BYTES + 1)
        except (OSError, http.client.HTTPException):
            raise InfluxError("the node's InfluxDB answer was cut") from None
        finally:
            resp.close()
        if not 200 <= resp.status < 300:
            raise InfluxError(_status_reason(resp.status), resp.status)
        if len(data) > MAX_JSON_BYTES:
            raise InfluxError("the node's InfluxDB answer is too large", resp.status)
        if not data.strip():
            return None
        try:
            return json.loads(data)
        except ValueError:
            raise InfluxError("the node's InfluxDB answered something that is not JSON",
                              resp.status) from None

    def _list(self, path: str, key: str, query: dict[str, str]) -> list[dict]:
        """The items of a list answer. InfluxDB 2.9 (Go) answers an empty
        list as ``null`` (``{"remotes": null}``), which is an empty list
        here; only a missing key or another type is an error. Items without
        a string id are skipped."""
        out = self.call("GET", path, query)
        if not isinstance(out, dict) or key not in out:
            raise InfluxError("the node's InfluxDB answered a list without its items")
        items = out[key]
        if items is None:
            return []
        if not isinstance(items, list):
            raise InfluxError("the node's InfluxDB answered a list without its items")
        return [i for i in items
                if isinstance(i, dict) and isinstance(i.get("id"), str) and i["id"]]

    # -- ids ----------------------------------------------------------------------

    def org_id(self) -> str:
        if self._org_id is None:
            orgs = self._list("/api/v2/orgs", "orgs", {"org": self.org})
            found = [o for o in orgs if o.get("name") == self.org and o.get("id")]
            if not found:
                raise InfluxError("INFLUX_ORG names no organization on this node's InfluxDB")
            self._org_id = str(found[0]["id"])
        return self._org_id

    def bucket_id(self) -> str:
        if self._bucket_id is None:
            buckets = self._list("/api/v2/buckets", "buckets",
                                 {"orgID": self.org_id(), "name": self.bucket})
            found = [b for b in buckets if b.get("name") == self.bucket and b.get("id")]
            if not found:
                raise InfluxError("INFLUX_BUCKET names no bucket on this node's InfluxDB")
            self._bucket_id = str(found[0]["id"])
        return self._bucket_id

    # -- remotes and replications ---------------------------------------------------

    def find_remote(self) -> Remote | None:
        items = self._list("/api/v2/remotes", "remotes", {"orgID": self.org_id(), "name": NAME})
        mine = [Remote.from_api(r) for r in items if r.get("name") == NAME]
        return mine[0] if mine else None

    def find_replication(self) -> Replication | None:
        items = self._list("/api/v2/replications", "replications",
                           {"orgID": self.org_id(), "name": NAME})
        mine = [Replication.from_api(r) for r in items if r.get("name") == NAME]
        return mine[0] if mine else None

    def create_remote(self, url: str, remote_org_id: str, token: Secret) -> Remote:
        out = self.call("POST", "/api/v2/remotes", body={
            "name": NAME, "orgID": self.org_id(), "remoteURL": url,
            "remoteOrgID": remote_org_id, "remoteAPIToken": token.reveal(),
            "allowInsecureTLS": False,
            "description": "Smoking Pi Fleet: this node's data, through the fleet agent"})
        if not isinstance(out, dict) or not out.get("id"):
            raise InfluxError("the node's InfluxDB created a remote without an id")
        return Remote.from_api(out)

    def update_remote(self, remote_id: str, url: str, remote_org_id: str,
                      token: Secret) -> None:
        self.call("PATCH", "/api/v2/remotes/" + quote(remote_id, safe=""), body={
            "remoteURL": url, "remoteOrgID": remote_org_id, "remoteAPIToken": token.reveal(),
            "allowInsecureTLS": False})

    def delete_remote(self, remote_id: str) -> None:
        self._delete("/api/v2/remotes/" + quote(remote_id, safe=""))

    def create_replication(self, remote_id: str, remote_bucket_id: str,
                           max_queue_bytes: int) -> Replication:
        out = self.call("POST", "/api/v2/replications", body={
            "name": NAME, "orgID": self.org_id(), "remoteID": remote_id,
            "localBucketID": self.bucket_id(), "remoteBucketID": remote_bucket_id,
            "maxQueueSizeBytes": max_queue_bytes,
            # 401 and 404 are retried whatever this says (the spike, 3g);
            # what it drops is a 400, which the forwarder answers only for
            # points the lead's InfluxDB rejected: skipping that batch beats
            # blocking every later write behind it (fleet/forwarder.py).
            "dropNonRetryableData": True,
            "description": "Smoking Pi Fleet: this node's measurements to its fleet store"})
        if not isinstance(out, dict) or not out.get("id"):
            raise InfluxError("the node's InfluxDB created a replication without an id")
        return Replication.from_api(out)

    def update_replication(self, replication_id: str, remote_id: str,
                           remote_bucket_id: str, max_queue_bytes: int) -> None:
        self.call("PATCH", "/api/v2/replications/" + quote(replication_id, safe=""), body={
            "remoteID": remote_id, "remoteBucketID": remote_bucket_id,
            "maxQueueSizeBytes": max_queue_bytes, "dropNonRetryableData": True})

    def delete_replication(self, replication_id: str) -> None:
        self._delete("/api/v2/replications/" + quote(replication_id, safe=""))

    def _delete(self, path: str) -> None:
        try:
            self.call("DELETE", path)
        except InfluxError as err:
            if err.status != 404:  # already gone is what was asked
                raise

    # -- history (the seed) ---------------------------------------------------------

    def query_csv(self, flux: str) -> Response:
        """A Flux query whose annotated CSV the caller streams (and closes)."""
        resp = self.open("POST", "/api/v2/query", {"orgID": self.org_id()},
                         body=json.dumps({"query": flux, "type": "flux", "dialect": {
                             "header": True, "annotations": ["datatype", "group"]}}).encode(),
                         headers={"Content-Type": "application/json",
                                  "Accept": "application/csv"})
        if not 200 <= resp.status < 300:
            resp.close()
            raise InfluxError(_status_reason(resp.status), resp.status)
        return resp

    def query_rows(self, flux: str, max_bytes: int) -> list[dict[str, str]]:
        """A small Flux query's rows (no annotations; fleet.influx.parse_csv).
        An answer over ``max_bytes``, or one that fails while streaming (an
        error table), raises InfluxError: never a shorter answer."""
        from .influx import parse_csv
        resp = self.open("POST", "/api/v2/query", {"orgID": self.org_id()},
                         body=json.dumps({"query": flux, "type": "flux", "dialect": {
                             "header": True, "annotations": []}}).encode(),
                         headers={"Content-Type": "application/json",
                                  "Accept": "application/csv"})
        try:
            if not 200 <= resp.status < 300:
                raise InfluxError(_status_reason(resp.status), resp.status)
            parts, size = [], 0
            while size <= max_bytes:
                piece = resp.read(min(64 << 10, max_bytes + 1 - size))
                if not piece:
                    break
                parts.append(piece)
                size += len(piece)
            body = b"".join(parts)
        except OSError:
            raise InfluxError("the node's InfluxDB answer was cut") from None
        finally:
            resp.close()
        if len(body) > max_bytes:
            raise InfluxError("the node's InfluxDB answer was too large")
        rows = parse_csv(body)
        if any("error" in r and "reference" in r and "_value" not in r for r in rows):
            raise InfluxError("the node's InfluxDB failed the query", 200)
        return rows


def _status_reason(status: int) -> str:
    return {
        401: "the node's InfluxDB refused INFLUX_TOKEN (401)",
        403: "INFLUX_TOKEN may not do this on the node's InfluxDB (403)",
        404: "the node's InfluxDB has no such object (404)",
        422: "the node's InfluxDB refused the request as invalid (422)",
    }.get(status, f"the node's InfluxDB answered HTTP {int(status)}")
