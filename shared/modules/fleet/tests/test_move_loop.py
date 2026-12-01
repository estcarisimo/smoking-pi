"""Moving the lead role, driven through the real service loop only: a
probe that heartbeats, follows the lead list it is handed, takes the store
directives it is given and writes through the store route, against two
leads that hand the role back and forth. No registry row or store is set
by hand: what a live fleet does is what is tested (the throwaway run of
#499 found a move back that never reopened the probe's store)."""

import gzip

import pytest
from fakeinflux import ORG_ID, FakeInflux
from leadkit import (LEAD_URL, Clock, attach_store, call, enroll, heartbeat_body,
                     make_lead, store_write)
from test_standby import STANDBY_URL, Wsgi, run_join, standby_cfg, token

from fleet import admin, lead, promote, protocol, registry
from fleet import store as store_mod

LINES = b"latency,host=www.google.com median=0.0123,loss=0 1795799595000000000\n"


class Probe:
    """What a probe's agent does with the lead's answers, nothing more."""

    def __init__(self, resp, epoch):
        self.cert = resp.cert_chain[0]
        self.epoch = epoch
        self.current = LEAD_URL
        self.results: list[dict] = []
        self.seeds: list[dict] = []
        self._take_store(protocol.encode(resp.store))

    def _take_store(self, store: dict) -> None:
        self.store_id, self.token = store["store_id"], store["write_token"]
        self.bucket = store["bucket_id"]

    def beat(self, leads: dict) -> list[str]:
        """One heartbeat to its current lead; follows a 421 to the lead it
        names (as the agent does). The directive types it was given."""
        service = leads[self.current]
        body = heartbeat_body(epoch=self.epoch,
                              capabilities=["influxdb", "replication", "seed"])
        body["store_id"] = self.store_id
        if self.results:
            body["directive_results"], self.results = self.results, []
        status, out = call(service, "POST", "/fleet/heartbeat", body, cert_pem=self.cert)
        if status == 421:
            self._take_list(out["lead_endpoints"])
            return self.beat(leads)
        assert status == 200, out
        kinds = []
        for d in out.get("directives", []):
            kinds.append(d["type"])
            if d["type"] == "set_lead_endpoints":
                self._take_list(d["lead_endpoints"])
            elif d["type"] == "repoint_store":
                self._take_store(d["store"])
            elif d["type"] == "start_seed":
                self.seeds.append(d)
            self.results.append({"id": d["id"], "status": "done"})
        return kinds

    def _take_list(self, endpoints: dict) -> None:
        if endpoints["epoch"] > self.epoch:
            self.epoch, self.current = endpoints["epoch"], endpoints["current"]

    def write(self, leads: dict) -> int:
        """One replication write to its current lead's store."""
        status, *_ = store_write(leads[self.current], self.cert, gzip.compress(LINES),
                                 f"bucket={self.bucket}&org={ORG_ID}", token=self.token)
        return status

    def settle(self, leads: dict, beats: int = 3) -> None:
        for _ in range(beats):
            self.beat(leads)


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    apaths, l1 = make_lead(tmp_path / "active", clock=clock)
    fake1, fake2 = FakeInflux(), FakeInflux()  # each lead's own InfluxDB, kept
    attach_store(l1, fake1)
    _key, resp = enroll(l1, apaths)
    spaths, _result, *_ = run_join(tmp_path, apaths, l1, token(apaths))
    probe = Probe(resp, l1.endpoints.epoch)
    return {"clock": clock, "paths": {LEAD_URL: apaths, STANDBY_URL: spaths},
            "fakes": {LEAD_URL: fake1, STANDBY_URL: fake2},
            "leads": {LEAD_URL: l1}, "probe": probe}


def _start(world, url):
    """A lead's service started after a promote (or a retired one's restart),
    with its own InfluxDB."""
    paths = world["paths"][url]
    service, *_ = lead.build(standby_cfg((url,)), paths)
    service.clock = service.registry.clock = world["clock"]
    since = getattr(service.store, "active_since", None)  # set by build from promoted_at
    attach_store(service, world["fakes"][url], clock=world["clock"]).active_since = since
    world["leads"][url] = service
    return service


def _move(world, to):
    """`fleet lead promote` on ``to``: the handover asked of the active lead."""
    other = STANDBY_URL if to == LEAD_URL else LEAD_URL
    out = promote.promote(standby_cfg((to,)), world["paths"][to],
                          Wsgi(**{other: world["leads"][other]}), lambda s: None)
    assert out["promoted"] and not out["already"]
    return out


