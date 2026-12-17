"""On the lead: which probes are in a loss episode, for their heartbeats.

A probe with no store cannot see a shared loss episode, whose loss is on
this lead. The lead's alerter sees it (alerter/trace_request.py) and writes
``fleet_episode`` (``node_id``; ``start``, ``until``: Unix seconds) into the
directory's bucket. This reads the newest row of each probe on the
directory's thread, and the heartbeat answer carries its start
(``HeartbeatResponse.loss_episode``) until ``until``.

Memory only, and never asked of InfluxDB inside a heartbeat: a slow
InfluxDB delays the next reading, not an answer. A reading that fails keeps
the last one, whose rows end by their own ``until``.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import directory, pki
from .influx import Influx, InfluxError

log = logging.getLogger("fleet.episodes")

#: Seconds between readings: the probe is asked within a heartbeat of one.
READ_SECONDS = 30
#: How far back a row can still hold: an episode stays under way three steps
#: after its last lossy cycle, so a slow probe's ``until`` is hours ahead.
LOOKBACK = "-6h"

EPISODES_FLUX = f"""from(bucket: "{directory.BUCKET}")
  |> range(start: {LOOKBACK})
  |> filter(fn: (r) => r._measurement == "fleet_episode" and (r._field == "start" or r._field == "until"))
  |> last()
  |> keep(columns: ["node_id", "_field", "_value"])"""


@dataclass
class Episodes:
    store: Any
    influx: Influx | None
    clock: Callable[[], float] = time.time
    _next: float = 0.0
    #: node id -> (start as protocol time, until). Replaced whole, read by
    #: the heartbeats.
    _open: dict[str, tuple[str, int]] = field(default_factory=dict)
    #: Whether a reading has worked. Until one has, this lead does not know
    #: (service.py says nothing), which is not "no episode".
    ready: bool = False
    _failing: bool = False

    def tick(self) -> None:
        now = self.clock()
        if self.influx is None or now < self._next:
            return
        self._next = now + READ_SECONDS
        try:
            rows = self.influx.query(self.store.org_id(), EPISODES_FLUX)
        except InfluxError as err:
            if not self._failing:
                log.warning("loss episodes of the probes cannot be read (InfluxDB answered "
                            "%s); logged once until they can", err.status)
            self._failing = True
            return
        self._failing = False
        found: dict[str, dict[str, int]] = {}
        for row in rows:
            try:
                found.setdefault(row["node_id"], {})[row["_field"]] = int(row["_value"])
            except (KeyError, TypeError, ValueError):
                continue
        under_way = {}
        for node, f in found.items():
            if f.get("start", 0) > 0 and "until" in f:
                # Here and not in since(): a start that is no time must not
                # cost that probe its heartbeat's answer.
                try:
                    start = dt.datetime.fromtimestamp(f["start"], dt.timezone.utc)
                except (OverflowError, OSError, ValueError):
                    continue
                under_way[node] = (pki.rfc3339(start), f["until"])
        self._open = under_way
        self.ready = True

    def since(self, node_id: str) -> str | None:
        """When the episode under way on this probe began (protocol time),
        or None when there is none."""
        start, until = self._open.get(node_id, (None, 0))
        return start if self.clock() < until else None
