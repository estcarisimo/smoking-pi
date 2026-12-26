"""The lead's registry (SQLite, ``lead/registry.db``, mode 0600).

Nodes, the certificates issued to them, the instance ids seen per node (for
"Two installations, one node id"), sites, join tokens (SHA-256 only, single
use, expiring), failed-token attempts (lockout), a mirror of the lead list's
epoch (its home is fleet.json now: fleet/roster.py), and
(schema 2) each node's place in the store: its bucket, the InfluxDB id of
its current write token (never the token: InfluxDB shows it only once, and
it goes to the node), the history seed asked for, and the replication and
seed states the node last reported. Schema 1 is migrated in place when the
lead opens the file (:meth:`Registry.migrate`).

One connection per call, WAL, ``BEGIN IMMEDIATE`` around every
read-then-write: the HTTP service's threads and the admin command (run in
the same container or a one-off one on the same volume) share the file.
Times are integers, Unix seconds, UTC.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .protocol import INSTANCE_MEMORY_SECONDS

SCHEMA_VERSION = 2
#: Schemas this code opens (and migrates to SCHEMA_VERSION).
KNOWN_SCHEMAS = ("1", "2")

#: Join tokens: default and longest life, in seconds.
TOKEN_TTL_DEFAULT = 15 * 60
TOKEN_TTL_MAX = 24 * 3600

#: Invalid join tokens: from the LOCKOUT_PER_SOURCE-th one from one address
#: within LOCKOUT_WINDOW, that address's invalid tokens are answered
#: rate_limited instead of token_invalid. A VALID token always enrolls,
#: whatever came before it from anywhere: the throttle slows a guesser down
#: and keeps the log readable, it never locks a real node out (behind
#: Docker's port publishing every client may share one address). Guessing a
#: 256-bit token is hopeless anyway.
LOCKOUT_WINDOW = 15 * 60
LOCKOUT_PER_SOURCE = 5

#: Node states. ``conflict``: two live instances (duplicate_node).
STATES = ("active", "revoked", "left", "conflict")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sites (
    site_id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS nodes (
    node_id TEXT PRIMARY KEY,
    node_name TEXT NOT NULL,
    name_by_operator INTEGER NOT NULL DEFAULT 0,
    site_id TEXT NOT NULL REFERENCES sites(site_id),
    site_by_operator INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    state_reason TEXT,
    state_at INTEGER NOT NULL,
    enrolled_at INTEGER NOT NULL,
    last_seen INTEGER,
    instance_id TEXT NOT NULL,
    version TEXT,
    edition TEXT,
    lead_epoch INTEGER,
    last_heartbeat TEXT
);
CREATE TABLE IF NOT EXISTS certs (
    fingerprint TEXT PRIMARY KEY,
    node_id TEXT NOT NULL REFERENCES nodes(node_id),
    serial TEXT NOT NULL,
    issuer TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    not_after INTEGER NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS certs_node ON certs(node_id);
CREATE TABLE IF NOT EXISTS instances (
    node_id TEXT NOT NULL, instance_id TEXT NOT NULL, replaced_at INTEGER NOT NULL,
    PRIMARY KEY (node_id, instance_id));
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    token_id TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER,
    used_by TEXT,
    node_name TEXT,
    site_name TEXT
);
CREATE TABLE IF NOT EXISTS token_failures (source TEXT NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS token_failures_at ON token_failures(at);
"""

#: Schema 2: the store. Added to a schema 1 file by migrate(), in one
#: transaction; a fresh registry gets it the same way.
_SCHEMA_2 = """
CREATE TABLE IF NOT EXISTS node_stores (
    node_id TEXT PRIMARY KEY REFERENCES nodes(node_id),
    bucket_id TEXT NOT NULL,
    bucket_name TEXT NOT NULL,
    org_id TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    auth_id TEXT,
    token_issued_at INTEGER,
    token_via TEXT,
    repoint_directive TEXT,
    repoint_result TEXT,
    seed_wanted INTEGER NOT NULL DEFAULT 0,
    seed_since INTEGER,
    seed_until INTEGER,
    seed_directive TEXT,
    seed_sent_at INTEGER,
    seed_result TEXT,
    closed_at INTEGER
);
CREATE TABLE IF NOT EXISTS token_deletions (
    auth_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, since INTEGER NOT NULL);
"""
#: Requests from hosts becoming standby leads (`smoking-pi fleet lead
#: token|join|approve`): the lead join token (SHA-256 only), what the host
#: asked for, the intermediate the root signed once a person approved, and
#: when the standby last copied the registry. Added to any schema-2 file by
#: migrate() WITHOUT changing the schema number: a lead taken back to an
#: older release opens the file as before and ignores the table.
_LEAD_REQUESTS = """
CREATE TABLE IF NOT EXISTS lead_requests (
    token_hash TEXT PRIMARY KEY,
    token_id TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    token_name TEXT,
    state TEXT NOT NULL,
    lead_id TEXT,
    lead_name TEXT,
    urls TEXT,
    csr_pem TEXT,
    cert_pem TEXT,
    requested_at INTEGER,
    approved_at INTEGER,
    done_at INTEGER,
    snapshot_at INTEGER
)
"""
#: Where a lead that just took the role over asks each probe to copy its
#: history from (``fleet lead promote``): consumed when the probe's bucket
#: is made (store.ensure_bucket). Added like lead_requests, without changing
#: the schema number.
_SEED_HINTS = """
CREATE TABLE IF NOT EXISTS seed_hints (
    node_id TEXT PRIMARY KEY,
    since INTEGER NOT NULL
)
"""
#: Probes a lead took in after an unplanned promotion (`fleet lead promote
#: --old-lead-gone`): their certificate was renewed by the old lead after the
#: copy this lead imported, so this lead had no record of it
#: (LeadService._adopt). `fleet nodes` marks them. Added like seed_hints.
_ADOPTED = """
CREATE TABLE IF NOT EXISTS adopted (
    node_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    adopted_at INTEGER NOT NULL
)
"""
#: Hours a probe counted, waiting for this lead's verdict, then for the
#: heartbeat that carries it (fleet/audit.py, fleet/reconcile.py). Rows only
#: live that long: a verdict sent is deleted, and the probe sends an hour
#: again when no verdict came. Added like seed_hints; never copied to a
#: standby (a new lead starts a new verification).
_RECONCILE = """
CREATE TABLE IF NOT EXISTS reconcile_windows (
    node_id TEXT NOT NULL,
    start INTEGER NOT NULL,
    counts TEXT NOT NULL,
    total INTEGER NOT NULL,
    reported_at INTEGER NOT NULL,
    verdict TEXT,
    lead_total INTEGER,
    judged_at INTEGER,
    PRIMARY KEY (node_id, start)
)
"""
#: A reconcile row not delivered within this long is dropped (the probe
#: sends its hour again).
RECONCILE_KEEP_SECONDS = 86400
#: How long an approved request waits for its standby to fetch the
#: intermediate (the join polls; a person may also run it again).
LEAD_PICKUP_SECONDS = 24 * 3600
#: The default life of a lead join token: long enough for a person to
#: approve it on the active lead.
LEAD_TOKEN_TTL_DEFAULT = 60 * 60
#: After a standby fetched its intermediate, the very same request (token,
#: lead id, key) is answered the same again for this long: an answer lost
#: on the way is fetched again instead of leaving a lead in the list that
#: never got its certificate.
LEAD_REPLAY_SECONDS = 60 * 60
#: Lead requests that lapsed (never used, never approved, or approved and
#: never fetched) are deleted this long after: rows only, never data. A
#: fetched request stays (it records the standby's last registry copy).
LEAD_REQUEST_KEEP_SECONDS = 30 * 86400

