"""The lead's store: where the nodes' measurements land (docs/fleet-reference.md,
"Data: what the lead stores").

Each node replicates its InfluxDB into its own bucket on the lead's
InfluxDB, ``node-<node_id>``, with a write token scoped to that bucket
alone. Nothing is tagged: the bucket is the attribution. The node's
InfluxDB never talks to the lead's directly: its fleet agent forwards each
replication write over mutual TLS to the lead's one HTTPS port
(:data:`fleet.protocol.STORE_WRITE_PATH`), and the lead's service passes it
on, unchanged, to its own InfluxDB, which is never published
(:meth:`fleet.service.LeadService.store_write`). So the certificate that
heartbeats is also what writes, and revoking a node closes both at once.

The token: InfluxDB 2.9 shows a token only in the answer that creates it.
The lead creates one per node, hands it over once (in ``EnrollResponse.store``
or a ``repoint_store`` directive) and keeps only its InfluxDB authorization
id, to delete it later. A node that reports no store, or another one,
gets a fresh token (the old one is deleted), at most once per
:data:`REISSUE_SECONDS`, and only when it says it can replicate
(``capabilities`` holds ``replication``). Revoke and leave delete the token;
the bucket and its data stay until ``smoking-pi fleet delete-data``.

A lead that also measures (FLEET_LEAD_MODE=node) is a node of its own fleet
whose data is its local bucket: it gets no ``node-`` bucket and no token,
and `fleet nodes` shows the local bucket as its data. Its own installation
(``own_node_id``, its FLEET_NODE_ID) gets no store here in any lead mode: a
lead switched to ``dedicated`` whose own agent is enrolled must not seed or
replicate its own data into a ``node-`` bucket of its own InfluxDB (it would
be written twice); there its row simply has no data in the fleet.

States (``Store.state``): ``off`` (TSDB_TYPE=clickhouse: Fleet's data plane
is InfluxDB replication, so this lead has no store and says so),
``unconfigured`` (no InfluxDB token or URL), ``unreachable`` (InfluxDB did
not answer, or refused the token, the last time it was asked) and ``ready``.
Every state but ``ready`` answers ``store: null`` at enrollment and sends no
store directive; nothing else changes, and a later heartbeat catches up.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import protocol
from .influx import (Influx, InfluxError, InfluxRefused, InfluxUnreachable, connector,
                     http_sender, split_url, valid_id)
from .protocol import Secret
from .registry import Registry, RegistryRetired, only_copied

log = logging.getLogger("fleet.store")

STATES = ("off", "unconfigured", "unreachable", "ready")

DEFAULT_INFLUX_URL = "http://influxdb:8086"
#: 0: nothing on the lead expires unless its operator sets a number of days
#: (the maintainer's decision, 2026-11-29: "I do not want to lose my data").
DEFAULT_RETENTION_DAYS = 0
DEFAULT_QUEUE_MB = 256
DEFAULT_SEED_DAYS = 30

#: A node that does not report this store gets a new token at most this
#: often (it may be applying the last one; a lost one is replaced).
REISSUE_SECONDS = 15 * 60
#: A node that applied this store and has since moved to another (another
#: lead repointed it, as while two leads served) gets a new token sooner,
#: but at most this often: a probe going back and forth between two serving
#: leads is not given a token, and its replication repointed, at each turn.
MOVED_REISSUE_SECONDS = 5 * 60

#: The history seed's rate limit, bytes per second (60 days of a node at
#: the real 300 s step are about 0.3-0.4 GiB: under two hours).
SEED_BYTES_PER_SECOND = 64 * 1024

#: A re-joining node's seed starts this long before it left (points that
#: overlap overwrite, never duplicate).
SEED_OVERLAP_SECONDS = 3600

#: Verdicts on a probe's hours in one heartbeat answer, at most (the
#: protocol's Reconcile.verdicts).
RECONCILE_VERDICTS = 64
#: A probe that does not report the verification's scope (it just
#: started, or another lead's) is sent it again at most this often.
RECONCILE_ASK_SECONDS = 300

#: How often a store that is not ready asks InfluxDB again.
RETRY_SECONDS = 60

#: Seconds InfluxDB has to take one node write and answer it (connect and
#: each read). Longer than a management call (influx.TIMEOUT, 10 s): a
#: large batch on a Pi's SD card can take a while, and answering 503 while
#: InfluxDB still commits only makes the node send the same batch again.
WRITE_TIMEOUT = 30

#: Every write token the lead creates is described with this prefix and
#: the store id, so housekeeping finds one a crash left untracked
#: (created in InfluxDB, never recorded in the registry) and deletes it.
TOKEN_DESCRIPTION = "smoking-pi fleet store {store_id}: node {node_id}"

#: How often housekeeping looks for untracked write tokens.
RECONCILE_SECONDS = 3600

#: The InfluxDB user that owns the lead's own credential and the write
#: tokens it mints (fleet/credential.py). A lead whose token is another
#: user's (the operator's, before that release, or an env file nobody
#: migrated) says so in `fleet status` (``store.credential``).
LEAD_USER = "smoking-pi-fleet-lead"

#: InfluxDB's answers to a token delete that this credential may not do:
#: a token another user owns (one an earlier release minted as the
#: operator). Not a store failure; the token stays queued, and
#: `smoking-pi upgrade` (credential settle) deletes it as the operator.
NOT_ALLOWED = (401, 403)


class NotANodeBucket(Exception):
    """A store row whose bucket is not ``node-<node_id>``: never deleted."""


def bucket_name(node_id: str) -> str:
    return f"node-{node_id}"


def _int_setting(env, name: str, default: int, low: int, high: int,
                 problems: list[str]) -> int:
    text = (env.get(name) or "").strip()
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        problems.append(f"{name}: a whole number")
        return default
    if not low <= value <= high:
        problems.append(f"{name}: from {low} to {high}")
        return default
    return value


@dataclass(frozen=True)
class StoreConfig:
    backend: str
    url: str
    token: Secret | None
    org: str
    local_bucket: str
    retention_days: int
    queue_bytes: int
    seed_days: int
    problems: tuple[str, ...] = field(default=())
    #: FLEET_LEAD_INFLUX_USER: the InfluxDB user the command minted the
    #: lead's credential for (fleet/credential.py); "" when not recorded.
    lead_user_id: str = ""

    @property
    def retention_seconds(self) -> int:
        return self.retention_days * 86400


def load_config(env: dict[str, str] | None = None) -> StoreConfig:
    """The store's settings: the stack's own InfluxDB ones (TSDB_TYPE,
    INFLUX_URL, INFLUX_TOKEN, INFLUX_ORG, INFLUX_BUCKET) and the
    FLEET_STORE_* ones. Problems name a setting, never its value."""
    env = os.environ if env is None else env
    problems: list[str] = []
    backend = (env.get("TSDB_TYPE") or "").strip().lower() or "influxdb"
    url = (env.get("INFLUX_URL") or "").strip() or DEFAULT_INFLUX_URL
    try:
        split_url(url)
    except ValueError:
        problems.append("INFLUX_URL: an http(s) base URL")
        url = ""
    token_text = (env.get("INFLUX_TOKEN") or "").strip()
    token = Secret(token_text) if token_text else None
    org = (env.get("INFLUX_ORG") or "").strip() or "smokeping"
    local_bucket = (env.get("INFLUX_BUCKET") or "").strip() or "smokeping"
    retention = _int_setting(env, "FLEET_STORE_RETENTION_DAYS", DEFAULT_RETENTION_DAYS,
                             0, 36500, problems)
    queue_mb = _int_setting(env, "FLEET_STORE_QUEUE_MB", DEFAULT_QUEUE_MB, 16, 1 << 20,
                            problems)
    seed_days = _int_setting(env, "FLEET_STORE_SEED_DAYS", DEFAULT_SEED_DAYS, 0, 36500,
                             problems)
    lead_user_id = (env.get("FLEET_LEAD_INFLUX_USER") or "").strip()
    return StoreConfig(backend, url, token, org, local_bucket, retention, queue_mb << 20,
                       seed_days, tuple(problems),
                       lead_user_id if valid_id(lead_user_id) else "")


def store_url(lead_url: str) -> str:
    """The store's base URL for a node: the lead's own URL plus the store
    prefix. The node appends InfluxDB's write path to it."""
    return lead_url.rstrip("/") + protocol.STORE_PATH


