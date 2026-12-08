"""Moving a live lead onto its own InfluxDB credential, and rotating it,
end to end through the real loops (the staging run of PR #544 found a probe
whose data did not reach the lead for 14 minutes after the move).

The probe is the real agent (fleet/agent.py: heartbeats, the data plane,
the forwarder; that code is unchanged since v2.66.1, so this is a released
probe), joined with a real join string, talking to the real lead service
in process (tests/test_agent_lead.py's transport). Its InfluxDB's
replication is modeled as InfluxDB 2.9 runs it: a queue sent in order
through the forwarder's real listener, held on 429 until Retry-After,
dropped only on 400 (``dropNonRetryableData``). The time bounds below hold
under that model: InfluxDB honors Retry-After on a 429 (``writer.go``; the
forwarder's docstring) and the forwarder sends 60 s, so staging should see
the same order; recipe part B records it. The lead's InfluxDB checks
every call's permissions (tests/fakeinfluxauth.py). Nothing is set by hand
in a registry or a store: the move is ``python -m fleet.credential``'s
``ensure`` and ``settle`` as the CLI runs them, and the lead service
restarted on the credential.
"""

import gzip
import random

import pytest
from fakeinflux import ADMIN_TOKEN, ORG
from fakeinfluxauth import AuthInflux
from fakenodeinflux import ADMIN_TOKEN as NODE_ADMIN_TOKEN
from fakenodeinflux import FakeInflux as NodeInflux
from leadkit import NODE, Clock, attach_store, make_lead
from test_agent_lead import WsgiTransport, join_string
from test_data_joint import WsgiUpstream, influxdb_replication_request, through_listener

from fleet import credential, join, settings, store as store_mod
from fleet.agent import Agent
from fleet.influx import Influx
from fleet.layout import node_paths
from fleet.protocol import Secret

#: The node's env as a v2.66.1 probe's compose file gives its agent.
NODE_ENV = {"SMOKING_PI_VERSION": "2.66.1", "COMPOSE_PROFILES": "influxdb,fleet",
            "TSDB_TYPE": "influxdb", "INFLUX_TOKEN": NODE_ADMIN_TOKEN,
            "INFLUX_ORG": "smokeping", "INFLUX_BUCKET": "smokeping",
            "INFLUX_URL": "http://influxdb:8086"}


class Replication:
    """The node InfluxDB's replication queue, sent as InfluxDB 2.9 sends it:
    in order, the oldest first; a 429 holds the queue until its
    Retry-After; a 400 drops that write (dropNonRetryableData); anything
    else is retried after a few seconds."""

    def __init__(self, agent, node_db, clock):
        self.agent, self.db, self.clock = agent, node_db, clock
        self.queue: list[bytes] = []
        self.dropped: list[bytes] = []
        self.retry_at = 0.0
        self.answers: list[int] = []

    def write(self, marker: int) -> None:
        self.queue.append(gzip.compress(
            b"marker,host=probe n=%di %d000000000\n" % (marker, 1795799595 + marker)))

    def drain(self) -> None:
        while self.queue and self.clock() >= self.retry_at:
            rem, rep = self.db.the_remote(), self.db.the_replication()
            status, headers, _body, _ = through_listener(
                self.agent.forwarder, influxdb_replication_request(
                    rem["remoteAPIToken"], self.queue[0], rep["remoteBucketID"],
                    rem["remoteOrgID"]))
            self.answers.append(status)
            if status == 204:
                self.queue.pop(0)
            elif status == 400:
                self.dropped.append(self.queue.pop(0))
            else:
                wait = float(headers.get("Retry-After", 4)) if status == 429 else 4.0
                self.retry_at = self.clock() + wait
                return


class NotDone(Exception):
    """run_until's time ran out."""


