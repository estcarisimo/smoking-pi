"""The agent's side of the lead roster: it says whose list it holds
(``lead_id``), pins the leads' intermediates when the list names them, and
works as before against a lead of v2.56-v2.58 (no ``lead_id``, no pins).
The pin check itself runs on a real TLS handshake, in memory (no socket)."""

import dataclasses
import hashlib
import json
import random
import ssl

import pytest
from fakelead import LEAD, LEAD2, NODE, FakeLead, enrolled, error, now
from leadkit import make_lead

from fleet import agent, forwarder, layout, pki, protocol, server, settings, transport
from fleet.transport import Tls, TransportError

LEAD_ID = "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a"


class Clock:
    def __init__(self, offset: float = 61.0):
        self.t = now().timestamp() + offset

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def paths(tmp_path):
    return layout.node_paths(tmp_path / "state")


def make(paths, lead):
    cfg = settings.load({"FLEET_NODE_ID": NODE})
    return agent.Agent(cfg, paths, lead, clock=Clock(), rng=random.Random(7),
                       env={"SMOKING_PI_VERSION": "2.59.0", "COMPOSE_PROFILES": "fleet"})


def pinned_list(epoch=2, pins=("ab" * 32,), urls=(LEAD,)):
    return protocol.LeadEndpoints(epoch=epoch, current=urls[0], urls=tuple(urls),
                                  lead_mode="node", lead_id=LEAD_ID,
                                  lead_intermediates=tuple(pins))


def directive(endpoints):
    return {"type": "lead_endpoints", "id": "d-1",
            "lead_endpoints": protocol.encode(endpoints)}


# -- a new agent against an old lead (v2.56-v2.58) ----------------------------------


def test_against_an_old_lead_nothing_is_pinned_and_no_lead_id_is_sent(paths):
    lead = enrolled(paths)  # the fake lead's list has neither field, as v2.58's
    a = make(paths, lead)
    a.step()
    (hb,) = lead.to("/fleet/heartbeat")
    assert "lead_id" not in hb.body
    assert hb.tls.pins == ()


@dataclasses.dataclass(frozen=True, kw_only=True)
class V258Heartbeat:
    """The part of HeartbeatRequest a v2.58 lead reads first; it ignores
    every field it does not know, as this decoder does (protocol.py)."""

    node_id: str = protocol.spec("uuid", "")
    lead_epoch: int = protocol.spec("int", "", min=0, max=2**53)


def test_an_old_lead_reads_a_new_agents_heartbeat(paths):
    lead = enrolled(paths)
    lead.directives.append([directive(pinned_list())])
    a = make(paths, lead)
    a.step()
    a.next_attempt = 0
    a.step()
    hb = lead.to("/fleet/heartbeat")[-1]
    assert hb.body["lead_id"] == LEAD_ID
    old = protocol.decode(V258Heartbeat, hb.body)
    assert old.lead_epoch == 2


# -- the list's lead_id and pins ----------------------------------------------------


def test_a_pinned_list_is_kept_reported_and_used(paths):
    lead = enrolled(paths)
    lead.directives.append([directive(pinned_list())])
    a = make(paths, lead)
    a.step()
    a.next_attempt = 0
    a.step()
    first, second = lead.to("/fleet/heartbeat")
    assert first.tls.pins == ()
    assert second.tls.pins == ("ab" * 32,) and second.body["lead_id"] == LEAD_ID
    held = json.loads(paths.enrollment.read_text())["lead_endpoints"]
    assert held["lead_intermediates"] == ["ab" * 32] and held["lead_id"] == LEAD_ID


def test_an_unpinned_lead_is_skipped_for_the_next(paths):
    lead = enrolled(paths, None, LEAD, LEAD2)
    lead.directives.append([directive(pinned_list(urls=(LEAD, LEAD2)))])
    a = make(paths, lead)
    a.step()
    a.next_attempt = 0

    real = lead.request

    def pinning(method, url, body, tls):
        if url.startswith(LEAD + "/") and tls.pins:
            raise TransportError("not_pinned")
        return real(method, url, body, tls)

    a.transport = pinning_transport(pinning)
    a.step()
    assert lead.to("/fleet/heartbeat")[-1].url == LEAD2 + "/fleet/heartbeat"