class Store:
    """The store of one serving lead (or of one admin command)."""

    def __init__(self, cfg: StoreConfig, registry: Registry, *, root_pem: str = "",
                 url: str = "", lead_node_id: str | None = None,
                 own_node_id: str | None = None,
                 influx: Influx | None = None, connect: Callable | None = None,
                 clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.registry = registry
        self.root_pem = root_pem
        self.url = url
        self.lead_node_id = lead_node_id or None
        #: This Pi's own node id whatever the lead mode: never given a store.
        self.own_node_id = own_node_id or self.lead_node_id
        #: When this lead took the role over (fleet.json ``promoted_at``):
        #: the node directory counts a probe's silence from then at most.
        self.active_since: float | None = None
        self.clock = clock
        self._org_id: str | None = None
        self._store_id: str | None = None
        self._lock = threading.Lock()
        self._checked_at = 0.0
        #: ``own`` (the lead's own user's token), ``operator`` (another
        #: user's: the operator token), or None (not asked yet, or InfluxDB
        #: would not say).
        self.credential: str | None = None
        self._reconciled_at: float | None = None
        #: The node directory's facts, set by its thread (Directory._publish).
        self.directory_facts: dict | None = None
        #: node id -> when it was last sent the verification's scope.
        self._reconcile_asked: dict[str, int] = {}
        #: node id -> whether it was last told that another lead has what came
        #: before the scope.
        self._told_elsewhere: dict[str, bool] = {}
        if cfg.backend != "influxdb":
            self.state, self.detail = "off", (
                "this lead's time-series backend is ClickHouse; Fleet's data plane is "
                "InfluxDB replication, so it has no store (nodes still enroll and heartbeat)")
        elif cfg.token is None or not cfg.url:
            self.state, self.detail = "unconfigured", (
                "INFLUX_TOKEN or INFLUX_URL is not set for the fleet-lead service")
        else:
            self.state, self.detail = "unreachable", "InfluxDB not asked yet"
        configured = self.state != "off" and self.state != "unconfigured"
        self.influx = influx if influx is not None else (
            Influx(http_sender(cfg.url, cfg.token)) if configured else None)
        self.connect = connect if connect is not None else (
            connector(cfg.url, WRITE_TIMEOUT) if configured else None)

    # -- state --------------------------------------------------------------

    @property
    def configured(self) -> bool:
        return self.state in ("unreachable", "ready")

    def is_lead_self(self, node_id: str) -> bool:
        """Whether ``node_id`` is this Pi's own installation (any lead mode):
        its data is this InfluxDB already, so it gets no store, no token and
        no write through the store route."""
        return self.own_node_id is not None and node_id == self.own_node_id

    def ready(self) -> bool:
        """Whether the store can be used now (asks InfluxDB again when it
        is due; never more often than RETRY_SECONDS, so a heartbeat does
        not wait on an InfluxDB that is down)."""
        return self.check() == "ready"

    def store_id(self) -> str:
        if self._store_id is None:
            self._store_id = self.registry.store_id()
        return self._store_id

    def _failed(self, err: InfluxError) -> None:
        self._org_id = None
        self._checked_at = self.clock()
        self.state = "unreachable"
        # Literal sentences, chosen by the exception's type (never built
        # from the exception or what InfluxDB answered).
        self.detail = ("InfluxDB did not answer" if isinstance(err, InfluxUnreachable)
                       else "InfluxDB refused the lead's request; is its credential "
                       "valid ('smoking-pi fleet lead credential' makes a new one when "
                       "it is not) and INFLUX_ORG its organization?")

    def org_id(self) -> str:
        """The lead's InfluxDB organization id (cached once found)."""
        if not self.configured:
            raise InfluxUnreachable()
        if self._org_id is not None:
            return self._org_id
        try:
            org = self.influx.org_id(self.cfg.org)
        except InfluxError as err:
            self._failed(err)
            raise
        self._org_id = org
        self.state, self.detail = "ready", "InfluxDB answers"
        self._whose()
        return org

    def _whose(self) -> None:
        """Which user this lead's token is (``credential``): asked once each
        time InfluxDB is found again. Never a reason not to serve."""
        try:
            user_id, name = self.influx.me()
        except InfluxError:
            self.credential = None
            return
        # The id the command recorded when it minted the credential; by name
        # only for an env file from before it recorded one.
        own = (user_id == self.cfg.lead_user_id if self.cfg.lead_user_id
               else name == LEAD_USER)
        credential = "own" if own else "operator"
        if credential == "operator" and self.credential != "operator":
            log.warning("this lead runs with an InfluxDB token of another user than %s "
                        "(the operator's): whoever takes this container over administers "
                        "InfluxDB. 'smoking-pi fleet lead credential' gives it its own",
                        LEAD_USER)
        self.credential = credential

    def check(self, force: bool = False) -> str:
        """Ask InfluxDB again when not ready (at most every RETRY_SECONDS
        unless ``force``); the state."""
        if self.state == "unreachable" and self._org_id is None and (
                force or self.clock() - self._checked_at >= RETRY_SECONDS):
            self._checked_at = self.clock()
            try:
                self.org_id()
            except InfluxError:
                pass
        return self.state

    def facts(self) -> dict:
        """What `fleet status` shows about the store (never a secret)."""
        return {"state": self.state, "detail": self.detail, "credential": self.credential,
                "retention_days": self.cfg.retention_days,
                "queue_mb": self.cfg.queue_bytes >> 20, "seed_days": self.cfg.seed_days,
                "url": self.url or None,
                # The node directory's state (fleet/directory.py sets it).
                "directory": self.directory_facts}

    # -- buckets and tokens --------------------------------------------------

    def ensure_bucket(self, node_id: str) -> dict:
        """The node's store row, its bucket created when missing. Decides
        the history seed: everything within FLEET_STORE_SEED_DAYS for a new
        bucket, the gap since it left for a node that joins again (its
        bucket kept its data)."""
        org = self.org_id()
        row = self.registry.node_store(node_id)
        copied = only_copied(row)
        if copied:
            row = None  # the node sent nothing here: taken in as for a new bucket
        now = int(self.clock())
        horizon = now - self.cfg.seed_days * 86400
        try:
            bucket, created = self.influx.ensure_bucket(org, bucket_name(node_id),
                                                        self.cfg.retention_seconds)
        except InfluxError as err:
            self._failed(err)
            raise
        hint = self.registry.seed_hint(node_id)
        if hint is not None and (row is None or created):
            # A lead that took the role over: copy what the lead handing over
            # held (fleet lead promote; Registry.import_snapshot).
            horizon = min(horizon, hint)
        if row is None or created or row["bucket_id"] != bucket.id:
            if created:
                log.info("created bucket %s for node %s (retention %s)", bucket.name,
                         node_id, f"{self.cfg.retention_days} days"
                         if self.cfg.retention_days else "forever")
            fields: dict[str, Any] = dict(bucket_id=bucket.id, bucket_name=bucket.name,
                                          org_id=org, created_at=now, closed_at=None)
            if created or row is None:
                fields.update(seed_wanted=int(self.cfg.seed_days > 0), seed_since=horizon,
                              seed_until=None, seed_directive=None, seed_sent_at=None,
                              seed_result=None)
                if created or not copied:
                    fields.update(gaps=None)
                    if hint is not None:
                        # What came before is on the lead that handed over.
                        fields.update(gap_since=hint)
            self.registry.update_store(node_id, **fields)
        elif row["closed_at"] is not None:
            # Joining again: the bucket kept what came before; seed the gap.
            self.registry.update_store(
                node_id, closed_at=None, seed_wanted=int(self.cfg.seed_days > 0),
                seed_since=max(horizon, int(row["closed_at"]) - SEED_OVERLAP_SECONDS),
                seed_until=None, seed_directive=None, seed_sent_at=None, seed_result=None)
        if hint is not None:
            self.registry.drop_seed_hint(node_id)
        return self.registry.node_store(node_id)

    def keep_copy(self, node_id: str, gaps: list[list[int]]) -> dict:
        """A closed row for a node that sent nothing here, whose bucket holds
        what was copied from another lead (fleet/copyhistory.py) but for
        ``gaps``: `fleet nodes`, `fleet delete-data` and the next lead find it
        by its row."""
        org = self.org_id()
        bucket, _created = self.influx.ensure_bucket(org, bucket_name(node_id),
                                                     self.cfg.retention_seconds)
        now = int(self.clock())
        self.registry.update_store(node_id, bucket_id=bucket.id, bucket_name=bucket.name,
                                   org_id=org, created_at=now, closed_at=now,
                                   gap_since=None, gaps=json.dumps(gaps))
        return self.registry.node_store(node_id)

    def issue(self, node_id: str, via: str,
              directive: str | None = None) -> protocol.StoreDescriptor | None:
        """A new write token for the node's bucket, recorded as its current
        one (the previous one is deleted), and the descriptor carrying it.
        None when the node was revoked meanwhile (the token just made is
        deleted again). Raises InfluxError when InfluxDB fails."""
        with self._lock:
            issued = self._issue_locked(node_id, via, directive)
        if issued is None:
            return None
        row, token = issued
        self.flush_deletions()
        return protocol.StoreDescriptor(
            store_id=self.store_id(), url=self.url, org_id=row["org_id"],
            bucket_id=row["bucket_id"], bucket_name=row["bucket_name"], write_token=token,
            ca_pem=self.root_pem, max_queue_bytes=self.cfg.queue_bytes)

    def _issue_locked(self, node_id: str, via: str,
                      directive: str | None) -> tuple[dict, str] | None:
        """issue()'s work, with ``self._lock`` held by the caller."""
        row = self.ensure_bucket(node_id)
        try:
            auth_id, token = self.influx.create_write_token(
                row["org_id"], row["bucket_id"],
                TOKEN_DESCRIPTION.format(store_id=self.store_id(), node_id=node_id))
        except InfluxError as err:
            self._failed(err)
            raise
        try:
            recorded = self.registry.set_token(node_id, auth_id, via, directive)
        except RegistryRetired:
            # This lead handed the role over between the bucket and the
            # record: the token just made is nobody's; never leave it live.
            if not self._delete_token(auth_id):
                self.registry.queue_token_deletion(auth_id, node_id)
            raise
        if not recorded:
            self._delete_token(auth_id)
            return None
        log.info("issued a write token for node %s (bucket %s, via %s)", node_id,
                 row["bucket_name"], via)
        return row, token

    def _repoint(self, node_id: str, reported: str | None, capable: bool,
                 new_id: Callable[[], str], moved: bool = False) -> list:
        """A ``repoint_store`` when the node needs one and it is due: the
        decision and the token under one lock, on a row read inside it, so
        two heartbeats of one node at once issue one token."""
        if not capable:
            return []
        now = int(self.clock())
        with self._lock:
            row = self.registry.node_store(node_id)
            if row is not None and not self._needs_repoint(row, reported, now, moved) \
                    and not self._token_gone(row):
                return []
            directive = new_id()
            issued = self._issue_locked(node_id, "repoint", directive)
        if issued is None:
            return []
        row, token = issued
        self.flush_deletions()
        return [protocol.RepointStore(id=directive, store=protocol.StoreDescriptor(
            store_id=self.store_id(), url=self.url, org_id=row["org_id"],
            bucket_id=row["bucket_id"], bucket_name=row["bucket_name"], write_token=token,
            ca_pem=self.root_pem, max_queue_bytes=self.cfg.queue_bytes))]

    def _needs_repoint(self, row: dict, reported: str | None, now: int,
                       moved: bool = False) -> bool:
        """Whether a node needs a new token for this store now. It does when
        it holds none that writes here (its row closed, as after a move back,
        or no token): at once, whatever store id it reports, since the row's
        token time may be from an earlier term. It does when it reports
        another store, once REISSUE_SECONDS have passed since its last token
        here (time to apply that one); or, when it ``moved`` (its last
        heartbeat here reported this store, so it had applied it, and this
        one reports another: another lead repointed it meanwhile, as while
        two leads served), once MOVED_REISSUE_SECONDS have passed since that
        token. A node back within those 5 minutes waits until they pass;
        meanwhile its writes are held (the forwarder answers its InfluxDB
        429) and stay queued, then go here with the new token."""
        if row["closed_at"] is not None or row["auth_id"] is None:
            return True
        if reported == self.store_id():
            return False
        wait = MOVED_REISSUE_SECONDS if moved else REISSUE_SECONDS
        return (row["token_issued_at"] is None
                or now - int(row["token_issued_at"]) >= wait)

    def _token_gone(self, row: dict) -> bool:
        """Whether the node's current token is no longer one this lead's
        credential sees in InfluxDB: deleted under it (``smoking-pi``
        replacing the operator-minted tokens of an older release, a rotation
        deleting the lead's user with its tokens, or by hand), so the node
        cannot be applying it and waiting out REISSUE_SECONDS would hold its
        writes for up to that long for nothing. Asked only of a node that
        does not report this store; False when InfluxDB cannot say (the
        wait then applies, as before; issuing would fail on the same outage
        and mark the store then).

        A token this credential cannot read counts as gone: InfluxDB lists
        only the tokens whose owner the caller may read. That is the
        operator-minted token of an older release, between the lead's
        restart on its own credential and ``settle`` (seconds), and only for
        a node that does not report the store then (one writing with it
        does). It then gets one token of the lead's own user a little
        sooner than the limit, once: deliberate, and the deletion of the
        old one waits for ``settle``."""
        try:
            listed = {auth_id for auth_id, _ in self.influx.list_tokens(row["org_id"])}
        except InfluxError:
            return False
        if row["auth_id"] in listed:
            return False
        log.info("node %s: its write token is gone from InfluxDB; issuing a new one now",
                 row["node_id"])
        return True

    def for_enroll(self, node_id: str) -> protocol.StoreDescriptor | None:
        """``EnrollResponse.store``: None for the lead itself, without a
        ready store, or when InfluxDB fails now (the node is enrolled all
        the same; a heartbeat brings the store later)."""
        if self.is_lead_self(node_id) or not self.ready():
            return None
        try:
            return self.issue(node_id, "enroll")
        except InfluxError as err:
            log.warning("node %s enrolled without a store: InfluxDB failed (%s); a later "
                        "heartbeat brings it", node_id, type(err).__name__)
            return None

    # -- heartbeats ----------------------------------------------------------

    def on_heartbeat(self, node_id: str, req: protocol.HeartbeatRequest,
                     new_id: Callable[[], str], previous: str | None = None) -> list:
        """The store directives for this heartbeat (already recorded): a
        ``repoint_store`` with a fresh token when the node does not report
        this store, and a ``start_seed`` once it does. ``previous``: the
        store id its last heartbeat here reported (_needs_repoint). Never
        raises for InfluxDB: a failed round sends nothing and the next one
        retries."""
        if self.is_lead_self(node_id) or not self.ready():
            return []
        store_id = self.store_id()
        row = self.registry.node_store(node_id)
        if only_copied(row):
            row = None
        if row is not None:
            self._results(node_id, row, req.directive_results)
            row = self.registry.node_store(node_id)
        now = int(self.clock())
        try:
            if row is None:
                # Enrolled before this lead had a store (or InfluxDB failed
                # then): the bucket now; the token below.
                row = self.ensure_bucket(node_id)
                if row["gap_since"] is None and "seed" not in req.inventory.capabilities:
                    # A probe that keeps no history held every point since it
                    # joined in its spool, and sends them all here.
                    self.registry.update_store(
                        node_id, seed_wanted=0,
                        seed_since=self.registry.node(node_id)["enrolled_at"])
                    row = self.registry.node_store(node_id)
            holds_one = row["closed_at"] is None and row["auth_id"] is not None
            if req.store_id != store_id or not holds_one:
                # Not replicating here, or holding no token that writes here
                # (whatever store id it reports): a repoint, when due.
                return self._repoint(node_id, req.store_id,
                                     "replication" in req.inventory.capabilities, new_id,
                                     moved=previous == store_id)
        except InfluxError as err:
            log.warning("store for node %s not ready: InfluxDB failed (%s); retried at its "
                        "next heartbeat", node_id, type(err).__name__)
            return []
        if "seed" not in req.inventory.capabilities:
            row = self._settle_gap(node_id, row, now)
        elif row.get("gap_since") is not None:
            self.registry.update_store(node_id, gap_since=None)  # the seed copies it
        return self._seed(node_id, row, now, new_id) + self._reconcile(node_id, row, req,
                                                                      now, new_id)

    def _results(self, node_id: str, row: dict, results) -> None:
        for r in results or ():
            if row.get("repoint_directive") and r.id == row["repoint_directive"]:
                self.registry.update_store(node_id, repoint_result=r.status)
            if row.get("seed_directive") and r.id == row["seed_directive"]:
                self.registry.update_store(node_id, seed_result=r.status)

    def _unsettled(self, row: dict) -> bool:
        return (row.get("gap_since") is not None or row["seed_result"] == "ignored"
                or bool(row["seed_wanted"] and row["seed_sent_at"] is None)
                or self._moved_unasked(row))

    def _moved_unasked(self, row: dict) -> bool:
        """v2.68.0 to v2.71.1 with FLEET_STORE_SEED_DAYS=0 took a probe in
        after a move without asking for its history: the bucket was made in
        this lead's term, the row claims the copy from before that, and the
        probe joined before the term."""
        return (bool(self.active_since) and not row["seed_wanted"]
                and row["seed_sent_at"] is None and not gaps_of(row)
                and int(row["seed_since"]) < int(row["created_at"])
                and int(row["created_at"]) >= self.active_since
                and self.registry.node(row["node_id"])["enrolled_at"] < self.active_since)

    def _settle_gap(self, node_id: str, row: dict, now: int) -> dict:
        """A probe that keeps no measurements (it cannot seed) sends here
        now, so nothing is asked of it. What it sent to another lead stays
        there: that period is recorded (``gaps``), and this lead's copy is
        verified from its end on. The end is this heartbeat, not the move:
        points still in the spool at the move may be here from a little
        before it, and are never claimed to be complete. The row, as it is
        after."""
        if not self._unsettled(row):
            return row
        with self._lock:
            row = self.registry.node_store(node_id)
            if not self._unsettled(row):
                return row
            since, until = row["gap_since"], now
            if row["seed_result"] == "ignored":
                # v2.68.0 to v2.71.1 asked such a probe for its history and
                # left it at the answer. It was elsewhere only if it joined
                # before this lead took the role.
                until = int(row["seed_until"])
                node = self.registry.node(node_id)
                if self.active_since and node["enrolled_at"] < self.active_since:
                    since = row["seed_since"]
            elif since is None and self._moved_unasked(row):
                since, until = row["seed_since"], int(row["created_at"])
            fields: dict[str, Any] = dict(
                gap_since=None, seed_wanted=0, seed_until=None, seed_directive=None,
                seed_sent_at=None, seed_result=None)
            if since is None:  # it joined here
                fields["seed_since"] = max(int(row["seed_since"]), int(row["created_at"]))
            else:
                fields.update(seed_since=until,
                              gaps=json.dumps(gaps_of(row) + [[int(since), until]]))
                log.warning("node %s keeps no measurements of its own: what it measured from %s "
                            "to %s is on the lead that led then, not here", node_id,
                            _rfc(int(since)), _rfc(until))
            self.registry.update_store(node_id, **fields)
            return self.registry.node_store(node_id)

    def _seed(self, node_id: str, row: dict, now: int, new_id) -> list:
        """The node replicates here: ask once for the history before that."""
        if not row["seed_wanted"] or row["seed_sent_at"] is not None:
            return []
        since = int(row["seed_since"] or now - self.cfg.seed_days * 86400)
        if since >= now:
            self.registry.update_store(node_id, seed_wanted=0)
            return []
        directive = new_id()
        seed = protocol.StartSeed(id=directive, since=_rfc(since), until=_rfc(now),
                                  max_bytes_per_second=SEED_BYTES_PER_SECOND)
        self.registry.update_store(node_id, seed_until=now, seed_directive=directive,
                                   seed_sent_at=now, seed_result=None)
        log.info("asked node %s to seed its history from %s to %s", node_id, seed.since,
                 seed.until)
        return [seed]

    # -- verifying the copy (fleet/reconcile.py, fleet/audit.py) ---------------

    @staticmethod
    def reconcile_since(row: dict) -> int:
        """Where this lead's copy of the node is meant to start: the history
        seed's start (every bucket row has one), else the bucket's creation;
        rounded up to an hour."""
        since = int(row.get("seed_since") or row["created_at"])
        return -(-since // 3600) * 3600

    def _reconcile(self, node_id: str, row: dict, req: protocol.HeartbeatRequest,
                   now: int, new_id) -> list:
        """Record the hours the node counted (fleet/audit.py judges them on
        its own thread) and send back the verdicts ready, with the scope.
        Only to a node that says it can (capability ``reconcile``): an older
        agent is never asked."""
        if "reconcile" not in req.inventory.capabilities:
            return []
        store_id = self.store_id()
        since = _rfc(self.reconcile_since(row))
        report = req.reconcile
        scoped = (report is not None and report.store_id == store_id
                  and report.since == since)
        if scoped and report.digests:
            self.registry.reconcile_report(node_id, [
                (int(protocol.parse_time(d.start).timestamp()),
                 {c.m: c.n for c in d.counts}) for d in report.digests])
        verdicts = self.registry.reconcile_take(node_id, RECONCILE_VERDICTS)
        elsewhere = bool(gaps_of(row))
        if not verdicts:
            # A probe with no store gets no verdicts, so it is told again when
            # a copy closed the period (fleet/copyhistory.py).
            if scoped and ("seed" in req.inventory.capabilities
                           or self._told_elsewhere.get(node_id) == elsewhere):
                return []
            if now - self._reconcile_asked.get(node_id, 0) < RECONCILE_ASK_SECONDS:
                return []
        self._reconcile_asked[node_id] = now
        self._told_elsewhere[node_id] = elsewhere
        return [protocol.Reconcile(
            id=new_id(), store_id=store_id, since=since,
            max_bytes_per_second=SEED_BYTES_PER_SECOND,
            earlier_elsewhere=elsewhere or None,
            verdicts=tuple(protocol.WindowVerdict(
                start=_rfc(v["start"]), status=v["verdict"], probe_total=int(v["total"]),
                lead_total=int(v["lead_total"]) if v["lead_total"] is not None else None)
                for v in verdicts))]

    # -- closing -------------------------------------------------------------

    def close(self, node_id: str) -> None:
        """Revoke or leave: the node's token is deleted (now, or by the
        serving lead's housekeeping once InfluxDB answers). Its bucket and
        data stay. The data plane is already closed by then: the store
        route refuses a revoked or left node's certificate."""
        if self.registry.close_store(node_id):
            log.info("closed node %s's write token (its data stays)", node_id)
        self.registry.reconcile_forget(node_id)
        self.flush_deletions()

    def _delete_token(self, auth_id: str) -> bool:
        try:
            self.influx.delete_token(auth_id)
        except InfluxRefused as err:
            if err.status not in NOT_ALLOWED:
                self._failed(err)
                return False
            # Not allowed: another user's token, or this lead's credential
            # itself refused (deleted, or an env file restored onto another
            # InfluxDB). Asking whose it is tells them apart: only the
            # second is a store failure.
            try:
                self.influx.me()
            except InfluxError as whose:
                self._failed(whose)
            return False
        except InfluxError as err:
            self._failed(err)
            return False
        return True

    def flush_deletions(self) -> int:
        """Delete the tokens waiting for it; how many are left."""
        pending = self.registry.token_deletions()
        if not pending or not self.configured:
            return len(pending)
        left = 0
        for auth_id in pending:
            if self._delete_token(auth_id):
                self.registry.token_deleted(auth_id)
            else:
                left += 1
        if left:
            log.warning("%d write token(s) of revoked, departed or re-issued nodes could "
                        "not be deleted yet; retried every minute", left)
        return left

    def reconcile_tokens(self, force: bool = False) -> int:
        """Delete this store's write tokens that the registry does not
        track: one created just before a crash, before the registry
        recorded it, would otherwise stay valid with no one to delete it.
        Holds the issuing lock, so a token being issued right now is never
        taken for one. At most every RECONCILE_SECONDS unless ``force``;
        how many were deleted."""
        now = self.clock()
        if not force and self._reconciled_at is not None and \
                now - self._reconciled_at < RECONCILE_SECONDS:
            return 0
        prefix = TOKEN_DESCRIPTION.format(store_id=self.store_id(), node_id="")
        deleted = 0
        with self._lock:
            try:
                tokens = self.influx.list_tokens(self.org_id())
            except InfluxError as err:
                self._failed(err)
                return 0
            tracked = {row["auth_id"] for row in self.registry.node_stores().values()
                       if row.get("auth_id")}
            tracked.update(self.registry.token_deletions())
            for auth_id, description in tokens:
                if description.startswith(prefix) and auth_id not in tracked:
                    if self._delete_token(auth_id):
                        deleted += 1
        self._reconciled_at = now
        if deleted:
            log.warning("deleted %d write token(s) the registry did not track (left by "
                        "an interrupted issue)", deleted)
        return deleted

    def apply_retention(self) -> int:
        """FLEET_STORE_RETENTION_DAYS on every node bucket (a change takes
        effect when the lead restarts, which a setting change does). The
        number of buckets changed."""
        changed = 0
        for node_id, row in self.registry.node_stores().items():
            try:
                bucket = self.influx.find_bucket(self.org_id(), row["bucket_name"])
                if bucket is not None and bucket.retention_seconds != self.cfg.retention_seconds:
                    self.influx.set_retention(bucket.id, self.cfg.retention_seconds)
                    changed += 1
            except InfluxError as err:
                self._failed(err)
                break
        if changed:
            log.info("retention of %d node bucket(s) set to %s", changed,
                     f"{self.cfg.retention_days} days" if self.cfg.retention_days
                     else "forever")
        return changed

    def delete_data(self, node_id: str, frozen: bool = False) -> str:
        """Delete the node's bucket and everything in it, and forget it:
        ``deleted``, ``active`` (it is active again: nothing deleted) or
        ``none``. Only ever a ``node-<node_id>`` bucket: a row naming
        anything else raises NotANodeBucket and nothing is deleted."""
        expected = bucket_name(node_id)

        def drop(row: dict) -> None:
            if row["bucket_name"] != expected:
                raise NotANodeBucket()
            self.influx.delete_bucket(row["bucket_id"])

        try:
            outcome = self.registry.forget_store_if_inactive(node_id, drop, frozen)
        except InfluxError as err:
            self._failed(err)
            raise
        if outcome == "deleted":
            log.info("deleted bucket %s of node %s", expected, node_id)
            self.flush_deletions()
        return outcome

    def local_bucket_id(self) -> str | None:
        """The id of this host's own bucket (INFLUX_BUCKET), for the lead's
        own row in `fleet nodes`; None when InfluxDB does not say."""
        if not self.configured:
            return None
        try:
            bucket = self.influx.find_bucket(self.org_id(), self.cfg.local_bucket)
        except InfluxError:
            return None
        return bucket.id if bucket else None


def gaps_of(row: dict) -> list[list[int]]:
    """The periods of a probe's history this lead does not hold, oldest first."""
    return json.loads(row.get("gaps") or "[]")


def _rfc(ts: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