def _data(world, url):
    service = world["leads"][url]
    return {v["node_id"]: v["data"]
            for v in admin.node_views(service.registry, standby_cfg((url,)), service.store,
                                     serving=True)}


def _assert_served(world, url, seed_since):
    """On lead ``url``: the probe's store open, repointed here, its writes
    taken, and the history it lacks asked for once, from ``seed_since``."""
    probe, service = world["probe"], world["leads"][url]
    probe.settle(world["leads"])
    assert probe.current == url
    assert probe.store_id == service.registry.store_id()
    row = service.registry.node_store(next(iter(service.registry.node_stores())))
    assert row["closed_at"] is None and row["auth_id"] is not None
    assert probe.write(world["leads"]) == 204
    assert probe.seeds, "no history copy was asked"
    assert protocol.parse_time(probe.seeds[-1]["since"]).timestamp() == seed_since
    probe.seeds.clear()
    assert [d["state"] for d in _data(world, url).values()] == ["replicating"]


@pytest.mark.parametrize("offline", [0, 3 * 3600], ids=["online", "offline"])
def test_move_move_back_and_move_again_through_the_service_loop(world, offline):
    clock, probe = world["clock"], world["probe"]
    probe.settle(world["leads"])
    assert probe.write(world["leads"]) == 204
    enrolled_at = world["leads"][LEAD_URL].registry.node(
        next(iter(world["leads"][LEAD_URL].registry.node_stores())))["enrolled_at"]
    seed_days = store_mod.load_config().seed_days

    # 1. L1 -> L2: the range the old lead held.
    clock.advance(120)
    _move(world, STANDBY_URL)
    _start(world, STANDBY_URL)
    _assert_served(world, STANDBY_URL, enrolled_at - seed_days * 86400)

    # 2. L2 -> L1 (the move back), the probe silent for ``offline`` seconds
    # around it: its store on L1 closed at the first handover is reopened,
    # and the gap since then is copied.
    clock.advance(120)
    closed_on_l1 = registry.Registry(world["paths"][LEAD_URL].registry).node_store(
        next(iter(world["leads"][LEAD_URL].registry.node_stores())))["closed_at"]
    clock.advance(offline)
    _move(world, LEAD_URL)
    _start(world, LEAD_URL)
    # Before the probe's next heartbeat, the new lead does not call a closed
    # store "closed (kept)": an active probe without an open store here.
    assert [d["state"] for d in _data(world, LEAD_URL).values()] == ["no_store"]
    clock.advance(offline)
    _assert_served(world, LEAD_URL, closed_on_l1 - store_mod.SEED_OVERLAP_SECONDS)

    # 3. L1 -> L2 again: L2 now has a closed row too.
    clock.advance(120)
    closed_on_l2 = registry.Registry(world["paths"][STANDBY_URL].registry).node_store(
        next(iter(world["leads"][STANDBY_URL].registry.node_stores())))["closed_at"]
    assert closed_on_l2 is not None
    _move(world, STANDBY_URL)
    _start(world, STANDBY_URL)
    _assert_served(world, STANDBY_URL, closed_on_l2 - store_mod.SEED_OVERLAP_SECONDS)


def test_an_active_probe_without_a_store_on_the_active_lead_is_a_fault(world):
    """No store on the active lead: `NO STORE here yet` at once, and listed
    with the probes that send nothing once 30 minutes pass from the move
    (what `fleet status` and the doctor read), never a silent `closed (kept)`."""
    from fleet import directory
    _move(world, STANDBY_URL)
    _start(world, STANDBY_URL)
    world["probe"].settle(world["leads"])
    _move(world, LEAD_URL)
    service = _start(world, LEAD_URL)  # the probe has not reported here yet
    views = admin.node_views(service.registry, standby_cfg((LEAD_URL,)), service.store,
                             serving=True)
    view = next(v for v in views if not v["is_lead"])
    assert view["data"]["state"] == "no_store"
    assert directory.data_text(view) == "NO STORE here yet"
    now = protocol.parse_time(view["data_since"]).timestamp()
    view["last_seen"] = protocol.now_rfc3339()  # it reports in
    assert not directory.sends_nothing(view, None, now + 60)
    assert directory.sends_nothing(view, None, now + directory.DATA_SILENT_SECONDS + 1)
    # The same lead's view when it does not serve: the frozen word.
    frozen = admin.node_views(service.registry, standby_cfg((LEAD_URL,)), service.store)
    assert next(v for v in frozen if not v["is_lead"])["data"]["state"] == "closed"
