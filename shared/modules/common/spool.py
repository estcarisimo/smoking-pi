"""The measurement spool: where a probe without a local InfluxDB keeps what
its exporters write until the fleet's lead has stored it.

Every exporter writes through :func:`write_api`. With ``MEASUREMENT_SINK``
unset or ``influxdb`` (every install today) that is the local InfluxDB's
synchronous write API, exactly as before. With ``MEASUREMENT_SINK=spool``
it is :class:`SpoolWriteApi`, which appends the same points, as InfluxDB
line protocol, to a SQLite file at ``SPOOL_PATH``.

The data shape, one row per ``write()`` call and precision::

    batch(id, precision, lines, first_ts, appended, body)

``id`` is the order to ship in and the handle an acknowledgment names;
``precision`` is the line protocol's (``s``, ``ms``, ``us``, ``ns``), as
the lead's ``/api/v2/write`` takes it; ``first_ts`` is the oldest point's
time in Unix seconds; ``body`` is the lines, newline-joined, as the
exporter's client would have sent them. Every line carries its timestamp
(one is added at append if a point has none), so sending a row twice
stores each point once: InfluxDB keeps one value per series, field and
timestamp.

**Nothing is dropped unacknowledged.** Rows leave only through
:meth:`Spool.ack`, which the shipper calls for rows the lead answered 204.
When the spool holds :data:`MAX_BYTES`, or its disk has less than
:data:`MIN_FREE_BYTES` free, :meth:`Spool.append` raises
:class:`SpoolFull` instead of writing. The exporter sees a failed write,
as when InfluxDB is down (``rrd2influx`` keeps its RRD state and exports
the window again). Each refused ``write()`` is counted in ``meta``
(``refused_writes``, ``last_refused``), which :meth:`Spool.stats` reports.
That is a count of refused write attempts, not of points lost: a writer
that retries counts every attempt, and ``rrd2influx`` loses nothing at all
(it exports the window again once there is room). It says the spool is
refusing, and since when; what a writer did about it is the writer's.

The bounds are checked and the rows inserted under one write lock
(``BEGIN IMMEDIATE``), so concurrent writers cannot overshoot them together.

**A row the lead refuses as content is kept, apart.** When the lead's
InfluxDB answers a row 400 (its points are invalid), sending it again can
never succeed, and holding it at the head would stop every later row. The
shipper moves it to ``dead`` (:meth:`Spool.dead_letter`): out of the
sending order, still on the disk and counted in :meth:`Spool.stats`,
never deleted here. It is a hole in the lead's copy that only a person can
explain.

**Last values survive a restart.** A few exporters mark a change against
the last value they wrote (``public_ip``'s address, ``resolver_identity``'s
owners, ``wifi_link``'s uplink) and read that value back from InfluxDB when
they start. With the spool there is nothing to read back, so they keep it
here instead (:func:`recall`, :func:`remember`: a ``state:`` row in
``meta``), after the point is written. A crash between the two marks the
same change once more at the next start; losing it would be worse.

SQLite in WAL mode with ``synchronous=NORMAL``: each append is one
transaction and no fsync; the WAL is synced at checkpoints. A power cut can
lose the last few seconds of appends, never corrupt the file. Several
processes append at once (each exporter is its own); they wait for each
other up to :data:`BUSY_TIMEOUT` seconds.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

DEFAULT_PATH = "/spool/measurements.db"
#: Modes of the spool's file and directory (_shared).
SHARED_FILE_MODE = 0o666
SHARED_DIR_MODE = 0o777
#: What the spool may hold, live rows and SQLite's overhead. Staging's whole
#: probe writes about 13 MB of line protocol a day (9.4 MB/day measured for
#: rrd2influx, wifi_link, dns_wizard, measurement_budget and uplink_traffic,
#: scaled by InfluxDB's points counter), so ≈ 80 days of an unreachable lead.
MAX_BYTES = 1 << 30
#: The spool never takes the disk below this: SmokePing's RRDs and the
#: rest of the host share it.
MIN_FREE_BYTES = 512 << 20
BUSY_TIMEOUT = 30.0

#: Seconds per unit of each precision, to read ``first_ts``.
_DIVISORS = {"s": 1, "ms": 10**3, "us": 10**6, "ns": 10**9}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS batch (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    precision TEXT NOT NULL,
    lines INTEGER NOT NULL,
    first_ts INTEGER NOT NULL,
    appended REAL NOT NULL,
    body BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value
);
CREATE TABLE IF NOT EXISTS dead (
    id INTEGER PRIMARY KEY,
    precision TEXT NOT NULL,
    lines INTEGER NOT NULL,
    first_ts INTEGER NOT NULL,
    appended REAL NOT NULL,
    body BLOB NOT NULL,
    status INTEGER NOT NULL,
    dead_at REAL NOT NULL
);
"""


