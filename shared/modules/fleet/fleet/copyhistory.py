"""Copy the history another lead holds of the fleet to this one
(docs/fleet.md, "Bringing the history over").

``python -m fleet.copyhistory [--from LEAD] [--status]`` is run by
``smoking-pi fleet lead copy-history`` in a one-off container of the
``fleet-lead`` service, on a standby (before the move) or on the lead that
took the role (after it).

One hour of one bucket at a time: the other lead counts it and sends its
points (fleet/history.py), this one writes them and reads them back. The hour
is done when every value is here. A count here would not say that: in the hour
in which the role moved, this lead also has points of its own.

* **Resumable.** The ledger (:class:`Ledger`) records each hour once
  InfluxDB here has it, so a run stopped anywhere goes on from there. A point
  written twice is one point.
* **Confirmed after the move.** While the other lead leads, an hour that was
  copied can still grow: a probe's queue brings old points. Such an hour is
  counted once more there when that lead is retired, and copied again when it
  grew.
* **The record closes on evidence.** A period this lead lacks (``gaps``,
  fleet/store.py) goes only where a lead that was copied from says that it
  led then, and its points of that time are here, by a count of that lead
  after it stopped leading. A count of zero is no evidence. The rest stays,
  and the command says why (:func:`still_missing`).
* **This Pi's own measurements are in its own InfluxDB**, but for the time it
  kept no store (``role probe --no-store``) and what it lost since. The other
  lead has a bucket of them from when it led. The active lead reads each hour
  of that bucket and of the one it measures into (``INFLUX_BUCKET``), and
  writes there the values that it lacks. Such an hour is done when each value
  the other lead sent has one here in its place: the same series, field and
  time. Counts do not say that. Two things can differ in an hour that is done:
  a value that this Pi had is kept, whatever the other lead has there, and a
  detection it withdrew (:data:`CORRECTED`) does not come back, since those are
  copied only for an hour of which nothing is here. A standby leaves its own
  hours for when it leads: what it writes to that bucket goes to the active
  lead through its queue, and weeks of them would fill it.
* **Nothing is deleted**, and nothing is changed on the other lead.
* **Every run ends the same way** (:meth:`Copy._end`): what it did, then each
  lead that led this fleet before and is not finished, with the command that
  goes on (:meth:`Copy._others`), then one verdict. The exit code follows it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import gzip
import json
import math
import re
import shlex
import shutil
import sqlite3
import sys
import time
from contextlib import contextmanager
from copy import copy
from pathlib import Path
from typing import Any, Callable, Collection, Iterator, NamedTuple

from . import pki, protocol, reconcile, roster, settings, statefile
from .admin import Refusal, _loaded, _roster_match
from .history import AWAY_SECONDS, UNKNOWN_BUCKET, History, Later, TooLarge
from .influx import Bucket, Influx, InfluxError, InfluxUnreachable, http_sender
from .layout import LeadPaths, lead_paths
from .lead import make_store
from .registry import only_copied
from .store import WRITE_TIMEOUT, bucket_name, gaps_of
from .transport import HttpsTransport, Tls, Transport, TransportError

HOUR = reconcile.WINDOW_SECONDS
#: While the other lead leads, an hour is copied this long after its end.
SETTLE_SECONDS = 1800
#: Times an hour is asked for and written before it is ``failed``.
TRIES = 3
#: An hour of a probe on disk, at most: 1.7 GiB in a year.
HOUR_BYTES = 208 << 10
#: Free disk a copy never uses.
RESERVE_BYTES = 1 << 30
#: The other lead answers within its own hold (history.MAX_HOLD_SECONDS) and
#: InfluxDB's time for one query.
TIMEOUT_SECONDS = 60
#: How long a lead that does not answer, or asks to wait, is waited for.
PATIENCE_SECONDS = 900
PROGRESS_SECONDS = 60
#: A probe measures once an hour at the least. A longer time without a point
#: is a silence, and stays on record.
SILENCE_SECONDS = HOUR
#: The most periods a probe's record keeps (another lead takes 256 of them:
#: protocol.HistoryBucket.lacks).
MAX_PERIODS = 200
#: What the inference service writes and corrects again by deleting it
#: (inference/store.py GUARD). InfluxDB replicates no deletion, so another
#: lead can still hold a period that this Pi withdrew. The same goes for what
#: inference/inject.py injects on a staging Pi and its cleanup deletes: raw loss
#: points and episode traces, which are not told from measured ones here. A
#: staging Pi that leads later and copies gets them back.
CORRECTED = frozenset({"persistent_congestion", "loss_degradation", "shared_degradation",
                       "shared_congestion", "shared_segment"})
#: Why an own hour failed that INFLUX_BUCKET's retention does not let in.
TOO_OLD = "it is older than this Pi's own bucket keeps"
#: A line of the points fleet/history.py sends: the series, its fields and the
#: time. A quoted text can hold anything, also line ends.
_NAME = rb"(?:[^,= \\\n]|\\.)+="
_FIELD_NAME = re.compile(_NAME, re.DOTALL)
_FIELD = _NAME + rb'(?:"(?:[^"\\]|\\.)*"|[^," \n]+)'
_FIELDS = re.compile(_FIELD, re.DOTALL)
_POINT = re.compile(rb"((?:[^ \\\n]|\\.)+) (" + _FIELD + rb"(?:," + _FIELD + rb")*) (\d+)\n",
                    re.DOTALL)


def _minute(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts))


def _long(seconds: int) -> str:
    days, rest = divmod(seconds, 86400)
    n, unit = (seconds // HOUR, "hour") if rest else (days, "day")
    return f"{n} {unit}{'' if n == 1 else 's'}"


def _size(size: float) -> str:
    return f"{size / 2**30:.1f} GiB" if size >= 2**30 else f"{math.ceil(size / 2**20)} MiB"


class Term(NamedTuple):
    """A time in which a lead led the fleet (roster.terms_of)."""

    since: float
    until: float
    took_from: str | None
    handed_to: str | None


class Move(NamedTuple):
    """The role went from one lead to another."""

    giver: str
    taker: str
    #: The epoch of the lead list that did it, which is the same in the record
    #: of both. A record of an earlier release has none, and only the lead
    #: that made it (its id and its time, as text) tells such a move from others.
    which: int | str


class Source(NamedTuple):
    """What a lead that was copied from says of a probe, and what of it is here."""

    lead: str
    #: When it led, and the periods it does not hold.
    terms: list[Term]
    lacks: list[tuple[float, float]]
    #: When the probe joined the fleet there, if that lead was sent nothing older.
    joined: float | None = None
    #: From the first point to the last of each hour that is here, and that it
    #: counted after it stopped leading.
    held: list[tuple[int, int]] = []
    #: The hours of it that are not here, or that it could not count then.
    undone: list[tuple[int, int]] = []


class Row(NamedTuple):
    """An hour of a bucket in the ledger. It is ``done``, ``failed`` or
    ``gone`` (the other lead deleted points of it before this one had them for
    certain). An hour with no row is pending."""

    state: str = "gone"
    #: The most values the other lead counted in it.
    total: int = 0
    #: When the other lead stopped leading, once this count is one from after
    #: that.
    term: str | None = None
    #: Its first and its last point.
    since: int | None = None
    until: int | None = None
    why: str | None = None


class Ledger:
    """The hours copied from the lead ``source``, and what it said of them."""

    def __init__(self, path: Path, source: str):
        self.source = source
        self.db = sqlite3.connect(path, timeout=30)
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS sources (source TEXT PRIMARY KEY, term TEXT,"
                " terms TEXT NOT NULL)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS buckets (source TEXT NOT NULL, name TEXT NOT NULL,"
                " bucket_id TEXT NOT NULL, first INTEGER, last INTEGER, lacks TEXT NOT NULL,"
                " joined INTEGER,"
                " PRIMARY KEY (source, name))")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS hours (source TEXT NOT NULL, name TEXT NOT NULL,"
                " hour INTEGER NOT NULL, state TEXT NOT NULL CHECK (state IN"
                " ('done', 'failed', 'gone')),"
                " total INTEGER NOT NULL, term TEXT, since INTEGER, until INTEGER, why TEXT,"
                " PRIMARY KEY (source, name, hour)) WITHOUT ROWID")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS asked (source TEXT NOT NULL, name TEXT NOT NULL,"
                " moves TEXT NOT NULL, PRIMARY KEY (source, name))")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS own_written (source TEXT NOT NULL, name TEXT NOT NULL,"
                " hour INTEGER NOT NULL, empty INTEGER NOT NULL,"
                " PRIMARY KEY (source, name, hour)) WITHOUT ROWID")

    def listed(self, term: str | None, terms: list[dict],
               found: dict[str, tuple[str, tuple[int, int] | None, list, int | None]],
               left: Collection[str] = ()) -> None:
        """What the other lead says of itself (``term``: when it stopped
        leading, None while it leads), and of each bucket: its id here, the
        hours the other lead holds of it (None: none), the periods it lacks
        and when the probe joined there (:attr:`Source.joined`). Hours copied
        to a bucket that is gone from here since are to be copied again. Hours
        it held at an earlier run, holds no more, and did not count since it
        stopped leading are ``gone``. ``left``: the buckets this run leaves as
        they are."""
        known = self.buckets()
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO sources VALUES (?, ?, ?)",
                            (self.source, term, json.dumps(terms)))
            for name, (bucket_id, _span, lacks, joined) in found.items():
                for table in ("hours", "own_written"):
                    self.db.execute(
                        f"DELETE FROM {table} WHERE source = ? AND name = ? AND EXISTS (SELECT 1"
                        f" FROM buckets WHERE source = {table}.source AND name = {table}.name AND"
                        " bucket_id != ?)", (self.source, name, bucket_id))
                self.db.execute(
                    "INSERT INTO buckets VALUES (?, ?, ?, NULL, NULL, ?, ?) ON CONFLICT DO UPDATE"
                    " SET bucket_id = excluded.bucket_id, lacks = excluded.lacks,"
                    " joined = excluded.joined",
                    (self.source, name, bucket_id, json.dumps(lacks), joined))
            for name in (known.keys() | found.keys()) - set(left):
                self._span(name, known.get(name, (None, None)),
                           found[name][1] if name in found else None, term)

    def _span(self, name: str, held: tuple[int | None, int | None],
              span: tuple[int, int] | None, term: str | None) -> None:
        rows = self.hours(name)
        for hour in () if held[0] is None else range(held[0], held[1] + HOUR, HOUR):
            row = rows.get(hour)
            if (span is None or not span[0] <= hour <= span[1]) and (
                    row is None or row.state != "done" or term not in (None, row.term)):
                self._put(name, hour, (row or Row())._replace(state="gone"))
        self.db.execute("UPDATE buckets SET first = ?, last = ? WHERE source = ? AND name = ?",
                        (*(span or (None, None)), self.source, name))

    def buckets(self) -> dict[str, tuple[int | None, int | None]]:
        return {name: (first, last) for name, first, last in self.db.execute(
            "SELECT name, first, last FROM buckets WHERE source = ? ORDER BY name",
            (self.source,))}

    def hours(self, name: str) -> dict[int, Row]:
        return {hour: Row(*rest) for hour, *rest in self.db.execute(
            "SELECT hour, state, total, term, since, until, why FROM hours WHERE source = ?"
            " AND name = ?", (self.source, name))}

    def record(self, name: str, hour: int, row: Row) -> None:
        with self.db:
            self._put(name, hour, row)

    def _put(self, name: str, hour: int, row: Row) -> None:
        self.db.execute("INSERT OR REPLACE INTO hours VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (self.source, name, hour, *row))

    def todo(self, name: str, term: str | None) -> list[tuple[int, Row | None]]:
        """The hours to copy, and those to count again in ``term``."""
        first, last = self.buckets()[name]
        if first is None:
            return []
        rows = self.hours(name)
        return [(hour, rows.get(hour)) for hour in range(first, last + HOUR, HOUR)
                if hour not in rows or rows[hour].state != "done"
                or term not in (None, rows[hour].term)]

    def term(self) -> str | None:
        """When the other lead had stopped leading, as it said last."""
        return self.db.execute("SELECT MAX(term) FROM sources WHERE source = ?",
                               (self.source,)).fetchone()[0]

    def asks(self, name: str, moves: set[Move]) -> None:
        """The other lead does not lead now, and everything it held was looked
        at: the probes' buckets (``name`` is empty), or this Pi's own one.
        ``moves``: each move of the role to it or from it that was known then."""
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO asked VALUES (?, ?, ?)",
                            (self.source, name, json.dumps(sorted(moves, key=repr))))

    def asked(self, name: str) -> set[Move] | None:
        """The moves that :meth:`asks` knew last. None: no run came that far."""
        found = self.db.execute("SELECT moves FROM asked WHERE source = ? AND name = ?",
                                (self.source, name)).fetchone()
        return {Move(*move) for move in json.loads(found[0])} if found else None

    def writes(self, name: str, hour: int, empty: bool) -> None:
        """An hour of this Pi's own is about to be written, and nothing of it
        was here before (``empty``). Recorded first: a run stopped after the
        write leaves an hour that is not empty any more."""
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO own_written VALUES (?, ?, ?, ?)",
                            (self.source, name, hour, empty))

    def was_empty(self, name: str, hour: int) -> bool:
        return self.db.execute(
            "SELECT 1 FROM own_written WHERE source = ? AND name = ? AND hour = ? AND empty",
            (self.source, name, hour)).fetchone() is not None

    def brought(self, name: str) -> int:
        """The hours of this Pi's own that needed values of the other lead,
        in any run, and have them."""
        return self.db.execute(
            "SELECT COUNT(*) FROM own_written JOIN hours USING (source, name, hour)"
            " WHERE source = ? AND name = ? AND state = 'done'",
            (self.source, name)).fetchone()[0]

    def moves(self) -> set[Move]:
        """The moves of the role that the leads copied from have on record."""
        return {move for source, terms in self.db.execute("SELECT source, terms FROM sources")
                for move in _moves(source, json.loads(terms))}

    def leads(self) -> list[str]:
        """The leads that were copied from. Each said when it led."""
        return [source for source, in self.db.execute("SELECT source FROM sources")]

    def bucket_ids(self) -> dict[str, str]:
        return dict(self.db.execute("SELECT name, bucket_id FROM buckets WHERE source = ?",
                                    (self.source,)))

    def copied(self, name: str, bucket_id: str, periods: list) -> list[tuple[Ledger, int, Row]]:
        """The hours of the ``periods`` that were copied to this lead's bucket
        and counted again on the lead that sent them, with its ledger."""
        out = []
        for source, in self.db.execute("SELECT source FROM buckets WHERE name = ? AND bucket_id"
                                       " = ?", (name, bucket_id)).fetchall():
            its = self._of(source)
            out += [(its, hour, row) for hour, row in sorted(its.hours(name).items())
                    if row.state == "done" and row.term and row.total
                    and _both([(hour, hour + HOUR)], periods)]
        return out

    def _of(self, source: str) -> Ledger:
        its = copy(self)
        its.source = source
        return its

    def sources(self, name: str, bucket_id: str) -> list[Source]:
        """What each lead that was copied from after it stopped leading said of
        the bucket, and what of that is in this lead's one."""
        found = self.db.execute(
            "SELECT source, term, terms, lacks, joined FROM sources JOIN buckets USING (source)"
            " WHERE term IS NOT NULL AND name = ? AND bucket_id = ?", (name, bucket_id)).fetchall()
        out = []
        for source, term, terms, lacks, joined in found:
            its = self._of(source)
            rows = its.hours(name)
            undone = {hour for hour, _row in its.todo(name, term)}
            undone |= {hour for hour, row in rows.items() if row.state == "gone"}
            out.append(Source(
                source, _terms(json.loads(terms)),
                [(a, math.inf if b is None else b) for a, b in json.loads(lacks)], joined,
                [(row.since, row.until) for row in rows.values()
                 if (row.state, row.term) == ("done", term) and row.since is not None],
                [(hour, hour + HOUR) for hour in undone]))
        return out

    def summary(self, name: str) -> dict:
        first, last = self.buckets()[name]
        hours = 0 if first is None else (last - first) // HOUR + 1
        known = self.hours(name)
        rows = [r for h, r in known.items() if first is not None and first <= h <= last]
        done, failed, gone = (sum(1 for r in rows if r.state == state)
                              for state in ("done", "failed", "gone"))
        return {"first": first, "last": last, "hours": hours, "done": done, "failed": failed,
                "pending": hours - done - failed - gone,
                "gone": sum(1 for r in known.values() if r.state == "gone"),
                "unconfirmed": sum(1 for r in rows if r.state == "done" and r.term is None)}


