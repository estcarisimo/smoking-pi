"""The node agent (profile ``fleet``): ``python -m fleet.agent``.

Once ``smoking-pi fleet join`` has enrolled the node (``fleet/join.py``),
the agent sends a heartbeat every ``next_heartbeat`` seconds over mutual
TLS, trying the lead URLs in order, applies the directives that come back,
and renews its certificate (with a new key) from two thirds of its life on.

It is never in the measurement path, and a lead that is away changes
nothing on the node: the agent backs off (30 s doubling to 30 min, +-20 %
jitter) and keeps trying, and the node measures exactly as a standalone
one. Nothing here exits on a bad state: ``state_corrupt``,
``identity_mismatch``, ``revoked``, ``cert_expired`` and ``stopped`` are
states that ``smoking-pi fleet status`` shows and a person resolves, and an
unexpected error is logged with an error id and retried later. Memory and
disk are bounded: a few small files, at most 64 pending directive results,
and log lines only when something changes (or hourly while failing).

What a heartbeat reports today is what the agent knows without any new
privilege: the node's names, the software version and edition, the enabled
profiles and the capabilities they imply. The doctor's counts, measurement
freshness and the uplink interface are left out (absent, never invented)
until the agent can read them (docs/fleet-reference.md, "What a node reports").

The data plane (docs/fleet-reference.md, "Data: what a node sends") hangs off the
same loop: the store the lead names is applied to the node's InfluxDB as a
replication (fleet/dataplane.py), whose writes reach the lead through the
forwarder thread (fleet/forwarder.py); its state goes out in every
heartbeat, and a ``start_seed`` runs in the seed thread (fleet/seed.py).
The loop gives the forwarder an immutable route each turn and never waits
on either thread. A node without InfluxDB has no data plane, and says so.

A probe with no store (``MEASUREMENT_SINK=spool``) has no InfluxDB and no
replication: its exporters write a spool, which the shipper thread sends
through the same forwarder and the same store route (fleet/shipper.py).
The heartbeat reports the spool where a replicating node reports its queue
and its verified hours, so a lead needs nothing new to serve it. Every
answer says whether that lead alerts for such a probe (``lead_alerts``);
the agent keeps the last one, and `fleet status` shows it, so nobody gives
up alerting here on a promise no lead made. The answer also says when a loss
episode is under way here, which only the lead can see (``loss_episode``);
the agent leaves that in the spool for the path meter, which decides what
it traces (common/episode_request.py).

A host that keeps a store again (``role probe --store``) can still hold
rows that stint never sent. A second shipper, ``leftover``, sends those
beside the replication until the spool is empty, and `fleet status` shows
them under ``data.spool`` with ``leftover`` true while any are left. It
never creates a spool, so a host that always kept a store reports none.
"""

from __future__ import annotations

import logging
import os
import random
import re
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from common import episode_request

from . import (chain, dataplane, forwarder, nodekeys, nodestate, protocol, reconcile, runner,
               settings, statefile, status)
from .forwarder import Nowhere, Route
from .nodeinflux import Influx, InfluxError
from .layout import NodePaths, node_paths
from .transport import BadAnswer, HttpsTransport, LeadError, Tls, Transport, TransportError
from .transport import call as lead_call

log = logging.getLogger("fleet")

#: The agent's states. Only ``not_enrolled`` may lead to enrolling: the
#: others wait for a person (``fleet leave`` clears every one of them).
STATES = ("no_identity", "not_enrolled", "enrolled", "state_corrupt", "identity_mismatch",
          "revoked", "cert_expired", "stopped")

#: After an error the protocol says to stop on (unauthenticated,
#: duplicate_node, ...), the agent sends nothing for this long, then tries
#: once more: the operator may have fixed it on the lead. A restart of the
#: agent also tries again at once. ``revoked`` is different: it is for good.
STOP_RETRY_SECONDS = 6 * 3600
#: A failed renewal is retried this often (the old certificate still has a
#: third of its life, 30 days, when renewal starts).
RENEW_RETRY_SECONDS = 900
#: Enrolled and no lead has answered for this long (or three heartbeat
#: intervals, if longer): ``lead_link`` is ``failing``.
FAILING_AFTER_SECONDS = 600
#: Directive results waiting for the next successful heartbeat.
MAX_PENDING_RESULTS = 64
#: While failing, the same failure is logged again at most this often.
RELOG_SECONDS = 3600
#: The node's InfluxDB refused or did not answer a data-plane change: the
#: next attempt is this much later.
DATA_RETRY_SECONDS = 300
#: Until the node's InfluxDB first answers after the agent started (it
#: starts with it after an upgrade or a restore, and takes ~20 s), the
#: retries come sooner: this, then twice as long each time, up to
#: DATA_RETRY_SECONDS.
DATA_START_RETRY_SECONDS = 5

#: The edition: the fleet profile exists only in Pro's compose file.
EDITION = "pro"
_VERSION = re.compile(r"[0-9A-Za-z.+~-]{1,40}", re.ASCII)


def iso(ts: datetime | float) -> str:
    if not isinstance(ts, datetime):
        ts = datetime.fromtimestamp(ts, timezone.utc)
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def software_version(env: dict[str, str] | None = None) -> str:
    """The release this node runs (SMOKING_PI_VERSION, the image tag the
    command chose; ``dev`` for a source checkout)."""
    env = os.environ if env is None else env
    value = (env.get("SMOKING_PI_VERSION") or "").strip().lstrip("v") or "dev"
    return value if _VERSION.fullmatch(value) else "unknown"


def enabled_profiles(env: dict[str, str] | None = None) -> tuple[str, ...]:
    env = os.environ if env is None else env
    out: list[str] = []
    for p in (env.get("COMPOSE_PROFILES") or "").split(","):
        p = p.strip()
        if re.fullmatch(protocol.TOKEN_PATTERN, p, re.ASCII) and p not in out:
            out.append(p)
    return tuple(out[:64])


# ---------------------------------------------------------------------------
# What the files say
# ---------------------------------------------------------------------------


@dataclass
class Local:
    """The node's state as its files say, before anything is sent."""

    state: str
    line: str
    problems: list[str] = field(default_factory=list)
    enrollment: dict = field(default_factory=dict)
    endpoints: protocol.LeadEndpoints | None = None
    creds: nodestate.Credentials | None = None


