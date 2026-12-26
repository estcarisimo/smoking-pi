"""Test helpers for a fleet whose lead role moves: two real leads, each on
its own fake InfluxDB, and the real node agent of a probe (with no store, or
with one) that joins, heartbeats, follows the lead list and ships its spool
to whichever lead it is told. In process, no socket; time is one shared
clock."""

from __future__ import annotations

import gzip
import json
import time
from types import SimpleNamespace

from common.spool import Spool, SpoolWriteApi
from fakeinflux import ORG_ID
from leadkit import (LEAD_URL, NODE, NODE2, Clock, attach_store, call, enroll, heartbeat_body,
                     make_lead)
from pointinflux import PointInflux
from test_agent_lead import join_string, node_cfg
from test_data_joint import _WsgiConn
from test_standby import STANDBY_URL, Wsgi, run_join, standby_cfg, token

from fleet import admin, copyhistory, join, lead, pki, promote, protocol, settings, standby
from fleet.agent import Agent
from fleet.layout import node_paths
from fleet.transport import TransportError

HOUR = 3600
NODE3 = "8b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d6e"
THIRD_URL = "https://third.example:8443"


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts)))


class _Line:
    write_precision = "s"

    def __init__(self, line: str):
        self.line = line

    def to_line_protocol(self) -> str:
        return self.line


class _Upstream:
    """The forwarder's connection to a lead's store route, by base URL, under
    the certificate the probe holds at that moment."""

    def __init__(self, leads: dict, paths):
        self.leads, self.paths = leads, paths

    def connect(self, base_url, tls):
        base = next((b for b in self.leads if base_url.startswith(b)), None)
        if base is None:
            raise TransportError("refused")
        return _WsgiConn(self.leads[base], self.paths.chain.read_text()), base_url[len(base):]


def reader_of(paths) -> str:
    """LEAD_ID:KEY_SHA256 of the lead with these files, from its client certificate."""
    _key, leaf, _inter = pki.read_server_pair(paths.lead_client)
    return f"{pki.lead_id_of(leaf)}:{pki.public_key_sha256(leaf.public_key())}"


def share(service, paths, reader, now: float) -> None:
    """The lead with the files ``reader`` is named on ``service``, whose are ``paths``."""
    value = admin.share_history(paths, reader_of(reader), now)["new"]["value"]
    service.history_reader = settings.history_reader({"FLEET_LEAD_SHARE_HISTORY": value})


class Home:
    """The fleet: ``old`` leads, ``new`` is its standby, one probe. With
    ``store_ready`` false, the lead's InfluxDB is away while the probe joins
    (:meth:`start_store`). ``store_env``: every lead's store settings."""

    node_id = NODE

    def __init__(self, tmp_path, store_ready=True, store_env=None):
        self.root, self.store_env = tmp_path, store_env
        self.clock = Clock()
        apaths, l1 = make_lead(tmp_path / "active", clock=self.clock)
        self.fakes = {url: PointInflux(self.clock) for url in (LEAD_URL, STANDBY_URL)}
        self.leads = {LEAD_URL: l1}
        if store_ready:
            self.start_store()
        spaths, *_ = run_join(tmp_path, apaths, l1, token(apaths))
        self.paths = {LEAD_URL: apaths, STANDBY_URL: spaths}
        self.npaths = node_paths(tmp_path / "node")
        join.enroll(join_string(l1), node_cfg(), self.npaths, Wsgi(**self.leads))
        self.joined_at = int(self.clock())
        self.spool = Spool(str(tmp_path / "s.db"))
        self.env = {"SMOKING_PI_VERSION": "2.69.0", "SPOOL_PATH": str(tmp_path / "s.db"),
                    "COMPOSE_PROFILES": "fleet", "MEASUREMENT_SINK": "spool"}
        self.start_agent()

    def join_lead(self, url: str, name: str, to: str = LEAD_URL) -> None:
        """One more host joins the active lead at ``to`` as a standby."""
        text, _about = admin.lead_token(self.paths[to], standby_cfg((to,)), HOUR, name)
        self.paths[url], *_ = run_join(
            self.root / name, self.paths[to], self.leads[to],
            protocol.LeadJoinString.parse(text), name=name, urls=(url,), at=to,
            root_key=self.paths[LEAD_URL].root_key.read_bytes())
        self.fakes[url] = PointInflux(self.clock)
        self.start_standby(url)

    def start_standby(self, url: str = STANDBY_URL) -> None:
        self.start_lead(url)
        self.copy_registry(url)

    def copy_registry(self, url: str) -> None:
        """The lead at ``url``, which does not serve, takes its next registry copy."""
        service, copy = self.leads[url], standby.CopyState()
        standby.copy_once(service.paths, service.lead, service.fleet.fleet_id, service.ca,
                          Wsgi(**self.leads), copy, (url,))
        assert copy.state == "ok", copy.state

    def lead_id(self, url: str) -> str:
        return json.loads(self.paths[url].fleet.read_text())["lead_id"]

    def share(self, by: str, url: str = LEAD_URL) -> None:
        """`fleet lead share-history --with` the lead at ``by``, on the one at
        ``url``, and its restart."""
        share(self.leads[url], self.paths[url], self.paths[by], self.clock())

    def start_store(self) -> None:
        attach_store(self.leads[LEAD_URL], self.fakes[LEAD_URL], env=self.store_env,
                     clock=self.clock).check(force=True)

    def start_agent(self) -> None:
        self.agent = Agent(node_cfg(), self.npaths, Wsgi(**self.leads), clock=self.clock,
                           env=self.env, upstream=_Upstream(self.leads, self.npaths))
        self.agent.transport.leads = self.leads

    def measure(self, hours: float = 0, every: int = 900) -> None:
        """The probe measures and reports in for this long, shipping as it goes."""
        end = self.clock() + hours * HOUR
        while True:
            SpoolWriteApi(self.spool).write(
                bucket="b", record=_Line(f"latency,target=a loss=0 {int(self.clock())}"))
            self.agent.step()
            self.agent.shipper.step()
            if self.clock() >= end:
                return
            self.clock.advance(every)

    def start_lead(self, url: str):
        """The lead's service started after a promote, as its restart does."""
        service, *_ = lead.build(standby_cfg((url,)), self.paths[url])
        service.clock = service.registry.clock = self.clock
        since = getattr(service.store, "active_since", None)
        store = attach_store(service, self.fakes[url], env=self.store_env, clock=self.clock)
        store.active_since = since
        store.check(force=True)
        self.leads[url] = service
        return service

    def move(self, to: str, start: bool = True):
        """`fleet lead promote` on ``to``, then its service started."""
        said: list[str] = []
        others = {u: s for u, s in self.leads.items() if u != to}
        out = promote.promote(standby_cfg((to,)), self.paths[to], Wsgi(**others), said.append,
                              now=self.clock)
        assert out["promoted"] and not out["already"]
        return self.start_lead(to) if start else out

    def take(self, url: str):
        """`fleet lead promote --old-lead-gone` on ``url``, then its service
        started."""
        out = promote.promote_unplanned(
            standby_cfg((url,)), self.paths[url], Wsgi(**self.leads), lambda _text: None,
            "Home fleet", now=self.clock, accept_risk=True)
        assert out["promoted"]
        return self.start_lead(url)

    def view(self, url: str, node_id: str = NODE) -> dict:
        service = self.leads[url]
        views = admin.node_views(service.registry, standby_cfg((url,)), service.store,
                                 serving=True)
        return next(v for v in views if v["node_id"] == node_id)

    def stored(self, url: str) -> list[int]:
        """The times of the points the lead at ``url`` holds of the probe."""
        fake = self.fakes[url]
        bucket, _ = fake.bucket_named(f"node-{NODE}") or ("", None)
        return sorted({int(line.rsplit(b" ", 1)[1])
                       for w in fake.writes if w["query"].get("bucket") == bucket
                       for line in gzip.decompress(w["body"]).splitlines()})