class World:
    def __init__(self, tmp_path):
        self.clock = Clock()
        self.lead_paths, self.service = make_lead(tmp_path / "lead", clock=self.clock)
        self.influx = AuthInflux()
        answer = self.influx.answer_write

        def recorded(target, headers, body):
            # Every write the lead's InfluxDB was sent, with what it answered.
            out = answer(target, headers, body)
            self.influx.writes[-1]["status"] = out[0]
            return out

        self.influx.answer_write = recorded
        # A v2.66.1 lead: its store on the operator token.
        self.restart_lead(ADMIN_TOKEN, "")
        transport = WsgiTransport(self.service)
        self.npaths = node_paths(tmp_path / "node")
        cfg = settings.load({"FLEET_NODE_ID": NODE, "FLEET_NODE_NAME": "Kitchen Pi"})
        join.enroll(join_string(self.service), cfg, self.npaths, transport)
        cert = self.npaths.chain.read_text()
        self.node_db = NodeInflux()
        self.agent = Agent(cfg, self.npaths, transport, clock=self.clock,
                           rng=random.Random(7), env=NODE_ENV, influx_http=self.node_db,
                           upstream=WsgiUpstream(self.service, cert),
                           seed_sleep=lambda s: False)
        self.replication = Replication(self.agent, self.node_db, self.clock)
        self.next_step = 0.0
        self.run_until(lambda: self.node_db.replications, 300)

    def restart_lead(self, token: str, user_id: str) -> None:
        """The lead service (re)created with this INFLUX_TOKEN, as the
        compose file gives it: a new process, a new store, the same
        registry."""
        s = attach_store(self.service, self.influx, clock=self.clock,
                         env={"INFLUX_TOKEN": token, "FLEET_LEAD_INFLUX_USER": user_id})
        s.influx = Influx(self.influx.sender(token))
        assert s.check(force=True) == "ready"

    def run_until(self, done, seconds: float) -> float:
        """Run the agent's loop and the replication for at most
        ``seconds`` of the shared clock until ``done()``; how long it took."""
        start = self.clock()
        while self.clock() - start <= seconds:
            if self.clock() >= self.next_step:
                self.next_step = self.clock() + max(self.agent.step(), 1.0)
            self.replication.drain()
            if done():
                return self.clock() - start
            self.clock.advance(1.0)
        raise NotDone(f"not done within {seconds:.0f} s")

    def landed(self) -> list[int]:
        """The markers in the node's bucket on the lead, in arrival order."""
        out = []
        for w in self.influx.writes:
            if w["query"].get("bucket") != self.bucket_id() or w["status"] != 204:
                continue
            for line in gzip.decompress(w["body"]).splitlines():
                if line.startswith(b"marker,"):
                    out.append(int(line.split(b"n=")[1].split(b"i")[0]))
        return out

    def bucket_id(self) -> str:
        return self.service.registry.node_store(NODE)["bucket_id"]

    def write_and_wait(self, marker: int, seconds: float) -> float:
        self.replication.write(marker)
        return self.run_until(lambda: marker in self.landed()
                              and not self.replication.queue, seconds)

    def cli(self, action: str, *args, current: str = "", recorded: str = "") -> dict:
        """``python -m fleet.credential`` as the CLI runs it, as the operator."""
        op = Influx(self.influx.sender(ADMIN_TOKEN))
        scoped = lambda t: Influx(self.influx.sender(t.reveal()))  # noqa: E731
        if action == "ensure":
            return credential.ensure(op, scoped, ORG, Secret(current) if current else None,
                                     recorded or None, rotate="--rotate" in args)
        return credential.settle(op, ORG, args[0])

    def move(self, rotate: bool = False, current: str = "", recorded: str = "") -> dict:
        """``smoking-pi upgrade`` / ``fleet lead credential [--rotate]``:
        ensure, the lead recreated on the credential, settle."""
        out = self.cli("ensure", *(["--rotate"] if rotate else []), current=current,
                       recorded=recorded)
        if out["action"] == "minted":
            self.restart_lead(out["token"], out["user_id"])
        out["settled"] = self.cli("settle", out["auth_id"])
        return out


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def probe_tokens(world) -> list[dict]:
    return [a for a in world.influx.auths.values()
            if a["description"].startswith(credential.STORE_TOKEN_PREFIX)]