def assess(cfg: settings.Settings, paths: NodePaths, now: datetime) -> Local:
    read = statefile.read_object(paths.enrollment)
    enrollment: dict = read if isinstance(read, dict) else {}
    problems = list(cfg.problems)
    present = read != statefile.ABSENT
    who = f"node {cfg.node_id} ({cfg.node_name}, site {cfg.site_name})"
    if read == statefile.CORRUPT or (
            present and not settings.valid_node_id(str(enrollment.get("node_id", "")))):
        problems.append("enrollment.json is unreadable, not a JSON object, or has no "
                        "valid node_id")
        return Local("state_corrupt",
                     "fleet agent: the enrollment file is corrupt; nothing is sent, and the "
                     "node will not enroll over it ('smoking-pi fleet leave --force' clears "
                     "it). Idle.", problems)
    if present and enrollment["node_id"] != cfg.node_id:
        problems.append("enrollment.json was made for another node id than FLEET_NODE_ID")
        return Local("identity_mismatch",
                     f"fleet agent: enrolled as node {enrollment['node_id']}, but "
                     f"FLEET_NODE_ID is {cfg.node_id or 'empty'} (an older env file restored "
                     "beside this agent's volume?); nothing is sent. Idle.", problems)
    if not cfg.has_identity:
        return Local("no_identity",
                     "fleet agent: no node id (FLEET_NODE_ID is empty or invalid); "
                     "run 'smoking-pi fleet status' on the host to create one. Idle.", problems)
    if not present:
        return Local("not_enrolled",
                     f"fleet agent: {who} is not enrolled; nothing is sent. "
                     "'smoking-pi fleet join' joins a fleet. Idle.", problems)
    fleet_id = str(enrollment.get("fleet_id", ""))
    revoked = enrollment.get("revoked")
    if isinstance(revoked, dict):
        return Local("revoked",
                     f"fleet agent: the lead revoked {who} from fleet {fleet_id} "
                     f"({revoked.get('at', '?')}); nothing is sent again, and the node keeps "
                     "measuring on its own. 'smoking-pi fleet leave' clears the enrollment.",
                     problems, enrollment)
    try:
        endpoints = nodestate.lead_endpoints(enrollment)
        if not protocol.valid_uuid(fleet_id):
            raise protocol.ValidationError(["fleet_id: malformed"])
        creds = nodestate.load_credentials(paths, cfg.node_id,
                                           str(enrollment.get("root_sha256", "")))
    except protocol.ValidationError:
        problems.append("enrollment.json has no valid fleet_id or lead list")
        creds, endpoints = None, None
    except nodestate.CredentialError as err:
        problems.append(f"credentials: {err.reason}")
        creds, endpoints = None, None
    if creds is None:
        return Local("state_corrupt",
                     f"fleet agent: enrolled in fleet {fleet_id}, but the enrollment or its "
                     "credentials cannot be used; nothing is sent ('smoking-pi fleet leave "
                     "--force', then a new join). Idle.", problems, enrollment)
    if now >= creds.not_after:
        return Local("cert_expired",
                     f"fleet agent: this node's certificate expired on {iso(creds.not_after)} "
                     "(no lead answered while it could renew); nothing is sent. Re-join: "
                     "'smoking-pi fleet leave --force', then 'smoking-pi fleet join' with a "
                     "new join string.", problems, enrollment, endpoints, creds)
    return Local("enrolled",
                 f"fleet agent: {who} is enrolled in fleet {fleet_id}; heartbeats go to "
                 f"{endpoints.current}.", problems, enrollment, endpoints, creds)


def describe(cfg: settings.Settings, paths=None, now: datetime | None = None
             ) -> tuple[dict, str]:
    """The status report and the one log line, from settings and the state
    dir alone (no runtime: see :meth:`Agent.report`)."""
    local = assess(cfg, paths or node_paths(), now or datetime.now(timezone.utc))
    return _report(cfg, local), local.line


def _report(cfg: settings.Settings, local: Local, **runtime: Any) -> dict:
    enrolled = local.state in ("enrolled", "stopped", "cert_expired", "revoked")
    e = local.enrollment if enrolled else {}
    endpoints = local.endpoints
    store = e.get("store") if isinstance(e.get("store"), dict) else None
    revoked = e.get("revoked") if isinstance(e.get("revoked"), dict) else None
    alerts = e.get("lead_alerts") if isinstance(e.get("lead_alerts"), bool) else None
    values = dict(
        role="agent", state=local.state, node_id=cfg.node_id or None,
        node_name=cfg.node_name, site_name=cfg.site_name,
        lead_urls=list(endpoints.urls) if endpoints else list(cfg.lead_urls),
        enrolled=enrolled, fleet_id=e.get("fleet_id") if enrolled else None,
        site_id=e.get("site_id") if enrolled else None,
        problems=local.problems,
        cert_not_after=iso(local.creds.not_after) if local.creds else None,
        renew_after=iso(local.creds.renew_after()) if local.creds else None,
        revoked_at=revoked.get("at") if revoked else None,
        store_received=bool(store),
        # What the last lead that answered said about alerting for this
        # probe while it keeps no store; null until one has answered.
        lead_alerts=alerts,
        data=_data_facts(store),
        lead_link=("idle" if local.state in ("no_identity", "not_enrolled")
                else "ok" if local.state == "enrolled" else "failing"),
    )
    values.update(runtime)
    return status.snapshot(**values)


def _data_facts(store: dict | None) -> dict:
    """The store as the enrollment says (no token); the agent adds the
    live facts (replication, seed, forwarder) in :meth:`Agent.report`."""
    return {"store_id": store.get("store_id") if store else None,
            "store_url": store.get("url") if store else None,
            "bucket_name": store.get("bucket_name") if store else None,
            "applied": bool(store.get("applied")) if store else False,
            "applied_at": store.get("applied_at") if store else None,
            "local": bool(store.get("local")) if store else False}


# ---------------------------------------------------------------------------
# The agent
# ---------------------------------------------------------------------------


def _same_url(a: str, b: str) -> bool:
    from urllib.parse import urlsplit

    def norm(u: str) -> tuple:
        # Scheme and host in any case, the scheme's default port written or
        # not, a trailing slash or not: lenient only toward the same lead.
        p = urlsplit(u.strip())
        scheme = p.scheme.lower()
        port = p.port or {"https": 443, "http": 80}.get(scheme)
        return (scheme, (p.hostname or "").lower(), port, p.path.rstrip("/"))
    try:
        return norm(a) == norm(b)
    except ValueError:
        return a.rstrip("/") == b.rstrip("/")


@dataclass
class Outcome:
    """How one exchange with the leads ended."""

    kind: str  # ok, unreachable, backoff, stop, revoked
    url: str | None = None
    response: Any = None
    code: str | None = None
    retry_after: int | None = None
    #: Leads refused because their certificate is not one the lead list
    #: names (transport ``not_pinned``): said in `fleet status`.
    not_pinned: tuple = ()
    #: Leads, not the current one, whose refusal was not acted on (their
    #: URL and code): said in `fleet status`.
    refused_by: tuple = ()