class Remote:
    """The other lead's history routes (fleet/service.py)."""

    def __init__(self, paths: LeadPaths, ca: pki.CA, lead_id: str, entry: dict, name: str,
                 transport: Transport):
        self.paths, self.ca, self.lead_id = paths, ca, lead_id
        self.entry, self.transport = entry, transport
        self.name = name
        self.urls = [u.rstrip("/") for u in entry["urls"]]
        # Pinned to this one lead: its answer decides what is on it alone.
        self.tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
                       pins=(entry["intermediate_sha256"],))

    def _ask(self, route: str, cls: type, **fields: Any) -> bytes:
        request = protocol.encode_json(cls(
            protocol=protocol.PROTOCOL_MAX, protocol_min=protocol.PROTOCOL_MIN,
            lead_id=self.lead_id, **fields)).encode()
        why = "no address"
        for url in list(self.urls):
            try:
                status, body = self.transport.request("POST", url + route, request, self.tls)
            except TransportError as err:
                why = err.reason
                continue
            self.urls.sort(key=lambda u: u != url)  # the one that answered, first
            if status == 200:
                return body
            return self._refused(body)
        raise Later(f"{self.name} does not answer ({why})", AWAY_SECONDS)

    def _refused(self, body: bytes) -> bytes:
        try:
            error = protocol.decode_json(protocol.ErrorResponse, body)
        except protocol.ValidationError:
            raise Later(f"{self.name} answers with an error", AWAY_SECONDS) from None
        if error.code == "too_large":
            return b""
        if error.code == "history_not_shared":
            # A key that lasts as long as the name will (fleet/settings.py HistoryReader).
            pki.ensure_lead_client(self.paths, self.ca, self.lead_id, dt.datetime.now(
                dt.timezone.utc) + dt.timedelta(days=settings.HISTORY_READER_DAYS))
            raise Refusal(
                f"{self.name} does not let this lead read its history. On {self.name}, run:"
                + _command("fleet", "lead", "share-history", "--with",
                           f"{self.lead_id}:{self.key()}")
                + "\nIt shows this id and this key before it asks.")
        if UNKNOWN_BUCKET in (error.reasons or ()):
            raise Refusal(f"Stopped: a probe's data was deleted on {self.name} during this run. "
                          "What was copied stays. Run this again: it goes on with the rest.")
        said = {
            "bad_request":
                f"{self.name} does not know this request: it runs an older release. Upgrade it "
                "(smoking-pi upgrade), then run this again here.",
            "not_current_lead":
                f"{self.name} never led this fleet: it holds no history to copy.",
        }.get(error.code)
        if said:
            raise Refusal(said)
        raise Later(f"{self.name} asks to wait", error.retry_after or AWAY_SECONDS)

    def key(self) -> str:
        """The SHA-256 of the key this lead shows the other one."""
        _key, leaf, _intermediate = pki.read_server_pair(self.paths.lead_client)
        return pki.public_key_sha256(leaf.public_key())

    def _decoded(self, cls: type, body: bytes) -> Any:
        try:
            return protocol.decode_json(cls, body)
        except protocol.ValidationError:
            raise Refusal(f"{self.name} sent an answer this lead cannot read: upgrade both to "
                          "the same release.") from None

    def buckets(self, name: str | None = None) -> protocol.LeadHistoryResponse:
        return self._decoded(protocol.LeadHistoryResponse, self._ask(
            protocol.LEAD_HISTORY_PATH, protocol.LeadHistoryRequest, bucket=name))

    def count(self, name: str, hour: int) -> dict[str, int]:
        answer = self._decoded(protocol.LeadHistoryCount, self._ask(
            protocol.LEAD_HISTORY_COUNT_PATH, protocol.LeadHistoryHourRequest,
            bucket=name, hour=reconcile._iso(hour)))
        return {c.m: c.n for c in answer.counts}

    def points(self, name: str, hour: int) -> bytes:
        """Gzip line protocol; empty: the hour is over what one answer holds."""
        return self._ask(protocol.LEAD_HISTORY_POINTS_PATH, protocol.LeadHistoryHourRequest,
                         bucket=name, hour=reconcile._iso(hour))