class SpoolFull(Exception):
    """The spool is at its size limit or its disk is short: nothing written."""


@dataclass(frozen=True)
class Batch:
    id: int
    precision: str
    lines: int
    first_ts: int
    body: bytes


@dataclass(frozen=True)
class Stats:
    batches: int
    lines: int
    bytes: int
    #: Oldest point not yet acknowledged, Unix seconds; None when empty.
    oldest_point: int | None
    #: When the oldest unacknowledged row was appended; None when empty.
    oldest_appended: float | None
    #: write() calls refused for want of room (each retry counts again).
    refused_writes: int
    last_refused: float | None
    #: Body bytes waiting to be sent (not the file's size: see ``bytes``).
    pending_bytes: int = 0
    #: Rows the lead refused as content, kept apart (:meth:`Spool.dead_letter`).
    dead_batches: int = 0
    dead_lines: int = 0
    #: The oldest point among them, Unix seconds; None when there is none.
    oldest_dead_point: int | None = None
    #: The hours (UTC) those rows start in: holes in the lead's copy.
    dead_hours: int = 0


def _shared(path: str) -> None:
    """The spool's directory and file, writable by every container that
    opens them: the writers run as root, the fleet agent that ships and
    deletes as ``nobody`` (fleet/Dockerfile), and SQLite needs to write the
    file and create its ``-wal``/``-shm`` beside it (with the file's mode).
    The volume holds measurements only, never a secret. Done by whoever
    owns each; a failure is left for SQLite to say."""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    for target, mode in ((folder, SHARED_DIR_MODE), (path, SHARED_FILE_MODE)):
        try:
            if target == path and not os.path.exists(path):
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
                try:
                    os.fchmod(fd, mode)  # the umask trimmed os.open's mode
                finally:
                    os.close(fd)
            info = os.stat(target)
            if info.st_uid == os.geteuid() and info.st_mode & 0o777 != mode:
                os.chmod(target, mode)
        except OSError:
            pass


