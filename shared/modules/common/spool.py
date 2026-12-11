"""The measurement spool: where a probe without a local InfluxDB keeps what
its exporters write until the fleet's lead has stored it.

Every exporter writes through :func:`write_api`. With ``MEASUREMENT_SINK``
unset or ``influxdb`` (every install today) that is the local InfluxDB's
synchronous write API, exactly as before. With ``MEASUREMENT_SINK=spool``
it is :class:`SpoolWriteApi`, which appends the same points, as InfluxDB
line protocol, to a SQLite file at ``SPOOL_PATH``.

The data shape, one row per ``write()`` call and precision::

    batch(id, precision, lines, first_ts, appended, body, tries)

``id`` is the order to ship in and the handle an acknowledgment names;
``precision`` is the line protocol's (``s``, ``ms``, ``us``, ``ns``), as
the lead's ``/api/v2/write`` takes it; ``first_ts`` is the oldest point's
time in Unix seconds; ``body`` is the lines, newline-joined, as the
exporter's client would have sent them. Every line carries its timestamp
(one is added at append if a point has none), so sending a row twice
stores each point once: InfluxDB keeps one value per series, field and
timestamp. ``tries`` is how many times the lead has already refused these
lines as content: 0 for a row an exporter just appended, and the dead
letter's count for a row :meth:`Spool.requeue` put back.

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
shipper moves it to ``dead`` (:meth:`Spool.settle`, one row per refused
line): out of the sending order, still on the disk and counted in
:meth:`Spool.stats`, never deleted here. It is a hole in the lead's copy
that only a person can explain.

**A dead letter is sent again only by hand.** ``python -m
fleet.deadletters list`` shows the dead letters by the hour their points
start in and the status the lead gave (:meth:`Spool.dead_groups`), and
``requeue`` puts those rows back at the end of the sending order, carrying
the count of refusals they already have (:meth:`Spool.requeue`). The two
tables hold the same bodies: a row moves between them, and neither path
deletes one. Refused once more, it returns to ``dead`` with ``tries`` one
higher, the new status and a new ``dead_at``, and nothing requeues it on
its own: a line the lead can never store would otherwise cost the same
requests forever.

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
    body BLOB NOT NULL,
    tries INTEGER NOT NULL DEFAULT 0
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
    dead_at REAL NOT NULL,
    tries INTEGER NOT NULL DEFAULT 1
);
"""

#: ``tries`` by table, for a spool a release before it created: every row
#: of ``batch`` has been refused no times, every row of ``dead`` once (the
#: refusal that put it there). Both are the count those rows would carry
#: had the column always been here, so no row is read differently for
#: having been written by an older agent.
_ADDED_COLUMNS = (("batch", "tries", "INTEGER NOT NULL DEFAULT 0"),
                  ("dead", "tries", "INTEGER NOT NULL DEFAULT 1"))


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
class DeadGroup:
    """Dead letters that start in the same hour and were refused with the
    same status: what a person decides about together."""

    #: The hour (UTC) the group's points start in, Unix seconds.
    hour: int
    #: The status the lead's InfluxDB (or the route) gave them.
    status: int
    lines: int
    bytes: int
    #: The oldest refusal in the group, Unix seconds: since when they wait.
    held_since: float
    #: The most refusals any row in the group carries (1 after the first).
    tries: int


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