def _command(*words: str) -> str:
    """A command to run, on a line of its own, as a shell takes it."""
    return "\n  " + shlex.join(["sudo", "smoking-pi", *words])


def _ref(entry: dict, leads: list[dict]) -> str:
    """What a command takes for the lead, and for no other of ``leads``. Two
    leads can have one name, a lead with no name has a label that no command
    takes (roster.lead_label), and a name can look like an option."""
    id_ = entry["lead_id"]
    name = str(entry.get("name") or "").strip()
    for ref in (*([name] if name and not name.startswith("-") else ()),
                *(id_[:n] for n in range(8, len(id_)))):
        try:
            if _roster_match(leads, ref)["lead_id"] == id_:
                return ref
        except Refusal:
            continue
    return id_


def _label(entry: dict, leads: list[dict]) -> str:
    """roster.lead_label, with the id when another lead has the same one."""
    label = roster.lead_label(entry)
    if all(e["lead_id"] == entry["lead_id"] or roster.lead_label(e) != label for e in leads):
        return label
    return f"{label} ({_ref(dict(entry, name=None), leads)})"


def _ts(text: str) -> int:
    return int(protocol.parse_time(text).timestamp())


def _terms(terms: list[dict]) -> list[Term]:
    return [Term(_ts(t["since"]) if t.get("since") else -math.inf,
                 _ts(t["until"]) if t.get("until") else math.inf,
                 t.get("took_from"), t.get("handed_to")) for t in terms]