def test_a_released_probe_keeps_writing_through_the_move_and_a_rotation(world):
    # The v2.66.1 lead: the probe's token is the operator's.
    world.write_and_wait(1, 120)
    (old,) = probe_tokens(world)
    assert old["user_id"] == world.influx.holder(ADMIN_TOKEN)["user_id"]

    # Marker 2 queued while the lead moves (staging: written at 16:47:03).
    world.replication.write(2)
    moved = world.move()
    assert moved["action"] == "minted" and moved["settled"]["adopted"] == 1
    # Marker 3 right after (staging: missing for 14 minutes). The probe's
    # next write is refused (the token is gone), held, its next heartbeat
    # reports no store, and the lead issues a new token at once.
    took = world.write_and_wait(3, 180)
    assert took <= 150, took
    assert sorted(world.landed()) == [1, 2, 3] and world.replication.dropped == []
    (new,) = probe_tokens(world)
    assert new["user_id"] == moved["user_id"]

    # An upgrade again: kept, nothing churns, the probe keeps writing.
    again = world.move(current=moved["token"], recorded=moved["user_id"])
    assert again["action"] == "kept" and probe_tokens(world) == [new]
    assert world.write_and_wait(4, 120) < 120

    # A rotation deletes the user and its tokens, the probe's included:
    # the same at once.
    rotated = world.move(rotate=True, current=moved["token"], recorded=moved["user_id"])
    assert rotated["users_deleted"] == 1
    world.replication.write(5)
    took = world.write_and_wait(6, 180)
    assert took <= 150, took
    assert sorted(world.landed()) == [1, 2, 3, 4, 5, 6] and world.replication.dropped == []
    (newer,) = probe_tokens(world)
    assert newer["user_id"] == rotated["user_id"]
    # Held, never dropped: every refusal the replication saw was a 429.
    assert set(world.replication.answers) <= {204, 429}


def test_without_asking_influxdb_the_lead_would_have_waited_the_reissue_limit(world,
                                                                          monkeypatch):
    # The defect, kept visible: a lead that only counts time since the
    # token it issued holds the probe's writes until REISSUE_SECONDS pass.
    monkeypatch.setattr(store_mod.Store, "_token_gone", lambda self, row: False)
    world.write_and_wait(1, 120)
    world.move()
    took = world.write_and_wait(2, store_mod.REISSUE_SECONDS + 300)
    assert took > 10 * 60
    assert world.replication.dropped == []


def test_a_probe_not_reporting_the_store_with_a_live_token_still_waits(world):
    # What REISSUE_SECONDS is for still holds: a node that does not report
    # the store while its token is live in InfluxDB (it may be applying it)
    # gets no second one before that limit.
    world.write_and_wait(1, 120)
    (token,) = probe_tokens(world)
    world.agent.token_refused = 401  # its heartbeats now say no store
    issued = world.service.registry.node_store(NODE)["token_issued_at"]
    world.clock.advance(1)
    with pytest.raises(NotDone):
        world.run_until(lambda: probe_tokens(world) != [token], 300)
    assert world.service.registry.node_store(NODE)["token_issued_at"] == issued


def test_an_influxdb_that_cannot_list_tokens_keeps_the_wait(world, monkeypatch):
    from fleet.influx import InfluxUnreachable

    world.write_and_wait(1, 120)
    row = world.service.registry.node_store(NODE)

    def down(org_id):
        raise InfluxUnreachable("down")

    monkeypatch.setattr(world.service.store.influx, "list_tokens", down)
    assert world.service.store._token_gone(row) is False
