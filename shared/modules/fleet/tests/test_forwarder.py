"""The forwarder: InfluxDB's replication writes in, the lead's store out.
Fidelity (gzip bytes, the token header, statuses back), only the write
call, failover in lead order, the 429 that keeps data queued, bounded
memory. No socket: the upstream is fake, the handler reads and writes
byte buffers."""

import gzip
import io
import os
import threading
import time
from email.message import Message

import pytest
from fakenodeinflux import FakeStore

from fleet import forwarder
from fleet.forwarder import Forwarder, Nowhere, Route, store_targets
from fleet.transport import Tls

TLS = Tls(root=None)
STORE = "https://lead.example:8443/fleet/store"
ROUTE = Route(targets=(STORE, "https://lead2.example/fleet/store"), tls=TLS,
              org_id="f1fa537058857594", bucket_id="9270c06460e70461")
TOKEN = "SENTINEL-WRITE-TOKEN-7f3e"
LP = b"latency,target=Google median=0.0123,loss=0,pings=10i 1764000000000000000\n"


def headers(**h) -> Message:
    m = Message()
    for k, v in h.items():
        m[k.replace("_", "-")] = v
    return m


def write(fw, body: bytes, gz=True, query="bucket=x&org=y&precision=ns", **extra):
    h = headers(Content_Length=str(len(body)), Authorization="Token " + TOKEN,
                Content_Type="text/plain; charset=utf-8", **extra)
    if gz:
        h["Content-Encoding"] = "gzip"
    return fw.handle("POST", "/api/v2/write?" + query, h, io.BytesIO(body).read)


def test_a_write_reaches_the_store_byte_for_byte_with_its_token():
    store = FakeStore()
    fw = Forwarder(lambda: ROUTE, store)
    body = gzip.compress(LP * 100)
    reply = write(fw, body)
    assert reply.status == 204 and not reply.abort
    (sent,) = store.sent
    assert sent.body == body  # gzip untouched, never re-encoded
    assert sent.header("Content-Encoding") == "gzip"
    assert sent.header("Authorization") == "Token " + TOKEN
    assert sent.header("Content-Length") == str(len(body))
    method, url = sent.request_line
    # Always this node's store bucket and org, whatever the request named.
    assert method == "POST"
    assert url == ("/fleet/store/api/v2/write?org=f1fa537058857594&bucket=9270c06460e70461"
                   "&precision=ns")
    assert store.conns[0].closed


@pytest.mark.parametrize("status,hdrs,body", [
    (204, {}, b""),
    (429, {"Retry-After": "17"}, b""),
    (503, {}, b"busy"),
    (500, {}, b"oops"),
])
def test_the_stores_answer_comes_back_as_it_is(status, hdrs, body):
    fw = Forwarder(lambda: ROUTE, FakeStore(status=status, headers=hdrs, body=body))
    reply = write(fw, gzip.compress(LP))
    assert reply.status == status and reply.body == body
    assert dict(reply.headers) == hdrs


@pytest.mark.parametrize("method,target,expect", [
    ("GET", "/api/v2/write", 405),
    ("POST", "/api/v2/query", 404),
    ("POST", "/api/v2/buckets", 404),
    ("GET", "/health", 404),
    ("POST", "/api/v2/write/../query", 404),
])
def test_only_the_write_call_is_accepted(method, target, expect):
    store = FakeStore()
    fw = Forwarder(lambda: ROUTE, store)
    reply = fw.handle(method, target, headers(Content_Length="2"), io.BytesIO(b"{}").read)
    assert reply.status == expect and store.tried == []


def test_a_write_must_be_sized_and_plain_or_gzip():
    store = FakeStore()
    fw = Forwarder(lambda: ROUTE, store)
    assert fw.handle("POST", "/api/v2/write", headers(), io.BytesIO(b"").read).status == 411
    big = headers(Content_Length=str(forwarder.MAX_BODY_BYTES + 1))
    assert fw.handle("POST", "/api/v2/write", big, io.BytesIO(b"").read).status == 413
    assert write(fw, LP, gz=False, Content_Encoding="br").status == 415
    assert store.tried == []


def test_nowhere_to_send_keeps_the_data_queued_with_a_429():
    store = FakeStore()
    fw = Forwarder(lambda: Nowhere("this node was revoked from its fleet"), store)
    reply = write(fw, gzip.compress(LP))
    assert reply.status == 429
    assert ("Retry-After", str(forwarder.RETRY_AFTER_NOWHERE)) in reply.headers
    assert b"revoked" in reply.body and b"stays queued" in reply.body
    assert store.tried == [] and fw.stats.as_dict()["refused"] == 1


def test_a_store_that_cannot_be_reached_is_skipped_in_lead_order():
    store = FakeStore(down={STORE})
    fw = Forwarder(lambda: ROUTE, store)
    assert write(fw, gzip.compress(LP)).status == 204
    assert store.tried == [STORE, "https://lead2.example/fleet/store"]
    assert fw.stats.as_dict()["last_store"] == "https://lead2.example/fleet/store"