def _moves(lead: str, terms: list[dict]) -> Iterator[Move]:
    """The moves in the terms that the lead has on record of itself."""
    for t in terms:
        if t.get("took_from"):
            yield Move(t["took_from"], lead, t.get("since_epoch") or f"{lead} {t.get('since')}")
        if t.get("handed_to"):
            yield Move(lead, t["handed_to"], t.get("until_epoch") or f"{lead} {t.get('until')}")


def _values(body: bytes) -> Iterator[tuple[bytes, bytes, int]]:
    """Every value of an hour of points: its series, its field with the value,
    and its time in nanoseconds. Two leads that hold the same points can put
    their fields on different lines (seed.to_line_protocol)."""
    for point in _POINT.finditer(gzip.decompress(body)):
        series, fields, at = point.groups()
        for field in _FIELDS.findall(fields):
            yield series, field, int(at)


def _slot(value: tuple[bytes, bytes, int]) -> tuple[bytes, bytes, int]:
    """Where InfluxDB keeps a value: one written to the same place replaces it."""
    series, field, at = value
    return series, _FIELD_NAME.match(field)[0], at


def _packed(values: list[tuple[bytes, bytes, int]]) -> bytes:
    return gzip.compress(b"".join(b"%b %b %d\n" % value for value in values))


def _both(one: list, other: list) -> list[tuple[float, float]]:
    """Where a period of ``one`` and a period of ``other`` overlap."""
    return [(max(a, c), min(b, d)) for a, b in one for c, d in other if max(a, c) < min(b, d)]


def _without(periods: list, taken: tuple[float, float]) -> list[tuple[float, float]]:
    return _both(periods, [(-math.inf, taken[0]), (taken[1], math.inf)])


def moves(leads: list[Source]) -> Iterator[tuple[float, float]]:
    """The times from a probe's last report to one lead until its first report
    to a later one, when the role went straight from each lead in between to
    the next. No other lead led then: what the probe measured waited in its
    spool for that report."""
    def lacking(lead: Source, at: float) -> list[tuple[float, float]]:
        # Two of them when the probe reported to it in that second alone.
        return [p for p in lead.lacks if p[0] <= at <= p[1]]

    def after(lead: Source, term: Term, passed: dict[str, int]) -> tuple[Source, int] | None:
        # The two clocks may differ. A lead that stepped down did so in the
        # other one's term, not at its start. One that led before (``passed``)
        # led again in a later term.
        return min(((other, n) for other in leads for n, t in enumerate(other.terms)
                    if n > passed.get(other.lead, -1) and t.took_from == lead.lead
                    and term.handed_to in (None, other.lead)
                    and t.since - HOUR <= term.until <= t.until + HOUR),
                   key=lambda found: abs(found[0].terms[found[1]].since - term.until),
                   default=None)

    for lead in leads:
        for n, term in enumerate(lead.terms):
            left = lacking(lead, term.until)
            if not left or left[-1][0] < term.since:
                continue  # it did not report to this lead in this term
            since, at, passed = left[-1][0], (lead, term), {lead.lead: n}
            while (found := after(*at, passed)) is not None:
                other, i = found
                at, passed[other.lead] = (other, other.terms[i]), i
                back = lacking(other, at[1].since)
                if not back:
                    break
                until = back[0][1]
                if until <= at[1].until:
                    if since < until:
                        yield since, until
                    break


#: Why a period stays on record, the one that says most first.
WHY = {
    "led": "no lead that was copied from says that it held this time. Another one led then, or "
           "the probe's data was deleted there",
    "undone": "hours of it were not copied, or were deleted before the lead that held them "
              "counted them after it stopped leading",
    "silent": "no lead that was copied from has a point of it. The probe measured nothing then, or "
              "its points were deleted there",
}


def still_missing(gaps: list, me: Source, sources: list[Source],
                  silences: Callable[[int, int], list]) -> list[tuple[int, int, str]]:
    """What is left of the periods this lead lacks (``gaps``), and why (WHY).
    A time in them goes when a lead that was copied from says that it led
    then, or that only the role moved (:func:`moves`), every hour of it that
    lead held is here, and no silence covers it: a time without a point for
    longer than SILENCE_SECONDS. The time before the probe joined goes when
    the lead it joined was never sent anything older. ``silences``: those of
    this lead's bucket."""
    for source in sources:
        if source.joined is not None:
            gaps = _both(gaps, [(source.joined, math.inf)])
    led = gaps
    for source in sources:
        led = _both(led, source.lacks)
    for move in moves([me, *sources]):
        led = _without(led, move)
    left = [(a, b, "led") for a, b in led]
    left += [(a, b, "undone") for a, b in _both(gaps, [p for s in sources for p in s.undone])]
    held = sorted(p for s in sources for p in s.held)
    for since, until in gaps:
        at = since
        for first, last in [*(p for p in held if since < p[1] and p[0] < until), (until, until)]:
            if first - at > SILENCE_SECONDS:
                left += [(a, b, "silent") for a, b in silences(at, first)]
            at = max(at, last)
    out: list[tuple[int, int, str]] = []
    for since, until, why in sorted(left):
        if out and since <= out[-1][1]:
            a, b, before = out[-1]
            out[-1] = a, max(b, until), min(before, why, key=list(WHY).index)
        else:
            out.append((since, until, why))
    while len(out) > MAX_PERIODS:
        i = min(range(1, len(out)), key=lambda n: out[n][0] - out[n - 1][1])
        out[i - 1:i + 1] = [(out[i - 1][0], out[i][1], out[i - 1][2])]
    return out


class Other(NamedTuple):
    """Another lead that led this fleet, and what is left to do with it."""

    label: str
    #: Its entry in the lead list. None: ``fleet lead remove`` took it off.
    entry: dict | None
    #: What is left, for a person. None: nothing that a run can do now.
    left: str | None
    #: Everything it held is here, by what it said after it led last.
    whole: bool
    #: The hours of this Pi's own measurements that INFLUX_BUCKET's retention
    #: refuses. No run can bring them, and whoever set it chose that.
    refused: list[int]


