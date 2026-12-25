"""Copy the history another lead holds of the fleet to this one
(docs/fleet.md, "Bringing the history over").

``python -m fleet.copyhistory [--from LEAD] [--status]`` is run by
``smoking-pi fleet lead copy-history`` in a one-off container of the
``fleet-lead`` service, on a standby (before the move) or on the lead that
took the role (after it).

One hour of one bucket at a time: the other lead counts it and sends its
points (fleet/history.py), this one writes them and counts its own. The hour
is done when this lead holds at least as many values of every measurement.

* **Resumable.** The ledger (:class:`Ledger`) records each hour once
  InfluxDB here has it, so a run stopped anywhere goes on from there. A point
  written twice is one point.
* **Confirmed after the move.** While the other lead leads, an hour that was
  copied can still grow: a probe's queue brings old points. Such an hour is
  counted once more there when that lead is retired, and copied again when it
  grew.
* **The record closes last.** A period this lead lacks (``gaps``,
  fleet/store.py) goes only when every hour of that probe's bucket is done
  and confirmed, and only as far as the hours that came over reach
  (:func:`still_elsewhere`).
* **Nothing is deleted**, and nothing is changed on the other lead.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import shutil
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple

from . import pki, protocol, reconcile, roster, settings, statefile
from .admin import Refusal, _loaded, _roster_match
from .history import AWAY_SECONDS, UNKNOWN_BUCKET, History, Later
from .influx import Influx, InfluxError, InfluxUnreachable, http_sender
from .layout import LeadPaths, lead_paths
from .lead import make_store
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


def _minute(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts))


def _size(size: float) -> str:
    return f"{size / 2**30:.1f} GiB" if size >= 2**30 else f"{math.ceil(size / 2**20)} MiB"


class Ledger:
    """The hours copied from the lead ``source``. An hour of a bucket is
    ``done``, ``failed``, ``gone`` (it was not copied, and the other lead has
    it no more), or none of them yet (pending). ``term``: when the other lead
    stopped leading, once its count of the hour is one from after that."""

    def __init__(self, path: Path, source: str):
        self.source = source
        self.db = sqlite3.connect(path, timeout=30)
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS buckets (source TEXT NOT NULL, name TEXT NOT NULL,"
                " bucket_id TEXT NOT NULL, first INTEGER, last INTEGER,"
                " PRIMARY KEY (source, name))")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS hours (source TEXT NOT NULL, name TEXT NOT NULL,"
                " hour INTEGER NOT NULL, state TEXT NOT NULL CHECK (state IN"
                " ('done', 'failed', 'gone')),"
                " total INTEGER NOT NULL, term TEXT, why TEXT,"
                " PRIMARY KEY (source, name, hour)) WITHOUT ROWID")
            self.db.execute("CREATE TABLE IF NOT EXISTS copied (source TEXT PRIMARY KEY, terms"
                            " TEXT NOT NULL, lost TEXT NOT NULL)")

    def set_bucket(self, name: str, bucket_id: str, span: tuple[int, int] | None) -> None:
        """The hours the other lead holds (None: none). Hours copied to a
        bucket that is gone from here since are to be copied again."""
        with self.db:
            self.db.execute(
                "DELETE FROM hours WHERE source = ? AND name = ? AND EXISTS (SELECT 1 FROM"
                " buckets WHERE source = hours.source AND name = hours.name AND bucket_id != ?)",
                (self.source, name, bucket_id))
            self.db.execute("INSERT INTO buckets VALUES (?, ?, ?, NULL, NULL) ON CONFLICT DO"
                            " UPDATE SET bucket_id = excluded.bucket_id",
                            (self.source, name, bucket_id))
        self.set_span(name, span)

    def set_span(self, name: str, span: tuple[int, int] | None) -> None:
        """An hour the other lead held at an earlier run, holds no more, and
        that is not here, is ``gone``."""
        first, last = span or (None, None)
        (from_hour, to_hour), known = self.buckets()[name], self.hours(name)
        gone = [] if from_hour is None else [
            hour for hour in range(from_hour, to_hour + HOUR, HOUR)
            if (span is None or not first <= hour <= last)
            and known.get(hour, ("pending",))[0] != "done"]
        with self.db:
            self.db.executemany(
                "INSERT INTO hours VALUES (?, ?, ?, 'gone', 0, NULL, NULL)"
                " ON CONFLICT DO UPDATE SET state = 'gone'",
                [(self.source, name, hour) for hour in gone])
            self.db.execute("UPDATE buckets SET first = ?, last = ? WHERE source = ? AND"
                            " name = ?", (first, last, self.source, name))

    def finished(self, terms: list[dict], lost: dict[str, list]) -> None:
        """Everything the other lead holds from its ``terms`` is here.
        ``lost``: the periods of each bucket that were deleted there first."""
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO copied VALUES (?, ?, ?)",
                            (self.source, json.dumps(terms), json.dumps(lost)))

    def copied(self) -> dict[str, tuple[list[dict], dict[str, list]]]:
        """source -> (terms, lost), of every lead whose whole history is here."""
        return {source: (json.loads(terms), json.loads(lost)) for source, terms, lost in
                self.db.execute("SELECT source, terms, lost FROM copied")}

    def buckets(self) -> dict[str, tuple[int | None, int | None]]:
        return {name: (first, last) for name, first, last in self.db.execute(
            "SELECT name, first, last FROM buckets WHERE source = ? ORDER BY name",
            (self.source,))}

    def hours(self, name: str) -> dict[int, tuple[str, int, str | None, str | None]]:
        """hour -> (state, total, term, why)"""
        return {hour: rest for hour, *rest in self.db.execute(
            "SELECT hour, state, total, term, why FROM hours WHERE source = ? AND name = ?",
            (self.source, name))}

    def record(self, name: str, hour: int, state: str, total: int, term: str | None,
               why: str | None = None) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO hours VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (self.source, name, hour, state, total, term, why))

    def todo(self, name: str, term: str | None) -> list[tuple[int, int | None]]:
        """(hour, None) to copy, (hour, its total) to confirm in ``term``."""
        first, last = self.buckets()[name]
        if first is None:
            return []
        known, out = self.hours(name), []
        for hour in range(first, last + HOUR, HOUR):
            state, total, confirmed, _why = known.get(hour, ("pending", 0, None, None))
            if state != "done":
                out.append((hour, None))
            elif term is not None and confirmed != term:
                out.append((hour, total))
        return out

    def summary(self, name: str) -> dict:
        first, last = self.buckets()[name]
        hours = 0 if first is None else (last - first) // HOUR + 1
        known = self.hours(name)
        rows = [r for h, r in known.items() if first is not None and first <= h <= last]
        done, failed = (sum(1 for r in rows if r[0] == state) for state in ("done", "failed"))
        return {"first": first, "last": last, "hours": hours, "done": done, "failed": failed,
                "pending": hours - done - failed,
                "gone": sum(1 for r in known.values() if r[0] == "gone"),
                "unconfirmed": sum(1 for r in rows if r[0] == "done" and r[2] is None)}


class Remote:
    """The other lead's history routes (fleet/service.py)."""

    def __init__(self, paths: LeadPaths, lead_id: str, entry: dict, transport: Transport):
        self.entry, self.lead_id, self.transport = entry, lead_id, transport
        self.name = roster.lead_label(entry)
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
        if error.code == "leads_unconfirmed":
            raise Later(
                f"{self.name} cannot tell whether this Pi is one of the fleet's leads, because "
                "the active lead does not answer it (if the lead that took the role from "
                f"{self.name} is gone, run on the active lead: sudo smoking-pi fleet lead standby "
                f"{self.entry['lead_id'][:8]})", error.retry_after or AWAY_SECONDS)
        if UNKNOWN_BUCKET in (error.reasons or ()):
            raise Refusal(f"Stopped: a probe's data was deleted on {self.name} during this run. "
                          "What was copied stays. Run this again: it goes on with the rest.")
        said = {
            "history_not_shared":
                f"{self.name} does not share its history. On it, run: sudo smoking-pi config set "
                "FLEET_LEAD_SHARE_HISTORY true. Then run this again here.",
            "bad_request":
                f"{self.name} does not know this request: it runs an older release. Upgrade it "
                "(smoking-pi upgrade), then run this again here.",
            "not_current_lead":
                f"{self.name} never led this fleet: it holds no history to copy.",
            "unauthenticated":
                f"This Pi is not on the fleet's list of leads, as {self.name} has it from the "
                "active lead. On the active lead: smoking-pi fleet lead list.",
            "lead_removed":
                f"{self.name} says this lead was removed from the fleet's leads.",
        }.get(error.code)
        if said:
            raise Refusal(said)
        raise Later(f"{self.name} asks to wait", error.retry_after or AWAY_SECONDS)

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