_NODE_COLUMNS_2 = (("reported_store_id", "TEXT"), ("replication", "TEXT"),
                   ("replication_at", "INTEGER"), ("seed_report", "TEXT"),
                   ("seed_report_at", "INTEGER"))

#: What this lead's copy of a probe lacks because the lead role was elsewhere
#: and the probe keeps no measurements to send again. ``gap_since``: since when
#: another lead may hold them, open until the probe's first heartbeat on this
#: store (Store._settle_gap). ``gaps``: the periods found missing, a JSON list
#: of [from, to] in Unix seconds. Added like seed_hints.
_STORE_COLUMNS_GAPS = (("gap_since", "INTEGER"), ("gaps", "TEXT"))

#: node_stores columns update_store() may set (a literal list: column
#: names never come from a caller's string).
STORE_COLUMNS = ("bucket_id", "bucket_name", "org_id", "created_at", "seed_wanted",
                 "seed_since", "seed_until", "seed_directive", "seed_sent_at", "seed_result",
                 "repoint_result", "closed_at", "gap_since", "gaps")


class RegistryError(ValueError):
    """The registry cannot be used; raised without a message."""


class RegistryMissing(RegistryError):
    pass


class RegistryRetired(Exception):
    """This lead handed its role over: its registry takes no write that
    matters any more (enrollments, renewals, revocations, labels, tokens).
    What it held went to the new lead in the final copy."""


class RegistryUnreadable(RegistryError):
    pass


REGISTRY_PROBLEMS: dict[type, str] = {
    RegistryMissing: "the registry is missing",
    RegistryUnreadable: "the registry is unreadable or of an unknown schema",
}


def only_copied(row: dict | None) -> bool:
    """Whether a store row is one that Store.keep_copy made: closed, and no
    write token was ever issued for it. The probe never sent anything here,
    and what another lead held of it may not be all that it measured."""
    return row is not None and row["closed_at"] is not None and row["token_issued_at"] is None