def _migrate(db: sqlite3.Connection) -> None:
    """Add the columns a spool made by an earlier release lacks, keeping
    every row it holds. Only ``ALTER TABLE ... ADD COLUMN``: a spool is
    measurements nobody else has yet, so nothing here rewrites or drops a
    table. Two processes opening the same old file at once both try; the
    loser reads its own column as a duplicate and goes on."""
    for table, column, kind in _ADDED_COLUMNS:
        if column in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
            continue
        try:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc):
                raise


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
                    _migrate(db)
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
        db = self._conn()
        now = time.time()
        moved = 0
        with db:
            for i in ids:
                # A dead letter gets its own id: a batch's could already be
                # one of settle()'s. A row leaves the sending order only once
                # its copy is in `dead`, in the same transaction.
                cur = db.execute(
                    "INSERT INTO dead (precision, lines, first_ts, appended, body, status,"
                    " dead_at, tries) SELECT precision, lines, first_ts, appended, body, ?, ?,"
                    " tries + 1 FROM batch WHERE id = ?", (status, now, i))
                if cur.rowcount == 1:
                    db.execute("DELETE FROM batch WHERE id = ?", (i,))
                    moved += 1
        return moved

    def _tries_of(self, ids: list[int]) -> dict[bytes, int]:
        """How many times each line of rows ``ids`` has been refused, for
        the rows that carry a count at all (only ones :meth:`requeue` put
        back, so usually none and no rows to read)."""
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        out: dict[bytes, int] = {}
        for body, tries in self._conn().execute(
                f"SELECT body, tries FROM batch WHERE tries > 0 AND id IN ({marks})", ids):
            for line in body.split(b"\n"):
                out[line] = max(out.get(line, 0), tries)
        return out

    def settle(self, ids: Iterable[int], precision: str,
               refused: Iterable[tuple[bytes, int]]) -> None:
        """The lead stored every line of rows ``ids`` but ``refused`` (each
        a line and the status it was refused with): in one transaction the
        rows leave the sending order and each refused line is kept in
        ``dead``, one row per line, never deleted here. A line that had
        been refused before (requeued by hand) is kept with one more try to
        its name, so ``fleet.deadletters`` shows how often the lead has
        turned it down."""
        ids = list(ids)
        refused = list(refused)
        now = time.time()
        tried = self._tries_of(ids) if refused else {}
        dead = [(precision, 1, int(line.rpartition(b" ")[2]) // _DIVISORS[precision], now,
                 line, status, now, tried.get(line, 0) + 1) for line, status in refused]
        db = self._conn()
        with db:
            db.executemany(
                "INSERT INTO dead (precision, lines, first_ts, appended, body, status,"
                " dead_at, tries) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", dead)
            db.executemany("DELETE FROM batch WHERE id = ?", [(i,) for i in ids])

    def dead_groups(self) -> list[DeadGroup]:
        """The dead letters, grouped by the hour their points start in and
        the status the lead gave them, oldest hour first. Each group is a
        hole in the lead's copy that a person can look at and, once the
        reason is gone, requeue."""
        if self._not_yet():
            return []
        return [DeadGroup(*row) for row in self._conn().execute(
            "SELECT first_ts / 3600 * 3600, status, coalesce(sum(lines), 0),"
            " coalesce(sum(length(body)), 0), min(dead_at), max(tries) FROM dead"
            " GROUP BY first_ts / 3600, status ORDER BY 1, 2")]

    def requeue(self, hours: Iterable[int] | None = None) -> tuple[int, int, list[int]]:
        """Put dead letters back in the sending order: all of them, or the
        ones whose points start in one of ``hours`` (any second within the
        hour). The bodies, their precision and their refusal count move
        unchanged; the rows go to the end of the order, so what is waiting
        now is sent first. One transaction: a row is in exactly one of the
        two tables at every moment, and none is deleted.

        Returns ``(lines, bytes, hours moved)``. Nothing resends them by
        itself afterwards: refused again, they come back here."""
        if self._not_yet():
            return 0, 0, []  # no file: nothing to move, and none is created
        db = self._conn()
        where, params = "", ()
        if hours is not None:
            wanted = sorted({int(h) // 3600 for h in hours})
            if not wanted:
                return 0, 0, []
            marks = ",".join("?" * len(wanted))
            where = f" WHERE first_ts / 3600 IN ({marks})"
            params = tuple(wanted)
        db.execute("BEGIN IMMEDIATE")
        try:
            rows = db.execute("SELECT id, precision, lines, first_ts, appended, body, tries"
                              " FROM dead" + where, params).fetchall()
            if rows:
                db.executemany(
                    "INSERT INTO batch (precision, lines, first_ts, appended, body, tries)"
                    " VALUES (?, ?, ?, ?, ?, ?)", [row[1:] for row in rows])
                db.executemany("DELETE FROM dead WHERE id = ?", [(row[0],) for row in rows])
            db.commit()
        except BaseException:
            db.rollback()
            raise
        return (sum(row[2] for row in rows), sum(len(row[5]) for row in rows),
                sorted({row[3] // 3600 * 3600 for row in rows}))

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