class Spool:
    def __init__(self, path: str, max_bytes: int = MAX_BYTES,
                 min_free: int = MIN_FREE_BYTES):
        self.path = path
        self.max_bytes = max_bytes
        self.min_free = min_free
        self._db: sqlite3.Connection | None = None
        self._kept: dict[str, str] = {}

    def _conn(self) -> sqlite3.Connection:
        # One connection per Spool, used from the thread that opened it:
        # every exporter writes from its main thread.
        if self._db is None:
            _shared(self.path)
            db = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT)
            # Writers opening a new file at once: switching it to WAL can
            # answer "locked" at once instead of waiting, so wait here.
            deadline = time.monotonic() + BUSY_TIMEOUT
            while True:
                try:
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute("PRAGMA synchronous=NORMAL")
                    db.executescript(_SCHEMA)
                    break
                except sqlite3.OperationalError as exc:
                    # The primary code: under WAL it can come extended
                    # (SQLITE_BUSY_RECOVERY, SQLITE_BUSY_SNAPSHOT).
                    if (exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY
                            or time.monotonic() > deadline):
                        db.close()
                        raise
                    time.sleep(0.05)
            self._db = db
        return self._db

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def held_bytes(self) -> int:
        """Pages in use: the file's size less the pages acks freed for reuse."""
        db = self._conn()
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        free = db.execute("PRAGMA freelist_count").fetchone()[0]
        size = db.execute("PRAGMA page_size").fetchone()[0]
        return (pages - free) * size

    def _room(self, incoming: int) -> bool:
        st = os.statvfs(os.path.dirname(os.path.abspath(self.path)))
        return (self.held_bytes() + incoming <= self.max_bytes
                and st.f_bavail * st.f_frsize - incoming >= self.min_free)

    def append(self, lines_by_precision: Mapping[str, list[str]]) -> None:
        """Store each precision's lines as one row, all in one transaction.

        Every line must end in its timestamp (:class:`SpoolWriteApi` sees to
        it). Raises :class:`SpoolFull`, having written nothing, when there
        is no room.
        """
        rows = []
        for precision, lines in lines_by_precision.items():
            if not lines:
                continue
            first = min(int(line.rpartition(" ")[2]) for line in lines)
            body = "\n".join(lines).encode()
            rows.append((precision, len(lines), first // _DIVISORS[precision], body))
        if not rows:
            return
        db = self._conn()
        # The write lock first, so that no other writer fills the room
        # between the check and the insert.
        db.execute("BEGIN IMMEDIATE")
        try:
            room = self._room(sum(len(r[3]) for r in rows))
            if room:
                now = time.time()
                db.executemany(
                    "INSERT INTO batch (precision, lines, first_ts, appended, body)"
                    " VALUES (?, ?, ?, ?, ?)",
                    [(p, n, first, now, body) for p, n, first, body in rows])
                db.commit()
        except BaseException:
            db.rollback()
            raise
        if not room:
            db.rollback()
            self._refused()
            raise SpoolFull(f"spool {self.path} is full or its disk is short")

    def _refused(self) -> None:
        db = self._conn()
        try:
            with db:
                db.execute("INSERT INTO meta VALUES ('refused_writes', 1) ON CONFLICT(key)"
                           " DO UPDATE SET value = value + 1")
                db.execute("INSERT OR REPLACE INTO meta VALUES ('last_refused', ?)",
                           (time.time(),))
        except sqlite3.OperationalError:
            pass  # a disk too full to count on; the raise that follows still says so

    def remember(self, key: str, value) -> None:
        """Keep ``value`` (JSON) under ``key`` until replaced. Written only
        when it changed; a disk too full to take it loses the value, not
        the exporter's cycle (the next start then marks no change)."""
        text = json.dumps(value, sort_keys=True)
        if self._kept.get(key) == text:
            return
        db = self._conn()
        try:
            with db:
                db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"state:{key}", text))
        except sqlite3.OperationalError:
            return
        self._kept[key] = text

    def recall(self, key: str):
        """The value last kept under ``key``, or None."""
        row = self._conn().execute("SELECT value FROM meta WHERE key = ?",
                                   (f"state:{key}",)).fetchone()
        if row is None:
            return None
        try:
            value = json.loads(row[0])
        except ValueError:
            return None  # as when InfluxDB cannot be read: no change is marked
        self._kept[key] = row[0]
        return value

    def _not_yet(self) -> bool:
        """No file yet, and none opened: nothing was ever spooled here. The
        agent (``nobody``) may start before the first writer (root) has
        created the file in a folder only root can write to; that is an
        empty spool, not an unreadable one."""
        return self._db is None and not os.path.exists(self.path)

    def peek(self, max_bytes: int) -> list[Batch]:
        """The oldest rows, in order, up to ``max_bytes`` of body (at least one)."""
        if self._not_yet():
            return []
        out: list[Batch] = []
        total = 0
        for row in self._conn().execute(
                "SELECT id, precision, lines, first_ts, body FROM batch ORDER BY id"):
            if out and total + len(row[4]) > max_bytes:
                break
            out.append(Batch(*row))
            total += len(row[4])
        return out

    def ack(self, ids: Iterable[int]) -> int:
        """Forget rows the lead has stored. Acking a row twice is harmless."""
        db = self._conn()
        with db:
            cur = db.executemany("DELETE FROM batch WHERE id = ?", [(i,) for i in ids])
        return cur.rowcount

    def dead_letter(self, ids: Iterable[int], status: int) -> int:
        """Move rows the lead refused as content out of the sending order,
        keeping them (see the module docstring). Returns how many moved."""
        ids = list(ids)
        db = self._conn()
        now = time.time()
        with db:
            db.executemany(
                "INSERT OR IGNORE INTO dead SELECT id, precision, lines, first_ts, appended,"
                " body, ?, ? FROM batch WHERE id = ?", [(status, now, i) for i in ids])
            cur = db.executemany("DELETE FROM batch WHERE id = ?", [(i,) for i in ids])
        return cur.rowcount

    def settle(self, ids: Iterable[int], precision: str,
               refused: Iterable[tuple[bytes, int]]) -> None:
        """The lead stored every line of rows ``ids`` but ``refused`` (each
        a line and the status it was refused with): in one transaction the
        rows leave the sending order and each refused line is kept in
        ``dead``, one row per line, never deleted here."""
        ids = list(ids)
        now = time.time()
        dead = [(precision, 1, int(line.rpartition(b" ")[2]) // _DIVISORS[precision], now,
                 line, status, now) for line, status in refused]
        db = self._conn()
        with db:
            db.executemany(
                "INSERT INTO dead (precision, lines, first_ts, appended, body, status, dead_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)", dead)
            db.executemany("DELETE FROM batch WHERE id = ?", [(i,) for i in ids])

    def stats(self) -> Stats:
        if self._not_yet():
            return Stats(0, 0, 0, None, None, 0, None)
        db = self._conn()
        batches, lines, oldest_point, oldest_appended, pending = db.execute(
            "SELECT count(*), coalesce(sum(lines), 0), min(first_ts), min(appended),"
            " coalesce(sum(length(body)), 0) FROM batch").fetchone()
        dead_batches, dead_lines, oldest_dead, dead_hours = db.execute(
            "SELECT count(*), coalesce(sum(lines), 0), min(first_ts),"
            " count(DISTINCT first_ts / 3600) FROM dead").fetchone()
        meta = dict(db.execute("SELECT key, value FROM meta WHERE key NOT LIKE 'state:%'"))
        return Stats(batches=batches, lines=lines, bytes=self.held_bytes(),
                     oldest_point=oldest_point, oldest_appended=oldest_appended,
                     refused_writes=int(meta.get("refused_writes", 0)),
                     last_refused=meta.get("last_refused"), pending_bytes=pending,
                     dead_batches=dead_batches, dead_lines=dead_lines,
                     oldest_dead_point=oldest_dead, dead_hours=dead_hours)


