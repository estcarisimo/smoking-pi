"""The TLS client: the pinned root is the only trust anchor, hostnames are
checked, and the one unverified context is the join's root fetch.

The handshakes run between two SSLObjects over in-memory BIOs: no socket."""

import ast
import errno
import socket
import ssl
from pathlib import Path

import pytest
from fakelead import CA

from fleet import chain, transport
from fleet.transport import Tls, TransportError

FLEET_SRC = Path(__file__).resolve().parents[1] / "fleet"


@pytest.fixture
def ca():
    return CA()


@pytest.fixture
def root_file(tmp_path, ca):
    p = tmp_path / "root.pem"
    p.write_text(ca.root_pem)
    return p


def test_a_verified_context_trusts_the_pinned_root_alone(root_file, ca):
    ctx = transport.context(Tls(root=root_file))
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.get_ca_certs(binary_form=True) == [chain.der(ca.root)]


def test_a_missing_root_raises_and_never_falls_back(tmp_path):
    with pytest.raises(OSError):
        transport.context(Tls(root=tmp_path / "missing.pem"))
    with pytest.raises(TransportError) as err:
        transport.HttpsTransport().request("POST", "https://lead.example/fleet/heartbeat",
                                           b"{}", Tls(root=tmp_path / "missing.pem"))
    assert err.value.reason == "local_credentials"


def test_root_none_is_the_one_unverified_context():
    ctx = transport.context(Tls(root=None))
    assert ctx.verify_mode == ssl.CERT_NONE and ctx.check_hostname is False


def test_only_the_joins_root_fetch_asks_for_an_unverified_context():
    """Every `Tls(...)` in the package names a root, except inside
    join.fetch_root."""
    unverified = []
    for path in sorted(FLEET_SRC.glob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Tls"):
                    root = next((k.value for k in node.keywords if k.arg == "root"),
                                node.args[0] if node.args else None)
                    if isinstance(root, ast.Constant) and root.value is None:
                        unverified.append(f"{path.stem}.{fn.name}")
    assert unverified == ["join.fetch_root"]


def handshake(client_ctx, server_ctx, server_hostname):
    """Run a TLS handshake between two in-memory ends; raise what the
    client raises."""
    c_in, c_out, s_in, s_out = (ssl.MemoryBIO() for _ in range(4))
    client = client_ctx.wrap_bio(c_in, c_out, server_hostname=server_hostname)
    server = server_ctx.wrap_bio(s_in, s_out, server_side=True)
    client_done = server_done = False
    for _ in range(50):
        for end, done_attr in ((client, "c"), (server, "s")):
            if (done_attr == "c" and client_done) or (done_attr == "s" and server_done):
                continue
            try:
                end.do_handshake()
                if done_attr == "c":
                    client_done = True
                else:
                    server_done = True
            except ssl.SSLWantReadError:
                pass
            except ssl.SSLError:
                if end is client:
                    raise
                server_done = True  # the client's alert ends the server's side
        if c_out.pending:
            s_in.write(c_out.read())
        if s_out.pending:
            c_in.write(s_out.read())
        if client_done and server_done:
            return
    raise AssertionError("handshake did not finish")


def server_context(tmp_path, issuer, **names):
    chain_pem, key_pem = issuer.issue_server(**names)
    (tmp_path / "srv.pem").write_text(chain_pem)
    (tmp_path / "srv.key").write_bytes(key_pem)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tmp_path / "srv.pem", tmp_path / "srv.key")
    return ctx


def test_a_lead_certificate_naming_the_host_is_accepted(tmp_path, ca, root_file):
    server = server_context(tmp_path, ca, dns=("lead.example",))
    handshake(transport.context(Tls(root=root_file)), server, "lead.example")


def test_an_ip_literal_with_an_ip_san_is_accepted(tmp_path, ca, root_file):
    server = server_context(tmp_path, ca, ips=("192.0.2.10",))
    handshake(transport.context(Tls(root=root_file)), server, "192.0.2.10")


def test_a_certificate_for_another_name_is_refused_as_hostname(tmp_path, ca, root_file):
    server = server_context(tmp_path, ca, dns=("other.example",))
    with pytest.raises(ssl.SSLCertVerificationError) as err:
        handshake(transport.context(Tls(root=root_file)), server, "lead.example")
    assert transport.failure_kind(err.value) == "hostname"


def test_a_certificate_from_another_ca_is_refused_as_foreign(tmp_path, root_file):
    """A real handshake: a chain that does not reach the fleet root is
    ``foreign`` (not this fleet's lead: fleet lead promote --old-lead-gone
    tells it from a lead with a bad clock, which is ``certificate``)."""
    server = server_context(tmp_path, CA("impostor"), dns=("lead.example",))
    with pytest.raises(ssl.SSLCertVerificationError) as err:
        handshake(transport.context(Tls(root=root_file)), server, "lead.example")
    assert transport.failure_kind(err.value) == "foreign"