def test_each_address_of_the_lead_records_when_it_last_answered():
    # `fleet status` tells an address that stopped answering from one that
    # never answered from this node: the first keeps its last time.
    t = [1000.0]
    other = "https://lead2.example/fleet/store"
    store = FakeStore()
    fw = Forwarder(lambda: ROUTE, store, clock=lambda: t[0])
    write(fw, gzip.compress(LP))
    assert fw.stats.as_dict()["store_answered_at"] == {STORE: 1000.0}
    t[0] = 1300.0
    store.down = {STORE}
    write(fw, gzip.compress(LP))
    d = fw.stats.as_dict()
    assert d["store_answered_at"] == {STORE: 1000.0, other: 1300.0}
    assert d["last_store"] == other
    # A copy: what status reads cannot change the forwarder's own record.
    d["store_answered_at"].clear()
    assert fw.stats.as_dict()["store_answered_at"]


def test_no_store_at_all_is_a_network_failure_to_influxdb():
    store = FakeStore(down=set(ROUTE.targets))
    fw = Forwarder(lambda: ROUTE, store)
    reply = write(fw, gzip.compress(LP))
    # No answer: InfluxDB records latestResponseCode 0 and retries.
    assert reply.abort and fw.stats.as_dict()["unreachable"] == 1


def test_a_body_cut_on_either_side_is_never_answered():
    body = os.urandom(3 * forwarder.CHUNK_BYTES)
    assert len(body) > 2 * forwarder.CHUNK_BYTES
    store = FakeStore(cut_after=1)
    fw = Forwarder(lambda: ROUTE, store)
    assert write(fw, body).abort
    # InfluxDB itself went away mid-body: nothing is answered either.
    fw = Forwarder(lambda: ROUTE, FakeStore())
    h = headers(Content_Length=str(len(body) + 10), Content_Encoding="gzip")
    assert fw.handle("POST", "/api/v2/write", h, io.BytesIO(body).read).abort


def test_memory_stays_bounded_whatever_the_write_size():
    size = 20 << 20
    reads = []

    def reader(n):
        reads.append(n)
        return b"x" * n

    store = FakeStore()
    fw = Forwarder(lambda: ROUTE, store)
    reply = fw.handle("POST", "/api/v2/write",
                      headers(Content_Length=str(size), Content_Encoding="gzip"), reader)
    assert reply.status == 204
    assert max(reads) <= forwarder.CHUNK_BYTES
    assert max(len(p) for p in store.sent[0].pieces) <= forwarder.CHUNK_BYTES
    assert sum(len(p) for p in store.sent[0].pieces) == size


def test_more_writes_in_flight_than_allowed_are_told_to_come_back():
    gate = threading.Event()
    entered = threading.Semaphore(0)

    class Slow(FakeStore):
        def answer(self, sent):
            entered.release()
            gate.wait(5)
            return 204, {}, b""

    fw = Forwarder(lambda: ROUTE, Slow())
    threads = [threading.Thread(target=write, args=(fw, LP), kwargs={"gz": False})
               for _ in range(forwarder.MAX_CONCURRENT)]
    for t in threads:
        t.start()
    for _ in threads:
        assert entered.acquire(timeout=5)
    reply = write(fw, LP, gz=False)
    gate.set()
    for t in threads:
        t.join(5)
    assert reply.status == 429
    assert ("Retry-After", str(forwarder.RETRY_AFTER_BUSY)) in reply.headers


def test_store_targets_follow_the_lead_order_only_for_a_store_on_a_lead():
    leads = ["https://lead2.example", "https://lead.example:8443", "https://lead3.example/"]
    assert store_targets("https://lead.example:8443/fleet/store/", leads) == (
        "https://lead.example:8443/fleet/store", "https://lead2.example/fleet/store",
        "https://lead3.example/fleet/store")
    assert store_targets("https://store.elsewhere/x", leads) == ("https://store.elsewhere/x",)


# -- the HTTP handler, on byte buffers --------------------------------------------


class _Sock:
    def __init__(self, data: bytes):
        self.rfile = io.BytesIO(data)
        self.wfile = io.BytesIO()

    def makefile(self, mode, *a, **k):
        return self.rfile if "r" in mode else self.wfile

    def settimeout(self, t):
        pass

    def setsockopt(self, *a):
        pass

    def sendall(self, b):
        self.wfile.write(b)


def _serve_bytes(fw, raw: bytes) -> bytes:
    handler = type("H", (forwarder.Handler,), {"forwarder": fw})
    sock = _Sock(raw)
    h = handler.__new__(handler)
    h.request, h.client_address, h.server = sock, ("10.0.0.2", 1), None
    h.connection = sock
    h.rfile, h.wfile = sock.rfile, sock.wfile
    h.close_connection = True
    h.handle_one_request()
    return sock.wfile.getvalue()