class SpoolWriteApi:
    """The part of influxdb_client's synchronous ``WriteApi`` the exporters
    use: ``write(bucket=..., record=...)`` with a Point or a list of them.
    The bucket is not kept: a probe writes one bucket, INFLUX_BUCKET."""

    def __init__(self, spool: Spool):
        self.spool = spool

    def write(self, bucket: str, org: str | None = None, record=None, **_kwargs) -> None:
        points = [record] if hasattr(record, "to_line_protocol") else list(record or ())
        by_precision: dict[str, list[str]] = {}
        now_ns = time.time_ns()
        for point in points:
            if not hasattr(point, "to_line_protocol"):
                raise TypeError(f"the spool takes Points, not {type(point).__name__}")
            line = point.to_line_protocol()
            if not line:
                continue  # a point with no fields, which InfluxDB would not store either
            precision = str(point.write_precision)
            if not line.rpartition(" ")[2].lstrip("-").isdigit():
                # No timestamp: InfluxDB would stamp it on arrival; stamp it
                # here so a resend stores the same point, not a second one.
                line, precision = f"{line} {now_ns}", "ns"
            by_precision.setdefault(precision, []).append(line)
        self.spool.append(by_precision)


def sink(env: Mapping[str, str] = os.environ) -> str:
    """``influxdb`` (unset or empty too) or ``spool``; anything else raises."""
    value = env.get("MEASUREMENT_SINK") or "influxdb"
    if value not in ("influxdb", "spool"):
        raise ValueError(f"MEASUREMENT_SINK must be influxdb or spool, not {value!r}")
    return value


def recall(api, key: str, read: Callable[[], object]):
    """An exporter's last value at start: from the spool when ``api`` writes
    it, else ``read()`` (the exporter's own InfluxDB query, as before)."""
    if isinstance(api, SpoolWriteApi):
        return api.spool.recall(key)
    return read()


def remember(api, key: str, value) -> None:
    """Keep the value :func:`recall` returns at the next start. Nothing with
    InfluxDB: there the points written are the record."""
    if isinstance(api, SpoolWriteApi):
        api.spool.remember(key, value)


def write_api(client, env: Mapping[str, str] = os.environ):
    """Where an exporter's points go: the local InfluxDB, or the spool."""
    if sink(env) == "influxdb":
        from influxdb_client.client.write_api import SYNCHRONOUS
        return client.write_api(write_options=SYNCHRONOUS)
    # Opened now, so that a spool that cannot be written stops the exporter
    # at start instead of failing every write like a down lead.
    store = Spool(env.get("SPOOL_PATH") or DEFAULT_PATH)
    store._conn()
    return SpoolWriteApi(store)