def test_fleet_status_says_which_lead_was_refused_for_pinning(paths):
    lead = enrolled(paths)
    lead.directives.append([directive(pinned_list())])
    a = make(paths, lead)
    a.step()
    a.next_attempt = 0

    def refuse(method, url, body, tls):
        raise TransportError("not_pinned")

    a.transport = pinning_transport(refuse)
    a.step()
    err = a.report()["last_error"]
    assert LEAD in err and "certificate the lead list does not name" in err


class pinning_transport:
    def __init__(self, fn):
        self.request = fn


def test_a_not_current_lead_answer_with_a_pinned_list_is_taken(paths):
    lead = enrolled(paths, None, LEAD)
    code, body = error("not_current_lead",
                       lead_endpoints=pinned_list(epoch=2, urls=(LEAD2, LEAD)))
    lead.answer("POST", LEAD + "/fleet/heartbeat", code, body)
    lead.serve_heartbeat(LEAD2)
    a = make(paths, lead)
    a.step()
    hb = lead.to("/fleet/heartbeat")[-1]
    assert hb.url == LEAD2 + "/fleet/heartbeat" and hb.tls.pins == ("ab" * 32,)


# -- the pin check on a real handshake ----------------------------------------------


def handshake(server_ctx, client_ctx, hostname="lead.example"):
    c_in, c_out, s_in, s_out = (ssl.MemoryBIO() for _ in range(4))
    client = client_ctx.wrap_bio(c_in, c_out, server_side=False, server_hostname=hostname)
    srv = server_ctx.wrap_bio(s_in, s_out, server_side=True)
    done = {"c": False, "s": False}
    for _ in range(50):
        for name, obj in (("c", client), ("s", srv)):
            if not done[name]:
                try:
                    obj.do_handshake()
                    done[name] = True
                except ssl.SSLWantReadError:
                    pass
        data = c_out.read()
        if data:
            s_in.write(data)
        data = s_out.read()
        if data:
            c_in.write(data)
        if all(done.values()):
            return client
    raise AssertionError("handshake did not finish")


@pytest.fixture
def lead_tls(tmp_path):
    from gunicorn import sock as gsock

    paths, service = make_lead(tmp_path / "lead")
    app = server._Application(object(), server.options(paths, lambda _w: None))
    return paths, service, gsock.ssl_context(app.cfg)


def test_the_lead_chain_carries_its_pinned_intermediate(lead_tls):
    paths, service, server_ctx = lead_tls
    inter = pki.fingerprint(service.ca.intermediate)
    client = handshake(server_ctx, transport.context(Tls(root=paths.root_cert)))
    chain = client.get_verified_chain()
    assert hashlib.sha256(bytes(chain[1])).hexdigest() == inter
    transport.check_pins(client, Tls(root=paths.root_cert, pins=(inter,)))
    transport.check_pins(client, Tls(root=paths.root_cert))  # nothing pinned
    with pytest.raises(TransportError) as err:
        transport.check_pins(client, Tls(root=paths.root_cert, pins=("cd" * 32,)))
    assert err.value.reason == "not_pinned"


def test_the_root_alone_is_never_a_pin(lead_tls):
    paths, service, server_ctx = lead_tls
    client = handshake(server_ctx, transport.context(Tls(root=paths.root_cert)))
    root = pki.fingerprint(service.ca.root)
    leaf = hashlib.sha256(bytes(client.get_verified_chain()[0])).hexdigest()
    chain = client.get_verified_chain()
    assert len(chain) == 3  # leaf, the intermediate the lead sends, the root
    assert hashlib.sha256(bytes(chain[-1])).hexdigest() == root
    # The root's hash in the pins does not pin, nor does the leaf's.
    for pin in (root, leaf):
        assert not transport.chain_pinned(chain, {pin})
        with pytest.raises(TransportError):
            transport.check_pins(client, Tls(root=paths.root_cert, pins=(pin,)))
    # A chain without an intermediate is never pinned.
    assert not transport.chain_pinned([chain[0], chain[-1]], {root})