def test_the_listener_speaks_http_and_closes_on_an_unread_body():
    body = gzip.compress(LP)
    raw = (b"POST /api/v2/write?org=a&bucket=b HTTP/1.1\r\nHost: fleet-agent:8186\r\n"
           b"Authorization: Token " + TOKEN.encode() + b"\r\nContent-Encoding: gzip\r\n"
           b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
    store = FakeStore()
    out = _serve_bytes(Forwarder(lambda: ROUTE, store), raw)
    assert out.startswith(b"HTTP/1.1 204")
    assert store.sent[0].body == body
    out = _serve_bytes(Forwarder(lambda: Nowhere("not in a fleet"), store), raw)
    assert out.startswith(b"HTTP/1.1 429") and b"Retry-After: 60" in out
    assert b"Connection: close" in out


def test_a_cut_store_closes_the_connection_without_an_answer():
    body = gzip.compress(LP)
    raw = (b"POST /api/v2/write HTTP/1.1\r\nHost: x\r\nContent-Length: "
           + str(len(body)).encode() + b"\r\n\r\n" + body)
    out = _serve_bytes(Forwarder(lambda: ROUTE, FakeStore(down=set(ROUTE.targets))), raw)
    assert out == b""


# -- what happens to a write, answer by answer (docs/fleet.md, the table) --------


@pytest.mark.parametrize("status,hdrs,expect_status,retry_after,stop", [
    # The lead's own refusals (X-Fleet-Refused).
    (403, {"X-Fleet-Refused": "revoked"}, 429, "60", "revoked"),
    (401, {"X-Fleet-Refused": "unauthenticated"}, 429, "60", "unauthenticated"),
    # Also what the lead says for a body cut short in transit: retried soon.
    (400, {"X-Fleet-Refused": "bad_request"}, 429, "15", None),
    (413, {"X-Fleet-Refused": "too_large"}, 429, "60", None),
    (503, {"X-Fleet-Refused": "unavailable", "Retry-After": "10"}, 429, "10", None),
    (500, {"X-Fleet-Refused": "internal"}, 500, None, None),
    # A code this agent does not know counts as 'internal': passed on.
    (503, {"X-Fleet-Refused": "something-new"}, 503, None, None),
    # InfluxDB's answers through the lead: passed on, InfluxDB retries.
    (204, {}, 204, None, None),
    (429, {"Retry-After": "7"}, 429, "7", None),
    (500, {}, 500, None, None),
    (503, {"Retry-After": "3"}, 429, "3", None),
])
def test_each_answer_is_handled_as_the_table_says(status, hdrs, expect_status, retry_after,
                                                    stop):
    stops = []
    fw = Forwarder(lambda: ROUTE, FakeStore(status=status, headers=hdrs),
                   on_refused=stops.append)
    reply = write(fw, gzip.compress(LP))
    assert reply.status == expect_status
    assert dict(reply.headers).get("Retry-After") == retry_after
    assert stops == ([stop] if stop else [])
    if "X-Fleet-Refused" in hdrs:
        assert fw.stats.as_dict()["last_refused"] in (hdrs["X-Fleet-Refused"], "internal")


def test_a_refusal_is_past_once_the_lead_takes_a_write_again():
    # `fleet status` shows a refusal older than the last accepted write as
    # recovered, with its time, never as the current state.
    t = [1000.0]
    store = FakeStore(status=503, headers={"X-Fleet-Refused": "unavailable",
                                           "Retry-After": "5"})
    fw = Forwarder(lambda: ROUTE, store, clock=lambda: t[0])
    write(fw, gzip.compress(LP))
    d = fw.stats.as_dict()
    assert d["last_refused"] == "unavailable" and d["last_refused_at"] == 1000.0
    assert d["last_accepted_at"] is None
    t[0] = 1060.0
    store.status, store.headers = 204, {}
    write(fw, gzip.compress(LP))
    d = fw.stats.as_dict()
    assert d["last_accepted_at"] == 1060.0 > d["last_refused_at"]


def test_a_transfer_cut_is_retried_never_a_refusal():
    # Cut on the way to the lead: InfluxDB sees a network failure (code 0)
    # and sends the whole write again; nothing is counted as refused.
    fw = Forwarder(lambda: ROUTE, FakeStore(cut_after=0))
    reply = write(fw, os.urandom(2 * forwarder.CHUNK_BYTES))
    assert reply.abort and fw.stats.as_dict()["last_refused"] is None


def test_the_store_always_gets_a_content_length_never_chunked():
    store = FakeStore()
    write(Forwarder(lambda: ROUTE, store), os.urandom(3 * forwarder.CHUNK_BYTES))
    names = [k.lower() for k, _ in store.sent[0].headers]
    assert "content-length" in names and "transfer-encoding" not in names


@pytest.mark.parametrize("status", [401, 403, 404])
def test_influxdbs_token_or_bucket_refusal_is_held_and_a_new_token_asked_for(status):
    tokens, stops = [], []
    fw = Forwarder(lambda: ROUTE, FakeStore(status=status, body=b'{"code":"unauthorized"}'),
                   on_refused=stops.append, on_token_refused=tokens.append)
    reply = write(fw, gzip.compress(LP))
    # Passed on, InfluxDB would retry it several times a second, forever.
    assert reply.status == 429 and ("Retry-After", "60") in reply.headers
    assert reply.upstream_status == status and tokens == [status] and stops == []
    assert b"new token" in reply.body
    st = fw.stats.as_dict()
    assert st["upstream_refused"] == status and st["upstream_refused_at"] is not None


@pytest.mark.parametrize("status", [400, 422])
def test_points_the_leads_influxdb_rejects_are_skipped_counted_never_looped(status):
    fw = Forwarder(lambda: ROUTE, FakeStore(status=status, body=b'{"code":"invalid"}'),
                   on_token_refused=lambda s: pytest.fail("not a token problem"))
    reply = write(fw, gzip.compress(LP))
    # 400 is what the replication (dropNonRetryableData on) drops.
    assert reply.status == 400 and reply.upstream_status == status
    assert reply.body == b'{"code":"invalid"}'
    assert fw.stats.as_dict()["rejected"] == 1


def test_a_lead_that_drops_packets_costs_the_connect_budget_not_the_read_timeout():
    t = [0.0]

    class Blackhole(FakeStore):
        def connect(self, base_url, tls):
            self.tried.append(base_url)
            t[0] += forwarder.CONNECT_TIMEOUT
            from fleet.transport import TransportError
            raise TransportError("timeout")

    many = Route(targets=tuple(f"https://l{i}.example/fleet/store" for i in range(6)),
                 tls=TLS, org_id="a" * 16, bucket_id="b" * 16)
    store = Blackhole()
    fw = Forwarder(lambda: many, store, monotonic=lambda: t[0])
    assert write(fw, gzip.compress(LP)).abort
    assert len(store.tried) == 3 and t[0] <= forwarder.CONNECT_BUDGET + forwarder.CONNECT_TIMEOUT


def test_the_upstream_uses_a_short_connect_timeout_then_the_read_timeout():
    up = forwarder.HttpsUpstream()
    assert up.connect_timeout == forwarder.CONNECT_TIMEOUT < up.timeout


def test_influxdb_going_away_mid_body_is_not_counted_against_the_store():
    def broken(n):
        raise ConnectionResetError()

    fw = Forwarder(lambda: ROUTE, FakeStore())
    h = headers(Content_Length="10")
    assert fw.handle("POST", "/api/v2/write", h, broken).abort
    st = fw.stats.as_dict()
    assert st["cut_by_influxdb"] == 1 and st["unreachable"] == 0


def test_the_listener_closes_connections_past_its_cap_before_any_thread(monkeypatch):
    import socketserver
    started, closed = [], []
    monkeypatch.setattr(socketserver.ThreadingMixIn, "process_request",
                        lambda self, request, address: started.append(request))
    monkeypatch.setattr(forwarder, "MAX_CONNECTIONS", 1)
    server = forwarder._Server.__new__(forwarder._Server)
    server._conns = threading.BoundedSemaphore(forwarder.MAX_CONNECTIONS)
    server.shutdown_request = closed.append
    server.process_request("first", None)
    server.process_request("second", None)
    assert started == ["first"] and closed == ["second"]


# -- chunked bodies: what InfluxDB's replication really sends --------------------


def chunked(*pieces: bytes, trailer: bytes = b"", ext: bool = False) -> bytes:
    out = b""
    for p in pieces:
        out += (b"%x;name=v\r\n" if ext else b"%x\r\n") % len(p) + p + b"\r\n"
    return out + b"0\r\n" + trailer + b"\r\n"


def chunked_headers(**extra):
    return headers(Transfer_Encoding="chunked", Authorization="Token " + TOKEN,
                   Content_Encoding="gzip", Content_Type="text/plain", **extra)


def test_a_chunked_body_is_read_whole_and_sent_with_its_length():
    body = os.urandom(3 * forwarder.CHUNK_BYTES)
    store = FakeStore()
    fw = Forwarder(lambda: ROUTE, store)
    raw = io.BytesIO(chunked(body[:7], body[7:300], body[300:], ext=True,
                             trailer=b"X-Trailer: 1\r\n") + b"NEXT")
    reply = fw.handle("POST", "/api/v2/write?bucket=x&org=y", chunked_headers(), raw)
    assert reply.status == 204 and reply.consumed
    assert store.sent[0].body == body
    assert store.sent[0].header("Content-Length") == str(len(body))
    assert raw.read() == b"NEXT"  # read exactly to its end, nothing more
    assert fw._spooled == 0


@pytest.mark.parametrize("raw", [
    b"zz\r\nabc\r\n0\r\n\r\n",          # not a size
    b"5\r\nabc",                         # cut inside a chunk
    b"3\r\nabcXX0\r\n\r\n",              # no CRLF after the chunk
    b"3\r\nabc\r\n",                     # no last chunk
    b"",                                 # nothing at all
])
def test_a_broken_or_cut_chunked_body_is_never_answered(raw):
    fw = Forwarder(lambda: ROUTE, FakeStore())
    reply = fw.handle("POST", "/api/v2/write", chunked_headers(), io.BytesIO(raw))
    assert reply.abort and fw.stats.as_dict()["cut_by_influxdb"] == 1
    assert fw._spooled == 0


def test_a_chunked_body_over_the_limit_is_refused_and_counted(monkeypatch):
    monkeypatch.setattr(forwarder, "MAX_CHUNKED_BYTES", 1000)
    fw = Forwarder(lambda: ROUTE, FakeStore())
    reply = fw.handle("POST", "/api/v2/write", chunked_headers(),
                      io.BytesIO(chunked(b"x" * 600, b"y" * 600)))
    assert reply.status == 413
    st = fw.stats.as_dict()
    assert st["local_refused"] == 1 and st["last_local_status"] == 413
    assert fw._spooled == 0


def test_the_spool_budget_holds_a_write_that_does_not_fit_now(monkeypatch):
    monkeypatch.setattr(forwarder, "SPOOL_BUDGET_BYTES", 1000)
    fw = Forwarder(lambda: ROUTE, FakeStore())
    assert fw._take(800)  # another write being spooled
    reply = fw.handle("POST", "/api/v2/write", chunked_headers(),
                      io.BytesIO(chunked(b"x" * 300)))
    assert reply.status == forwarder.HOLD == 429
    assert ("Retry-After", str(forwarder.RETRY_AFTER_BUSY)) in reply.headers
    assert fw.stats.as_dict()["busy"] == 1 and fw._spooled == 800


@pytest.mark.parametrize("method,target,hdrs,status", [
    ("POST", "/api/v2/query", {}, 404),
    ("GET", "/api/v2/write", {}, 405),
    ("POST", "/api/v2/write", {}, 411),
    ("POST", "/api/v2/write", {"Transfer-Encoding": "gzip"}, 501),
    ("POST", "/api/v2/write", {"Content-Length": "1", "Content-Encoding": "br"}, 415),
])
def test_every_local_refusal_is_counted_for_fleet_status(method, target, hdrs, status):
    fw = Forwarder(lambda: ROUTE, FakeStore())
    h = Message()
    for k, v in hdrs.items():
        h[k] = v
    assert fw.handle(method, target, h, io.BytesIO(b"x")).status == status
    st = fw.stats.as_dict()
    assert st["local_refused"] == 1 and st["last_local_status"] == status
    assert st["last_local_at"] is not None


def test_holds_are_429_the_one_answer_whose_retry_after_influxdb_honors():
    fw = Forwarder(lambda: Nowhere("not in a fleet"), FakeStore())
    reply = fw.handle("POST", "/api/v2/write", chunked_headers(),
                      io.BytesIO(chunked(b"x")))
    assert reply.status == 429 and ("Retry-After", "60") in reply.headers


def test_every_answer_closes_its_connection_and_a_204_has_no_length():
    """InfluxDB's replication opens a new connection for every write and
    leaves it open after the answer: kept alive, each one held a thread
    here for CLIENT_TIMEOUT (the stalled probe, 2026-11-30 21:15 UTC on)."""
    body = gzip.compress(LP)
    raw = (b"POST /api/v2/write?bucket=b&org=o HTTP/1.1\r\nHost: fleet-agent:8186\r\n"
           b"Transfer-Encoding: chunked\r\nContent-Encoding: gzip\r\n"
           b"Authorization: Token " + TOKEN.encode() + b"\r\n\r\n" + chunked(body))
    store = FakeStore()
    out = _serve_bytes(Forwarder(lambda: ROUTE, store), raw)
    assert out.startswith(b"HTTP/1.1 204") and b"Connection: close" in out
    assert b"Content-Length" not in out and out.endswith(b"\r\n\r\n")
    assert store.sent[0].body == body


def test_a_refusal_reads_the_body_first_so_the_answer_is_not_reset():
    """A socket closed with unread bytes is reset (RST), and the client may
    never see the answer: InfluxDB logged EOF / broken pipe instead of 429."""
    body = gzip.compress(LP)
    raw = (b"POST /api/v2/write?bucket=b&org=o HTTP/1.1\r\nHost: fleet-agent:8186\r\n"
           b"Transfer-Encoding: chunked\r\nContent-Encoding: gzip\r\n\r\n"
           + chunked(body[:10], body[10:]) + b"NEXT")
    fw = Forwarder(lambda: Nowhere("the replication is not set up yet"), FakeStore())
    handler = type("H", (forwarder.Handler,), {"forwarder": fw})
    sock = _Sock(raw)
    h = handler.__new__(handler)
    h.request, h.client_address, h.server = sock, ("10.0.0.2", 1), None
    h.connection, h.rfile, h.wfile, h.close_connection = sock, sock.rfile, sock.wfile, True
    h.handle_one_request()
    out = sock.wfile.getvalue()
    assert out.startswith(b"HTTP/1.1 429") and b"Retry-After: 60" in out
    assert b"Connection: close" in out
    assert sock.rfile.read() == b"NEXT"  # the body read to its end, nothing more
    assert fw.stats.drained == 1
    # A sized body the same way.
    raw2 = (b"POST /api/v2/write HTTP/1.1\r\nHost: x\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\n\r\n" + body + b"NEXT")
    sock = _Sock(raw2)
    h = handler.__new__(handler)
    h.request, h.client_address, h.server = sock, ("10.0.0.2", 1), None
    h.connection, h.rfile, h.wfile, h.close_connection = sock, sock.rfile, sock.wfile, True
    h.handle_one_request()
    assert sock.rfile.read() == b"NEXT" and fw.stats.drained == 2


def test_a_connection_closed_unanswered_is_counted_and_never_reads_as_204(monkeypatch):
    import socketserver
    monkeypatch.setattr(socketserver.ThreadingMixIn, "process_request",
                        lambda self, request, address: None)
    monkeypatch.setattr(forwarder, "MAX_CONNECTIONS", 1)
    fw = Forwarder(lambda: ROUTE, FakeStore())
    fw.stats.last_answer = 204
    server = forwarder._Server.__new__(forwarder._Server)
    server._conns = threading.BoundedSemaphore(1)
    server.RequestHandlerClass = type("H", (forwarder.Handler,), {"forwarder": fw})
    closed = []
    server.shutdown_request = closed.append
    server.process_request("first", None)
    server.process_request("second", None)
    assert closed == ["second"]
    s = fw.stats.as_dict()
    assert s["saturated"] == 1 and s["last_saturated_at"] and s["last_answer"] == 0


class InfluxLikeQueue:
    """What InfluxDB 2.9's replication does, as measured against the real
    one (2026-12-01 UTC, a 2.9.1 container replicating to this listener): a
    new connection for every queued write, left open after its answer;
    a drain sends the writes in order and commits only when all of them
    were answered 204; any failure rewinds to the last commit."""

    def __init__(self, port: int, writes: list[bytes], settle=lambda: None):
        self.port, self.writes, self.committed = port, writes, 0
        self.kept: list = []
        self.settle = settle

    def _post(self, body: bytes) -> int:
        import socket
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.kept.append(s)  # never closed: the client keeps it idle
        s.sendall(b"POST /api/v2/write?bucket=b&org=o HTTP/1.1\r\nHost: fleet-agent\r\n"
                  b"Transfer-Encoding: chunked\r\nContent-Encoding: gzip\r\n\r\n"
                  + chunked(body))
        data = b""
        while b"\r\n\r\n" not in data:
            piece = s.recv(4096)
            if not piece:
                raise ConnectionError("EOF")
            data += piece
        return int(data.split(b" ", 2)[1])

    def drain(self) -> bool:
        for body in self.writes[self.committed:]:
            try:
                if self._post(body) != 204:
                    return False
            except OSError:
                return False  # rewound: the next drain starts at the commit again
            self.settle()
        self.committed = len(self.writes)
        return True

    def close(self):
        for s in self.kept:
            s.close()


def test_a_queue_longer_than_the_connection_cap_drains(monkeypatch):
    """The stalled probe (2026-11-30 21:15 UTC on): with more writes queued than the
    listener's connection cap, every drain got the cap's worth through,
    the next was closed unanswered, and the queue rewound, forever.
    Loopback only, in this process."""
    monkeypatch.setattr(forwarder, "MAX_CONNECTIONS", 4)
    store = FakeStore()
    fw = Forwarder(lambda: ROUTE, store)
    handler = type("H", (forwarder.Handler,), {"forwarder": fw})
    server = forwarder._Server(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    def settle():
        # Deterministic on a loaded runner: the next write starts once the
        # server has let go of this connection's slot (fixed: at once; the
        # released forwarder kept it CLIENT_TIMEOUT, and this waits 2 s).
        deadline = time.monotonic() + 2
        while server._conns._value < forwarder.MAX_CONNECTIONS and \
                time.monotonic() < deadline:
            time.sleep(0.005)

    queue = InfluxLikeQueue(server.server_address[1],
                            [gzip.compress(LP + b"%d" % i) for i in range(12)], settle)
    try:
        assert queue.drain(), fw.stats.as_dict()
        assert len(store.sent) == 12  # each once: nothing re-sent
        assert fw.stats.saturated == 0
    finally:
        queue.close()
        server.shutdown()
        server.server_close()


# -- the review of #478: framing, deadlines, empty bodies ------------------------


def test_a_transfer_encoding_other_than_chunked_closes_the_connection():
    for te in (b"gzip, chunked", b"identity"):
        raw = (b"POST /api/v2/write HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: " + te +
               b"\r\n\r\n5\r\nhello\r\n0\r\n\r\n")
        out = _serve_bytes(Forwarder(lambda: ROUTE, FakeStore()), raw)
        assert out.startswith(b"HTTP/1.1 501") and b"Connection: close" in out


def test_two_transfer_encoding_headers_are_refused_and_closed():
    raw = (b"POST /api/v2/write HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"
           b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
    out = _serve_bytes(Forwarder(lambda: ROUTE, FakeStore()), raw)
    assert out.startswith(b"HTTP/1.1 501") and b"Connection: close" in out


def test_chunked_wins_over_a_content_length_and_an_unread_body_closes():
    body = os.urandom(100)
    store = FakeStore()
    raw = (b"POST /api/v2/write HTTP/1.1\r\nHost: x\r\nContent-Length: 3\r\n"
           b"Transfer-Encoding: chunked\r\n\r\n" + chunked(body))
    out = _serve_bytes(Forwarder(lambda: ROUTE, store), raw)
    assert out.startswith(b"HTTP/1.1 204") and store.sent[0].body == body
    # Held before the body is read (nowhere to send): the connection closes.
    out = _serve_bytes(Forwarder(lambda: Nowhere("not in a fleet"), FakeStore()), raw)
    assert out.startswith(b"HTTP/1.1 429") and b"Connection: close" in out


def test_an_empty_body_is_answered_here_without_asking_the_lead():
    store = FakeStore()
    fw = Forwarder(lambda: ROUTE, store)
    assert fw.handle("POST", "/api/v2/write", chunked_headers(),
                     io.BytesIO(b"0\r\n\r\n")).status == 204
    assert fw.handle("POST", "/api/v2/write", headers(Content_Length="0"),
                     io.BytesIO(b"")).status == 204
    assert store.tried == []


def test_a_chunked_body_must_arrive_within_the_deadline():
    t = [0.0]
    body = b"x" * (3 * forwarder.CHUNK_BYTES)
    data = io.BytesIO(chunked(body))

    class Slow:
        def readline(self, n):
            return data.readline(n)

        def read(self, n):
            t[0] += forwarder.CHUNKED_DEADLINE / 2  # a trickle
            return data.read(n)

    fw = Forwarder(lambda: ROUTE, FakeStore(), monotonic=lambda: t[0])
    reply = fw.handle("POST", "/api/v2/write", chunked_headers(), Slow())
    assert reply.abort and fw.stats.as_dict()["cut_by_influxdb"] == 1 and fw._spooled == 0


def test_endless_trailers_are_cut():
    raw = b"1\r\nx\r\n0\r\n" + b"X-T: 1\r\n" * (forwarder.MAX_TRAILER_LINES + 5) + b"\r\n"
    fw = Forwarder(lambda: ROUTE, FakeStore())
    assert fw.handle("POST", "/api/v2/write", chunked_headers(), io.BytesIO(raw)).abort


def test_the_budget_is_charged_as_bytes_arrive_not_as_declared():
    fw = Forwarder(lambda: ROUTE, FakeStore())
    # Declares 15 MiB, sends 3 bytes and stops: only what arrived was held.
    raw = b"%x\r\nabc" % (15 << 20)
    seen = []
    real_take = fw._take

    def take(n):
        seen.append(n)
        return real_take(n)

    fw._take = take
    assert fw.handle("POST", "/api/v2/write", chunked_headers(), io.BytesIO(raw)).abort
    assert sum(seen) == 3 and fw._spooled == 0


def test_what_influxdb_was_told_and_what_the_lead_said_are_kept_apart():
    fw = Forwarder(lambda: ROUTE, FakeStore(status=503, headers={
        "X-Fleet-Refused": "unavailable", "Retry-After": "10"}))
    write(fw, gzip.compress(LP))
    st = fw.stats.as_dict()
    assert st["last_lead_status"] == 503 and st["last_answer"] == 429
    fw = Forwarder(lambda: ROUTE, FakeStore(down=set(ROUTE.targets)))
    write(fw, gzip.compress(LP))
    st = fw.stats.as_dict()
    assert st["last_answer"] == 0 and st["last_unreachable_at"] is not None


# -- the review of #497: every refusal over a fully read body, an enforced deadline --


def _handler_run(fw, raw: bytes):
    handler = type("H", (forwarder.Handler,), {"forwarder": fw})
    sock = _Sock(raw)
    h = handler.__new__(handler)
    h.request, h.client_address, h.server = sock, ("10.0.0.2", 1), None
    h.connection, h.rfile, h.wfile, h.close_connection = sock, sock.rfile, sock.wfile, True
    h.handle_one_request()
    return sock.wfile.getvalue(), sock.rfile.read()


def _chunked_request(*pieces: bytes) -> bytes:
    return (b"POST /api/v2/write?bucket=b&org=o HTTP/1.1\r\nHost: fleet-agent:8186\r\n"
            b"Transfer-Encoding: chunked\r\nContent-Encoding: gzip\r\n\r\n"
            + chunked(*pieces) + b"NEXT")


def test_busy_mid_body_still_reads_the_body_to_its_end(monkeypatch):
    monkeypatch.setattr(forwarder, "SPOOL_BUDGET_BYTES", 100)
    fw = Forwarder(lambda: ROUTE, FakeStore())
    out, rest = _handler_run(fw, _chunked_request(b"a" * 60, b"b" * 60, b"c" * 60))
    assert out.startswith(b"HTTP/1.1 429") and b"Retry-After: 5" in out
    assert rest == b"NEXT"  # read exactly to its end: no reset under the answer
    assert fw._spooled == 0 and fw.stats.busy == 1


def test_a_chunked_body_too_large_is_read_to_its_end_then_refused(monkeypatch):
    monkeypatch.setattr(forwarder, "MAX_CHUNKED_BYTES", 100)
    fw = Forwarder(lambda: ROUTE, FakeStore())
    out, rest = _handler_run(fw, _chunked_request(b"a" * 80, b"b" * 80, b"c" * 80))
    assert out.startswith(b"HTTP/1.1 413") and rest == b"NEXT" and fw._spooled == 0


def test_a_sized_body_too_large_is_drained_then_refused(monkeypatch):
    monkeypatch.setattr(forwarder, "MAX_BODY_BYTES", 100)
    fw = Forwarder(lambda: ROUTE, FakeStore())
    body = b"x" * 300
    raw = (b"POST /api/v2/write HTTP/1.1\r\nHost: x\r\nContent-Length: 300\r\n\r\n"
           + body + b"NEXT")
    out, rest = _handler_run(fw, raw)
    assert out.startswith(b"HTTP/1.1 413") and rest == b"NEXT" and fw.stats.drained == 1


def test_a_body_beyond_the_drain_cap_is_closed_unanswered_and_counted(monkeypatch):
    monkeypatch.setattr(forwarder, "MAX_CHUNKED_BYTES", 100)
    monkeypatch.setattr(forwarder, "DRAIN_MAX_BYTES", 150)
    fw = Forwarder(lambda: ROUTE, FakeStore())
    out, _rest = _handler_run(fw, _chunked_request(b"a" * 80, b"b" * 80, b"c" * 80))
    assert out == b"" and fw.stats.cut_by_influxdb == 1 and fw._spooled == 0


def test_a_trickling_peer_is_cut_at_the_deadline_whatever_the_socket_timeout(monkeypatch):
    """One byte under the socket timeout, forever: the timeout restarts at
    each byte; the listener's own deadline must end it. A socket pair in
    this process, no network."""
    import socket
    import time as _time
    monkeypatch.setattr(forwarder, "CHUNKED_DEADLINE", 0.6)
    fw = Forwarder(lambda: ROUTE, FakeStore())
    handler = type("H", (forwarder.Handler,), {"forwarder": fw, "timeout": 30})
    server_side, client = socket.socketpair()
    client.sendall(b"POST /api/v2/write?bucket=b&org=o HTTP/1.1\r\nHost: x\r\n"
                   b"Transfer-Encoding: chunked\r\n\r\n1000\r\n")
    stop = threading.Event()

    def trickle():
        while not stop.wait(0.1):
            try:
                client.send(b"x")
            except OSError:
                return
    threading.Thread(target=trickle, daemon=True).start()
    started = _time.monotonic()
    done = threading.Event()

    def serve():
        try:
            handler(server_side, ("10.0.0.2", 1), object())
        except OSError:
            pass
        done.set()
    threading.Thread(target=serve, daemon=True).start()
    try:
        assert done.wait(5), "the handler was still reading after 5 s"
        assert _time.monotonic() - started < 3
        assert fw.stats.cut_by_influxdb == 1
    finally:
        stop.set()
        client.close()
        server_side.close()



def test_the_record_keeps_only_the_routes_current_addresses():
    # The lead's addresses changed without an agent restart: the dropped one
    # goes, and the new one is always recorded (no cap to run into).
    t = [1000.0]
    route = [ROUTE]
    fw = Forwarder(lambda: route[0], FakeStore(), clock=lambda: t[0])
    write(fw, gzip.compress(LP))
    new = "https://lead3.example/fleet/store"
    route[0] = Route(targets=(new,), tls=TLS, org_id=ROUTE.org_id,
                     bucket_id=ROUTE.bucket_id)
    t[0] = 1300.0
    write(fw, gzip.compress(LP))
    assert fw.stats.as_dict()["store_answered_at"] == {new: 1300.0}


def test_writes_lost_in_a_row_are_counted_until_one_is_answered():
    store = FakeStore(down=set(ROUTE.targets))
    fw = Forwarder(lambda: ROUTE, store)
    for n in (1, 2, 3):
        write(fw, gzip.compress(LP))
        assert fw.stats.as_dict()["unreachable_streak"] == n
    store.down = set()
    write(fw, gzip.compress(LP))
    d = fw.stats.as_dict()
    assert d["unreachable_streak"] == 0 and d["unreachable"] == 3
    # A write cut after the connection counts too: it did not get through.
    store.cut_after = 1
    body = os.urandom(3 * forwarder.CHUNK_BYTES)
    write(fw, body, gz=False)
    assert fw.stats.as_dict()["unreachable_streak"] == 1