class Term(NamedTuple):
    """A time in which ``lead`` led the fleet (roster.terms_of)."""

    lead: str
    since: float
    until: float
    took_from: str | None


def _terms(lead: str, terms: list[dict]) -> list[Term]:
    return [Term(lead, _ts(t["since"]) if t.get("since") else -math.inf,
                 _ts(t["until"]) if t.get("until") else math.inf, t.get("took_from"))
            for t in terms]


def only_the_move(since: float, until: float, terms: list[Term]) -> bool:
    """Whether only leads in ``terms`` led from ``since`` to ``until``, each
    taking the role from the one before. Then a probe silent from its report
    to one of them until its report to the next left nothing on a third lead:
    what it measured waited in its spool for that next report."""
    def latest(found: Iterator[Term]) -> Term | None:
        return max(found, key=lambda t: t.since, default=None)

    leads = {t.lead for t in terms}
    at = latest(t for t in terms if t.since <= until <= t.until)
    while at is not None and at.since > since:
        start, before = at.since, at.took_from
        at = latest(t for t in terms if t.lead == before and t.since < start <= t.until + HOUR)
        if at is None and before in leads:
            # A term from before a lead kept a record of them: an hour of it.
            at = Term(before, start - HOUR, start, None)
    return at is not None


def _both(one: list, other: list) -> list[tuple[int, int]]:
    """Where a period of ``one`` and a period of ``other`` overlap."""
    return [(max(a, c), min(b, d)) for a, b in one for c, d in other if max(a, c) < min(b, d)]