def test_the_system_store_is_not_consulted(tmp_path, root_file, monkeypatch):
    """Even a CA the system trusts would not do: only the pinned file."""
    other = CA("system")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "sys.pem"))
    (tmp_path / "sys.pem").write_text(other.root_pem)
    server = server_context(tmp_path, other, dns=("lead.example",))
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(transport.context(Tls(root=root_file)), server, "lead.example")


def _verify_error(code):
    err = ssl.SSLCertVerificationError()
    err.verify_code = code
    return err


@pytest.mark.parametrize("err,kind", [
    (ConnectionRefusedError(), "refused"), (TimeoutError(), "timeout"),
    (ssl.SSLError(), "tls"), (OSError(), "network"),
    # Accepted, then cut: something is there (fleet lead promote --old-lead-gone
    # counts it as an answer, transport.NO_ANSWER_KINDS).
    (ConnectionResetError(), "reset"), (BrokenPipeError(), "reset"),
    (OSError(errno.EHOSTUNREACH, "x"), "no_route"), (OSError(errno.ENETUNREACH, "x"),
                                                      "no_route"),
    (_verify_error(18), "foreign"), (_verify_error(20), "foreign"),
    (_verify_error(10), "certificate"), (_verify_error(62), "hostname"),
])
def test_failure_kinds_are_literal(err, kind):
    assert transport.failure_kind(err) == kind


# -- HttpsTransport over a socketpair: the socket code itself, no network -----


class _NoDelay(socket.socket):
    def setsockopt(self, level, option, value, *rest):
        if (level, option) == (socket.IPPROTO_TCP, socket.TCP_NODELAY):
            return None
        return super().setsockopt(level, option, value, *rest)


class Pair:
    """socket.create_connection replaced: each call hands the client one end
    of a socketpair and runs ``serve(end, n)`` on the other in a thread
    (``n``: which connection this is, from 0). ``serve=None``: the
    connection attempt times out."""

    def __init__(self, monkeypatch, serve):
        import threading
        self.serve, self.calls, self.threads = serve, 0, []

        def connect(address, timeout=None, *args, **kwargs):
            if self.serve is None:
                raise TimeoutError()
            unix, server = socket.socketpair()
            # http.client sets TCP_NODELAY, which an AF_UNIX pair refuses.
            client = _NoDelay(unix.family, unix.type, fileno=unix.detach())
            client.settimeout(timeout)
            server.settimeout(5)
            n, self.calls = self.calls, self.calls + 1
            t = threading.Thread(target=self._run, args=(server, n), daemon=True)
            t.start()
            self.threads.append(t)
            return client

        monkeypatch.setattr(socket, "create_connection", connect)

    def _run(self, server, n):
        try:
            self.serve(server, n)
        except (OSError, ssl.SSLError):
            pass
        finally:
            server.close()

    def join(self):
        for t in self.threads:
            t.join(5)


def _tls_server(tmp_path, issuer, **kw):
    ctx = server_context(tmp_path, issuer, dns=("lead.example",))
    for k, v in kw.items():
        setattr(ctx, k, v)
    return ctx


def _chain_der(tmp_path):
    from cryptography import x509
    pems = x509.load_pem_x509_certificates((tmp_path / "srv.pem").read_bytes())
    return tuple(chain.der(c) for c in pems)


def test_peer_reads_the_chain_a_tls_server_presents(tmp_path, ca, monkeypatch):
    ctx = _tls_server(tmp_path, ca)

    def serve(end, n):
        with ctx.wrap_socket(end, server_side=True) as tls:
            tls.recv(1)  # until the client closes

    pair = Pair(monkeypatch, serve)
    peer = transport.HttpsTransport(timeout=2).peer("https://lead.example:8443")
    pair.join()
    assert peer.kind == "chain" and peer.certs == _chain_der(tmp_path)
    assert pair.calls == 1  # no plain HTTP attempt after a chain


def test_peer_keeps_the_chain_when_a_tls12_handshake_fails_after_it(tmp_path, ca,
                                                                    monkeypatch):
    """Q6: a lead that wants a client certificate, over TLS 1.2: the
    handshake fails after its certificates arrived. They are still read
    (the lead), not thrown away for a plain HTTP try."""
    ctx = _tls_server(tmp_path, ca, maximum_version=ssl.TLSVersion.TLSv1_2,
                      verify_mode=ssl.CERT_REQUIRED)
    ctx.load_verify_locations(cadata=ca.root_pem)

    def serve(end, n):
        with ctx.wrap_socket(end, server_side=True) as tls:
            tls.recv(1)

    pair = Pair(monkeypatch, serve)
    peer = transport.HttpsTransport(timeout=2).peer("https://lead.example:8443")
    pair.join()
    assert peer.kind == "chain" and peer.certs == _chain_der(tmp_path)