class FakeConn:
    def __init__(self, chain):
        self.sock = FakeSock(chain)
        self.closed = False
        self.sent = []

    def connect(self):
        pass

    def request(self, method, path, body=None, headers=None):
        self.sent.append(path)

    def getresponse(self):
        raise AssertionError("must not be reached when the pin fails")

    def close(self):
        self.closed = True


class FakeSock:
    def __init__(self, chain):
        self.chain = chain

    def get_verified_chain(self):
        return self.chain

    def settimeout(self, _t):
        pass


def test_the_control_transport_checks_pins_before_sending(monkeypatch, tmp_path):
    conn = FakeConn([b"leaf", b"intermediate", b"root"])
    monkeypatch.setattr(transport.http.client, "HTTPSConnection", lambda *a, **k: conn)
    monkeypatch.setattr(transport, "context", lambda tls: object())
    with pytest.raises(TransportError) as err:
        transport.HttpsTransport().request("POST", LEAD + "/fleet/heartbeat", b"{}",
                                           Tls(root=tmp_path, pins=("ab" * 32,)))
    assert err.value.reason == "not_pinned" and conn.sent == [] and conn.closed


def test_the_forwarder_checks_pins_before_sending(monkeypatch, tmp_path):
    inter = hashlib.sha256(b"intermediate").hexdigest()
    conn = FakeConn([b"leaf", b"intermediate", b"root"])
    monkeypatch.setattr(forwarder.http.client, "HTTPSConnection", lambda *a, **k: conn)
    up = forwarder.HttpsUpstream()
    monkeypatch.setattr(up, "_context", lambda tls: object())
    got, base = up.connect(LEAD + "/fleet/store", Tls(root=tmp_path, pins=(inter,)))
    assert got is conn and base == "/fleet/store"
    conn2 = FakeConn([b"leaf", b"other", b"root"])
    monkeypatch.setattr(forwarder.http.client, "HTTPSConnection", lambda *a, **k: conn2)
    with pytest.raises(TransportError) as err:
        up.connect(LEAD + "/fleet/store", Tls(root=tmp_path, pins=(inter,)))
    assert err.value.reason == "not_pinned" and conn2.closed


def test_an_agent_not_enrolled_never_connects_so_nothing_is_pinned_or_sent(paths):
    # A lead in mode node whose own agent never joined its fleet
    # (`enrolled: not needed (this host is the lead)`): idle as before.
    lead = FakeLead()
    lead.serve_all(LEAD)
    a = make(paths, lead)
    for _ in range(3):
        a.step()
    assert lead.calls == [] and a.report()["state"] == "not_enrolled"


# -- a lead list with a standby (two leads) -----------------------------------------


def two_leads(epoch=2):
    return protocol.LeadEndpoints(epoch=epoch, current=LEAD, urls=(LEAD, LEAD2),
                                  lead_mode="node", lead_id=LEAD_ID,
                                  lead_intermediates=("ab" * 32, "cd" * 32))


def test_an_older_agent_reads_a_two_lead_list():
    from test_roster import V258LeadEndpoints
    old = protocol.decode(V258LeadEndpoints, json.loads(json.dumps(
        protocol.encode(two_leads()))))
    assert old.urls == (LEAD, LEAD2) and old.current == LEAD