class Agent:
    def __init__(self, cfg: settings.Settings, paths: NodePaths | None = None,
                 transport: Transport | None = None, clock: Callable[[], float] = time.time,
                 rng: random.Random | None = None, env: dict[str, str] | None = None,
                 influx_http=None, upstream: forwarder.Upstream | None = None,
                 seed_sleep: Callable[[float], bool] | None = None):
        self.cfg = cfg
        self.paths = paths or node_paths()
        self.transport = transport or HttpsTransport()
        self.clock = clock
        self.rng = rng or random.Random()
        self.version = software_version(env)
        self.profiles = enabled_profiles(env)
        self.instance_id = protocol.new_instance_id()
        self.started = clock()
        self.local: Local | None = None
        self.in_use: str | None = None
        self.last_ok: float | None = None
        self.next_attempt: float | None = None
        self.interval: int | None = None
        self.backoff = 0.0
        self.failures = 0
        self.last_error: str | None = None
        self.pending: list[protocol.DirectiveResult] = []
        self.stopped_until: float | None = None
        self.stop_code: str | None = None
        self.renew_retry_at = 0.0
        #: The last failed renewal, until one succeeds: when, its error id
        #: (the log line that says why carries it) and what failed. The
        #: doctor's fleet-probe-renewal check names it.
        self.renew_error: dict[str, str] | None = None
        self._said: dict[str, float] = {}
        self._state_said: str | None = None
        self._skew_said = False
        # The data plane. ``_route`` is replaced, never mutated: the
        # forwarder thread reads it without a lock.
        self.data = settings.load_data(os.environ if env is None else env)
        self._route: Route | Nowhere = Nowhere("the fleet agent is starting")
        self.plane: dataplane.DataPlane | None = None
        # The lead refused this node's writes ('revoked', 'unauthenticated'):
        # set by the forwarder thread, read by the loop (a plain attribute).
        self.refused: str | None = None
        # The lead's InfluxDB refused the write token or bucket (401/403/404):
        # set by the forwarder thread; the heartbeat then reports no store,
        # which makes the lead send a fresh token (repoint_store).
        self.token_refused: int | None = None
        self.forwarder = forwarder.Forwarder(lambda: self._route, upstream, clock,
                                             self._writes_refused, self._token_refused)
        self.seeder = None
        self.reconciler: reconcile.Reconciler | None = None
        self.shipper = None
        #: A second shipper on a host that keeps a store: it sends what a
        #: stint with no store left in the spool, beside the replication,
        #: and idles once the spool is empty (fleet/shipper.py). None when
        #: this host has no data plane at all.
        self.leftover = None
        #: Whether the lead says when a loss episode is under way here, as
        #: its last answer had it (`fleet status`: episode traces). None
        #: before an answer, with a store, or with no path meter to tell.
        self.episodes_told: bool | None = None
        if self.data.capable and self.data.spool:
            from .shipper import Shipper, SpoolVerifier
            self.shipper = Shipper(self.data.spool_path, self.forwarder,
                                   self.paths.store_token, clock)
            self.reconciler = SpoolVerifier(
                self.shipper.stats, clock,
                lambda store_id: nodestate.unmet_until(self.local.enrollment, store_id))
        elif self.data.capable:
            from .shipper import Shipper
            self.leftover = Shipper(self.data.spool_path, self.forwarder,
                                    self.paths.store_token, clock, leftover=True)
            influx = Influx(self.data.influx_url, self.data.token, self.data.org,
                            self.data.bucket, influx_http)
            self.plane = dataplane.DataPlane(self.data, influx, clock)
            from .seed import Seeder
            self.seeder = Seeder(self.paths, influx, self.forwarder,
                                 self.data.seed_bytes_per_second, clock, seed_sleep)
            # Verifying the lead's copy, on the seed's thread (fleet/reconcile.py).
            self.reconciler = reconcile.Reconciler(
                self.paths, lambda start, stop: _count_local(influx, start, stop),
                self.seeder.repair_window, self.data.seed_bytes_per_second, clock,
                wake=self.seeder.wake, timings=reconcile.load_timings(env))
            self.seeder.reconciler = self.reconciler
        self.data_retry_at = 0.0
        self.data_error: str | None = None
        # Whether the node's InfluxDB answered anything since this start
        # (even an error), and the attempts that found it not answering
        # before: the startup backoff (DATA_START_RETRY_SECONDS).
        self.influx_answered = False
        self.influx_start_failures = 0
        self.replication = None  # influx.Replication, last looked at
        self.replication_at: float | None = None  # when
        self.verified = False  # the replication was seen as applied, this run

    # -- logging, once per change ------------------------------------------------

    def _say(self, kind: str, fmt: str, *args: Any, level: int = logging.WARNING) -> None:
        now = self.clock()
        if kind in self._said and now - self._said[kind] < RELOG_SECONDS:
            return
        if len(self._said) >= 64:  # bounded, whatever the leads do
            self._said.clear()
        self._said[kind] = now
        log.log(level, fmt, *args)

    def _note_state(self, local: Local) -> None:
        if local.state != self._state_said:
            self._state_said = local.state
            # The settings' own problems were logged once at start.
            for problem in local.problems[len(self.cfg.problems):]:
                log.warning("problem: %s", problem)
            log.info("%s", local.line)

    # -- the loop ----------------------------------------------------------------

    def tick(self) -> tuple[dict, float]:
        """One turn for runner.loop: never raises."""
        try:
            delay = self.step()
        except Exception as err:  # the agent must never crash-loop
            error_id = protocol.new_error_id()
            tb = err.__traceback__
            while tb is not None and tb.tb_next is not None:
                tb = tb.tb_next
            where = (f"{os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}"
                     if tb is not None else "?")
            log.error("unexpected %s at %s (error id %s); trying again later",
                      type(err).__name__, where, error_id)
            self.last_error = f"unexpected error (error id {error_id})"
            delay = self._next_backoff()
            self.next_attempt = self.clock() + delay
        return self.report(), delay

    def step(self) -> float:
        """Do what is due; return the seconds until something is due again."""
        now = self.clock()
        try:
            done = nodestate.finish_renewal(self.paths)
            if done:
                log.info("an interrupted certificate renewal was %s", done)
        except OSError as err:
            log.warning("cannot finish an interrupted renewal (%s)", type(err).__name__)
        local = assess(self.cfg, self.paths, self._dt(now))
        self.local = local
        self._note_state(local)
        self.data_step(now)
        if local.state != "enrolled":
            return status.TICK_SECONDS
        if self.stopped_until is not None:
            if now < self.stopped_until:
                return min(status.TICK_SECONDS, self.stopped_until - now)
            self.stopped_until = self.stop_code = None
        if self.next_attempt is None:
            self.next_attempt = self._first_heartbeat(local, now)
        if self.refused is not None and self.failures == 0:
            self.next_attempt = min(self.next_attempt, now)
        if now >= self.next_attempt:
            self._heartbeat(local, now)
        local = self.local
        if (local.state == "enrolled" and self.stopped_until is None
                and self.last_ok is not None and now >= self.renew_retry_at
                and local.creds is not None and self._dt(now) >= local.creds.renew_after()):
            log.info("the certificate is two thirds through its life (expires %s): renewing",
                     iso(local.creds.not_after))
            self._renew(local, now)
        due = self.stopped_until if self.stopped_until is not None else self.next_attempt
        if not self.influx_answered and self.data_retry_at > self.clock():
            # The startup backoff: wake for the next try at InfluxDB. Only
            # while that try is ahead: data_step may return before trying
            # (writes refused, no store yet), and a past retry time must not
            # turn the minute's tick into one a second.
            due = min(due, self.data_retry_at)
        return max(1.0, min(status.TICK_SECONDS, due - self.clock()))

    def report(self) -> dict:
        local = self.local or assess(self.cfg, self.paths, self._dt(self.clock()))
        state = "stopped" if (local.state == "enrolled" and self.stopped_until) else local.state
        shown = Local(state, local.line, local.problems, local.enrollment, local.endpoints,
                      local.creds)
        runtime: dict[str, Any] = {}
        data = _data_facts(local.enrollment.get("store")
                           if isinstance(local.enrollment.get("store"), dict) else None)
        data.update(self.data_report())
        runtime["data"] = data
        if local.state == "enrolled":
            now = self.clock()
            ref = self.last_ok if self.last_ok is not None else self.started
            grace = max(FAILING_AFTER_SECONDS,
                        3 * (self.interval or protocol.HEARTBEAT_DEFAULT))
            healthy = self.stopped_until is None and now - ref <= grace
            runtime.update(
                lead_link="ok" if healthy else "failing",
                lead_in_use=self.in_use,
                last_heartbeat=iso(self.last_ok) if self.last_ok is not None else None,
                next_heartbeat=(iso(self.stopped_until or self.next_attempt)
                                if (self.stopped_until or self.next_attempt) else None),
                failures=self.failures,
                last_error=self.last_error,
                renew_error=self.renew_error,
                episodes_told=self.episodes_told,
                detail=(f"stopped by the lead's '{self.stop_code}' answer; tries again at "
                        f"{iso(self.stopped_until)} or when the agent restarts"
                        if self.stopped_until else None),
            )
        else:
            runtime.update(detail=local.line)
        return _report(self.cfg, shown, **runtime)

    def _dt(self, ts: float) -> datetime:
        return datetime.fromtimestamp(ts, timezone.utc)

    def _first_heartbeat(self, local: Local, now: float) -> float:
        interval = local.enrollment.get("heartbeat_interval")
        if (isinstance(interval, int)
                and protocol.HEARTBEAT_MIN <= interval <= protocol.HEARTBEAT_MAX):
            self.interval = interval
            try:
                enrolled = protocol.parse_time(
                    str(local.enrollment.get("enrolled_at"))).timestamp()
                return max(now, min(enrolled + interval, now + interval))
            except ValueError:
                pass
        return now

    def _next_backoff(self) -> float:
        self.backoff = (protocol.BACKOFF_MIN if not self.backoff
                        else min(self.backoff * 2, protocol.BACKOFF_MAX))
        return self.backoff * self.rng.uniform(0.8, 1.2)

    # -- talking to the leads ----------------------------------------------------

    def lead_order(self, endpoints: protocol.LeadEndpoints) -> list[str]:
        """The lead that answered last (if still listed), the list's
        ``current``, the rest of the list, then FLEET_LEAD_URLS entries the
        list lacks (an operator's way in when every lead moved)."""
        order: list[str] = []
        first = [self.in_use] if self.in_use in endpoints.urls else []
        for url in [*first, endpoints.current, *endpoints.urls, *self.cfg.lead_urls]:
            if url and url not in order:
                order.append(url)
        return order

    def _tls(self) -> Tls:
        """The node's mTLS, pinned to the lead list's intermediates when it
        has them (a list from a lead older than the roster has none)."""
        endpoints = self.local.endpoints if self.local is not None else None
        pins = tuple(endpoints.lead_intermediates) if endpoints is not None else ()
        return Tls(root=self.paths.root_cert, chain=self.paths.chain, key=self.paths.key,
                   pins=pins)

    def exchange(self, route: str, message: Any, response_cls: type) -> Outcome:
        """Send to each lead in order until one answers what the protocol
        says to act on. Never raises for a lead's behavior."""
        assert self.local is not None and self.local.endpoints is not None
        leads = self.lead_order(self.local.endpoints)
        renegotiated = False
        restarts = 0
        unpinned: list[str] = []
        refused_by: list[str] = []
        i = 0
        while i < len(leads):
            url = leads[i]
            try:
                resp = lead_call(self.transport, url, "POST", route, message, response_cls,
                                 self._tls())
                return Outcome("ok", url=url, response=resp)
            except TransportError as err:
                if err.reason == "not_pinned":
                    unpinned.append(url)
                    self._say(f"unreachable:{url}:{err.reason}",
                              "lead %s presented a certificate the lead list does not name "
                              "(not one of this fleet's current leads); not used",
                              url, level=logging.ERROR)
                else:
                    self._say(f"unreachable:{url}:{err.reason}",
                              "lead %s did not answer (%s)", url, err.reason)
            except BadAnswer as err:
                self._say(f"bad:{url}", "lead %s answered outside the protocol: %s",
                          url, "; ".join(err.reasons[:5]))
            except LeadError as err:
                code, body = err.code, err.body
                action = protocol.agent_action(code)
                if action == "stop" and not self._is_current(url):
                    # A lead the list does not name as the current one (a
                    # standby, a retired lead, a lead back from away that
                    # does not know this node's renewed certificate): its
                    # word stops nothing. The next lead is tried, and the
                    # node keeps its normal cadence; only the current lead
                    # stops it (docs/fleet.md, "A probe went silent").
                    refused_by.append(f"{url} ('{code}')")
                    self._say(f"refused:{url}:{code}",
                              "lead %s answered '%s', but it is not the lead this node's "
                              "list names as current: its answer stops nothing; the next "
                              "lead is tried", url, code, level=logging.WARNING)
                    i += 1
                    continue
                if code == "revoked":
                    return Outcome("revoked", url=url, code=code)
                if action == "next_lead":
                    if (body is not None and body.lead_endpoints is not None and restarts < 3
                            and self._take_endpoints(body.lead_endpoints)):
                        restarts += 1
                        leads, i = self.lead_order(self.local.endpoints), 0
                        continue
                elif action == "backoff":
                    return Outcome("backoff", url=url, code=code,
                                   retry_after=body.retry_after if body else None)
                elif (action == "renegotiate" and not renegotiated and body is not None
                      and protocol.negotiate(body.supported_min or 0, body.supported_max or 0)
                      is not None):
                    renegotiated = True
                    continue
                else:
                    return Outcome("stop", url=url, code=code)
            i += 1
        return Outcome("unreachable", not_pinned=tuple(unpinned), refused_by=tuple(refused_by))

    def _is_current(self, url: str) -> bool:
        """Whether ``url`` is the lead this node's held list names as current,
        compared as URLs: scheme and host in any case, a trailing slash or
        not. (The list's URLs are the ones lead_order tries, so they match
        as written; this only keeps a case or slash from turning the
        current lead's refusal into 'another lead's'.)"""
        held = self.local.endpoints if self.local is not None else None
        return held is not None and _same_url(url, held.current)

    def _take_endpoints(self, new: protocol.LeadEndpoints) -> bool:
        """Replace the lead list durably if ``new`` has a higher epoch."""
        assert self.local is not None and self.local.endpoints is not None
        if new.epoch <= self.local.endpoints.epoch:
            return False
        enrollment = dict(self.local.enrollment, lead_endpoints=nodestate.endpoints_dict(new))
        nodestate.write_enrollment(self.paths, enrollment)
        self.local.enrollment, self.local.endpoints = enrollment, new
        self.in_use = None
        log.info("lead list replaced (epoch %d): current %s, %d endpoint(s)",
                 new.epoch, new.current, len(new.urls))
        return True

    def _heartbeat(self, local: Local, now: float) -> None:
        assert local.endpoints is not None
        message = protocol.HeartbeatRequest(
            protocol=protocol.PROTOCOL_MAX, protocol_min=protocol.PROTOCOL_MIN,
            node_id=self.cfg.node_id, instance_id=self.instance_id, sent_at=iso(now),
            lead_epoch=local.endpoints.epoch, lead_id=local.endpoints.lead_id,
            inventory=self.inventory(),
            directive_results=tuple(self.pending), **self.data_heartbeat())
        out = self.exchange("/fleet/heartbeat", message, protocol.HeartbeatResponse)
        if out.kind == "ok":
            resp: protocol.HeartbeatResponse = out.response
            if self.failures:
                log.info("heartbeat to %s answered again, after %d failed attempt(s)",
                         out.url, self.failures)
            elif self.last_ok is None:
                log.info("first heartbeat answered by %s", out.url)
            self._said.clear()
            self.in_use, self.last_ok, self.failures = out.url, self.clock(), 0
            self.backoff, self.last_error = 0.0, None
            self.interval = resp.next_heartbeat
            self.next_attempt = self.clock() + resp.next_heartbeat
            self.pending = []
            if self.plane is not None:
                self.plane.acknowledged()
            if self.shipper is not None:
                self.shipper.acknowledged()
            self._check_skew(resp.server_time)
            self._keep_lead_alerts(resp)
            self._tell_pathmeter(resp)
            refused, self.refused = self.refused, None
            self.apply(resp)
            if refused is not None and self.local is not None and (
                    self.local.state == "enrolled"):
                log.warning("the lead refused this node's writes ('%s') but its heartbeat "
                            "was answered; writes resume", refused)
                self.data_step(self.clock())
            return
        if self.reconciler is not None:
            self.reconciler.unsent(message.reconcile)
        self._failed(out, "heartbeat")

    def _failed(self, out: Outcome, what: str) -> None:
        now = self.clock()
        if out.kind == "revoked":
            self.revoke("revoked", now)
            return
        if out.kind == "stop":
            self.stopped_until = now + STOP_RETRY_SECONDS
            self.stop_code = out.code
            self.last_error = f"{what}: the lead answered '{out.code}'"
            log.error("%s: the lead at %s answered '%s'; nothing is sent until %s (or an "
                      "agent restart). See 'smoking-pi fleet status'.", what, out.url, out.code,
                      iso(self.stopped_until))
            return
        self.failures += 1
        delay = self._next_backoff()
        if out.kind == "backoff":
            delay = max(delay, float(out.retry_after or 0))
            self.in_use = out.url  # the protocol says: retry the same lead
            self.last_error = f"{what}: the lead answered '{out.code}'"
        elif out.not_pinned:
            self.last_error = (
                f"{what}: no lead answered as one of this fleet's current leads: "
                f"{', '.join(out.not_pinned)} presented a certificate the lead list does not "
                "name (a former lead, or something else at its address); the probe keeps "
                "trying the others (docs/fleet.md, \"A probe went silent\")")
        elif out.refused_by:
            self.last_error = (
                f"{what}: no lead answered; {', '.join(out.refused_by)} refused this node, "
                "but is not the lead its list names as current, so that stops nothing: the "
                "probe keeps trying, and resumes as soon as its current lead answers "
                "(docs/fleet.md, \"A probe went silent\")")
        else:
            self.last_error = f"{what}: no lead answered"
        self.next_attempt = now + delay
        self._say(f"failed:{what}:{out.kind}",
                  "%s failed (%s); next attempt in %d s. The node measures as usual.",
                  what, self.last_error, int(delay))

    def _keep_lead_alerts(self, resp: protocol.HeartbeatResponse) -> None:
        """Keep what the lead answered about alerting for a probe that keeps
        no store (``lead_alerts`` in the enrollment, and in `fleet status`).

        A lead that predates the field says nothing, which is a no; so the
        answer of whichever lead is answering now replaces the last one.
        Written only when it changed (a heartbeat a minute costs no
        SD-card write), and never a reason to fail a heartbeat."""
        local = self.local
        assert local is not None
        answered = bool(resp.lead_alerts)
        if local.enrollment.get("lead_alerts") is answered:
            return
        kept = dict(local.enrollment, lead_alerts=answered)
        try:
            nodestate.write_enrollment(self.paths, kept)
        except OSError as err:
            self._say("lead-alerts", "cannot record whether the lead alerts for this probe "
                      "(%s); it keeps measuring and sending as usual", type(err).__name__)
            return
        local.enrollment = kept
        log.info("the lead %s for this probe while it keeps no store",
                 "alerts" if answered else "does not alert")

    def _tell_pathmeter(self, resp: protocol.HeartbeatResponse) -> None:
        """Leave what the lead says of a loss episode here for the path
        meter, on a probe with no store that runs one. Never a reason to
        fail a heartbeat: untold, the path meter only makes its hourly
        traces."""
        if self.shipper is None or "pathmeter" not in self.profiles:
            return
        episode = resp.loss_episode
        since = (protocol.parse_time(episode.since).timestamp()
                 if episode is not None and episode.since else None)
        try:
            episode_request.put(self.data.spool_path, episode is not None, since, self.clock())
        except (OSError, sqlite3.Error) as err:
            self._say("episode-request", "cannot tell the path meter about loss episodes "
                      "(%s); it keeps its hourly traces", type(err).__name__)
            return
        self.episodes_told = episode is not None

    def _check_skew(self, server_time: str) -> None:
        try:
            skew = protocol.parse_time(server_time).timestamp() - self.clock()
        except ValueError:
            return
        if abs(skew) > 60 and not self._skew_said:
            self._skew_said = True
            log.warning("this node's clock differs from the lead's by %d s; certificates "
                        "and timestamps depend on it", int(skew))

    def inventory(self) -> protocol.Inventory:
        caps = tuple(c for c in ("influxdb", "clickhouse") if c in self.profiles)
        if self.data.capable and self.data.spool:
            # No local history to seed from; and no InfluxDB, so no alerter
            # of its own can run here: the lead alerts for it
            # (alerter/fleet_nodes.py). Said, never guessed from silence.
            caps += ("replication", "reconcile", "alerts_by_lead")
        elif self.data.capable:
            caps += ("replication", "seed", "reconcile")
        return protocol.Inventory(node_name=self.cfg.node_name, site_name=self.cfg.site_name,
                                  version=self.version, edition=EDITION,
                                  profiles=self.profiles, capabilities=caps)

    # -- directives --------------------------------------------------------------

    def _result(self, directive_id: str, outcome: str, error_id: str | None = None) -> None:
        self.pending.append(protocol.DirectiveResult(id=directive_id, status=outcome,
                                                     error_id=error_id))
        del self.pending[:-MAX_PENDING_RESULTS]

    def apply(self, resp: protocol.HeartbeatResponse) -> None:
        """The response's directives, in order; ``revoked`` overrides the rest."""
        for bad in resp.malformed:
            log.warning("directive #%d dropped (no usable id; a lead bug): %s",
                        bad.index, "; ".join(bad.reasons))
        for d in resp.directives:
            if isinstance(d, protocol.Revoked):
                self.revoke(d.reason, self.clock())
                return
        for d in resp.directives:
            try:
                self._apply_one(d)
            except OSError as err:
                error_id = protocol.new_error_id()
                log.error("directive %s could not be kept (%s, error id %s)",
                          d.id, type(err).__name__, error_id)
                self._result(d.id, "failed", error_id)

    def _apply_one(self, d: Any) -> None:
        local = self.local
        assert local is not None
        if isinstance(d, protocol.UnknownDirective):
            log.info("directive %s of unknown type '%s' ignored (this agent is older than "
                     "the lead)", d.id, d.type)
            self._result(d.id, "ignored")
        elif isinstance(d, protocol.InvalidDirective):
            log.warning("directive %s ('%s') is invalid: %s", d.id, d.type or "?",
                        "; ".join(d.reasons[:5]))
            self._result(d.id, "invalid")
        elif isinstance(d, protocol.SetLeadEndpoints):
            taken = self._take_endpoints(d.lead_endpoints)
            if not taken:
                log.info("directive %s: lead list epoch %d not above the one held; ignored",
                         d.id, d.lead_endpoints.epoch)
            self._result(d.id, "done" if taken else "ignored")
        elif isinstance(d, protocol.RenewNow):
            now = self.clock()
            if now < self.renew_retry_at:
                # A renewal failed less than RENEW_RETRY_SECONDS ago: the
                # lead asking again does not make a new key and a new
                # request on every heartbeat.
                self._say("renew-gated", "directive %s: a renewal failed recently; the next "
                          "attempt is at %s", d.id, iso(self.renew_retry_at),
                          level=logging.INFO)
                self._result(d.id, "failed")
                return
            log.info("directive %s: renewing the certificate now", d.id)
            ok, error_id = self._renew(local, now)
            self._result(d.id, "done" if ok else "failed", error_id)
        elif isinstance(d, protocol.RepointStore):
            # Kept first (token in its 0600 file), then applied in place:
            # the queue moves with the replication (fleet/dataplane.py).
            kept = nodestate.save_store(self.paths, local.enrollment, d.store,
                                        iso(self.clock()))
            if kept is not local.enrollment:
                local.enrollment = kept
                nodestate.write_enrollment(self.paths, kept)
                self.verified = False
            if self.plane is None and self.shipper is None:
                log.info("directive %s: store %s kept, not applied (%s)", d.id,
                         d.store.store_id, self.data.why_not)
                self._result(d.id, "ignored")
                return
            log.info("directive %s: %s to store %s from now on", d.id,
                     "shipping the spool" if self.shipper is not None else "replicating",
                     d.store.store_id)
            ok, error_id = self.apply_store(self.clock(), force=True)
            if ok:
                self.token_refused = None  # a new token: writes resume
            self._result(d.id, "done" if ok else "failed", error_id)
        elif isinstance(d, protocol.StartSeed):
            kept = nodestate.save_seed(
                local.enrollment, protocol.encode(d), iso(self.clock()),
                unmet_by=self._replicating_to() if self.shipper is not None else None)
            if kept is not local.enrollment:
                local.enrollment = kept
                nodestate.write_enrollment(self.paths, kept)
            if self.seeder is None:
                log.info("directive %s: history seed not run (%s)", d.id,
                         self.data.why_not or "this node keeps no history to copy")
                self._result(d.id, "ignored")
                return
            self.seeder.request(d)
            self._result(d.id, "done")
        elif isinstance(d, protocol.Reconcile):
            if self.reconciler is None:
                self._result(d.id, "ignored")
                return
            applied = self._replicating_to()
            self._result(d.id, "done" if self.reconciler.configure(d, applied) else "ignored")
        else:  # a type DIRECTIVES knows but this agent does not handle
            self._result(d.id, "ignored")

    def revoke(self, reason: str, now: float) -> None:
        """Stop for good. The enrollment says so (only a new join undoes
        it); the node's measurements are untouched."""
        local = self.local
        assert local is not None
        enrollment = dict(local.enrollment, revoked={"at": iso(now), "reason": reason})
        try:
            nodestate.write_enrollment(self.paths, enrollment)
        except OSError as err:
            log.error("cannot record the revocation (%s); stopping anyway",
                      type(err).__name__)
        log.error("the lead revoked this node (%s): nothing is sent again. The node keeps "
                  "measuring on its own; 'smoking-pi fleet leave' clears the enrollment.",
                  reason)
        self.local = assess(self.cfg, self.paths, self._dt(now))
        if self.local.state != "revoked":  # the file could not be written
            self.local = Local("revoked", "fleet agent: revoked by the lead; nothing is sent "
                               "again. 'smoking-pi fleet leave' clears the enrollment.",
                               local.problems, enrollment, local.endpoints, local.creds)
        self._state_said = "revoked"
        self.pending = []
        self._route = Nowhere("this node was revoked from its fleet")
        self.data_retry_at = 0.0
        self.data_step(now)

    # -- the data plane ----------------------------------------------------------

    def _token_refused(self, status: int) -> None:
        """From the forwarder thread: the lead's InfluxDB does not take this
        node's token or bucket. Writes stay queued; the next heartbeat
        reports no store, so the lead issues a new token."""
        self.token_refused = status

    def _writes_refused(self, code: str) -> None:
        """From the forwarder thread: the lead says this node may not write.
        Writes stay queued, and the next turn heartbeats at once to learn
        why (a revocation then stops the replication)."""
        self.refused = code
        self._route = Nowhere(f"the lead refused this node's writes ('{code}')")

    def _data_failed(self, what: str, err: InfluxError, now: float) -> str:
        error_id = protocol.new_error_id()
        self.data_error = f"{what}: {err.reason} (error id {error_id})"
        # An HTTP status means it answered (an error is an answer). Status 0
        # is "no answer", but also an answer that could not be used (cut, not
        # JSON, no such organization): a misconfiguration then walks the
        # startup backoff 5 s ... 300 s before settling on the usual 5 min,
        # a few extra tries and log lines, no harm.
        if err.status:
            self.influx_answered = True
        if not self.influx_answered:
            # Not answered once since the agent started: it is most likely
            # still starting, so try again soon (5 s, 10 s, 20 s...).
            wait = min(DATA_RETRY_SECONDS,
                       DATA_START_RETRY_SECONDS * 2 ** min(self.influx_start_failures, 16))
            self.influx_start_failures += 1
            self.data_retry_at = now + wait
            self._say(f"data-start:{what}", "%s: the node's InfluxDB does not answer yet (it "
                      "may be starting); trying again in %d s, then less and less often, up "
                      "to every %d min (error id %s)", what, wait, DATA_RETRY_SECONDS // 60,
                      error_id, level=logging.INFO)
            return error_id
        self.data_retry_at = now + DATA_RETRY_SECONDS
        self._say(f"data:{what}:{err.reason}", "%s failed: %s (error id %s); trying again in "
                  "%d min. The node measures as usual.", what, err.reason, error_id,
                  DATA_RETRY_SECONDS // 60)
        return error_id

    def data_step(self, now: float) -> None:
        """Bring the replication in line with the enrollment, look at it,
        and give the forwarder its route. Never raises for InfluxDB."""
        local = self.local
        if local is None or (self.plane is None and self.shipper is None):
            self._route = Nowhere(self.data.why_not or "the fleet agent is starting")
            return
        if local.state == "revoked":
            self._route = Nowhere("this node was revoked from its fleet")
            if self.plane is None:
                return  # a spool: nothing to tear down, and every row stays on this node
            if not local.enrollment.get("data_stopped") and now >= self.data_retry_at:
                try:
                    self.plane.teardown()
                except InfluxError as err:
                    self._data_failed("stopping the replication", err, now)
                    return
                self.influx_answered = True
                self.replication, self.data_error = None, None
                enrollment = dict(local.enrollment, data_stopped=iso(now))
                try:
                    nodestate.write_enrollment(self.paths, enrollment)
                    local.enrollment = enrollment
                except OSError:
                    pass  # done again at the next start: deleting is idempotent
                log.info("revoked: the replication to the fleet store is stopped and its "
                         "queue dropped; every measurement stays on this node")
            return
        if local.state not in ("enrolled", "stopped"):
            self._route = Nowhere({
                "cert_expired": "this node's fleet certificate expired",
            }.get(local.state, "this node is not in a fleet"))
            return
        if self.stopped_until is not None:
            self._route = Nowhere(f"the lead stopped this node ('{self.stop_code}')")
            return
        if self.refused is not None:
            self._route = Nowhere(f"the lead refused this node's writes ('{self.refused}')")
            return
        store = local.enrollment.get("store")
        if not isinstance(store, dict):
            self._route = Nowhere("the lead has named no store for this node yet")
            return
        if not (store.get("applied") and self.verified):
            if now < self.data_retry_at:
                self._route = Nowhere("the replication is not set up yet")
                return
            self.apply_store(now)
            store = local.enrollment.get("store")
            if not (isinstance(store, dict) and store.get("applied")):
                self._route = Nowhere("the replication is not set up yet")
                return
        if store.get("local"):
            self._route = Nowhere("the store is this node's own InfluxDB")
            return
        self._route = self._route_for(store, local)
        if self.plane is None:
            return  # the shipper sends the spool on its own thread
        try:
            self.replication = self.plane.look()
            self.replication_at = self.clock()
            self.influx_answered = True
            if self.reconciler is not None:
                rep = self.replication
                self.reconciler.note_queue(self.replication_at, rep.remaining_bytes
                                           if rep is not None and rep.remaining_known else None)
        except InfluxError as err:
            self._data_failed("reading the replication", err, now)
            return
        if self.replication is None:
            # Gone (a reset InfluxDB volume, a person): set it up again.
            log.warning("the fleet replication is missing on the node's InfluxDB; setting "
                        "it up again (anything it had queued is lost)")
            self.verified = False
            self.apply_store(now)

    def _route_for(self, store: dict, local: Local) -> Route:
        assert local.endpoints is not None
        return Route(targets=forwarder.store_targets(str(store["url"]),
                                                     self.lead_order(local.endpoints)),
                     tls=self._tls(), org_id=str(store["org_id"]),
                     bucket_id=str(store["bucket_id"]))

    def apply_store(self, now: float, force: bool = False) -> tuple[bool, str | None]:
        """Apply the enrollment's store to the node's InfluxDB (in place)
        and record it applied. (ok, error id)."""
        local = self.local
        assert local is not None and (self.plane is not None or self.shipper is not None)
        store = local.enrollment.get("store")
        if not isinstance(store, dict):
            return False, None
        if not force and now < self.data_retry_at:
            return False, None
        try:
            token = protocol.Secret(self.paths.store_token.read_text().strip())
        except OSError:
            error_id = protocol.new_error_id()
            self.data_error = f"the store's write token is missing (error id {error_id})"
            log.error("the store's write token file is missing (error id %s); the lead must "
                      "send the store again", error_id)
            self.data_retry_at = now + DATA_RETRY_SECONDS
            return False, error_id
        if self.plane is None:
            # A spool: nothing to set up on this node, only the token to hold.
            done = dataplane.Applied("spool")
        else:
            try:
                done = self.plane.apply(store, token)
            except InfluxError as err:
                return False, self._data_failed("setting up the replication", err, now)
        applied = dict(store, applied=True, applied_at=iso(now), local=done.kind == "local")
        enrollment = dict(local.enrollment, store=applied)
        enrollment.pop("data_stopped", None)
        try:
            if applied != store:
                nodestate.write_enrollment(self.paths, enrollment)
        except OSError as err:
            error_id = protocol.new_error_id()
            log.error("the replication is set up but cannot be recorded (%s, error id %s)",
                      type(err).__name__, error_id)
            return False, error_id
        local.enrollment = enrollment
        self.verified, self.data_error, self.data_retry_at = True, None, 0.0
        self.influx_answered = True
        if done.kind == "local":
            log.info("store %s is this node's own InfluxDB: nothing to replicate",
                     store.get("store_id"))
            self._route = Nowhere("the store is this node's own InfluxDB")
        elif self.plane is None:
            log.info("shipping the spool to store %s (%s)", store.get("store_id"),
                     store.get("bucket_name"))
            if self.shipper is not None:
                self.shipper.wake()  # a new store or token: send now
        elif done.kind != "unchanged" or force:
            log.info("replication to store %s (%s) %s; queue limit %d MiB",
                     store.get("store_id"), store.get("bucket_name"), done.kind,
                     self.plane.queue_bytes(store) >> 20)
        if done.kind != "local" and local.endpoints is not None:
            self._route = self._route_for(applied, local)
        return True, None

    def data_heartbeat(self) -> dict:
        """The heartbeat's store_id, replication and seed (absent: null)."""
        out: dict[str, Any] = {}
        local = self.local
        store = local.enrollment.get("store") if local is not None else None
        if ((self.plane is not None or self.shipper is not None) and isinstance(store, dict)
                and store.get("applied") and not store.get("local")
                and protocol.valid_uuid(str(store.get("store_id")))):
            if self.token_refused is None:
                out["store_id"] = store["store_id"]
            if self.shipper is not None:
                out["replication"] = self.shipper.replication_state(store["store_id"])
            elif self.replication is not None:
                out["replication"] = self.plane.state(store["store_id"], self.replication)
        if self.seeder is not None:
            seed = self.seeder.progress()
            if seed is not None:
                out["seed"] = seed
        if self.reconciler is not None:
            report = self.reconciler.report(self._replicating_to())
            if report is not None:
                out["reconcile"] = report
        return out

    def _replicating_to(self) -> str | None:
        """The store id this node's replication is applied to (not its own
        InfluxDB), else None."""
        local = self.local
        store = local.enrollment.get("store") if local is not None else None
        if ((self.plane is not None or self.shipper is not None) and isinstance(store, dict)
                and store.get("applied") and not store.get("local")
                and protocol.valid_uuid(str(store.get("store_id")))):
            return str(store["store_id"])
        return None

    def data_report(self) -> dict:
        """What `fleet status` shows of the data plane (no secret)."""
        out: dict[str, Any] = {"capable": self.data.capable, "why_not": self.data.why_not,
                               "error": self.data_error, "token_refused": self.token_refused,
                               "route": None if isinstance(self._route, Route)
                               else self._route.why}
        rep = self.replication
        if rep is not None and self.plane is not None:
            out["replication"] = {
                "remaining_bytes": rep.remaining_bytes, "max_queue_bytes": rep.max_queue_bytes,
                "latest_response_code": rep.latest_response_code,
                "latest_error": dataplane.clean_error(rep.latest_error),
                "queue_full": dataplane.queue_full(rep.remaining_bytes, rep.max_queue_bytes),
                "queue_full_last_at": (iso(self.plane.full_last_at)
                                       if self.plane.full_last_at else None),
                # Queued data that has not moved for STALL_SECONDS: nothing
                # reaches the lead (dataplane.DataPlane.stalled_since).
                "stalled_since": (iso(self.plane.stalled_since())
                                  if self.plane.stalled_since() else None),
                # InfluxDB is asked once a turn (at most a minute): this is
                # when, so `fleet status` never passes an old look for now.
                "as_of": iso(self.replication_at) if self.replication_at else None}
        out["forwarder"] = self.forwarder.stats.as_dict()
        for k in ("last_at", "last_refused_at", "last_accepted_at", "upstream_refused_at",
                  "rejected_last_at",
                  "last_local_at", "last_cut_at", "last_unreachable_at", "last_answer_at",
                  "last_saturated_at"):
            if out["forwarder"][k] is not None:
                out["forwarder"][k] = iso(out["forwarder"][k])
        out["forwarder"]["store_answered_at"] = {
            url: iso(t) for url, t in out["forwarder"]["store_answered_at"].items()}
        out["seed"] = self.seeder.facts() if self.seeder is not None else None
        if self.shipper is not None:
            spool = out["spool"] = self.shipper.facts()
            if "error" not in spool:
                # The queue `fleet status` shows, from the spool (the lines
                # a replication's would fill), so the command reads one shape.
                out["replication"] = {
                    "remaining_bytes": spool["pending_bytes"],
                    "max_queue_bytes": spool["max_bytes"],
                    "latest_response_code": spool["last_answer"] or 0,
                    "latest_error": spool["waiting_because"],
                    "queue_full": dataplane.queue_full(spool["pending_bytes"],
                                                       spool["max_bytes"]),
                    "queue_full_last_at": spool["last_refused"],
                    "stalled_since": spool["stalled_since"], "as_of": iso(self.clock())}
        if self.leftover is not None:
            # A host with a store of its own: the spool is reported only
            # while it still holds something, so a host that never ran
            # without a store says nothing about it, as before. The
            # replication above stays this host's queue: these rows are the
            # tail of an older stint, not what it measures now.
            spool = self.leftover.facts()
            if spool.get("error") or spool.get("pending_rows") or spool.get("dead_rows"):
                out["spool"] = spool
        if out["seed"] is not None:
            out["seed"]["as_of"] = iso(self.clock())
        # Verifying the lead's copy: None until a lead asked for it (a lead
        # of an older release never does).
        rec = out["reconcile"] = (self.reconciler.facts() if self.reconciler is not None
                                  else None)
        if rec is not None and rec.get("spool") and self.local is not None:
            # The lead's copy starts after this probe joined: another lead
            # led then, and has what came before.
            joined = protocol.parse_time(self.local.enrollment["enrolled_at"])
            started = protocol.parse_time(rec["since"])
            rec["starts_late"] = (started - joined).total_seconds() > reconcile.WINDOW_SECONDS
        return out

    # -- renewal -----------------------------------------------------------------

    def _renew_failed(self, now: float, error_id: str, why: str,
                      logged: bool = False) -> None:
        """Keep the failed attempt for the status. Its error id must be in
        the log (the doctor tells the person to grep it): every attempt
        gets a line, whatever the hourly warning says (``logged``: the
        caller's own line already carries the id)."""
        self.renew_error = {"at": iso(now), "error_id": error_id, "why": why}
        if not logged:
            log.info("renewal attempt failed: %s (error id %s)", why, error_id)

    def _renew(self, local: Local, now: float) -> tuple[bool, str | None]:
        """A new key, a CSR, ``/fleet/renew`` with the current certificate;
        the new pair replaces the old only once checked and stored."""
        assert local.creds is not None
        key = nodekeys.new_key()
        message = protocol.RenewRequest(
            protocol=protocol.PROTOCOL_MAX, protocol_min=protocol.PROTOCOL_MIN,
            node_id=self.cfg.node_id, instance_id=self.instance_id,
            csr_pem=nodekeys.csr_pem(key, self.cfg.node_id))
        out = self.exchange("/fleet/renew", message, protocol.RenewResponse)
        error_id = protocol.new_error_id()
        if out.kind != "ok":
            self.renew_retry_at = now + RENEW_RETRY_SECONDS
            self._renew_failed(now, error_id, f"no lead renewed it ({out.kind})")
            if out.kind in ("revoked", "stop"):
                self._failed(out, "renewal")
            else:
                self._say("renew-failed", "renewal failed (%s, error id %s); the current "
                          "certificate stays in use (expires %s), retrying in %d min",
                          out.kind, error_id, iso(local.creds.not_after),
                          RENEW_RETRY_SECONDS // 60)
            return False, error_id
        resp: protocol.RenewResponse = out.response
        try:
            issued = chain.verify(resp.cert_chain, local.creds.root, self._dt(self.clock()))
            if not nodekeys.matches(issued[0], key):
                raise chain.ChainError("the renewed certificate is not for the new key")
            if not chain.node_identity_ok(issued[0], self.cfg.node_id):
                raise chain.ChainError("the renewed certificate names another node")
        except chain.ChainError as err:
            self.renew_retry_at = now + RENEW_RETRY_SECONDS
            self._renew_failed(now, error_id, "the renewed certificate did not pass this "
                                              "node's checks", logged=True)
            log.error("renewal refused: %s (error id %s); the current certificate stays",
                      err.reason, error_id)
            return False, error_id
        try:
            nodestate.store_renewal(self.paths, nodekeys.key_pem(key),
                                    nodestate.chain_text(chain.pem(c) for c in issued))
            enrollment = dict(local.enrollment, not_after=iso(issued[0].not_valid_after_utc))
            nodestate.write_enrollment(self.paths, enrollment)
        except OSError as err:
            self.renew_retry_at = now + RENEW_RETRY_SECONDS
            self._renew_failed(now, error_id, "the renewed certificate could not be stored",
                               logged=True)
            log.error("cannot store the renewed certificate (%s, error id %s); the current "
                      "one stays", type(err).__name__, error_id)
            return False, error_id
        self.local = assess(self.cfg, self.paths, self._dt(self.clock()))
        self.renew_retry_at = 0.0
        self.renew_error = None
        log.info("certificate renewed; it expires %s", iso(issued[0].not_valid_after_utc))
        return True, None


def _count_local(influx: Influx, start: int, stop: int) -> dict[int, dict[str, int]]:
    """The node's hour [start, stop), counted (fleet/reconcile.py)."""
    try:
        rows = influx.query_rows(reconcile.count_flux(influx.bucket, start, stop),
                                 reconcile.COUNT_MAX_BYTES)
    except InfluxError as err:
        raise reconcile.Later(err.reason) from None
    return reconcile.parse_counts(rows, start)


def main(argv: list[str] | None = None, *, stop: threading.Event | None = None,
         transport: Transport | None = None) -> int:
    runner.configure_logging()
    cfg = settings.load()
    for problem in cfg.problems:
        if not problem.startswith("FLEET_NODE_ID"):
            log.warning("setting ignored: %s", problem)
    agent = Agent(cfg, transport=transport)
    for problem in agent.data.problems:
        log.warning("setting ignored: %s", problem)
    stop = stop or threading.Event()
    if agent.shipper is not None:
        # A probe with no store: the shipper sends the spool through the
        # forwarder in this process; nothing posts to its listener.
        threading.Thread(target=agent.shipper.run, name="fleet-ship", daemon=True).start()
        log.info("shipping the spool %s to the fleet store", agent.data.spool_path)
    elif agent.plane is not None and agent.seeder is not None:
        try:
            forwarder.serve(agent.forwarder, port=settings.FORWARDER_PORT, stop=stop)
        except OSError as err:
            log.error("the forwarder cannot listen on port %d (%s): nothing replicated "
                      "reaches the lead; the node measures as usual",
                      settings.FORWARDER_PORT, type(err).__name__)
        threading.Thread(target=agent.seeder.run, name="fleet-seed", daemon=True).start()
        if agent.leftover is not None:
            # Rows a stint with no store left in the spool, if there are
            # any: sent beside the replication until none is left, then an
            # idle look every few minutes (fleet/shipper.py).
            threading.Thread(target=agent.leftover.run, name="fleet-leftover",
                             daemon=True).start()
    else:
        log.info("no data plane on this node: %s", agent.data.why_not)
    runner.loop(agent.tick, stop=stop)
    if agent.seeder is not None:
        agent.seeder.stop()
    for ship in (agent.shipper, agent.leftover):
        if ship is not None:
            ship.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
