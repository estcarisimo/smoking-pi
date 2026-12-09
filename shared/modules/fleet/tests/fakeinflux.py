"""A fake InfluxDB 2 for the lead's store: the management API the store
calls (fleet/influx.py ``send``) and the write endpoint the store route
streams to (``connect``). No socket. It enforces what the Fleet spike
measured on InfluxDB 2.9 (3a): a write token writes its one bucket (204),
another bucket is 403, an unknown or deleted token 401, a missing bucket
404; a second bucket with the same name is 422."""

from __future__ import annotations

import gzip
import itertools
import json
import secrets
from urllib.parse import parse_qs, urlsplit

from fleet.influx import Answer

ORG = "smokeping"
ORG_ID = "0123456789abcdef"
ADMIN_TOKEN = "ADMIN-TOKEN-SENTINEL-1234567890"


def flux_csv(header: list[str], rows: list[list[str]]) -> bytes:
    """A Flux answer as InfluxDB 2.9 writes it with ``annotations: []`` and
    ``header: true``: an empty first column, ``result`` and ``table``,
    ``\\r\\n`` line ends, a blank line after each table."""
    lines = [",result,table," + ",".join(header)]
    lines += [",_result,0," + ",".join(row) for row in rows]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def _go(items: list) -> list | None:
    """InfluxDB 2.9 is Go: an empty list is marshaled as ``null``, not
    ``[]`` (the staging Pi, 2026-11-28 UTC). The fake answers the same, so no parser
    can assume a list."""
    return items or None


