"""The lead's half of verifying a probe's copy (docs/fleet-reference.md,
"Verifying the lead's copy"; the probe's half is fleet/reconcile.py).

A probe sends the hours it counted in its heartbeat; the lead's service
records them (``reconcile_windows``, fleet/store.py) and answers at once.
This thread, beside the node directory, counts the same hours in the
node's bucket with the same query (:func:`fleet.reconcile.count_flux`) and
writes a verdict per hour: ``complete`` when the lead holds at least as
much of every measurement, ``missing`` otherwise. The probe's next
heartbeat carries the verdicts back (a ``reconcile`` directive). So a slow
or absent InfluxDB never delays a heartbeat, and the lead never deletes
anything: holding more than the probe is complete.

One query per hour (the probe's own query, a bare ``count()``), the nodes
taken in turn (across rounds too: the round starts after the node served
last), guarded like the probe (fleet/reconcile.py ``Guard``: at most
``DUTY`` of the wall time counting, no query while the host is short of
memory, a stop after one slow hour). A round stops when the guard says
wait; the loop sleeps as long as the pace asks (at most TICK_SECONDS). A node whose bucket
the query fails for is tried again the next round; an InfluxDB that does
not answer ends the round.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import reconcile
from .influx import Influx, InfluxError, InfluxUnreachable, http_sender
from .protocol import new_error_id

log = logging.getLogger("fleet.audit")

#: How often the thread looks for hours to judge.
TICK_SECONDS = 15
#: Hours judged per round, at most, over all nodes.
ROUND_LIMIT = 1000


@dataclass
class Auditor:
    store: Any
    registry: Any
    influx: Influx | None = None
    clock: Callable[[], float] = time.time
    timer: Callable[[], float] = time.monotonic
    timings: reconcile.Timings | None = None
    memory: Callable[[], int | None] | None = None
    #: node id -> the error id logged when its query began failing.
    _failing: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        if self.timings is None:
            self.timings = reconcile.load_timings()
        self.guard = reconcile.Guard(self.timings, self.timer, self.memory)
        self._short_logged = False
        #: The node served last: the next round starts after it.
        self._last: str | None = None
        #: Whether the last round stopped with hours still waiting.
        self.more = False
        if self.influx is None and self.store.configured:
            self.influx = Influx(http_sender(self.store.cfg.url, self.store.cfg.token,
                                             max_bytes=reconcile.COUNT_MAX_BYTES, timeout=30))

    def tick(self) -> int:
        """Judge what waits; how many hours were judged."""
        self.more = False
        if self.influx is None or self.store.state != "ready":
            return 0
        waiting = self.registry.reconcile_unjudged(ROUND_LIMIT)
        if not waiting:
            return 0
        org_id = self.store.org_id()
        rows = self.registry.node_stores()
        queue: dict[str, list[tuple[int, dict[str, int]]]] = {}
        for node_id, hours in waiting.items():
            row = rows.get(node_id)
            if row is None or row.get("closed_at") is not None:
                self.registry.reconcile_forget(node_id)
            else:
                queue[node_id] = list(hours)
        judged = 0
        # The nodes in turn, one hour each, while the guard allows; the
        # first is the one after the node served last round.
        order = sorted(queue)
        if self._last is not None:
            order = ([n for n in order if n > self._last]
                     + [n for n in order if n <= self._last])
        queue = {n: queue[n] for n in order}
        while queue:
            for node_id in list(queue):
                if self.guard.wait() > 0:
                    self.more = True
                    return judged
                why = self.guard.short()
                if why is not None:
                    if not self._short_logged:
                        log.info("verifying the probes' copies is %s", why)
                    self._short_logged = True
                    return judged        # the next tick looks again
                self._short_logged = False
                h, counts = queue[node_id].pop(0)
                # Served, even if InfluxDB is unreachable for it: the next
                # round starts after it either way.
                self._last = node_id
                bucket = rows[node_id]["bucket_name"]
                try:
                    found = self.guard.measure(lambda: reconcile.parse_counts(
                        self.influx.query(org_id, reconcile.count_flux(
                            bucket, h, h + reconcile.WINDOW_SECONDS)), h, folded=False))
                except InfluxUnreachable:
                    raise
                except InfluxError as err:
                    self._failed(node_id, err.status)
                    del queue[node_id]
                    continue
                self._worked(node_id)
                lead = found.get(h, {})
                ok = reconcile.complete(counts, lead)
                if not ok:
                    log.info("node %s: hour %s holds %d value(s) here, %d on the probe: "
                             "missing (the probe sends it again)", node_id,
                             reconcile._iso(h), sum(lead.values()), sum(counts.values()))
                self.registry.reconcile_judge(node_id, h, counts,
                                              "complete" if ok else "missing",
                                              sum(lead.values()))
                judged += 1
                if not queue[node_id]:
                    del queue[node_id]
        return judged

    def _failed(self, node_id: str, status: int) -> None:
        if node_id in self._failing:
            return
        error_id = new_error_id()
        self._failing[node_id] = error_id
        log.warning("verifying node %s's copy: the count query failed (InfluxDB answered "
                    "%s); error id %s; retried every round, logged once", node_id, status,
                    error_id)

    def _worked(self, node_id: str) -> None:
        error_id = self._failing.pop(node_id, None)
        if error_id is not None:
            log.info("verifying node %s's copy works again (error id %s)", node_id, error_id)


def audit_loop(auditor: Auditor, store: Any, stop: threading.Event,
               tick: float = TICK_SECONDS, serving=lambda: True) -> None:
    """The auditor on its own thread, while this lead serves. Never raises."""
    while True:
        try:
            if serving() and store.configured and store.check() == "ready":
                auditor.tick()
        except Exception as err:  # it must never stop the lead
            log.warning("verifying the probes' copies failed (%s); retried", type(err).__name__)
        # Hours still waiting: back as soon as the guard allows (never
        # sooner than a second, never later than the tick).
        delay = max(1.0, min(tick, auditor.guard.wait())) if auditor.more else tick
        if stop.wait(delay):
            return