class FullHome(Home):
    """Home, and what else the first lead holds: 40 hours of a probe that
    keeps its own measurements (Attic), 20 of one that was then revoked
    (Shed), and the ``fleet`` bucket."""

    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, **kw)
        old, fake = self.leads[LEAD_URL], self.fakes[LEAD_URL]
        start = int(self.clock()) // HOUR * HOUR - 40 * HOUR
        self.attic = enroll(old, self.paths[LEAD_URL], node_id=NODE2, name="Attic")[1]
        enroll(old, self.paths[LEAD_URL], node_id=NODE3, name="Shed")
        admin.revoke(self.paths[LEAD_URL], NODE3, standby_cfg((LEAD_URL,)))
        fake.send("POST", "/api/v2/buckets", {"orgID": ORG_ID, "name": "fleet"})
        for name, hours in ((f"node-{NODE2}", 40), (f"node-{NODE3}", 20), ("fleet", 40)):
            fake.put(name, "".join(
                f'latency,target=a median=0.0{m},loss=0 {start + (h * 60 + m) * 60}\n'
                f'fleet_node,node_id={NODE2} bucket="",name="A \\"b\\"" '
                f'{start + (h * 60 + m) * 60}\n'
                for h in range(hours) for m in range(0, 60, 20)), "s")

    def report(self, url: str) -> None:
        """Attic's heartbeat to the lead at ``url``, as one that applied its store."""
        service = self.leads[url]
        body = heartbeat_body(node_id=NODE2, epoch=service.endpoints.epoch, node_name="Attic",
                              capabilities=["influxdb", "replication", "seed", "reconcile"])
        for store_id in (None, service.store.store_id()):
            status, out = call(service, "POST", "/fleet/heartbeat", dict(body, store_id=store_id),
                               cert_pem=self.attic.cert_chain[0])
            assert status == 200, out

    def copier(self, to: str = STANDBY_URL, ref=None, transport=None, env=None,
               own_node_id=None, sleep=lambda _s: None):
        """`fleet lead copy-history` on the lead at ``to``: the copy, and what it says."""
        said: list[str] = []
        copy = copyhistory.Copy(
            self.paths[to], standby_cfg((to,)), ref,
            transport or Wsgi(**{u: s for u, s in self.leads.items() if u != to}),
            clock=self.clock, sleep=sleep, say=said.append)
        beside = SimpleNamespace(registry=copy.registry, ca=copy.ca, clock=self.clock,
                                 endpoints=SimpleNamespace(current=to))
        attach_store(beside, self.fakes[to], env=env or self.store_env, own_node_id=own_node_id)
        copy.store, copy.here, copy.writer = beside.store, beside.history, beside.store.influx
        return copy, said

    def counts(self, url: str, name: str) -> dict[int, int]:
        """hour -> the values the lead at ``url`` holds of the bucket."""
        out: dict[int, int] = {}
        for *_, ns in self.fakes[url].points.get(name, {}):
            hour = ns // 10**9 // HOUR * HOUR
            out[hour] = out.get(hour, 0) + 1
        return out