class FakeInflux:
    def __init__(self):
        self._ids = itertools.count(0x1000)
        self.buckets: dict[str, dict] = {"aaaaaaaaaaaaaaaa": {"name": "smokeping",
                                                             "retention": 0}}
        self.auths: dict[str, dict] = {}
        self.down = False
        self.calls: list[tuple[str, str]] = []
        self.writes: list[dict] = []
        # Set to answer every write with this (status, headers, body).
        self.write_answer: tuple[int, dict, bytes] | None = None
        # Called before a bucket POST is answered (to stage a race).
        self.before_bucket_create = None
        self.connections: list["FakeConn"] = []
        # Line protocol written per bucket name, and the Flux queries asked.
        self.lines: dict[str, list[str]] = {}
        # PATCH /api/v2/buckets bodies, in order.
        self.patches: list[dict] = []
        self.queries: list[str] = []
        # (fake, flux) -> Answer, for a query; None answers no rows.
        self.query_answer = None

    def new_id(self) -> str:
        return format(next(self._ids), "016x")

    def tokens(self) -> set[str]:
        return {a["token"] for a in self.auths.values()}

    def bucket_named(self, name: str) -> tuple[str, dict] | None:
        for bid, b in self.buckets.items():
            if b["name"] == name:
                return bid, b
        return None

    # -- management ------------------------------------------------------------

    def send(self, method: str, path: str, body: dict | None) -> Answer:
        from fleet.influx import InfluxUnreachable

        if self.down:
            raise InfluxUnreachable()
        self.calls.append((method, path))
        url = urlsplit(path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if method == "GET" and url.path == "/api/v2/me":
            # The token these tests send is the operator's (tests/
            # fakeinfluxauth.py checks a lead credential's permissions).
            return Answer(200, b'{"id":"00000000000a0001","name":"admin"}')
        if method == "GET" and url.path == "/api/v2/orgs":
            orgs = [{"id": ORG_ID, "name": ORG}] if q.get("org") == ORG else []
            return Answer(200 if orgs else 404, json.dumps({"orgs": _go(orgs)}).encode())
        if method == "GET" and url.path == "/api/v2/buckets":
            found = self.bucket_named(q.get("name", ""))
            items = [] if found is None else [{
                "id": found[0], "name": found[1]["name"], "orgID": ORG_ID,
                # 2.9 lists an infinite bucket with an expire rule of 0 s.
                "retentionRules": [{"type": "expire", "everySeconds": found[1]["retention"],
                                    "shardGroupDurationSeconds": 604800}]}]
            return Answer(200, json.dumps({"buckets": _go(items)}).encode())
        if method == "POST" and url.path == "/api/v2/buckets":
            if self.before_bucket_create:
                hook, self.before_bucket_create = self.before_bucket_create, None
                hook(self, body)
            if self.bucket_named(body["name"]):
                return Answer(422, b'{"code":"conflict","message":"bucket exists"}')
            rules = body.get("retentionRules") or []
            bid = self.new_id()
            self.buckets[bid] = {"name": body["name"],
                                 "retention": rules[0]["everySeconds"] if rules else 0}
            return Answer(201, json.dumps({"id": bid, "name": body["name"]}).encode())
        if method == "PATCH" and url.path.startswith("/api/v2/buckets/"):
            bid = url.path.rsplit("/", 1)[1]
            if bid not in self.buckets:
                return Answer(404, b"{}")
            # An empty or absent list is "no change" here (the reading the
            # lead must not rely on): only an explicit rule changes it, and
            # everySeconds 0 is infinite, as InfluxDB's API defines it.
            rules = body.get("retentionRules") or []
            if rules:
                self.buckets[bid]["retention"] = rules[0]["everySeconds"]
            self.patches.append(body)
            return Answer(200, b"{}")
        if method == "DELETE" and url.path.startswith("/api/v2/buckets/"):
            bid = url.path.rsplit("/", 1)[1]
            return Answer(204 if self.buckets.pop(bid, None) else 404, b"")
        if method == "POST" and url.path == "/api/v2/authorizations":
            perms = body["permissions"]
            assert perms == [{"action": "write", "resource": {
                "type": "buckets", "id": perms[0]["resource"]["id"], "orgID": ORG_ID}}]
            aid = self.new_id()
            token = "wt_" + secrets.token_urlsafe(30)
            self.auths[aid] = {"token": token, "bucket": perms[0]["resource"]["id"],
                               "description": body["description"]}
            # 2.9: the token is in this answer, and nowhere else afterwards.
            return Answer(201, json.dumps({"id": aid, "token": token}).encode())
        if method == "GET" and url.path == "/api/v2/authorizations":
            items = [{"id": aid, "description": a["description"], "token": ""}
                     for aid, a in self.auths.items()]
            return Answer(200, json.dumps({"authorizations": _go(items)}).encode())
        if method == "POST" and url.path == "/api/v2/write":
            # The directory's writes (line protocol, operator token).
            from fleet.influx import LineProtocol

            assert isinstance(body, LineProtocol)
            if q.get("orgID") != ORG_ID:
                return Answer(404, b'{"code":"not found","message":"organization not found"}')
            if self.bucket_named(q.get("bucket", "")) is None:
                return Answer(404, b'{"code":"not found","message":"bucket not found"}')
            self.lines.setdefault(q["bucket"], []).extend(body.text.splitlines())
            return Answer(204, b"")
        if method == "POST" and url.path == "/api/v2/query":
            from fleet.influx import FluxQuery

            assert isinstance(body, FluxQuery)
            assert body.request()["dialect"] == {"header": True, "annotations": [],
                                                 "delimiter": ","}
            self.queries.append(body.flux)
            if self.query_answer is not None:
                return self.query_answer(self, body.flux)
            # No rows: InfluxDB 2.9 answers 200 with a lone line end.
            return Answer(200, b"\r\n")
        if method == "DELETE" and url.path.startswith("/api/v2/authorizations/"):
            aid = url.path.rsplit("/", 1)[1]
            return Answer(204 if self.auths.pop(aid, None) else 404, b"")
        return Answer(404, b"{}")

    # -- writes ------------------------------------------------------------------

    def connect(self) -> "FakeConn":
        conn = FakeConn(self)
        self.connections.append(conn)
        return conn

    def answer_write(self, target: str, headers: dict, body: bytes):
        q = {k: v[0] for k, v in parse_qs(urlsplit(target).query).items()}
        self.writes.append({"target": target, "headers": dict(headers), "body": body,
                            "query": q})
        if self.write_answer is not None:
            return self.write_answer
        auth = headers.get("Authorization", "")
        holder = next((a for a in self.auths.values() if "Token " + a["token"] == auth), None)
        if holder is None:
            return 401, {"Content-Type": "application/json"}, b'{"code":"unauthorized"}'
        if q.get("bucket") not in self.buckets:
            return 404, {"Content-Type": "application/json"}, b'{"code":"not found"}'
        if holder["bucket"] != q.get("bucket") or q.get("org") != ORG_ID:
            return 403, {"Content-Type": "application/json"}, b'{"code":"forbidden"}'
        if headers.get("Content-Encoding") == "gzip":
            gzip.decompress(body)  # a broken gzip would be a 400 in InfluxDB
        return 204, {}, b""


class FakeResponse:
    def __init__(self, status: int, headers: dict, body: bytes):
        self.status = status
        self._headers = {k.lower(): v for k, v in headers.items()}
        self._body = body

    def getheader(self, name: str, default=None):
        return self._headers.get(name.lower(), default)

    def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]


class FakeConn:
    def __init__(self, influx: FakeInflux):
        self.influx = influx
        self.target = None
        self.headers: dict[str, str] = {}
        self.body = b""
        self.closed = False
        self.answered = False

    def putrequest(self, method, target, skip_accept_encoding=False):
        assert method == "POST" and skip_accept_encoding
        self.target = target

    def putheader(self, name, value):
        self.headers[name] = value

    def endheaders(self):
        if self.influx.down:
            raise ConnectionRefusedError()

    def send(self, data: bytes):
        self.body += data

    def getresponse(self):
        self.answered = True
        assert int(self.headers["Content-Length"]) == len(self.body)
        return FakeResponse(*self.influx.answer_write(self.target, self.headers, self.body))

    def close(self):
        self.closed = True