def still_elsewhere(gaps: list[list[int]], lacks: list[tuple[float, float]],
                    lost: list[tuple[float, float]], terms: list[Term]) -> list[list[int]]:
    """What is left of the periods this lead lacks (``gaps``) once everything
    the other lead holds is here: where that lead lacks it too (``lacks``),
    unless only the role moved then (:func:`only_the_move`). What was deleted
    on a lead before it could be copied (``lost``) is left in any case."""
    lacking = _both(gaps, lacks)
    left: list[list[int]] = []
    for a, b in sorted([p for p in lacking if not only_the_move(*p, terms)]
                       + _both(lacking, lost)):
        if left and a <= left[-1][1]:
            left[-1][1] = max(left[-1][1], b)
        else:
            left.append([a, b])
    return left


def _ts(text: str) -> int:
    return int(protocol.parse_time(text).timestamp())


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
        self.entry = self._source(ref)
        self.remote = Remote(paths, self.me, self.entry, transport)
        self.here = History(self.store, sleep=sleep)
        self.writer = (Influx(http_sender(self.store.cfg.url, self.store.cfg.token, WRITE_TIMEOUT))
                       if self.store.configured else None)
        #: When the other lead stopped leading: its history does not change any
        #: more. None while it leads.
        self.term: str | None = None
        self.ledger = Ledger(paths.history_copy, self.entry["lead_id"])
        self.nodes = _nodes(paths, self.registry)

    def _source(self, ref: str | None) -> dict:
        others = [e for e in self.leads if e["lead_id"] != self.me]
        if ref is not None:
            return _roster_match(others, ref)
        wanted = (self.fleet.get("handover_from") if self.role == "active" else
                  next((e["lead_id"] for e in others if e["role"] == "active"), None))
        found = next((e for e in others if e["lead_id"] == wanted), None)
        if found is None:
            raise Refusal("Which lead to copy from is not known here: this lead did not take the "
                          "role from one on its list. Name it: smoking-pi fleet lead copy-history "
                          "--from LEAD ('smoking-pi fleet lead list').")
        return found

    # -- the run --------------------------------------------------------------------

    def run(self) -> bool:
        """Whether everything the other lead holds is here."""
        if self.store.cfg.backend != "influxdb":
            raise Refusal("This Pi's time-series backend is ClickHouse: it holds no fleet "
                          "history.")
        if self.store.check(force=True) != "ready":
            raise Refusal(f"This Pi's InfluxDB cannot be used now: {self.store.detail}.")
        pki.ensure_lead_client(self.paths, self.ca, self.me)
        listing = self._patient(self.remote.buckets)
        terms = [protocol.encode(t) for t in listing.terms]
        if listing.role == "retired":
            self.term = (terms[-1] if terms else {}).get("until", "retired")
        own = bucket_name(self.store.own_node_id) if self.store.own_node_id else None
        plan = {b.name: b for b in listing.buckets if b.name != own}
        for name in plan:
            plan[name] = self._patient(lambda: self.remote.buckets(name)).buckets[0]
        self._fits(plan)
        if own is not None and any(b.name == own for b in listing.buckets):
            self.say("Not copied: this Pi's own measurements, which are in its own InfluxDB.")
        for name in plan:
            self._bucket(name)
        return self._finish(plan, terms)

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
        oldest = min((span[0] for span in spans.values() if span), default=now)
        kept = self.store.cfg.retention_seconds
        if kept and oldest < now - kept:
            raise Refusal(
                f"FLEET_STORE_RETENTION_DAYS={self.store.cfg.retention_days} on this Pi would "
                f"delete part of what is copied: {self.remote.name} has points from "
                f"{_minute(oldest)}. Set it to 0 (keep everything) with 'sudo smoking-pi config "
                "set FLEET_STORE_RETENTION_DAYS 0', then run this again. Nothing was copied.")
        copied = {name: self.ledger.summary(name)["done"] for name in self.ledger.buckets()}
        need = sum(max(0, (span[1] - span[0]) // HOUR + 1 - copied.get(name, 0)) * HOUR_BYTES
                   for name, span in spans.items() if span and name.startswith("node-"))
        free = shutil.disk_usage(self.paths.root).free
        if free < need + RESERVE_BYTES:
            raise Refusal(
                f"The copy can take up to {_size(need)} on this Pi's disk, and {_size(free)} are "
                f"free ({_size(RESERVE_BYTES)} stay free). Nothing was copied.")
        self.say(f"Copying from {self.remote.name}: up to {_size(need)}, with {_size(free)} free "
                 "here. A run that is stopped goes on from where it was.")
        org = self.store.org_id()
        for name in self.ledger.buckets().keys() - spans.keys():
            self.ledger.set_span(name, None)  # its data was deleted there
        for name, span in spans.items():
            bucket, _created = self.store.influx.ensure_bucket(org, name, kept)
            if bucket.retention_seconds != kept:
                self.store.influx.set_retention(bucket.id, kept)
            self.ledger.set_bucket(name, bucket.id, span)

    def _bucket(self, name: str) -> None:
        todo = self.ledger.todo(name, self.term)
        what = self._named(name)
        if not todo:
            return
        self.say(f"{what}: {len(todo)} hours, {_minute(todo[0][0])} to "
                 f"{_minute(todo[-1][0] + HOUR)}")
        began = said = self.clock()
        for i, (hour, confirmed) in enumerate(todo):
            now = self.clock()
            if now - said >= PROGRESS_SECONDS:
                said = now
                left = (now - began) / i * (len(todo) - i)
                self.say(f"{what}: {i} of {len(todo)} hours, about {math.ceil(left / 60)} min "
                         "left")
            if shutil.disk_usage(self.paths.root).free < RESERVE_BYTES:
                raise Refusal(f"Stopped: less than {_size(RESERVE_BYTES)} are free on this Pi's "
                              "disk. What was copied stays, and another run goes on from here.")
            self._hour(name, hour, confirmed)

    def _hour(self, name: str, hour: int, confirmed: int | None) -> None:
        theirs = self._patient(lambda: self.remote.count(name, hour))
        total = sum(theirs.values())
        if total == 0 or total == confirmed:
            self.ledger.record(name, hour, "done", total, self.term)
            return
        for _ in range(TRIES):
            body = self._patient(lambda: self.remote.points(name, hour))
            if not body:
                why = "it is over 32 MiB, the most one answer holds"
                break
            why = self._patient(lambda: self._write(name, body))
            mine = self._patient(lambda: self.here.count(name, hour, folded=False))
            if reconcile.complete(theirs, mine):
                self.ledger.record(name, hour, "done", total, self.term)
                return
        self.ledger.record(name, hour, "failed", total, None,
                           why or f"{total} values there, {sum(mine.values())} here")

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
                    raise Refusal(f"Stopped: {later.why}, for {waited // 60} minutes. What was "
                                  "copied stays, and another run goes on from here.") from None
                self.sleep(later.retry_after)
                waited += later.retry_after

    # -- the end --------------------------------------------------------------------

    def _finish(self, plan: dict[str, protocol.HistoryBucket], terms: list[dict]) -> bool:
        there = self.remote.name
        failed, gone = ([(name, hour, row[3]) for name in self.ledger.buckets()
                         for hour, row in sorted(self.ledger.hours(name).items())
                         if row[0] == state] for state in ("failed", "gone"))
        lost = {name: self._lost(name, about) for name, about in plan.items()
                if name.startswith("node-")}
        if self.term is not None and not failed:
            self.ledger.finished(terms, lost)
        waiting, lacking = [], []
        if self.term is not None and self.role == "active":
            broken = {name for name, _hour, _why in failed}
            for name, about in plan.items():
                if name in lost and name not in broken:
                    self._settle(name, about, terms, lost[name], waiting, lacking)
        if failed:
            name, hour, why = failed[0]
            self.say(f"NOT COPIED: {len(failed)} hours, the first {self._named(name)} "
                     f"{_minute(hour)}: {why}. Another run tries them again. Keep "
                     f"{there}'s data.")
            return False
        if self.term is None:
            self.say(f"Done for now: every hour {there} held is here, counted. {there} still "
                     "leads, so run this again after the move: it copies what came since, and "
                     "counts these hours there once more.")
            return True
        self.say(f"Done: every hour {there} holds is here, counted hour by hour.")
        if gone:
            name, hour, _why = gone[0]
            self.say(f"NOT HERE, and not on {there} any more: {len(gone)} hours, the first "
                     f"{self._named(name)} {_minute(hour)}. They were deleted there before they "
                     "could be copied (its FLEET_STORE_RETENTION_DAYS, or fleet delete-data).")
        if self.role != "active":
            self.say(f"{there} does not lead any more: what came since is on the lead that does. "
                     "When this Pi has the lead role, run this once more. It then records whose "
                     "history is here.")
            return True
        for text in lacking:
            self.say(text)
        if waiting:
            self.say(f"{', '.join(waiting)}: no report to this lead since the move. Run this "
                     "again after one ('smoking-pi fleet nodes'): until then this lead records "
                     f"that the earlier history is on {there}.")
        self.say(f"{there} does not need to share its history any more. On it: sudo smoking-pi "
                 "config set FLEET_LEAD_SHARE_HISTORY false")
        return True

    def _held(self, name: str) -> list[int]:
        """The hours in which points of the bucket came over."""
        return sorted(hour for hour, row in self.ledger.hours(name).items()
                      if row[0] == "done" and row[1])

    def _lost(self, name: str, about: protocol.HistoryBucket) -> list[tuple[int, int]]:
        """What the other lead deleted before it could be copied: the hours
        that were seen there once, and those from the probe's first report
        there to the first hour it still had."""
        lost = [(hour, hour + HOUR) for hour, row in self.ledger.hours(name).items()
                if row[0] == "gone"]
        node, held = self.nodes.get(name.removeprefix("node-")), self._held(name)
        if node is not None and held:
            joined = node["enrolled_at"]
            reported = max([joined] + [_ts(p.until) for p in about.lacks
                                       if p.until and _ts(p.since) <= joined])
            lost.append((reported, held[0] - HOUR))
        return lost

    def _settle(self, name: str, about: protocol.HistoryBucket, terms: list[dict], lost: list,
                waiting: list[str], lacking: list[str]) -> None:
        """Every hour of a probe's bucket is here: what this lead records of
        the probe says so."""
        node, held = self.registry.node(name.removeprefix("node-")), self._held(name)
        if node is None or not held:
            return
        node_id, row = node["node_id"], self.registry.node_store(node["node_id"])
        if node["state"] == "active":
            if row is None or row["gap_since"] is not None:
                waiting.append(node["node_name"])  # its first report opens the period
                return
        elif row is None:
            # A probe that left or was revoked before this lead led: its
            # bucket, closed, so that `fleet nodes` and `fleet delete-data`
            # know it.
            self.store.ensure_bucket(node_id)
            self.registry.close_store(node_id)
            row = self.registry.node_store(node_id)
        gaps = gaps_of(row)
        # What the other lead says it lacks and, whatever it says, what is
        # after the last hour that came over.
        lacks = [(_ts(p.since), _ts(p.until) if p.until else math.inf) for p in about.lacks]
        lacks += [(held[-1] + HOUR, math.inf), *lost]
        led, deleted = _terms(self.me, roster.terms_of(self.fleet)), []
        copied = {**self.ledger.copied(), self.entry["lead_id"]: (terms, {name: lost})}
        for lead, (its_terms, its_lost) in copied.items():
            led += _terms(lead, its_terms)
            deleted += its_lost.get(name, [])
        left = still_elsewhere(gaps, lacks, deleted, led)
        if left != gaps:
            self.registry.update_store(node_id, gaps=json.dumps(left) if left else None)
        for since, until in left:
            lacking.append(
                f"{node['node_name']}: {_minute(since)} to {_minute(until)} is not on "
                f"{self.remote.name} either. If another lead led then, copy from it too: "
                "smoking-pi fleet lead copy-history --from LEAD.")

    def _named(self, name: str) -> str:
        return _name(self.nodes, name)


def _name(nodes: dict[str, dict], bucket: str) -> str:
    return nodes.get(bucket.removeprefix("node-"), {"node_name": bucket})["node_name"]


def _nodes(paths: LeadPaths, registry) -> dict[str, dict]:
    """Every probe by its id: this lead's registry, or a standby's copy of it."""
    copy = statefile.read_object(paths.snapshot)
    nodes = ((copy.get("registry") or {}).get("nodes") or []) if isinstance(copy, dict) else []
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m fleet.copyhistory")
    ap.add_argument("--from", dest="source", metavar="LEAD")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args(argv)
    paths = lead_paths()
    try:
        if args.status:
            print(status_text(paths))
            return 0
        copy = Copy(paths, settings.load(), args.source, HttpsTransport(
            timeout=TIMEOUT_SECONDS, max_body=protocol.MAX_STORE_BODY_BYTES))
        with _alone(paths) as alone:
            if not alone:
                raise Refusal("A copy is already running here: smoking-pi fleet lead "
                              "copy-history --status.")
            return 0 if copy.run() else 1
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
