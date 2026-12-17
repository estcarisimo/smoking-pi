"""The lead telling a probe with no store that a loss episode is under way
there (fleet/episodes.py), and the probe's agent leaving it for the path
meter."""

import logging

import pytest
from fakelead import enrolled
from leadkit import NODE, STORE_ENV, call, enroll, heartbeat_body, make_lead
from test_agent import Clock, make
from test_lead_service import leaf_of

from common import episode_request
from common.spool import Spool
from fleet import layout, protocol
from fleet.episodes import EPISODES_FLUX, READ_SECONDS, Episodes
from fleet.influx import InfluxUnreachable

T = 1_765_000_000


class Influx:
    def __init__(self):
        self.rows, self.queries, self.down = [], [], False

    def query(self, org_id, flux):
        self.queries.append(flux)
        if self.down:
            raise InfluxUnreachable(0)
        return self.rows

    def episode(self, start, until, node=NODE):
        self.rows = [{"node_id": node, "_field": "start", "_value": str(start)},
                     {"node_id": node, "_field": "until", "_value": str(until)}]


class Store:
    def org_id(self):
        return "0" * 16


@pytest.fixture
def book():
    clock = {"t": float(T)}
    influx = Influx()
    episodes = Episodes(Store(), influx, clock=lambda: clock["t"])
    return clock, influx, episodes


def test_an_episode_is_told_until_it_runs_out(book):
    clock, influx, episodes = book
    influx.episode(T - 600, T + 100)
    episodes.tick()
    assert episodes.since(NODE) == "2025-12-06T05:36:40Z"
    assert episodes.since("someone-else") is None
    clock["t"] = T + 100  # nothing renewed it: an alerter that stopped
    assert episodes.since(NODE) is None


def test_a_withdrawn_episode_is_not_told(book):
    clock, influx, episodes = book
    influx.episode(T - 600, T + 900)
    episodes.tick()
    influx.episode(0, 0)
    clock["t"] += READ_SECONDS
    episodes.tick()
    assert episodes.since(NODE) is None


def test_it_reads_on_its_own_pace_and_an_influx_away_is_said_once(book, caplog):
    clock, influx, episodes = book
    influx.episode(T - 600, T + 900)
    episodes.tick()
    episodes.tick()
    assert influx.queries == [EPISODES_FLUX]
    influx.down = True
    with caplog.at_level(logging.WARNING, logger="fleet"):
        for _ in range(3):
            clock["t"] += READ_SECONDS
            episodes.tick()
    assert len(caplog.records) == 1
    assert episodes.since(NODE)  # what was read still stands, until it ends


def test_a_row_that_makes_no_sense_costs_no_other_probe_its_episode(book):
    _clock, influx, episodes = book
    influx.episode(T - 600, T + 900)
    influx.rows += [{"node_id": "huge", "_field": "start", "_value": str(10**18)},
                    {"node_id": "huge", "_field": "until", "_value": str(10**18)},
                    {"node_id": "empty", "_field": "start", "_value": None}]
    episodes.tick()
    assert episodes.since(NODE) and episodes.since("huge") is None


# -- the answer ---------------------------------------------------------------------


def beat(service, resp, caps):
    body = heartbeat_body(epoch=service.endpoints.epoch)
    body["inventory"]["capabilities"] = caps
    _s, out = call(service, "POST", "/fleet/heartbeat", body, cert_pem=leaf_of(resp))
    return out.get("loss_episode", "absent")


def test_only_a_probe_with_no_store_of_a_lead_that_alerts_is_told(tmp_path, monkeypatch, book):
    monkeypatch.setenv("COMPOSE_PROFILES", "influxdb,alerts,fleet-lead")
    _clock, influx, episodes = book
    influx.episode(T - 600, T + 900)
    paths, service = make_lead(tmp_path)
    _key, resp = enroll(service, paths)
    no_store = ["replication", "reconcile", "alerts_by_lead"]
    assert beat(service, resp, no_store) == "absent"  # nothing reads the episodes
    service.episodes = episodes
    influx.down = True
    episodes.tick()
    assert beat(service, resp, no_store) == "absent"  # not read yet is not "none"
    influx.down = False
    _clock["t"] += READ_SECONDS
    episodes.tick()
    assert beat(service, resp, no_store) == {"since": "2025-12-06T05:36:40Z"}
    assert beat(service, resp, ["influxdb", "replication"]) == "absent"  # it sees its own
    influx.episode(0, 0)
    _clock["t"] += READ_SECONDS
    episodes.tick()
    assert beat(service, resp, no_store) == {}
    service.lead_alerts = False
    assert beat(service, resp, no_store) == "absent"


# -- the probe's agent ----------------------------------------------------------------


def probe(tmp_path, profiles="fleet,pathmeter", **env):
    paths = layout.node_paths(tmp_path / "state")
    lead = enrolled(paths)
    spool = str(tmp_path / "s.db")
    Spool(spool).remember("a-writer", 1)
    clock = Clock()
    agent = make(paths, lead, clock, env={"SMOKING_PI_VERSION": "2.69.0",
                                          "COMPOSE_PROFILES": profiles, "SPOOL_PATH": spool,
                                          **(env or {"MEASUREMENT_SINK": "spool"})})

    def answer(**kw):
        lead.serve_heartbeat(**kw)
        clock.advance(61)
        agent.step()
        return episode_request.get(clock(), {"SPOOL_PATH": spool})
    return agent, answer


def test_the_agent_leaves_each_answer_for_the_path_meter(tmp_path):
    agent, answer = probe(tmp_path)
    assert answer() == (False, None)  # a lead older than the field
    assert agent.report()["episodes_told"] is False
    assert answer(loss_episode={}) == (True, None)
    assert answer(loss_episode={"since": "2025-12-06T05:36:40Z"}) == (True, T - 600)
    assert agent.report()["episodes_told"] is True
    assert answer() == (True, T - 600)  # it does not say: the episode runs out by itself
    assert answer(loss_episode={}) == (True, None)
    assert answer() == (False, None)  # the role moved to an older lead


def test_a_host_with_its_own_store_is_left_alone(tmp_path):
    agent, answer = probe(tmp_path, profiles="influxdb,fleet,pathmeter",
                          INFLUX_TOKEN="T" * 20, **STORE_ENV)
    assert answer(loss_episode={"since": "2025-12-06T05:36:40Z"}) == (False, None)
    assert agent.report()["episodes_told"] is None


def test_with_no_path_meter_there_is_nobody_to_tell(tmp_path):
    agent, answer = probe(tmp_path, profiles="fleet")
    assert answer(loss_episode={}) == (False, None)
    assert agent.report()["episodes_told"] is None


def test_a_spool_that_fails_costs_no_heartbeat(tmp_path, monkeypatch):
    agent, answer = probe(tmp_path)

    def broken(*a):
        raise OSError("read-only file system")
    monkeypatch.setattr(episode_request, "put", broken)
    answer(loss_episode={})
    assert agent.failures == 0 and agent.report()["lead_link"] == "ok"
