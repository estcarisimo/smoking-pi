"""A fake node InfluxDB (its management API and a query endpoint) and a fake
store upstream for the forwarder. No socket opens.

Shapes follow InfluxDB 2.9 as the spike recorded them
(~/fleet-spike/results/04_https_private_ca.txt, 12_repoint_move.txt):
remotes carry ``remoteURL``/``remoteOrgID`` and never the token back;
replications carry ``remainingBytesToBeSynced``, ``latestResponseCode``,
``latestErrorMessage``, ``maxQueueSizeBytes``; a remote with a replication
cannot be deleted (500).
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

ORG_ID = "bc7cb113c9b519c9"
BUCKET_ID = "67a7b549c49679f4"
ADMIN_TOKEN = "SENTINEL-ADMIN-TOKEN-9a1c"


def _go(items: list) -> list | None:
    """InfluxDB 2.9 is Go: an empty list is marshaled as ``null``, not
    ``[]`` (``{"remotes": null}``; the staging Pi, 2026-11-28 UTC). The fake answers
    the same, so no parser can assume a list."""
    return items or None


class Resp:
    def __init__(self, status: int, body: bytes = b"", chunks: list[bytes] | None = None):
        self.status = status
        self._buf = io.BytesIO(body)
        self._chunks = list(chunks) if chunks is not None else None
        self.reads: list[int | None] = []
        self.closed = False

    def read(self, amt: int | None = None) -> bytes:
        self.reads.append(amt)
        if self._chunks is not None:
            return self._chunks.pop(0) if self._chunks else b""
        return self._buf.read(amt) if amt is not None else self._buf.read()

    def close(self) -> None:
        self.closed = True


@dataclass
class Req:
    method: str
    path: str
    query: dict
    headers: dict
    body: object


@dataclass
class FakeInflux:
    """The node's InfluxDB. ``down`` raises OSError on every call;
    ``fail`` maps (method, path prefix) to a status to answer."""

    remotes: dict = field(default_factory=dict)
    replications: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)
    down: bool = False
    fail: dict = field(default_factory=dict)
    query_chunks: list = field(default_factory=list)  # one list of chunks per query
    queries: list = field(default_factory=list)
    query_resps: list = field(default_factory=list)
    _n: int = 0

    def _id(self) -> str:
        self._n += 1
        return f"{0x11b3836d00000000 + self._n:016x}"

    def open(self, method, url, headers, body):
        parts = urlsplit(url)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        data = None
        if body:
            try:
                data = json.loads(body)
            except ValueError:
                data = body
        self.calls.append(Req(method, parts.path, query, dict(headers), data))
        if self.down:
            raise ConnectionRefusedError()
        for (m, prefix), code in self.fail.items():
            if m == method and parts.path.startswith(prefix):
                return Resp(code, b'{"code":"x","message":"no"}')
        if headers.get("Authorization") != "Token " + ADMIN_TOKEN:
            return Resp(401, b"{}")
        return self._route(method, parts.path, query, data)

    def _json(self, status, obj):
        return Resp(status, json.dumps(obj).encode())

    def _route(self, method, path, query, data):
        if (method, path) == ("GET", "/api/v2/orgs"):
            return self._json(200, {"orgs": [{"id": ORG_ID, "name": "smokeping"}]})
        if (method, path) == ("GET", "/api/v2/buckets"):
            return self._json(200, {"buckets": [{"id": BUCKET_ID, "name": "smokeping"}]})
        if (method, path) == ("GET", "/api/v2/remotes"):
            return self._json(200, {"remotes": _go([
                {k: v for k, v in r.items() if k != "remoteAPIToken"}
                for r in self.remotes.values() if r["name"] == query.get("name")])})
        if (method, path) == ("POST", "/api/v2/remotes"):
            rid = self._id()
            self.remotes[rid] = dict(data, id=rid)
            return self._json(201, {k: v for k, v in self.remotes[rid].items()
                                    if k != "remoteAPIToken"})
        if path.startswith("/api/v2/remotes/"):
            rid = path.rsplit("/", 1)[1]
            if rid not in self.remotes:
                return self._json(404, {"code": "not found"})
            if method == "PATCH":
                self.remotes[rid].update(data)
                return self._json(200, self.remotes[rid])
            if method == "DELETE":
                if any(r["remoteID"] == rid for r in self.replications.values()):
                    return self._json(500, {"message": "remote-connection cannot be deleted "
                                                       "as a replication references it"})
                del self.remotes[rid]
                return Resp(204)
        if (method, path) == ("GET", "/api/v2/replications"):
            return self._json(200, {"replications": _go([
                r for r in self.replications.values() if r["name"] == query.get("name")])})
        if (method, path) == ("POST", "/api/v2/replications"):
            rid = self._id()
            # As 2.9 creates it (spike results/04): nothing sent yet, so no
            # latestResponseCode and no latestErrorMessage.
            self.replications[rid] = dict(
                data, id=rid, currentQueueSizeBytes=0, remainingBytesToBeSynced=0,
                remoteBucketName="")
            return self._json(201, self.replications[rid])
        if path.startswith("/api/v2/replications/"):
            rid = path.rsplit("/", 1)[1]
            if rid not in self.replications:
                return self._json(404, {"code": "not found"})
            if method == "PATCH":
                self.replications[rid].update(data)
                return self._json(200, self.replications[rid])
            if method == "DELETE":
                del self.replications[rid]
                return Resp(204)
        if (method, path) == ("POST", "/api/v2/query"):
            self.queries.append(data["query"] if isinstance(data, dict) else data)
            chunks = self.query_chunks.pop(0) if self.query_chunks else []
            self.query_resps.append(Resp(200, chunks=chunks))
            return self.query_resps[-1]
        return self._json(404, {"code": "not found"})

    def made(self, method: str, prefix: str) -> list:
        return [c for c in self.calls if c.method == method and c.path.startswith(prefix)]

    def the_replication(self) -> dict:
        (rep,) = self.replications.values()
        return rep

    def the_remote(self) -> dict:
        (rem,) = self.remotes.values()
        return rem


# ---------------------------------------------------------------------------
# The store, as the forwarder's upstream sees it
# ---------------------------------------------------------------------------


class UpResp:
    def __init__(self, status: int, headers: dict, body: bytes):
        self.status = status
        self._headers = headers
        self._body = io.BytesIO(body)

    def read(self, amt=None):
        return self._body.read(amt)

    def getheader(self, name, default=None):
        return self._headers.get(name, default)


@dataclass
class Sent:
    url: str
    request_line: tuple = ()
    headers: list = field(default_factory=list)
    pieces: list = field(default_factory=list)

    @property
    def body(self) -> bytes:
        return b"".join(self.pieces)

    def header(self, name):
        found = [v for k, v in self.headers if k.lower() == name.lower()]
        return found[0] if found else None


class UpConn:
    def __init__(self, store: "FakeStore", sent: Sent):
        self.store, self.sent = store, sent
        self.closed = False

    def putrequest(self, method, url, skip_host=False, skip_accept_encoding=False):
        self.sent.request_line = (method, url)

    def putheader(self, header, *values):
        self.sent.headers.append((header, values[0]))

    def endheaders(self):
        pass

    def send(self, data):
        if self.store.cut_after is not None and len(self.sent.pieces) >= self.store.cut_after:
            raise ConnectionResetError()
        self.sent.pieces.append(bytes(data))

    def getresponse(self):
        status, headers, body = self.store.answer(self.sent)
        return UpResp(status, headers, body)

    def close(self):
        self.closed = True


@dataclass
class FakeStore:
    """Answers every write with ``status`` (or ``answer_fn``); a URL in
    ``down`` refuses the connection; ``cut_after`` cuts mid-body."""

    status: int = 204
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    down: set = field(default_factory=set)
    cut_after: int | None = None
    sent: list = field(default_factory=list)
    tried: list = field(default_factory=list)
    conns: list = field(default_factory=list)

    def connect(self, base_url, tls):
        from fleet.transport import TransportError
        self.tried.append(base_url)
        if base_url in self.down:
            raise TransportError("refused")
        sent = Sent(base_url)
        self.sent.append(sent)
        conn = UpConn(self, sent)
        self.conns.append(conn)
        return conn, urlsplit(base_url).path.rstrip("/")

    def answer(self, sent):
        return self.status, self.headers, self.body
