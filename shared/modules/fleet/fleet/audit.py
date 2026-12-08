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

One query per node and round, over at most COUNT_SPAN_HOURS of its
waiting hours; a node whose bucket the query fails for is tried again the
next round; an InfluxDB that does not answer ends the round.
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
    #: node id -> the error id logged when its query began failing.
    _failing: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        if self.influx is None and self.store.configured:
            self.influx = Influx(http_sender(self.store.cfg.url, self.store.cfg.token,
                                             max_bytes=reconcile.COUNT_MAX_BYTES, timeout=60))

    def tick(self) -> int:
        """Judge what waits; how many hours were judged."""
        if self.influx is None or self.store.state != "ready":
            return 0
        waiting = self.registry.reconcile_unjudged(ROUND_LIMIT)
        if not waiting:
            return 0
        org_id = self.store.org_id()
        rows = self.registry.node_stores()
        judged = 0
        for node_id, hours in waiting.items():
            row = rows.get(node_id)
            if row is None or row.get("closed_at") is not None:
                self.registry.reconcile_forget(node_id)
                continue
            span_end = hours[0][0] + reconcile.COUNT_SPAN_HOURS * reconcile.WINDOW_SECONDS
            batch = [(h, c) for h, c in hours if h < span_end]
            lo, hi = batch[0][0], batch[-1][0] + reconcile.WINDOW_SECONDS
            try:
                found = reconcile.parse_counts(self.influx.query(
                    org_id, reconcile.count_flux(row["bucket_name"], lo, hi)),
                    folded=False)
            except InfluxUnreachable:
                raise
            except InfluxError as err:
                self._failed(node_id, err.status)
                continue
            self._worked(node_id)
            for h, counts in batch:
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
        if stop.wait(tick):
            return
