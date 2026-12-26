"""The data plane end to end, in one process: the node's real forwarder
streams a replication write into the lead's real store route
(service.store_write, under the node's real certificate), which passes it
to the lead's fake InfluxDB. No socket: the forwarder's upstream turns the
request it would send into the WSGI call gunicorn would make."""

import gzip
import io
from email.message import Message
from urllib.parse import urlsplit

import pytest
from fakeinflux import ORG_ID, FakeInflux
from leadkit import (LEAD_URL, NODE, Clock, FakeTLSSocket, attach_store, cfg, der_of,
                     make_lead)
from test_lead_store import LINES, join_node

from fleet import admin, forwarder, protocol, seed
from fleet.forwarder import Forwarder, Route, store_targets
from fleet.transport import Tls


class _Resp:
    def __init__(self, status, headers, body):
        self.status, self._headers, self._body = status, headers, io.BytesIO(body)

    def read(self, amt=None):
        return self._body.read(amt)

    def getheader(self, name, default=None):
        for k, v in self._headers.items():
            if k.lower() == name.lower():
                return v
        return default


class _WsgiConn:
    """http.client's request half, delivered to the lead's WSGI app as
    gunicorn would: the TLS socket carries the node's certificate."""

    def __init__(self, service, cert_pem):
        self.service, self.cert_pem = service, cert_pem
        self.headers, self.body = {}, io.BytesIO()

    def putrequest(self, method, url, skip_host=False, skip_accept_encoding=False):
        self.method, self.url = method, url

    def putheader(self, header, *values):
        self.headers[header.lower()] = values[0]

    def endheaders(self):
        pass

    def send(self, data):
        self.body.write(data)

    def getresponse(self):
        parts = urlsplit(self.url)
        self.body.seek(0)
        environ = {"REQUEST_METHOD": self.method, "PATH_INFO": parts.path,
                   "QUERY_STRING": parts.query, "REMOTE_ADDR": "192.0.2.5",
                   "CONTENT_LENGTH": self.headers.get("content-length", ""),
                   "CONTENT_TYPE": self.headers.get("content-type", ""),
                   "HTTP_USER_AGENT": self.headers.get("user-agent", ""),
                   "wsgi.input": self.body,
                   "gunicorn.socket": FakeTLSSocket(der_of(self.cert_pem))}
        for name in ("authorization", "content-encoding"):
            if name in self.headers:
                environ["HTTP_" + name.upper().replace("-", "_")] = self.headers[name]
        seen = {}

        def start_response(status, headers):
            seen["status"], seen["headers"] = int(status.split()[0]), dict(headers)

        out = b"".join(self.service(environ, start_response))
        return _Resp(seen["status"], seen["headers"], out)

    def close(self):
        pass


class WsgiUpstream:
    def __init__(self, service, cert_pem):
        self.service, self.cert_pem = service, cert_pem
        self.tried = []

    def connect(self, base_url, tls):
        self.tried.append(base_url)
        return _WsgiConn(self.service, self.cert_pem), urlsplit(base_url).path.rstrip("/")


@pytest.fixture
def fleet(tmp_path):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    fake = FakeInflux()
    attach_store(service, fake, clock=clock)
    resp = join_node(service, paths)
    refused = []
    store = resp.store
    route = Route(targets=store_targets(store.url, [LEAD_URL]), tls=Tls(root=None),
                  org_id=store.org_id, bucket_id=store.bucket_id)
    fw = Forwarder(lambda: route, WsgiUpstream(service, service._test_cert[NODE]),
                   on_refused=refused.append, on_token_refused=lambda status: None)
    return paths, service, fake, store, fw, refused


def influxdb_replication_request(token: str, body: bytes, bucket: str, org: str,
                                 chunk: int | None = None) -> bytes:
    """Exactly what InfluxDB 2.9.1's replication sends its remote (captured
    on the staging Pi, 2026-11-28T23:56Z): no Content-Length, the body chunked
    (one chunk so far, but not to be relied on: ``chunk`` splits it), gzip,
    no ``precision``, these headers in this order."""
    pieces = [body] if chunk is None else [body[i:i + chunk]
                                           for i in range(0, len(body), chunk)]
    chunked = b"".join(b"%x\r\n" % len(p) + p + b"\r\n" for p in pieces) + b"0\r\n\r\n"
    head = (f"POST /api/v2/write?bucket={bucket}&org={org} HTTP/1.1\r\n"
            "Host: fleet-agent:8186\r\n"
            "User-Agent: influxdb-oss-replication/ (linux) Sha/ Date/\r\n"
            "Transfer-Encoding: chunked\r\n"
            "Accept: application/json\r\n"
            f"Authorization: Token {token}\r\n"
            "Content-Encoding: gzip\r\n"
            "Content-Type: text/plain\r\n"
            "Accept-Encoding: gzip\r\n\r\n")
    return head.encode() + chunked