def test_a_probe_that_reaches_the_standby_is_sent_back_to_the_active(paths):
    lead = enrolled(paths, None, LEAD, LEAD2)
    lead.directives.append([directive(two_leads())])
    a = make(paths, lead)
    a.step()
    a.next_attempt = 0
    a.step()  # holds the two-lead list now
    # The active lead is away; the standby answers where the lead is.
    lead.down.add(LEAD)
    code, body = error("not_current_lead", lead_endpoints=two_leads())
    lead.answer("POST", LEAD2 + "/fleet/heartbeat", code, body)
    a.next_attempt = 0
    a.step()
    assert [c.url for c in lead.calls[-2:]] == [LEAD + "/fleet/heartbeat",
                                                LEAD2 + "/fleet/heartbeat"]
    assert a.report()["state"] == "enrolled"  # keeps measuring, retries later
    # The active lead is back: the next report goes to it, first.
    lead.down.discard(LEAD)
    a.next_attempt = 0
    a.step()
    assert lead.calls[-1].url == LEAD + "/fleet/heartbeat"
    assert json.loads(paths.enrollment.read_text())["lead_endpoints"]["current"] == LEAD



def test_a_probe_that_is_its_own_standby_never_puts_itself_first(paths):
    """On a Pi that is a probe and a standby, FLEET_LEAD_URLS holds its own
    lead address. The agent's order is the held list first (the active lead
    current), the env value only as a last resort, which here is already in
    the list; a 421 from it never makes it the lead in use."""
    lead = enrolled(paths, None, LEAD, LEAD2)
    lead.directives.append([directive(two_leads())])
    a = make(paths, lead)
    a.cfg = settings.load({"FLEET_NODE_ID": NODE, "FLEET_LEAD_URLS": LEAD2})
    a.step()
    a.next_attempt = 0
    a.step()
    assert a.lead_order(a.local.endpoints) == [LEAD, LEAD2]
    lead.down.add(LEAD)
    code, body = error("not_current_lead", lead_endpoints=two_leads())
    lead.answer("POST", LEAD2 + "/fleet/heartbeat", code, body)
    a.next_attempt = 0
    a.step()
    assert a.in_use != LEAD2 and a.lead_order(a.local.endpoints)[0] == LEAD
    # A restart (enable fleet-lead recreates the containers): the same order.
    fresh = make(paths, lead)
    fresh.cfg = a.cfg
    fresh.step()
    assert fresh.lead_order(fresh.local.endpoints)[0] == LEAD


def test_the_old_leads_own_agent_follows_a_move_with_only_its_own_address_set(paths):
    """On the active lead, FLEET_LEAD_URLS is that lead's own address alone
    (`fleet join --self` keeps it so). Its agent finds the lead from the
    list held in its enrollment, never from the setting: when the role
    moves, the retired lead's 421 hands it the new list, it takes it, keeps
    it across a restart, and reports to the new lead; its own (retired)
    address stays last, a last resort only."""
    lead = enrolled(paths, None, LEAD, LEAD2)
    lead.directives.append([directive(two_leads())])
    a = make(paths, lead)
    a.cfg = settings.load({"FLEET_NODE_ID": NODE, "FLEET_LEAD_URLS": LEAD})
    a.step()
    a.next_attempt = 0
    a.step()
    assert a.lead_order(a.local.endpoints) == [LEAD, LEAD2]
    moved = protocol.LeadEndpoints(epoch=3, current=LEAD2, urls=(LEAD2, LEAD),
                                   lead_mode="node", lead_id="2e3d4c5b-6a7f-4e8d-9cab-1f2e3d4c5b6a",
                                   lead_intermediates=("cd" * 32, "ab" * 32))
    code, body = error("not_current_lead", lead_endpoints=moved)
    lead.answer("POST", LEAD + "/fleet/heartbeat", code, body)
    a.next_attempt = 0
    a.step()
    assert a.local.endpoints.epoch == 3 and a.local.endpoints.current == LEAD2
    assert a.in_use == LEAD2
    fresh = make(paths, lead)
    fresh.cfg = a.cfg
    fresh.step()
    assert fresh.lead_order(fresh.local.endpoints) == [LEAD2, LEAD]
