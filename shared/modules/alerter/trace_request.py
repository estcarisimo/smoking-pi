"""On a fleet's lead: telling its serving side that a probe with no store is
in a loss episode, so that the probe traces while it lasts.

pathmeter traces the destinations every five minutes during a shared loss
episode (pathmeter/episodes.py), and knows of one by reading the loss from
its own InfluxDB. A probe with no store has none; its loss is here, in
``node-<id>``. So the alerting run for that probe (fleet_nodes.py, ``main.py
--once --node``) applies the same rule to it (``common.loss_events.detect``)
and writes the answer where the lead's two containers already meet, its
``fleet`` bucket::

    fleet_episode,node_id=<id> start=<epoch>i,until=<epoch>i

The lead reads it (fleet/episodes.py) and says ``start`` in its answer to
that probe's heartbeats until ``until``. What to trace, and how much, stays
the probe's alone.

* **Only a serving lead asks.** A run for a probe starts only from a
  directory row written in the last DIRECTORY_FRESH_S (fleet_nodes.py, "Two
  leads"), so a standby writes nothing here; and only a serving lead answers
  heartbeats.
* **It ends by itself.** ``until`` is when the episode stops being under way
  without another lossy cycle (three steps after the last), so an alerter
  that stops leaves no request behind. One that ends sooner, or turns out to
  be the probe's own uplink or DNS, is withdrawn: ``until=0``, once.
* **It costs nothing in quiet hours.** The rule's queries run only while
  this cycle's signals already hold a widespread one (evaluator.py
  rule_widespread, whose window is longer than an episode stays under way).
* **Before the messages.** Handing an opening to an agent takes minutes; the
  probe is asked first.
"""

from __future__ import annotations

import logging
import os
from typing import Callable

from common import cadence, loss_events, tsdb

import fleet_nodes

log = logging.getLogger("alerter.trace_request")

#: The rules a widespread loss is told with (evaluator.rule_widespread).
WIDESPREAD_RULES = frozenset({"outage", "uplink_down", "internet_down", "monitor_dns"})
#: In a node's state: the last row written asked for traces.
ASKED = "trace_asked"


def point(node_id: str, start: int, until: int, now: float):
    from influxdb_client import Point, WritePrecision

    # A literal: the doctor reads Point("...") to know what is written.
    return (Point("fleet_episode").tag("node_id", node_id)
            .field("start", int(start)).field("until", int(until))
            .time(int(now), WritePrecision.S))


def tell(current: dict, incidents: list[dict], cadences: dict | None, now: float,
         query: Callable[[str], list[dict]], write=tsdb.write_points,
         env=os.environ) -> None:
    """Write, change or withdraw the request for this run's node."""
    node_id = env.get("FLEET_NODE_ID") or ""
    episode = None
    if any(i.get("rule") in WIDESPREAD_RULES for i in incidents):
        episode = loss_events.detect(now, query, cadences)
    if episode is None and not current.get(ASKED):
        return
    start = cadence.epoch(episode["start"]) if episode else 0
    write([point(node_id, start, episode["until"] if episode else 0, now)],
          bucket=fleet_nodes.DIRECTORY_BUCKET)
    if bool(episode) != bool(current.get(ASKED)):
        log.info("loss episode under way on this probe: asking it to trace" if episode
                 else "no loss episode under way on this probe any more")
    current[ASKED] = bool(episode)
