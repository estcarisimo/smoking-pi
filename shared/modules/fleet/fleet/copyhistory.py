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
  and confirmed, and only as far as the other lead holds it.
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
from typing import Any, Callable, Iterator

from . import pki, protocol, reconcile, roster, settings, statefile
from .admin import Refusal, _loaded, _roster_match
from .history import AWAY_SECONDS, History, Later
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
    ``done``, ``failed``, or neither yet (pending). ``term`` is this lead's
    term in which the other one, retired, confirmed the count."""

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
                " hour INTEGER NOT NULL, state TEXT NOT NULL CHECK (state IN ('done', 'failed')),"
                " total INTEGER NOT NULL, term TEXT, why TEXT,"
                " PRIMARY KEY (source, name, hour)) WITHOUT ROWID")

    def set_bucket(self, name: str, bucket_id: str, span: tuple[int, int] | None) -> None:
        """The hours the other lead holds (None: none). Hours copied to a
        bucket that is gone from here since are to be copied again."""
        first, last = span or (None, None)
        with self.db:
            self.db.execute(
                "DELETE FROM hours WHERE source = ? AND name = ? AND EXISTS (SELECT 1 FROM"
                " buckets WHERE source = hours.source AND name = hours.name AND bucket_id != ?)",
                (self.source, name, bucket_id))
            self.db.execute("INSERT OR REPLACE INTO buckets VALUES (?, ?, ?, ?, ?)",
                            (self.source, name, bucket_id, first, last))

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
        rows = [r for h, r in self.hours(name).items() if first is not None and first <= h <= last]
        done = sum(1 for r in rows if r[0] == "done")
        failed = len(rows) - done
        return {"first": first, "last": last, "hours": hours, "done": done, "failed": failed,
                "pending": hours - len(rows),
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
                f"{self.name} does not have this lead on its list of leads.",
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


def still_elsewhere(gaps: list[list[int]], lacks: list[tuple[int, int | None]],
                    direct: bool) -> list[list[int]]:
    """What is left of the periods this lead lacks (``gaps``) once everything
    the other lead holds is here: where that lead lacks it too, because a
    third one led.

    The two lists meet at a move, and overlap there: one ends at the probe's
    first report to this lead, the other starts at its last report to that
    one. Nothing is missing in between: what the probe measured then came
    here. ``direct``: this lead took the role from that one, so no lead led
    in between, however long the probe was away. Otherwise an overlap of up
    to an hour is taken for one."""
    left = []
    for since, until in gaps:
        for lack_since, lack_until in lacks:
            a = max(since, lack_since)
            b = until if lack_until is None else min(until, lack_until)
            at_the_move = lack_since > since and (lack_until is None or lack_until >= until)
            if b - a > HOUR and not (direct and at_the_move):
                left.append([a, b])
    return sorted(left)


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
        #: When this lead took the role, once the other one is known to be
        #: retired: its history does not change any more.
        self.term: str | None = None
        self.ledger = Ledger(paths.history_copy, self.entry["lead_id"])
        self.names = _names(paths, self.registry)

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
        if self.role == "active" and listing.role == "retired":
            self.term = self.fleet.get("promoted_at")
        own = bucket_name(self.store.own_node_id) if self.store.own_node_id else None
        plan = {b.name: b for b in listing.buckets if b.name != own}
        for name in plan:
            plan[name] = self._patient(lambda: self.remote.buckets(name)).buckets[0]
        self._fits(plan)
        if own is not None and any(b.name == own for b in listing.buckets):
            self.say("Not copied: this Pi's own measurements, which are in its own InfluxDB.")
        for name in plan:
            self._bucket(name)
        return self._finish(plan)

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
                if waited >= PATIENCE_SECONDS:
                    raise Refusal(f"Stopped: {later.why}, for {waited // 60} minutes. What was "
                                  "copied stays, and another run goes on from here.") from None
                self.sleep(later.retry_after)
                waited += later.retry_after

    # -- the end --------------------------------------------------------------------

    def _finish(self, plan: dict[str, protocol.HistoryBucket]) -> bool:
        there = self.remote.name
        failed = [(name, hour, row[3]) for name in plan
                  for hour, row in sorted(self.ledger.hours(name).items()) if row[0] == "failed"]
        waiting, lacking = [], []
        if self.term is not None:
            broken = {name for name, _hour, _why in failed}
            for name, about in plan.items():
                if name.startswith("node-") and name not in broken and about.first_hour:
                    self._settle(name, about, waiting, lacking)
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
        for text in lacking:
            self.say(text)
        if waiting:
            self.say(f"{', '.join(waiting)}: no report to this lead since the move. Run this "
                     "again after one ('smoking-pi fleet nodes'): until then this lead records "
                     f"that the earlier history is on {there}.")
        self.say(f"{there} does not need to share its history any more. On it: sudo smoking-pi "
                 "config set FLEET_LEAD_SHARE_HISTORY false")
        return True

    def _settle(self, name: str, about: protocol.HistoryBucket, waiting: list[str],
                lacking: list[str]) -> None:
        """Every hour of a probe's bucket is here: what this lead records of
        the probe says so."""
        node = self.registry.node(name.removeprefix("node-"))
        if node is None:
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
        left = still_elsewhere(
            gaps, [(_ts(p.since), _ts(p.until) if p.until else None) for p in about.lacks],
            direct=self.fleet.get("handover_from") == self.entry["lead_id"])
        if left != gaps:
            self.registry.update_store(node_id, gaps=json.dumps(left) if left else None)
        for since, until in left:
            lacking.append(f"{node['node_name']}: {_minute(since)} to {_minute(until)} is not on "
                           f"{self.remote.name} either. Another lead led then.")

    def _named(self, name: str) -> str:
        return self.names.get(name.removeprefix("node-"), name)


def _names(paths: LeadPaths, registry) -> dict[str, str]:
    """node id -> its name: this lead's registry, or a standby's copy of it."""
    copy = statefile.read_object(paths.snapshot)
    nodes = ((copy.get("registry") or {}).get("nodes") or []) if isinstance(copy, dict) else []
    return {n["node_id"]: n["node_name"] for n in [*nodes, *registry.nodes()]}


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
    names = _names(paths, registry)
    labels = {e["lead_id"]: roster.lead_label(e) for e in roster.roster_of(fleet) or []}
    for source in sources:
        ledger = Ledger(paths.history_copy, source)
        label = labels.get(source, source[:8])
        rows = [("FROM " + label.upper(), "FIRST HOUR", "LAST HOUR", "HOURS", "DONE", "PENDING",
                 "FAILED")]
        unconfirmed = 0
        for name in ledger.buckets():
            s = ledger.summary(name)
            unconfirmed += s["unconfirmed"]
            rows.append((names.get(name.removeprefix("node-"), name),
                         *("-" if s[k] is None else _minute(s[k]) for k in ("first", "last")),
                         *(str(s[k]) for k in ("hours", "done", "pending", "failed"))))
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