class Copy:
    def __init__(self, paths: LeadPaths, cfg: settings.Settings, ref: str | None,
                 transport: Transport, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 say: Callable[[str], None] = lambda text: print(text, flush=True)):
        self.paths, self.clock, self.sleep, self.say = paths, clock, sleep, say
        self.fleet, self.ca, self.registry = _loaded(paths)
        self.store = make_store(cfg, self.ca, self.registry)
        self.me = str(self.fleet.get("lead_id"))
        self.leads = roster.roster_of(self.fleet) or []
        self.role = next((e["role"] for e in self.leads if e["lead_id"] == self.me), None)
        self.ledger = Ledger(paths.history_copy, "")
        #: The lead to copy from. None: no other one on the list ever led.
        self.entry = self._source(ref)
        if self.entry is not None:
            self.ledger = self.ledger._of(self.entry["lead_id"])
            self.remote = Remote(paths, self.ca, self.me, self.entry,
                                 _label(self.entry, self.leads), transport)
        self.here = History(self.store, sleep=sleep)
        self.writer = (Influx(http_sender(self.store.cfg.url, self.store.cfg.token, WRITE_TIMEOUT))
                       if self.store.configured else None)
        #: When the other lead stopped leading: its history does not change any
        #: more. None while it leads.
        self.term: str | None = None
        self.terms: list[dict] = []
        self.nodes = _nodes(paths, self.registry)
        #: The hours of each bucket that this run copied or counted here.
        self.seen: set[tuple[str, int]] = set()
        #: The hours of this Pi's own measurements that this run completed.
        self.completed = 0
        #: This Pi's own bucket (INFLUX_BUCKET).
        self.local: Bucket | None = None
        #: The other lead has this Pi's own measurements, and this Pi does not
        #: lead: the run that copies them is one from after it does.
        self.own_waits = False
        #: Why the other lead was not read, though an earlier run copied
        #: everything it held.
        self.unread: str | None = None

    def _source(self, ref: str | None) -> dict | None:
        others = [e for e in self.leads if e["lead_id"] != self.me]
        if ref is not None:
            return _roster_match(others, ref)
        wanted = (self.fleet.get("handover_from") if self.role == "active" else
                  next((e["lead_id"] for e in others if e["role"] == "active"), None))
        led, copied = self._that_led(), self.ledger.leads()
        # The one that handed over the role was removed: any other that led,
        # one that no run asked first.
        return next((e for e in others if e["lead_id"] == wanted), None) or min(
            (e for e in others if e["lead_id"] in led),
            key=lambda e: e["lead_id"] in copied, default=None)

    @property
    def own(self) -> str | None:
        """The bucket another lead keeps this Pi's own measurements in."""
        return bucket_name(self.store.own_node_id) if self.store.own_node_id else None

    def _here(self, name: str) -> str:
        """The bucket of this Pi that has what the other lead has in ``name``."""
        return self.store.cfg.local_bucket if name == self.own else name

    # -- the run --------------------------------------------------------------------

    def run(self) -> bool:
        """Whether no lead that led this fleet before has something left to copy."""
        if self.store.cfg.backend != "influxdb":
            raise Refusal("This Pi's time-series backend is ClickHouse: it holds no fleet "
                          "history.")
        if self.store.check(force=True) != "ready":
            raise Refusal(f"This Pi's InfluxDB cannot be used now: {self.store.detail}.")
        pki.ensure_lead_client(self.paths, self.ca, self.me)
        if self.own is not None:
            self.local = self.store.influx.find_bucket(
                self.store.org_id(), self.store.cfg.local_bucket)
        read, stopped = False, None
        if self.entry is not None:
            try:
                read = self._read()
            except Refusal as err:
                if self.entry["lead_id"] not in self._that_led():
                    raise
                stopped = str(err)
        return self._end(read, stopped)

    def _read(self) -> bool:
        """Copy what the other lead holds. False: it was not read, and
        everything it held at an earlier run is here."""
        self.term = self.ledger.term() if (
            self.role == "active" and self._whole(self.ledger)) else None
        try:
            listing = (self._patient(self.remote.buckets) if self.term is None
                       else self.remote.buckets())
        except (Refusal, Later) as err:
            if self.term is None:
                raise
            self._lasts([first for name, (first, _last) in self.ledger.buckets().items()
                         if first and name != self.own])
            self.unread = f"{err}{'' if isinstance(err, Refusal) else '.'}"
            return False
        self.say(f"{self.remote.name} lets this lead read its history: id {self.me}, key SHA-256 "
                 f"{self.remote.key()}.")
        self.terms = [protocol.encode(t) for t in listing.terms]
        self.term = (None if listing.role != "retired" else
                     (self.terms[-1] if self.terms else {}).get("until", "retired"))
        # This Pi's own first: they can be nowhere else (docs/probe-no-store.md).
        plan = {b.name: b for b in sorted(listing.buckets, key=lambda b: b.name != self.own)}
        if self.role != "active":
            self.own_waits = plan.pop(self.own, None) is not None
        for name in plan:
            plan[name] = self._patient(lambda: self.remote.buckets(name)).buckets[0]
        self._fits(plan)
        for name in plan:
            self._bucket(name)
            if name == self.own:
                self._own_said()
        if self.term is not None:
            # Each time it led is over: it says that it does not lead now.
            known = {move for move in self._moves() if self.ledger.source in move[:2]}
            self.ledger.asks("", known)
            if self.own is not None and self.role == "active":
                self.ledger.asks(self.own, known)
        return True

    def _names(self, its: Ledger) -> list[str]:
        """The buckets to have here. A standby leaves its own one for later."""
        return [name for name in its.buckets() if name != self.own or self.role == "active"]

    def _open(self, its: Ledger, name: str) -> list[tuple[int, Row | None]]:
        """Ledger.todo, but for what another run cannot bring: the hours that
        the retention of INFLUX_BUCKET refuses, and those the other lead had
        deleted when they were counted after it stopped leading."""
        term = its.term()
        return [(hour, row) for hour, row in its.todo(name, term)
                if not (name == self.own and self._too_old(hour, row))
                and not (row and row.state == "gone" and term and row.term == term)]

    def _too_old(self, hour: int, row: Row | None) -> bool:
        kept = self.local.retention_seconds if self.local else 0
        return bool(row and row.why == TOO_OLD and kept and hour < self.clock() - kept)

    def _whole(self, its: Ledger) -> bool:
        """Whether every hour the other lead said it held is here, by the
        ledger, in a bucket that is still the one it was copied to."""
        ids = its.bucket_ids()
        for name in self._names(its):
            if self._open(its, name):
                return False
            if its.hours(name):
                bucket = self.store.influx.find_bucket(self.store.org_id(), self._here(name))
                if bucket is None or bucket.id != ids[name]:
                    return False
        return True

    def _fits(self, plan: dict[str, protocol.HistoryBucket]) -> None:
        """Refuse before anything is written what would be deleted again or
        would fill the disk; then make each bucket here and record its hours."""
        now = self.clock()
        newest = (reconcile.hour_floor(now - SETTLE_SECONDS) - HOUR
                  if self.term is None else math.inf)
        spans = {}
        for name, about in plan.items():
            spans[name] = None
            if about.first_hour is not None:
                first, last = _ts(about.first_hour), min(_ts(about.last_hour), newest)
                spans[name] = (first, last) if first <= last else None
        # Of its own, this Pi has nearly all, and no FLEET_STORE_RETENTION_DAYS.
        self._lasts([span[0] for name, span in spans.items() if span and name != self.own])
        copied = {name: self.ledger.summary(name)["done"] for name in self.ledger.buckets()}
        need = sum(max(0, (span[1] - span[0]) // HOUR + 1 - copied.get(name, 0)) * HOUR_BYTES
                   for name, span in spans.items()
                   if span and name.startswith("node-") and name != self.own)
        free = shutil.disk_usage(self.paths.root).free
        if free < need + RESERVE_BYTES:
            raise Refusal(
                f"The copy can take up to {_size(need)} on this Pi's disk, and {_size(free)} are "
                f"free ({_size(RESERVE_BYTES)} stay free). Nothing was copied.")
        self.say(f"Copying from {self.remote.name}: up to {_size(need)}, with {_size(free)} free "
                 "here. A run that is stopped goes on from where it was.")
        org, kept = self.store.org_id(), self.store.cfg.retention_seconds
        found = {}
        for name, span in spans.items():
            wanted = 0 if name == self.own else kept
            bucket, _created = self.store.influx.ensure_bucket(org, self._here(name), wanted)
            if name == self.own:
                self.local = bucket
            elif bucket.retention_seconds != kept:
                self.store.influx.set_retention(bucket.id, kept)
            about = plan[name]
            found[name] = bucket.id, span, [
                (_ts(p.since), _ts(p.until) if p.until else None) for p in about.lacks], (
                    _ts(about.joined_at) if about.joined_at else None)
        self.ledger.listed(self.term, self.terms, found,
                           left=() if self.role == "active" else (self.own,))

    def _lasts(self, firsts: list[int]) -> None:
        """Refuse when this Pi would delete what is copied, by the first hour
        of each bucket."""
        kept = self.store.cfg.retention_seconds
        oldest = min(firsts, default=math.inf)
        if kept and oldest < self.clock() - kept:
            raise Refusal(
                f"FLEET_STORE_RETENTION_DAYS={self.store.cfg.retention_days} on this Pi would "
                f"delete part of what is copied: {self.remote.name} has points from "
                f"{_minute(oldest)}. Nothing was copied. Set it to 0 (keep everything):"
                + _command("config", "set", "FLEET_STORE_RETENTION_DAYS", "0"))

    def _bucket(self, name: str) -> None:
        todo = self._open(self.ledger, name)
        what = self._named(name)
        if not todo:
            return
        if name != self.own:
            self.say(f"{what}: {len(todo)} hours, {_minute(todo[0][0])} to "
                     f"{_minute(todo[-1][0] + HOUR)}")
        began = said = self.clock()
        for i, (hour, row) in enumerate(todo):
            now = self.clock()
            if now - said >= PROGRESS_SECONDS:
                said = now
                left = (now - began) / i * (len(todo) - i)
                self.say(f"{what}: {i} of {len(todo)} hours, about {math.ceil(left / 60)} min "
                         "left")
            if shutil.disk_usage(self.paths.root).free < RESERVE_BYTES:
                raise Refusal(f"Stopped: less than {_size(RESERVE_BYTES)} are free on this Pi's "
                              "disk. What was copied stays, and another run goes on from here.")
            self._hour(name, hour, row or Row())
            self.seen.add((name, hour))

    def _hour(self, name: str, hour: int, row: Row) -> None:
        theirs = self._patient(lambda: self.remote.count(name, hour))
        total = sum(theirs.values())
        # It held more at an earlier count: what is not there now may not be
        # here either.
        now = row._replace(state="gone" if total < row.total else "done", term=self.term,
                           total=max(total, row.total), why=None)
        own = name == self.own
        if total == 0 or not own and row.state == "done" and total == row.total and (
                reconcile.complete(theirs, self._held(name, row))):
            self.ledger.record(name, hour, now)
            return
        empty = own and (row.state != "done" and self.ledger.was_empty(name, hour)
                         or not self._patient(lambda: self.here.count(self._here(name), hour)))
        skip = CORRECTED if own and not empty else frozenset()
        for _ in range(TRIES):
            body = self._patient(lambda: self.remote.points(name, hour))
            if not body:
                why = "it is over 32 MiB, the most one answer holds"
                break
            sent, missing = set(_values(body)), []
            try:
                if own:  # a value this Pi has stays as it is
                    missing = self._lacking(name, hour, sent, skip)
                    if missing:
                        self.ledger.writes(name, hour, empty)
                    body = _packed(missing)
                why, lacking = None, []
                if missing or not own:
                    why = self._patient(lambda: self._write(self._here(name), body))
                    lacking = self._lacking(name, hour, sent, skip)
            except TooLarge:
                why = "this lead holds over 32 MiB of it, the most that is read back"
                break
            kept = self.local.retention_seconds if own else 0
            if lacking and kept and (
                    min(at for _s, _f, at in lacking) < (self.clock() - kept) * 10**9):
                why = TOO_OLD
                break
            if why is None and not lacking and len(sent) >= total:
                times = [at // 10**9 for _series, _field, at in sent]
                self.ledger.record(name, hour, now._replace(since=min(times), until=max(times)))
                self.completed += bool(missing)
                return
        self.ledger.record(name, hour, now._replace(
            state="failed", term=None,
            why=why or f"{total} values there, {len(sent) - len(lacking)} of them here"))

    def _lacking(self, name: str, hour: int, sent: set, skip: frozenset[str]) -> list:
        """The values that were ``sent`` and are not here, but for the
        measurements to ``skip``. For this Pi's own bucket, a value is here
        when any value is in its place."""
        key = _slot if name == self.own else lambda value: value
        here = {key(value) for value in _values(self._patient(
            lambda: self.here.points(self._here(name), hour)))}
        return [value for value in sent if key(value) not in here
                and value[0].split(b",", 1)[0].decode() not in skip]

    def _own_said(self) -> None:
        about, brought = self.ledger.summary(self.own), self.ledger.brought(self.own)
        if brought:
            by = ("" if brought == self.completed else " by earlier runs" if not self.completed
                  else f", {self.completed} of them by this run")
            self.say(f"This Pi's own measurements: {brought} hours that its own InfluxDB did not "
                     f"have whole were copied from {self.remote.name} and read back here{by}.")
        elif not about["failed"] and not about["gone"]:
            self.say("Not copied: this Pi's own measurements, which are in its own InfluxDB.")

    def _held(self, name: str, row: Row) -> dict[str, int]:
        """The values here from the hour's first copied point to its last. In
        the hour of a move this lead gets points of its own after that, and
        they would hide a loss. Between the two it can hold more than was
        copied: an exporter writes a point late, or this lead led then too."""
        return self._patient(lambda: self.here.count(
            name, row.since, row.until + 1, folded=False))

    def _write(self, name: str, body: bytes) -> str | None:
        """None, or why InfluxDB here did not take every point."""
        try:
            self.writer.write_packed(self.store.org_id(), name, body)
        except InfluxUnreachable:
            raise Later("this Pi's InfluxDB does not answer", AWAY_SECONDS) from None
        except InfluxError as err:
            return f"this Pi's InfluxDB refused points (HTTP {err.status})"
        return None

    def _patient(self, ask: Callable[[], Any]) -> Any:
        """``ask``'s answer, through what passes by itself: a lead that
        restarts, reads that had their share, a host short of memory."""
        waited = 0
        while True:
            try:
                return ask()
            except Later as later:
                if not waited and later.retry_after >= AWAY_SECONDS:
                    self.say(f"Waiting: {later.why}.")
                if waited >= PATIENCE_SECONDS:
                    raise Refusal(f"Stopped after {waited // 60} minutes: {later.why}. What was "
                                  "copied stays, and another run goes on from here.") from None
                self.sleep(later.retry_after)
                waited += later.retry_after

    # -- the end --------------------------------------------------------------------

    def _end(self, read: bool, stopped: str | None) -> bool:
        """The end of every run, from the whole state: what this run did, each
        lead that is not finished with the command that goes on, the verdict.
        ``stopped``: why this run did not come to the end of its copy."""
        waiting: list[str] = []
        staying: list[str] = []
        if self.role == "active" and not stopped and (self.entry is None or self.term is not None):
            copied = {name for lead in self.ledger.leads()
                      for name in self.ledger._of(lead).buckets()}
            listed = copied if self.entry is None else self.ledger.buckets()
            for node in self.registry.nodes():
                if node["node_id"] != self.store.own_node_id:
                    self._settle(node, bucket_name(node["node_id"]) in listed, waiting, staying)
        others = self._others(stopped)
        self._did(read, others, staying, waiting)
        for o in others:
            if o.refused:
                self.say(f"NOT KEPT: {_hours(o.refused)} of this Pi's own measurements, the first "
                         f"{_minute(o.refused[0])}, that {o.label} has and this Pi lacks. The "
                         f"bucket {self.store.cfg.local_bucket} here keeps "
                         f"{_long(self.local.retention_seconds)}, so InfluxDB refuses what is "
                         f"older. They exist only on {o.label}'s disk: keep it, or a backup of it, "
                         "if they matter. " + (
                             "To bring them later, make the bucket keep more, share the history "
                             f"again on {o.label} (fleet lead share-history), and run this again."
                             if o.entry else
                             "That lead is off the lead list, so no run can bring them."))
        for o in others:
            if o.entry is None and not o.whole:
                self.say(f"REMOVED: {o.label} led this fleet, and was taken off the lead list "
                         "before everything it held was compared with what is here. What only it "
                         "had is not copied.")
        left = [o for o in others if o.left]
        for o in left:
            self.say(f"NOT FINISHED: {o.label}. {o.left}\nKeep its data, and run here:"
                     + _command("fleet", "lead", "copy-history", "--from", _ref(o.entry, self.leads))
                     + self._gone(o))
        # Two leads can hold the same hour.
        refused = set().union(*(o.refused for o in others))
        self.say(self._verdict([o.label for o in left], len(refused),
                               any(o.entry for o in others)))
        return not left

    def _verdict(self, left: list[str], refused: int, any_there: bool) -> str:
        if left:
            return (f"NOT DONE: {len(left)} lead{'s are' if len(left) > 1 else ' is'} not finished "
                    f"({', '.join(left)}). What to run for each is above.")
        if self.role != "active":
            return ("Done for now: this Pi does not lead. Run this again when it does: it copies "
                    "what came since, and records whose history is here.")
        if refused:
            return ("Done, except what this bucket's retention refuses: "
                    f"{'1 hour' if refused == 1 else f'{refused} hours'} of this Pi's own "
                    "measurements. Nothing else is left to copy.")
        if not any_there:
            return "Done: there is no lead left to copy from."
        return "Done: nothing is left to copy from a lead that led before."

    def _gone(self, other: Other) -> str:
        """What to do with a lead that will never answer again."""
        if other.entry["role"] == "active":
            return ""
        where = "" if self.role == "active" else ", on the lead that leads"
        return (f"\nIf its disk is gone, take it off the lead list{where}:"
                + _command("fleet", "lead", "remove", _ref(other.entry, self.leads)))

    def _did(self, read: bool, others: list[Other], staying: list[str],
             waiting: list[str]) -> None:
        """What this run found and did."""
        if self.entry is not None:
            there, id_ = self.remote.name, self.entry["lead_id"]
            whole = any(o.entry and o.entry["lead_id"] == id_ and o.left is None for o in others)
            if whole and read:
                self.say(f"Every hour {there} held{' of the other probes' if self.own_waits else ''}"
                         " is here, read back value by value.")
            elif whole and self.unread:
                self.say(f"{there} was not read now. An earlier run copied every hour it held.")
                if self.role == "active" and self.own in self.ledger.buckets() and (
                        self.ledger.brought(self.own)):
                    self._own_said()
            gone = [(name, hour) for name in self._names(self.ledger)
                    for hour, row in sorted(self.ledger.hours(name).items())
                    if row.state == "gone"]
            if gone:
                self.say(f"DELETED on {there}: {len(gone)} hours, the first "
                         f"{self._named(gone[0][0])} {_minute(gone[0][1])}. They went before they "
                         "were copied, or before they could be counted once more after the move "
                         "(its FLEET_STORE_RETENTION_DAYS, or fleet delete-data).")
            if self.own_waits:
                self.say(f"This Pi's own measurements wait until this Pi leads: {there} has a copy "
                         "of them, and nothing of it was compared or written now. Keep that "
                         "lead's data until then.")
        for text in staying:
            self.say(text)
        if waiting:
            self.say(f"{', '.join(waiting)}: no report to this lead since the move. Run this "
                     "again after one ('smoking-pi fleet nodes'): until then this lead records "
                     "that the earlier history is on the lead before it.")
        elif self.role == "active" and read and whole:
            self.say(f"{there} does not need to share its history any more. On it, run:"
                     + _command("fleet", "lead", "share-history", "--stop"))

    def _moves(self) -> set[Move]:
        """The moves of the role, as far as this lead and those it copied from
        have them on record."""
        return {*_moves(self.me, roster.terms_of(self.fleet)), *self.ledger.moves()}

    def _that_led(self) -> set[str]:
        """Every other lead that led this fleet, also one that is off the list."""
        return ({lead for move in self._moves() for lead in move[:2]}
                | set(self.ledger.leads())
                | {e["lead_id"] for e in self.leads if e["role"] in ("active", "retired")}
                ) - {self.me}

    def _others(self, stopped: str | None) -> list[Other]:
        """The state of every other lead that led this fleet, by the ledger and
        the lead list."""
        moves, that_led = self._moves(), self._that_led()
        entries = {e["lead_id"]: e for e in self.leads if e["lead_id"] in that_led}
        out = []
        for id_ in [*entries, *sorted(that_led - entries.keys())]:
            entry, its = entries.get(id_), self.ledger._of(id_)
            mine = id_ == self.ledger.source
            refused = sorted(hour for hour, row in its.hours(self.own or "").items()
                             if self._too_old(hour, row))
            if mine and stopped:
                whole = False
            elif entry and entry["role"] == "active" and self.role != "active":
                whole = id_ in self.ledger.leads() and self._whole(its)
            else:
                # A move it was not asked after: it led again since. No clock
                # says that, since the leads' clocks can differ.
                known = its.asked(self.own if self.own and self.role == "active" else "")
                whole = known is not None and its.term() is not None and (
                    known >= {move for move in moves if id_ in move[:2]}) and self._whole(its)
            left = None
            if entry and not whole:
                left = stopped if mine and stopped else self._left(its) + (
                    f" {self.unread}" if mine and self.unread else "")
            out.append(Other(_label(entry or {"lead_id": id_}, self.leads), entry, left, whole,
                             refused))
        return out

    def _left(self, its: Ledger) -> str:
        """Why a lead that this run did not stop at is not finished."""
        if its.source not in self.ledger.leads():
            return ("It led this fleet, and no run asked it what it holds. It can have hours that "
                    "are nowhere else, also of this Pi's own measurements.")
        todo = [(name, hour, row) for name in self._names(its)
                for hour, row in self._open(its, name)]
        failed = [(name, hour, row.why) for name, hour, row in todo
                  if row is not None and row.state == "failed"]
        if failed:
            name, hour, why = failed[0]
            return (f"{_hours(failed)} did not arrive, the first {self._named(name)} "
                    f"{_minute(hour)}: {why}. Another run tries them again.")
        if its.term() is None:
            return ("It still led when it was asked last. More can have come since, and each hour "
                    "is counted there once more after it stopped.")
        if todo:
            return f"{_hours(todo)} of it are still to copy or to count again."
        return ("It can hold more than was compared: it led again since, or this Pi took the role "
                "or lost data since.")

    def _settle(self, node: dict, listed: bool, waiting: list[str], staying: list[str]) -> None:
        """What this lead has on record of a probe goes by what is here now."""
        node_id, name = node["node_id"], bucket_name(node["node_id"])
        row = self.registry.node_store(node_id)
        if node["state"] == "active":
            if row is None or row["gap_since"] is not None:
                if listed:
                    waiting.append(node["node_name"])  # its first report opens the period
                return
        start, end = 0, math.inf  # when a lead can have taken points of it
        if node["state"] != "active" and listed and (row is None or only_copied(row)):
            # It left or was revoked before this lead led, so no report of it
            # opens a period: all of its time is on record until it is seen here.
            start = node["first_joined"] - self.store.cfg.seed_days * 86400
            end = node["state_at"]
            if row is None or row["gap_since"] is not None:
                row = self.store.keep_copy(node_id, [[0, int(self.clock())]])
        gaps = gaps_of(row or {})
        if not gaps:
            return
        self._count(name, row["bucket_id"], gaps)
        sources = [s._replace(lacks=_both(s.lacks, [(-math.inf, end)]))
                   for s in self.ledger.sources(name, row["bucket_id"])]
        left = still_missing(
            gaps, Source(self.me, _terms(roster.terms_of(self.fleet)), gaps), sources,
            lambda since, until: self._patient(lambda: self.here.silences(
                name, max(since, start), min(until, end), SILENCE_SECONDS)))
        periods = [[since, until] for since, until, _why in left]
        if periods != gaps:
            self.registry.update_store(node_id, gaps=json.dumps(periods) if periods else None)
        for reason, text in WHY.items():
            its = [(since, until) for since, until, why in left if why == reason]
            if its:
                more = f" and {len(its) - 1} more" if len(its) > 1 else ""
                staying.append(f"{node['node_name']}: {_minute(its[0][0])} to "
                               f"{_minute(its[0][1])}{more} stays on record as missing: {text}.")

    def _count(self, name: str, bucket_id: str, gaps: list) -> None:
        """An hour of the periods to close that an earlier run copied, and of
        which fewer values are here now, is failed: another run copies it."""
        copied = [(ledger, hour, row) for ledger, hour, row in self.ledger.copied(
            name, bucket_id, gaps)
            if ledger.source != self.ledger.source or (name, hour) not in self.seen]
        if copied:
            self.say(f"{self._named(name)}: counting here the {len(copied)} hours that an earlier "
                     "run copied")
        for ledger, hour, row in copied:
            if sum(self._held(name, row).values()) < row.total:
                ledger.record(name, hour, row._replace(
                    state="failed", term=None, why="it was copied, and is not here any more"))

    def _named(self, name: str) -> str:
        return _name(self.nodes, name)


def _hours(found: Collection) -> str:
    return f"{len(found)} hour{'' if len(found) == 1 else 's'}"


def _name(nodes: dict[str, dict], bucket: str) -> str:
    return nodes.get(bucket.removeprefix("node-"), {"node_name": bucket})["node_name"]


def _nodes(paths: LeadPaths, registry) -> dict[str, dict]:
    """Every probe by its id: this lead's registry, or a standby's copy of it."""
    held = statefile.read_object(paths.snapshot)
    nodes = ((held.get("registry") or {}).get("nodes") or []) if isinstance(held, dict) else []
    return {n["node_id"]: n for n in [*nodes, *registry.nodes()]}


@contextmanager
def _alone(paths: LeadPaths) -> Iterator[bool]:
    """Whether no other copy runs, held until the end."""
    with open(paths.history_copy.with_suffix(".lock"), "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True


def status_text(paths: LeadPaths) -> str:
    """The ledger, one table per lead copied from."""
    fleet, _ca, registry = _loaded(paths)
    sources = []
    if paths.history_copy.exists():
        db = sqlite3.connect(paths.history_copy, timeout=30)
        sources = [s for (s,) in db.execute("SELECT DISTINCT source FROM buckets")]
    if not sources:
        return ("No history was copied to this Pi. 'smoking-pi fleet lead copy-history' copies "
                "what another lead holds.")
    with _alone(paths) as idle:
        out = ["No copy is running now." if idle else "A copy is running now."]
    nodes = _nodes(paths, registry)
    labels = {e["lead_id"]: roster.lead_label(e) for e in roster.roster_of(fleet) or []}
    for source in sources:
        ledger = Ledger(paths.history_copy, source)
        label = labels.get(source, source[:8])
        rows = [("FROM " + label.upper(), "FIRST HOUR", "LAST HOUR", "HOURS", "DONE", "PENDING",
                 "FAILED", "GONE")]
        unconfirmed = 0
        for name in ledger.buckets():
            s = ledger.summary(name)
            unconfirmed += s["unconfirmed"]
            rows.append((_name(nodes, name),
                         *("-" if s[k] is None else _minute(s[k]) for k in ("first", "last")),
                         *(str(s[k]) for k in ("hours", "done", "pending", "failed", "gone"))))
        widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
        out += ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]
        if unconfirmed:
            out.append(f"{unconfirmed} hours were copied while {label} still led. After the "
                       "move, 'smoking-pi fleet lead copy-history' counts them there once more.")
    return "\n".join(out)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m fleet.copyhistory")
    ap.add_argument("--from", dest="source", metavar="LEAD")
    ap.add_argument("--status", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    paths = lead_paths()
    try:
        if args.status:
            print(status_text(paths))
            return 0
        run = Copy(paths, settings.load(), args.source, HttpsTransport(
            timeout=TIMEOUT_SECONDS, max_body=protocol.MAX_STORE_BODY_BYTES)).run
        with _alone(paths) as alone:
            if not alone:
                raise Refusal("A copy is already running here. To follow it:"
                              + _command("fleet", "lead", "copy-history", "--status"))
            return 0 if run() else 1
    except Refusal as err:
        print(err, file=sys.stderr)
        return 1
    except InfluxError:
        print("This Pi's InfluxDB failed. What was copied stays, and another run goes on from "
              "there.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped. What was copied stays, and another run goes on from there.",
              file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