def keeps_history(node: dict) -> bool | None:
    """Whether a probe keeps its own measurements, so that another lead can
    get its history from it. False: a probe with no store (it replicates and
    cannot seed: ``smoking-pi role probe --no-store``), whose history is only
    where it sent it. None: this lead has no heartbeat from it."""
    try:
        caps = json.loads(node.get("last_heartbeat") or "")["inventory"]["capabilities"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(caps, list):
        return None
    return "seed" in caps or "replication" not in caps


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_join_token() -> str:
    """43 base64url characters (256 bits): matches the protocol's pattern."""
    return secrets.token_urlsafe(32)


@dataclass(frozen=True)
class Token:
    token_id: str
    node_name: str | None
    site_name: str | None
    expires_at: int


@dataclass(frozen=True)
class Cert:
    fingerprint: str
    node_id: str
    serial: str
    issuer: str
    not_after: int
    revoked: bool


class Registry:
    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock

    def now(self) -> int:
        return int(self.clock())

    # -- connection ---------------------------------------------------------

    @contextlib.contextmanager
    def _db(self, write: bool = False, retired_ok: bool = False):
        """A connection; ``write``: inside BEGIN IMMEDIATE, refused with
        RegistryRetired once this lead handed its role over (the marker is
        set in the same transaction that takes the final copy:
        retire_and_snapshot), unless ``retired_ok`` (the bookkeeping a
        retired lead still does)."""
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 15000")
            if write:
                conn.execute("BEGIN IMMEDIATE")
                if not retired_ok:
                    try:
                        retired = conn.execute(
                            "SELECT 1 FROM meta WHERE key = 'retired'").fetchone()
                    except sqlite3.OperationalError:  # no meta table yet (create)
                        retired = None
                    if retired is not None:
                        conn.execute("ROLLBACK")
                        raise RegistryRetired()
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
            else:
                yield conn
        finally:
            conn.close()

    def create(self) -> None:
        """Create the file (0600) and its schema. Idempotent."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.path.exists():
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        os.chmod(self.path, 0o600)
        with self._db() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(_SCHEMA)
            conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema', '1')")
        self.migrate()

    def migrate(self) -> bool:
        """Bring a known older schema to SCHEMA_VERSION, in one transaction
        (two processes may open the file at once: the second finds it
        done). True when something changed."""
        with self._db(write=True, retired_ok=True) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if row is None or row["value"] not in KNOWN_SCHEMAS:
                raise RegistryUnreadable()
            conn.execute(_LEAD_REQUESTS)
            conn.execute(_SEED_HINTS)
            conn.execute(_ADOPTED)
            conn.execute(_RECONCILE)
            if row["value"] == str(SCHEMA_VERSION):
                self._add_columns(conn, "node_stores", _STORE_COLUMNS_GAPS)
                return False
            for statement in _SCHEMA_2.split(";"):
                if statement.strip():
                    conn.execute(statement)
            self._add_columns(conn, "nodes", _NODE_COLUMNS_2)
            self._add_columns(conn, "node_stores", _STORE_COLUMNS_GAPS)
            conn.execute("UPDATE meta SET value = ? WHERE key = 'schema'",
                         (str(SCHEMA_VERSION),))
        return True

    @staticmethod
    def _add_columns(conn, table: str, columns: tuple[tuple[str, str], ...]) -> None:
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, kind in columns:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")

    def check(self) -> None:
        """Raise a :class:`RegistryError` subclass when the file is not this
        registry (no message: :data:`REGISTRY_PROBLEMS` has the sentence)."""
        if not self.path.exists():
            raise RegistryMissing()
        try:
            with self._db() as conn:
                row = conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
        except sqlite3.DatabaseError:
            raise RegistryUnreadable() from None
        if row is None or row["value"] not in KNOWN_SCHEMAS:
            raise RegistryUnreadable()

    # -- lead list epoch ----------------------------------------------------

    def legacy_epoch(self) -> int:
        """The epoch kept here until v2.58.0 (and mirrored since): 0 when
        none. The fleet's epoch lives in fleet.json now (fleet/roster.py)."""
        with self._db() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'epoch'").fetchone()
        try:
            return max(0, int(row["value"])) if row is not None else 0
        except (TypeError, ValueError):
            return 0

    def mirror_epoch(self, epoch: int, urls: tuple[str, ...], mode: str) -> None:
        """Keep the epoch here in its old form, so a lead downgraded to
        v2.58.0 or older carries on from the same number for the same URLs
        and mode (it bumps it only when they differ)."""
        current = json.dumps({"urls": list(urls), "mode": mode}, sort_keys=True)
        with self._db(write=True, retired_ok=True) as conn:
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('epoch', ?)", (str(epoch),))
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('endpoints', ?)", (current,))

    # -- tokens -------------------------------------------------------------

    def add_token(self, ttl: int, node_name: str | None = None,
                  site_name: str | None = None) -> tuple[str, Token]:
        """A new single-use token: (the token, its record). Only the hash is
        stored; the token itself exists only in what the caller prints."""
        if not 60 <= ttl <= TOKEN_TTL_MAX:
            raise ValueError("ttl out of range")
        token = new_join_token()
        record = Token(token_id=secrets.token_hex(4), node_name=node_name,
                       site_name=site_name, expires_at=self.now() + ttl)
        with self._db(write=True) as conn:
            conn.execute("DELETE FROM tokens WHERE expires_at < ? AND used_at IS NULL",
                         (self.now() - 7 * 86400,))
            conn.execute(
                "INSERT INTO tokens (token_hash, token_id, created_at, expires_at, node_name,"
                " site_name) VALUES (?, ?, ?, ?, ?, ?)",
                (token_hash(token), record.token_id, self.now(), record.expires_at,
                 node_name, site_name))
        return token, record

    def tokens(self) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT token_id, created_at, expires_at, used_at, used_by, node_name,"
                " site_name FROM tokens ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def failures_from(self, source: str) -> tuple[int, int]:
        """(invalid tokens from ``source`` in the window, seconds until the
        oldest of them leaves it)."""
        since = self.now() - LOCKOUT_WINDOW
        with self._db() as conn:
            count, oldest = conn.execute(
                "SELECT COUNT(*), MIN(at) FROM token_failures WHERE source = ? AND at > ?",
                (source, since)).fetchone()
        return count, max(1, (oldest or self.now()) + LOCKOUT_WINDOW - self.now())

    def record_failure(self, source: str) -> None:
        with self._db(write=True, retired_ok=True) as conn:
            conn.execute("DELETE FROM token_failures WHERE at <= ?",
                         (self.now() - LOCKOUT_WINDOW,))
            conn.execute("INSERT INTO token_failures VALUES (?, ?)", (source, self.now()))

    # -- enrollment ---------------------------------------------------------

    def enroll(self, token: str, node_id: str, instance_id: str, node_name: str,
               site_name: str, version: str, edition: str, issue) -> tuple[str, dict]:
        """Consume ``token`` and enroll ``node_id``, all or nothing.

        ``issue()`` is called inside the transaction once the token and the
        node id are accepted, and returns (fingerprint, serial, issuer
        fingerprint, not_after) of the certificate it signed; it may raise
        (a bad CSR), which rolls everything back, token included.

        Returns ("ok", node row) or (error code, {}): ``token_invalid`` for
        an unknown, used or expired token; ``node_exists`` for a node id
        enrolled here that still holds an unexpired certificate (a clone with
        a fresh token), or one in conflict. A revoked or left node, or one
        whose certificates all expired, may join again: its old
        certificates are revoked."""
        now = self.now()
        with self._db(write=True) as conn:
            tok = conn.execute(
                "SELECT token_id, node_name, site_name FROM tokens WHERE token_hash = ?"
                " AND used_at IS NULL AND expires_at > ?", (token_hash(token), now)).fetchone()
            if tok is None:
                return "token_invalid", {}
            node = conn.execute("SELECT state FROM nodes WHERE node_id = ?",
                                (node_id,)).fetchone()
            if node is not None and node["state"] == "conflict":
                return "node_exists", {}
            if node is not None and node["state"] == "active" and conn.execute(
                    "SELECT 1 FROM certs WHERE node_id = ? AND revoked = 0 AND not_after > ?",
                    (node_id, now)).fetchone():
                # It holds a live certificate: another installation with this
                # id, or an earlier join whose answer was lost (the operator
                # revokes it first). One whose certificates all expired (the
                # lead was away too long) may simply join again.
                return "node_exists", {}
            fp, serial, issuer, cert_not_after = issue()
            name_by_op = tok["node_name"] is not None
            site_by_op = tok["site_name"] is not None
            name = tok["node_name"] if name_by_op else node_name
            site_id = self._site(conn, tok["site_name"] if site_by_op else site_name)
            conn.execute("UPDATE tokens SET used_at = ?, used_by = ? WHERE token_hash = ?",
                         (now, node_id, token_hash(token)))
            values = (name, int(name_by_op), site_id, int(site_by_op), now, now, now,
                      instance_id, version, edition, node_id)
            if node is not None:
                # Joining again (revoked, left, or every certificate expired):
                # a fresh start, and every
                # certificate it held before stays revoked.
                conn.execute("UPDATE certs SET revoked = 1 WHERE node_id = ?", (node_id,))
                conn.execute("DELETE FROM instances WHERE node_id = ?", (node_id,))
                conn.execute(
                    "UPDATE nodes SET node_name = ?, name_by_operator = ?, site_id = ?,"
                    " site_by_operator = ?, state = 'active', state_reason = NULL,"
                    " state_at = ?, enrolled_at = ?, last_seen = ?, instance_id = ?,"
                    " version = ?, edition = ?, lead_epoch = 0, last_heartbeat = NULL,"
                    " reported_store_id = NULL, replication = NULL, replication_at = NULL,"
                    " seed_report = NULL, seed_report_at = NULL"
                    " WHERE node_id = ?", values)
            else:
                conn.execute(
                    "INSERT INTO nodes (node_name, name_by_operator, site_id,"
                    " site_by_operator, state, state_at, enrolled_at, last_seen,"
                    " instance_id, version, edition, lead_epoch, node_id)"
                    " VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, 0, ?)", values)
            self._add_cert(conn, node_id, fp, serial, issuer, cert_not_after)
            row = dict(conn.execute("SELECT * FROM nodes WHERE node_id = ?",
                                    (node_id,)).fetchone())
        return "ok", row

    def _site(self, conn, name: str) -> str:
        row = conn.execute("SELECT site_id FROM sites WHERE name = ?", (name,)).fetchone()
        if row:
            return row["site_id"]
        site_id = str(uuid.uuid4())
        conn.execute("INSERT INTO sites VALUES (?, ?, ?)", (site_id, name, self.now()))
        return site_id

    def _add_cert(self, conn, node_id, fp, serial, issuer, cert_not_after) -> None:
        conn.execute("INSERT INTO certs (fingerprint, node_id, serial, issuer, issued_at,"
                     " not_after) VALUES (?, ?, ?, ?, ?, ?)",
                     (fp, node_id, serial, issuer, self.now(), cert_not_after))

    def add_cert(self, node_id: str, fp: str, serial: str, issuer: str,
                 cert_not_after: int, presented: str | None = None) -> bool:
        """Record a renewed certificate, in one transaction with the check
        that the node is still active and the certificate it presented
        (``presented``, a fingerprint) still unrevoked: a revoke that lands
        between the request's checks and this write wins. False: nothing
        recorded (the caller answers ``revoked``)."""
        with self._db(write=True) as conn:
            node = conn.execute("SELECT state FROM nodes WHERE node_id = ?",
                                (node_id,)).fetchone()
            if node is None or node["state"] != "active":
                return False
            if presented is not None and conn.execute(
                    "SELECT 1 FROM certs WHERE fingerprint = ? AND revoked = 0",
                    (presented,)).fetchone() is None:
                return False
            self._add_cert(conn, node_id, fp, serial, issuer, cert_not_after)
        return True

    def adopt_cert(self, node_id: str, fp: str, serial: str, issuer: str,
                   issued_at: int, cert_not_after: int) -> bool:
        """Record a certificate another lead of the roster issued after the
        copy this lead holds (LeadService._adopt), in one transaction with
        the check that the node is known and active here. False: nothing
        recorded (an unknown or revoked node). Idempotent."""
        with self._db(write=True) as conn:
            node = conn.execute("SELECT state FROM nodes WHERE node_id = ?",
                                (node_id,)).fetchone()
            if node is None or node["state"] != "active":
                return False
            conn.execute("INSERT OR IGNORE INTO certs (fingerprint, node_id, serial, issuer,"
                         " issued_at, not_after) VALUES (?, ?, ?, ?, ?, ?)",
                         (fp, node_id, serial, issuer, issued_at, cert_not_after))
            conn.execute("INSERT OR REPLACE INTO adopted VALUES (?, ?, ?)",
                         (node_id, fp, self.now()))
        return True

    def has_cert_from(self, node_id: str, issuer: str, since: float) -> bool:
        """Whether this node got a certificate from ``issuer`` (an
        intermediate's SHA-256) at or after ``since``: renewed by that lead
        since it took the role."""
        with self._db() as conn:
            return conn.execute("SELECT 1 FROM certs WHERE node_id = ? AND issuer = ?"
                                " AND issued_at >= ?", (node_id, issuer, int(since))
                                ).fetchone() is not None

    def active_without_cert_from(self, issuer: str, since: float) -> list[str]:
        """The active nodes that got no certificate from ``issuer`` since."""
        with self._db() as conn:
            return [r["node_id"] for r in conn.execute(
                "SELECT node_id FROM nodes WHERE state = 'active' AND node_id NOT IN"
                " (SELECT node_id FROM certs WHERE issuer = ? AND issued_at >= ?)",
                (issuer, int(since)))]

    def adopted(self) -> dict[str, int]:
        """node id -> when it was adopted (adopt_cert)."""
        with self._db() as conn:
            return {r["node_id"]: int(r["adopted_at"])
                    for r in conn.execute("SELECT node_id, adopted_at FROM adopted")}

    # -- lookups ------------------------------------------------------------

    def cert(self, fp: str) -> Cert | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM certs WHERE fingerprint = ?", (fp,)).fetchone()
        if row is None:
            return None
        return Cert(row["fingerprint"], row["node_id"], row["serial"], row["issuer"],
                    row["not_after"], bool(row["revoked"]))

    def node(self, node_id: str) -> dict | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT nodes.*, sites.name AS site_name FROM nodes JOIN sites USING (site_id)"
                " WHERE node_id = ?", (node_id,)).fetchone()
        return dict(row) if row else None

    def first_joined(self, node_id: str) -> int:
        """When the probe first joined the fleet: ``enrolled_at`` is the last
        time, and no certificate is ever deleted."""
        with self._db() as conn:
            return int(conn.execute("SELECT MIN(issued_at) AS at FROM certs WHERE node_id = ?",
                                    (node_id,)).fetchone()["at"] or 0)

    def nodes(self) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT nodes.*, sites.name AS site_name,"
                " COALESCE((SELECT MIN(issued_at) FROM certs WHERE certs.node_id ="
                "  nodes.node_id), enrolled_at) AS first_joined,"
                " (SELECT MAX(not_after) FROM certs WHERE certs.node_id = nodes.node_id"
                "  AND revoked = 0) AS cert_not_after"
                " FROM nodes JOIN sites USING (site_id) ORDER BY sites.name, node_name"
            ).fetchall()
        return [dict(r) for r in rows]

    def counts(self) -> dict[str, int]:
        with self._db() as conn:
            rows = conn.execute("SELECT state, COUNT(*) FROM nodes GROUP BY state").fetchall()
        return {r[0]: r[1] for r in rows}

    # -- instances ----------------------------------------------------------

    def claim_instance(self, node_id: str, instance_id: str) -> str:
        """Record that ``instance_id`` speaks for ``node_id``.

        Returns ``ok`` (the current instance, or a new one that replaces
        it: a restart) or ``duplicate_node`` (a replaced instance spoke
        again, or the node is already in conflict). A replaced instance is
        remembered INSTANCE_MEMORY_SECONDS."""
        now = self.now()
        with self._db(write=True) as conn:
            node = conn.execute("SELECT state, instance_id FROM nodes WHERE node_id = ?",
                                (node_id,)).fetchone()
            if node is None:
                return "unknown"
            if node["state"] == "conflict":
                return "duplicate_node"
            if node["instance_id"] == instance_id:
                return "ok"
            conn.execute("DELETE FROM instances WHERE replaced_at < ?",
                         (now - INSTANCE_MEMORY_SECONDS,))
            seen = conn.execute("SELECT 1 FROM instances WHERE node_id = ? AND instance_id = ?",
                                (node_id, instance_id)).fetchone()
            if seen:
                conn.execute("UPDATE nodes SET state = 'conflict', state_reason ="
                             " 'duplicate_instance', state_at = ? WHERE node_id = ?",
                             (now, node_id))
                return "duplicate_node"
            conn.execute("INSERT OR REPLACE INTO instances VALUES (?, ?, ?)",
                         (node_id, node["instance_id"], now))
            conn.execute("UPDATE nodes SET instance_id = ? WHERE node_id = ?",
                         (instance_id, node_id))
        return "ok"

    # -- heartbeat, leave, revoke ------------------------------------------

    def heartbeat(self, node_id: str, *, node_name: str, site_name: str, version: str,
                  edition: str, lead_epoch: int, summary: dict,
                  store_id: str | None = None, replication: dict | None = None,
                  seed: dict | None = None) -> bool:
        """Record a heartbeat; False (nothing recorded) when the node is no
        longer active: revoked or left since the request was checked.

        ``store_id`` is what the node reports replicating to (None: none);
        ``replication`` and ``seed``, when given, replace the last ones
        reported (a heartbeat without them keeps those, with their time)."""
        now = self.now()
        with self._db(write=True) as conn:
            node = conn.execute("SELECT name_by_operator, site_by_operator, state FROM nodes"
                                " WHERE node_id = ?", (node_id,)).fetchone()
            if node is None or node["state"] != "active":
                return False
            conn.execute("UPDATE nodes SET last_seen = ?, version = ?, edition = ?,"
                         " lead_epoch = ?, last_heartbeat = ?, reported_store_id = ?"
                         " WHERE node_id = ?",
                         (now, version, edition, lead_epoch,
                          json.dumps(summary, sort_keys=True), store_id, node_id))
            if replication is not None:
                conn.execute("UPDATE nodes SET replication = ?, replication_at = ?"
                             " WHERE node_id = ?",
                             (json.dumps(replication, sort_keys=True), now, node_id))
            if seed is not None:
                conn.execute("UPDATE nodes SET seed_report = ?, seed_report_at = ?"
                             " WHERE node_id = ?",
                             (json.dumps(seed, sort_keys=True), now, node_id))
            if not node["name_by_operator"]:
                conn.execute("UPDATE nodes SET node_name = ? WHERE node_id = ?",
                             (node_name, node_id))
            if not node["site_by_operator"]:
                conn.execute("UPDATE nodes SET site_id = ? WHERE node_id = ?",
                             (self._site(conn, site_name), node_id))
        return True

    def seen(self, node_id: str) -> None:
        with self._db(write=True) as conn:
            conn.execute("UPDATE nodes SET last_seen = ? WHERE node_id = ?",
                         (self.now(), node_id))

    def set_state(self, node_id: str, state: str, reason: str) -> bool:
        """revoked (from any state) or left (only from active): the node and
        every certificate it holds. False when nothing changed."""
        assert state in ("revoked", "left")
        only = " AND state = 'active'" if state == "left" else ""
        with self._db(write=True) as conn:
            cur = conn.execute("UPDATE nodes SET state = ?, state_reason = ?, state_at = ?"
                               " WHERE node_id = ?" + only,
                               (state, reason, self.now(), node_id))
            if cur.rowcount != 1:
                return False
            conn.execute("UPDATE certs SET revoked = 1 WHERE node_id = ?", (node_id,))
        return cur.rowcount == 1

    def set_labels(self, node_id: str, name: str | None = None, site: str | None = None,
                   reset: bool = False) -> dict | None:
        """The operator's labels: a name and/or a site that win over what
        the node proposes in its heartbeats. ``reset`` hands both back to
        the node (its next heartbeat sets them). The node row, or None."""
        with self._db(write=True) as conn:
            if conn.execute("SELECT 1 FROM nodes WHERE node_id = ?",
                            (node_id,)).fetchone() is None:
                return None
            if reset:
                conn.execute("UPDATE nodes SET name_by_operator = 0, site_by_operator = 0"
                             " WHERE node_id = ?", (node_id,))
            if name is not None:
                conn.execute("UPDATE nodes SET node_name = ?, name_by_operator = 1"
                             " WHERE node_id = ?", (name, node_id))
            if site is not None:
                conn.execute("UPDATE nodes SET site_id = ?, site_by_operator = 1"
                             " WHERE node_id = ?", (self._site(conn, site), node_id))
        return self.node(node_id)

    # -- the store (schema 2) ----------------------------------------------

    def store_id(self) -> str:
        """This lead's store id (created once): what a node reports when it
        replicates here. A different one means another store (repoint)."""
        with self._db(write=True, retired_ok=True) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'store_id'").fetchone()
            if row is not None:
                return row["value"]
            value = str(uuid.uuid4())
            conn.execute("INSERT INTO meta VALUES ('store_id', ?)", (value,))
        return value

    def node_store(self, node_id: str) -> dict | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM node_stores WHERE node_id = ?",
                               (node_id,)).fetchone()
        return dict(row) if row else None

    def node_stores(self) -> dict[str, dict]:
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM node_stores").fetchall()
        return {r["node_id"]: dict(r) for r in rows}

    def update_store(self, node_id: str, **fields) -> None:
        """Insert or update the node's store row with these columns (of
        STORE_COLUMNS; inserting needs bucket_id, bucket_name, org_id)."""
        if not set(fields) <= set(STORE_COLUMNS):
            raise ValueError("not a store column")
        names = [n for n in STORE_COLUMNS if n in fields]
        with self._db(write=True) as conn:
            exists = conn.execute("SELECT 1 FROM node_stores WHERE node_id = ?",
                                  (node_id,)).fetchone()
            if exists:
                if names:
                    conn.execute("UPDATE node_stores SET "
                                 + ", ".join(f"{n} = ?" for n in names)
                                 + " WHERE node_id = ?",
                                 [fields[n] for n in names] + [node_id])
            else:
                values = dict(fields)
                values.setdefault("created_at", self.now())
                names = [n for n in STORE_COLUMNS if n in values]
                conn.execute("INSERT INTO node_stores (node_id, " + ", ".join(names)
                             + ") VALUES (?" + ", ?" * len(names) + ")",
                             [node_id] + [values[n] for n in names])

    # -- verifying a probe's copy (fleet/audit.py) ---------------------------

    def reconcile_report(self, node_id: str, digests: list[tuple[int, dict[str, int]]]) -> int:
        """Record the hours a probe counted. An hour already recorded with
        the same counts keeps its verdict; new counts wait for one. How many
        rows now wait for a verdict."""
        now = self.now()
        with self._db(write=True) as conn:
            for start, counts in digests:
                text = json.dumps(counts, sort_keys=True)
                row = conn.execute("SELECT counts FROM reconcile_windows WHERE node_id = ?"
                                   " AND start = ?", (node_id, start)).fetchone()
                if row is not None and row["counts"] == text:
                    conn.execute("UPDATE reconcile_windows SET reported_at = ? WHERE"
                                 " node_id = ? AND start = ?", (now, node_id, start))
                    continue
                conn.execute("INSERT OR REPLACE INTO reconcile_windows (node_id, start, counts,"
                             " total, reported_at) VALUES (?, ?, ?, ?, ?)",
                             (node_id, start, text, sum(counts.values()), now))
            conn.execute("DELETE FROM reconcile_windows WHERE reported_at < ?",
                         (now - RECONCILE_KEEP_SECONDS,))
            row = conn.execute("SELECT COUNT(*) AS n FROM reconcile_windows WHERE"
                               " node_id = ? AND verdict IS NULL", (node_id,)).fetchone()
        return int(row["n"])

    def reconcile_unjudged(self, limit: int = 1000) -> dict[str, list[tuple[int, dict]]]:
        """Hours waiting for a verdict, by node, oldest first."""
        with self._db() as conn:
            rows = conn.execute("SELECT node_id, start, counts FROM reconcile_windows WHERE"
                                " verdict IS NULL ORDER BY node_id, start LIMIT ?",
                                (limit,)).fetchall()
        out: dict[str, list[tuple[int, dict]]] = {}
        for r in rows:
            try:
                counts = {str(k): int(v) for k, v in json.loads(r["counts"]).items()}
            except (ValueError, TypeError, AttributeError):
                counts = {}
            out.setdefault(r["node_id"], []).append((int(r["start"]), counts))
        return out

    def reconcile_judge(self, node_id: str, start: int, counts: dict[str, int],
                        verdict: str, lead_total: int) -> None:
        """A verdict on an hour, kept only if the probe's counts are still
        the ones judged."""
        with self._db(write=True) as conn:
            conn.execute("UPDATE reconcile_windows SET verdict = ?, lead_total = ?,"
                         " judged_at = ? WHERE node_id = ? AND start = ? AND counts = ?",
                         (verdict, lead_total, self.now(), node_id, start,
                          json.dumps(counts, sort_keys=True)))

    def reconcile_take(self, node_id: str, limit: int) -> list[dict]:
        """The judged hours of a node, oldest first, removed: the heartbeat
        answer carries them (a lost answer costs the probe one resend).
        A read first: most heartbeats have nothing judged, and a write
        transaction on each would contend with the registry's writers."""
        with self._db() as conn:
            if conn.execute("SELECT 1 FROM reconcile_windows WHERE node_id = ?"
                            " AND verdict IS NOT NULL LIMIT 1", (node_id,)).fetchone() is None:
                return []
        with self._db(write=True) as conn:
            rows = conn.execute("SELECT start, total, verdict, lead_total FROM"
                                " reconcile_windows WHERE node_id = ? AND verdict IS NOT NULL"
                                " ORDER BY start LIMIT ?", (node_id, limit)).fetchall()
            for r in rows:
                conn.execute("DELETE FROM reconcile_windows WHERE node_id = ? AND start = ?",
                             (node_id, r["start"]))
        return [dict(r) for r in rows]

    def reconcile_forget(self, node_id: str) -> None:
        with self._db(write=True) as conn:
            conn.execute("DELETE FROM reconcile_windows WHERE node_id = ?", (node_id,))

    def set_token(self, node_id: str, auth_id: str, via: str,
                  directive: str | None = None) -> bool:
        """Record a newly created write token (its authorization id) as the
        node's current one, in one transaction with the check that the node
        is still active: a revoke that landed meanwhile wins (False, nothing
        recorded: the caller deletes the token it just made). The token it
        replaces is queued for deletion (token_deletions)."""
        now = self.now()
        with self._db(write=True) as conn:
            node = conn.execute("SELECT state FROM nodes WHERE node_id = ?",
                                (node_id,)).fetchone()
            row = conn.execute("SELECT auth_id FROM node_stores WHERE node_id = ?",
                               (node_id,)).fetchone()
            if node is None or node["state"] != "active" or row is None:
                return False
            if row["auth_id"] and row["auth_id"] != auth_id:
                conn.execute("INSERT OR IGNORE INTO token_deletions VALUES (?, ?, ?)",
                             (row["auth_id"], node_id, now))
            conn.execute("UPDATE node_stores SET auth_id = ?, token_issued_at = ?,"
                         " token_via = ?, repoint_directive = ?, repoint_result = NULL,"
                         " closed_at = NULL WHERE node_id = ?",
                         (auth_id, now, via, directive, node_id))
        return True

    def close_store(self, node_id: str) -> bool:
        """Revoke or leave: the node's write token is queued for deletion
        and the data plane marked closed (its bucket and data stay). True
        when there was a token to close."""
        now = self.now()
        with self._db(write=True) as conn:
            row = conn.execute("SELECT auth_id FROM node_stores WHERE node_id = ?",
                               (node_id,)).fetchone()
            if row is None:
                return False
            if row["auth_id"]:
                conn.execute("INSERT OR IGNORE INTO token_deletions VALUES (?, ?, ?)",
                             (row["auth_id"], node_id, now))
            conn.execute("UPDATE node_stores SET auth_id = NULL, closed_at ="
                         " COALESCE(closed_at, ?), repoint_directive = NULL"
                         " WHERE node_id = ?", (now, node_id))
        return bool(row["auth_id"])

    def token_deletions(self) -> list[str]:
        with self._db() as conn:
            rows = conn.execute("SELECT auth_id FROM token_deletions ORDER BY since").fetchall()
        return [r["auth_id"] for r in rows]

    def queue_token_deletion(self, auth_id: str, node_id: str) -> None:
        """A token to delete once InfluxDB answers (also on a retired lead:
        it still deletes the tokens it made)."""
        with self._db(write=True, retired_ok=True) as conn:
            conn.execute("INSERT OR IGNORE INTO token_deletions VALUES (?, ?, ?)",
                         (auth_id, node_id, self.now()))

    def token_deleted(self, auth_id: str) -> None:
        with self._db(write=True, retired_ok=True) as conn:
            conn.execute("DELETE FROM token_deletions WHERE auth_id = ?", (auth_id,))

    def forget_store_if_inactive(self, node_id: str, delete, frozen: bool = False) -> str:
        """Delete a node's data, all or nothing, in one transaction with the
        check that the node is not active (a rejoin that lands meanwhile
        wins): ``delete(row)`` deletes the bucket (it may raise, which
        changes nothing here), then the row goes and its token, if any, is
        queued for deletion. ``deleted``, ``active`` or ``none``.

        ``frozen``: on a retired lead (fleet lead promote moved the role): the
        node's record here is as of the move and may still say active, but
        its store here is closed; that is what is checked."""
        with self._db(write=True, retired_ok=frozen) as conn:
            node = conn.execute("SELECT state FROM nodes WHERE node_id = ?",
                                (node_id,)).fetchone()
            row = conn.execute("SELECT * FROM node_stores WHERE node_id = ?",
                               (node_id,)).fetchone()
            if node is None:
                return "active"
            if frozen:
                if row is not None and row["closed_at"] is None:
                    return "active"
            elif node["state"] == "active":
                return "active"
            if row is None:
                return "none"
            delete(dict(row))
            if row["auth_id"]:
                conn.execute("INSERT OR IGNORE INTO token_deletions VALUES (?, ?, ?)",
                             (row["auth_id"], node_id, self.now()))
            conn.execute("DELETE FROM node_stores WHERE node_id = ?", (node_id,))
        return "deleted"

    # -- leads (standbys) -----------------------------------------------------

    def add_lead_token(self, ttl: int, name: str | None = None) -> tuple[str, dict]:
        """A new single-use lead join token: (the token, its record, without
        the hash). Only the SHA-256 is kept."""
        if not 60 <= ttl <= TOKEN_TTL_MAX:
            raise ValueError("ttl out of range")
        token = new_join_token()
        record = {"token_id": secrets.token_hex(4), "token_name": name,
                  "expires_at": self.now() + ttl}
        with self._db(write=True) as conn:
            conn.execute("DELETE FROM lead_requests WHERE (state IN ('open', 'pending')"
                         " AND expires_at < ?) OR (state = 'approved' AND approved_at < ?)",
                         (self.now() - LEAD_REQUEST_KEEP_SECONDS,
                          self.now() - LEAD_PICKUP_SECONDS - LEAD_REQUEST_KEEP_SECONDS))
            conn.execute(
                "INSERT INTO lead_requests (token_hash, token_id, created_at, expires_at,"
                " token_name, state) VALUES (?, ?, ?, ?, ?, 'open')",
                (token_hash(token), record["token_id"], self.now(), record["expires_at"],
                 name))
        return token, record

    def lead_token_usable(self, token: str) -> bool:
        """Whether ``token`` may be answered at all (read only): it exists,
        and is not expired before use, lapsed after approval, or fetched
        more than LEAD_REPLAY_SECONDS ago. Checked before anything the
        caller sent is parsed."""
        now = self.now()
        with self._db() as conn:
            row = conn.execute("SELECT state, expires_at, approved_at, done_at FROM"
                               " lead_requests WHERE token_hash = ?",
                               (token_hash(token),)).fetchone()
        if row is None:
            return False
        if row["state"] in ("open", "pending"):
            return row["expires_at"] >= now
        if row["state"] == "approved":
            return now - (row["approved_at"] or 0) <= LEAD_PICKUP_SECONDS
        return now - (row["done_at"] or 0) <= LEAD_REPLAY_SECONDS

    def lead_request(self, token: str, lead_id: str, lead_name: str, urls: list[str],
                     csr_pem: str) -> tuple[str, dict]:
        """A standby's enrollment, sent again until approved. ("ok", row)
        with the row's state (pending or approved), or ("token_invalid",
        {}): unknown, expired before approval, already fetched, or the same
        token used for another request."""
        now = self.now()
        urls_json = json.dumps(list(urls))
        with self._db(write=True) as conn:
            row = conn.execute("SELECT * FROM lead_requests WHERE token_hash = ?",
                               (token_hash(token),)).fetchone()
            if row is None:
                return "token_invalid", {}
            if row["state"] == "done":
                # The same request again, shortly after the fetch: the same
                # answer (an answer lost on the way). Anything else: spent.
                if (row["lead_id"] == lead_id and row["csr_pem"] == csr_pem
                        and row["urls"] == urls_json and row["lead_name"] == lead_name
                        and now - (row["done_at"] or 0) <= LEAD_REPLAY_SECONDS):
                    return "ok", self._lead_row(row)
                return "token_invalid", {}
            if row["state"] == "open":
                if row["expires_at"] < now:
                    return "token_invalid", {}
                conn.execute(
                    "UPDATE lead_requests SET state = 'pending', lead_id = ?, lead_name = ?,"
                    " urls = ?, csr_pem = ?, requested_at = ? WHERE token_hash = ?",
                    (lead_id, lead_name, urls_json, csr_pem, now, row["token_hash"]))
            elif (row["lead_id"] != lead_id or row["csr_pem"] != csr_pem
                  or row["urls"] != urls_json or row["lead_name"] != lead_name):
                return "token_invalid", {}
            elif row["state"] == "pending" and row["expires_at"] < now:
                return "token_invalid", {}
            elif (row["state"] == "approved"
                  and now - (row["approved_at"] or 0) > LEAD_PICKUP_SECONDS):
                return "token_invalid", {}
            row = conn.execute("SELECT * FROM lead_requests WHERE token_hash = ?",
                               (row["token_hash"],)).fetchone()
        return "ok", self._lead_row(row)

    @staticmethod
    def _lead_row(row) -> dict:
        out = {k: row[k] for k in row.keys() if k != "token_hash"}
        out["urls"] = json.loads(out["urls"]) if out.get("urls") else []
        return out

    def lead_requests(self) -> list[dict]:
        """Every lead request, newest first, without its token hash."""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM lead_requests ORDER BY created_at DESC").fetchall()
        return [self._lead_row(r) for r in rows]

    def approve_lead(self, token_id: str, lead_id: str, cert_pem: str) -> bool:
        """Record the intermediate the root signed for a pending request;
        False when it is no longer pending (or expired)."""
        with self._db(write=True) as conn:
            cur = conn.execute(
                "UPDATE lead_requests SET state = 'approved', cert_pem = ?, approved_at = ?"
                " WHERE token_id = ? AND lead_id = ? AND state = 'pending' AND expires_at >= ?",
                (cert_pem, self.now(), token_id, lead_id, self.now()))
            return cur.rowcount == 1

    def finish_lead(self, token: str, lead_id: str) -> None:
        """The standby fetched its intermediate: the token is spent."""
        with self._db(write=True) as conn:
            conn.execute(
                "UPDATE lead_requests SET state = 'done', done_at = ? WHERE token_hash = ?"
                " AND lead_id = ? AND state = 'approved'",
                (self.now(), token_hash(token), lead_id))

    def lead_snapshot_taken(self, lead_id: str) -> None:
        with self._db(write=True) as conn:
            conn.execute("UPDATE lead_requests SET snapshot_at = ? WHERE lead_id = ?"
                         " AND state = 'done'", (self.now(), lead_id))

    def snapshot(self) -> dict:
        """The registry as a standby keeps a copy of it: sites, nodes (who
        they are, their state and labels, which list they hold), every
        certificate issued (fingerprints, serials, revocations) and the
        instance ids seen. Never a join token (not even its hash), never a
        store's facts (buckets, write-token ids, the store's id: a promoted
        lead has its own InfluxDB), never another lead's request."""
        with self._db() as conn:
            return self._snapshot(conn)

    def retire_and_snapshot(self) -> dict:
        """The final copy for a handover: in ONE write transaction, mark this
        registry retired and read the copy. A write already committed is in
        the copy; any later one (an enrollment or renewal in flight, a
        revocation) is refused (RegistryRetired). Idempotent."""
        with self._db(write=True, retired_ok=True) as conn:
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('retired', '1')")
            return self._snapshot(conn)

    def unretire(self) -> None:
        """A retired lead takes the role back without the lead it handed
        over to (`fleet lead promote --old-lead-gone`): its registry, frozen
        at its retirement, is written to again, under a new store id (every
        probe is repointed here)."""
        with self._db(write=True, retired_ok=True) as conn:
            for r in conn.execute("SELECT node_id FROM nodes WHERE state = 'active'").fetchall():
                self._open_gap(conn, r["node_id"])
            conn.execute("DELETE FROM meta WHERE key IN ('retired', 'store_id')")

    @staticmethod
    def _open_gap(conn, node_id: str) -> None:
        """This lead takes the role back: what the probe sent since it last
        reported here is on the lead that led meanwhile. Read before the
        import replaces ``last_seen``; an earlier open gap stands."""
        conn.execute(
            "UPDATE node_stores SET gap_since = MIN(closed_at, COALESCE((SELECT last_seen FROM"
            " nodes WHERE nodes.node_id = node_stores.node_id), closed_at))"
            " WHERE node_id = ? AND closed_at IS NOT NULL AND gap_since IS NULL", (node_id,))

    def retired(self) -> bool:
        with self._db() as conn:
            return conn.execute("SELECT 1 FROM meta WHERE key = 'retired'").fetchone() \
                is not None

    @staticmethod
    def _snapshot(conn) -> dict:
        sites = [dict(r) for r in conn.execute(
            "SELECT site_id, name, created_at FROM sites ORDER BY created_at")]
        nodes = [dict(r) for r in conn.execute(
            "SELECT node_id, node_name, name_by_operator, site_id, site_by_operator,"
            " state, state_reason, state_at, enrolled_at, last_seen, instance_id,"
            " version, edition, lead_epoch, last_heartbeat FROM nodes ORDER BY enrolled_at")]
        for node in nodes:
            node["keeps_history"] = keeps_history(node)
            del node["last_heartbeat"]
        certs = [dict(r) for r in conn.execute(
            "SELECT fingerprint, node_id, serial, issuer, issued_at, not_after, revoked"
            " FROM certs ORDER BY issued_at")]
        instances = [dict(r) for r in conn.execute(
            "SELECT node_id, instance_id, replaced_at FROM instances")]
        return {"sites": sites, "nodes": nodes, "certs": certs, "instances": instances}

    # -- taking the lead role over (fleet lead promote) ----------------------------

    def import_snapshot(self, reg: dict, seed_days: int, now: int | None = None,
                        skip: str | None = None) -> int:
        """A registry copy from the lead handing over (Registry.snapshot):
        sites, nodes, certificates and instances, in one transaction,
        upserted (a row this registry has is updated in place: a node's
        store row may point at it). The store's id is dropped, so every
        probe is told to repoint here; what each probe last reported here
        is cleared. What a node sent to another lead is not here: its row
        says since when (``gap_since``), and a node that never sent anything
        here gets a seed hint, copy from when it joined, minus ``seed_days``
        (the range the handing-over lead held). So does a node that left
        after it was at another lead, for when it joins again. Idempotent.
        Returns the nodes imported."""
        now = self.now() if now is None else now
        with self._db(write=True, retired_ok=True) as conn:
            # A retired lead taking the role back: it serves again.
            conn.execute("DELETE FROM meta WHERE key = 'retired'")
            for site in reg.get("sites") or []:
                conn.execute(
                    "INSERT INTO sites (site_id, name, created_at) VALUES (?, ?, ?)"
                    " ON CONFLICT(site_id) DO UPDATE SET name = excluded.name",
                    (site["site_id"], site["name"], site["created_at"]))
            for n in reg.get("nodes") or []:
                known = conn.execute("SELECT MAX(enrolled_at, COALESCE(last_seen, 0)) AS at FROM"
                                     " nodes WHERE node_id = ?", (n["node_id"],)).fetchone()
                elsewhere = n["state"] == "active" or known is None or known["at"] < max(
                    n["enrolled_at"], n.get("last_seen") or 0)
                if elsewhere:
                    self._open_gap(conn, n["node_id"])
                conn.execute(
                    "INSERT INTO nodes (node_id, node_name, name_by_operator, site_id,"
                    " site_by_operator, state, state_reason, state_at, enrolled_at, last_seen,"
                    " instance_id, version, edition, lead_epoch) VALUES (?, ?, ?, ?, ?, ?, ?,"
                    " ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(node_id) DO UPDATE SET"
                    " node_name = excluded.node_name,"
                    " name_by_operator = excluded.name_by_operator,"
                    " site_id = excluded.site_id, site_by_operator = excluded.site_by_operator,"
                    " state = excluded.state, state_reason = excluded.state_reason,"
                    " state_at = excluded.state_at, enrolled_at = excluded.enrolled_at,"
                    " last_seen = excluded.last_seen, instance_id = excluded.instance_id,"
                    " version = excluded.version, edition = excluded.edition,"
                    " lead_epoch = excluded.lead_epoch, reported_store_id = NULL,"
                    " replication = NULL, replication_at = NULL",
                    (n["node_id"], n["node_name"], n["name_by_operator"], n["site_id"],
                     n["site_by_operator"], n["state"], n.get("state_reason"), n["state_at"],
                     n["enrolled_at"], n.get("last_seen"), n["instance_id"], n.get("version"),
                     n.get("edition"), n.get("lead_epoch")))
                store = conn.execute("SELECT closed_at, token_issued_at FROM node_stores"
                                     " WHERE node_id = ?", (n["node_id"],)).fetchone()
                # No hint for this lead's own installation (``skip``): its
                # data is its own bucket, never a copy.
                if (elsewhere and (store is None or only_copied(store))
                        and n["node_id"] != skip):
                    conn.execute(
                        "INSERT INTO seed_hints (node_id, since) VALUES (?, ?)"
                        " ON CONFLICT(node_id) DO UPDATE SET since = excluded.since",
                        (n["node_id"], int(n["enrolled_at"]) - seed_days * 86400))
            for c in reg.get("certs") or []:
                conn.execute(
                    "INSERT INTO certs (fingerprint, node_id, serial, issuer, issued_at,"
                    " not_after, revoked) VALUES (?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(fingerprint) DO UPDATE SET revoked = MAX(revoked,"
                    " excluded.revoked)",
                    (c["fingerprint"], c["node_id"], c["serial"], c["issuer"], c["issued_at"],
                     c["not_after"], c["revoked"]))
            for i in reg.get("instances") or []:
                conn.execute("INSERT OR IGNORE INTO instances (node_id, instance_id,"
                             " replaced_at) VALUES (?, ?, ?)",
                             (i["node_id"], i["instance_id"], i["replaced_at"]))
            # A new store id: every probe reports another, and is repointed here.
            conn.execute("DELETE FROM meta WHERE key = 'store_id'")
        return len(reg.get("nodes") or [])

    def seed_hint(self, node_id: str) -> int | None:
        with self._db() as conn:
            row = conn.execute("SELECT since FROM seed_hints WHERE node_id = ?",
                               (node_id,)).fetchone()
        return int(row["since"]) if row else None

    def drop_seed_hint(self, node_id: str) -> None:
        with self._db(write=True, retired_ok=True) as conn:
            conn.execute("DELETE FROM seed_hints WHERE node_id = ?", (node_id,))

    def close_all_stores(self) -> int:
        """Every open store row closed (a lead retiring: fleet lead promote
        on another): the write tokens are queued for deletion, the buckets
        and their data stay. A move back seeds each probe's gap from then."""
        now = self.now()
        with self._db(write=True, retired_ok=True) as conn:
            rows = conn.execute("SELECT node_id, auth_id FROM node_stores WHERE closed_at IS"
                                " NULL").fetchall()
            for r in rows:
                if r["auth_id"]:
                    conn.execute("INSERT OR IGNORE INTO token_deletions VALUES (?, ?, ?)",
                                 (r["auth_id"], r["node_id"], now))
            conn.execute("UPDATE node_stores SET closed_at = ?, auth_id = NULL WHERE"
                         " closed_at IS NULL", (now,))
        return len(rows)

    def find(self, ref: str) -> list[dict]:
        """Nodes matching a reference: the whole id, a prefix of at least 8
        of its characters, or the exact name."""
        ref = ref.strip()
        out = []
        for node in self.nodes():
            if (node["node_id"] == ref or node["node_name"] == ref
                    or (len(ref) >= 8 and node["node_id"].startswith(ref.lower()))):
                out.append(node)
        return out