class _Sock:
    def __init__(self, data: bytes):
        self.rfile, self.wfile = io.BytesIO(data), io.BytesIO()

    def makefile(self, mode, *a, **k):
        return self.rfile if "r" in mode else self.wfile

    def settimeout(self, t):
        pass

    def setsockopt(self, *a):
        pass

    def sendall(self, b):
        self.wfile.write(b)


def through_listener(fw, raw: bytes):
    """(status, headers, body, request bytes left unread) of one request
    through the real listener (forwarder.Handler), on byte buffers."""
    from http.client import HTTPResponse
    handler = type("H", (forwarder.Handler,), {"forwarder": fw})
    sock = _Sock(raw)
    h = handler.__new__(handler)
    h.request, h.client_address, h.server = sock, ("172.18.0.3", 1), None
    h.connection = sock
    h.rfile, h.wfile = sock.rfile, sock.wfile
    h.close_connection = True
    h.handle_one_request()
    out = sock.wfile.getvalue()
    if not out:
        return None, {}, b"", sock.rfile.read()

    class _R:
        def makefile(self, *a, **k):
            return io.BytesIO(out)

    resp = HTTPResponse(_R())
    resp.begin()
    return resp.status, dict(resp.getheaders()), resp.read(), sock.rfile.read()


def replicate(fw, token, body, store=None, chunk=None):
    """The replicated write, as InfluxDB sends it (chunked, no length)."""
    bucket = store.bucket_id if store is not None else "1111111111111111"
    org = store.org_id if store is not None else "2222222222222222"
    return through_listener(fw, influxdb_replication_request(token, body, bucket, org, chunk))


def test_a_replication_write_lands_in_the_nodes_bucket_byte_for_byte(fleet):
    _paths, _service, fake, store, fw, refused = fleet
    assert store.url == LEAD_URL + protocol.STORE_PATH
    body = gzip.compress(LINES * 2000)
    status, headers, out, left = replicate(fw, store.write_token.reveal(), body, store)
    assert status == 204 and not refused and left == b""
    sent = fake.writes[-1]
    # De-chunked, byte for byte, and sized for the lead (it refuses chunked).
    assert sent["body"] == body
    assert sent["headers"]["Content-Length"] == str(len(body))
    assert "Transfer-Encoding" not in sent["headers"]
    # The bucket and org are the store's ids, from the descriptor, as the
    # replication was set up; no precision (nanoseconds).
    assert sent["target"] == f"/api/v2/write?org={ORG_ID}&bucket={store.bucket_id}"
    assert sent["headers"]["Authorization"] == "Token " + store.write_token.reveal()
    assert sent["headers"]["Content-Encoding"] == "gzip"
    # Accept-Encoding: gzip is not passed on: the answer comes back plain,
    # and says nothing about an encoding.
    assert "Content-Encoding" not in headers
    assert fw.stats.as_dict()["forwarded"] == 1


def test_a_body_in_many_chunks_arrives_whole(fleet):
    _paths, _service, fake, store, fw, _refused = fleet
    body = gzip.compress(LINES * 3000)
    status, *_ = replicate(fw, store.write_token.reveal(), body, store, chunk=1000)
    assert status == 204 and fake.writes[-1]["body"] == body


def test_a_token_the_leads_influxdb_refuses_is_held_and_a_new_one_asked_for(fleet):
    *_, store, fw, refused = fleet
    status, headers, _out, _ = replicate(fw, "W" * 40, gzip.compress(LINES), store)
    # InfluxDB's 401, not the lead's refusal: held with a 429 (the one answer
    # whose Retry-After InfluxDB honors), never retried every few seconds.
    assert status == 429 and headers["Retry-After"] == "60" and not refused
    assert fw.stats.as_dict()["upstream_refused"] == 401


def test_a_revoked_node_is_refused_and_keeps_its_queue(fleet):
    paths, _service, fake, store, fw, refused = fleet
    admin.revoke(paths, NODE, cfg())
    writes = len(fake.writes)
    status, *_ = replicate(fw, store.write_token.reveal(), gzip.compress(LINES), store)
    assert status == 429 and refused == ["revoked"]
    assert len(fake.writes) == writes


def test_the_seed_goes_through_the_same_route(fleet, tmp_path):
    _paths, _service, fake, store, fw, _refused = fleet
    lines = list(seed.to_line_protocol(seed.lines_of(iter([(
        "#datatype,string,long,dateTime:RFC3339,double,string,string,string\r\n"
        "#group,false,false,false,false,true,true,true\r\n"
        ",result,table,_time,_value,_field,_measurement,target\r\n"
        ",_result,0,2026-11-01T00:05:00Z,0.0123,median,latency,Google\r\n").encode()]))))
    body = gzip.compress("".join(lines).encode())
    h = Message()
    h["Content-Length"] = str(len(body))
    h["Content-Encoding"] = "gzip"
    h["Authorization"] = "Token " + store.write_token.reveal()
    reply = fw.handle("POST", "/api/v2/write?precision=ns", h, io.BytesIO(body).read)
    assert reply.status == 204
    assert fake.writes[-1]["target"].endswith("&precision=ns")
    assert gzip.decompress(fake.writes[-1]["body"]).startswith(b"latency,target=Google ")