def test_peer_falls_back_to_plain_http(monkeypatch):
    def serve(end, n):
        if n == 0:  # the TLS attempt: an HTTP server answers a ClientHello
            end.recv(4096)
            end.sendall(b"HTTP/1.0 400 Bad Request\r\n\r\n")
            return
        assert end.recv(4096).startswith(b"HEAD / HTTP/1.0\r\nHost: lead.example\r\n")
        end.sendall(b"HTTP/1.0 200 OK\r\n\r\n")

    pair = Pair(monkeypatch, serve)
    peer = transport.HttpsTransport(timeout=2).peer("https://lead.example:8443")
    pair.join()
    assert peer == transport.Peer("http") and pair.calls == 2


@pytest.mark.parametrize("how", ["close", "reset", "silent"])
def test_peer_reads_nothing_from_a_peer_that_closes_resets_or_hangs(monkeypatch, how):
    """Accepted, then closed, reset or silent (a paused container behind a
    proxy): nothing read, with the kind; the plain HTTP try reads nothing
    either."""
    import struct
    import time

    def serve(end, n):
        end.recv(4096)
        if how == "reset":
            end.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        elif how == "silent":
            time.sleep(0.6)

    pair = Pair(monkeypatch, serve)
    peer = transport.HttpsTransport(timeout=0.3).peer("https://lead.example:8443")
    pair.join()
    assert peer.kind == "none" and peer.certs == ()
    if how == "silent":
        assert peer.detail == "timeout"


def test_peer_says_a_connection_attempt_timed_out(monkeypatch):
    Pair(monkeypatch, None)
    peer = transport.HttpsTransport(timeout=0.3).peer("https://lead.example:8443")
    assert peer == transport.Peer("none", detail="connect_timeout")


def test_request_tells_a_connect_timeout_from_a_timeout_after_it(monkeypatch, root_file):
    """Q1: the connection attempt timing out is ``connect_timeout`` (gone,
    to the unplanned promote); a peer that accepted and then said nothing
    is ``timeout`` (something is there)."""
    import time
    t = transport.HttpsTransport(timeout=0.3)
    url = "https://lead.example:8443/fleet/root"
    Pair(monkeypatch, None)
    with pytest.raises(TransportError) as err:
        t.request("GET", url, None, Tls(root=root_file))
    assert err.value.reason == "connect_timeout"
    pair = Pair(monkeypatch, lambda end, n: (end.recv(4096), time.sleep(0.6)))
    with pytest.raises(TransportError) as err:
        t.request("GET", url, None, Tls(root=root_file))
    pair.join()
    assert err.value.reason == "timeout"
    assert "connect_timeout" in transport.NO_ANSWER_KINDS
    assert "timeout" not in transport.NO_ANSWER_KINDS


def test_a_timeout_not_known_to_be_the_connection_attempts_is_not_gone(monkeypatch,
                                                                       root_file):
    """R1, fail safe: when nothing positively says the connection attempt
    timed out (here http.client never calls the hook), the timeout is
    ``timeout`` (the certificates decide), never ``connect_timeout``."""
    import http.client

    def connect(self):
        raise TimeoutError()

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)
    with pytest.raises(TransportError) as err:
        transport.HttpsTransport(timeout=0.3).request(
            "GET", "https://lead.example:8443/fleet/root", None, Tls(root=root_file))
    assert err.value.reason == "timeout"


@pytest.mark.parametrize("raised,kind", [
    (ConnectionRefusedError(), "reset"), (OSError(errno.EHOSTUNREACH, "x"), "network"),
    (OSError(errno.ENETUNREACH, "x"), "network"), (TimeoutError(), "timeout")])
def test_after_the_connection_was_made_no_kind_means_gone(monkeypatch, root_file, raised,
                                                          kind):
    """R2: once the TCP connection was made, an error is never one of
    NO_ANSWER_KINDS: something was there."""
    import http.client

    def connect(self):
        self.sock = self._create_connection((self.host, self.port), self.timeout)
        raise raised

    Pair(monkeypatch, lambda end, n: end.recv(1))
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)
    with pytest.raises(TransportError) as err:
        transport.HttpsTransport(timeout=0.3).request(
            "GET", "https://lead.example:8443/fleet/root", None, Tls(root=root_file))
    assert err.value.reason == kind
    assert err.value.reason not in transport.NO_ANSWER_KINDS


def test_peer_reads_nothing_when_tls_cannot_even_be_set_up(monkeypatch):
    """R3: an error wrapping the socket is "nothing read" (cannot tell), not
    a crash, and the socket is closed."""
    closed = []

    class Raw:
        def close(self):
            closed.append(True)

    class Ctx:
        def wrap_socket(self, *args, **kwargs):
            raise OSError(errno.ENOTCONN, "x")

    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: Raw())
    monkeypatch.setattr(transport, "unverified_context", lambda: Ctx())
    peer = transport.HttpsTransport(timeout=0.3).peer("https://lead.example:8443")
    assert peer.kind == "none" and closed == [True]
    assert peer.detail not in transport.NO_ANSWER_KINDS
