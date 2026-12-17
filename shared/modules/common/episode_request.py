"""A loss episode the lead saw, from the fleet agent to the path meter.

On a probe with no store the two share the spool's volume and nothing else.
The lead's answer to each heartbeat says whether a shared loss episode is
under way here (``loss_episode``, fleet/protocol.py); the agent keeps it as
a ``state:`` row of the spool (common/spool.py), the path meter reads it
every minute (pathmeter/episodes.py). The row is one of::

    null                             the lead does not say (an older lead, one
                                     that does not alert for this probe, or no
                                     answer yet)
    {"since": null}                  it watches, and sees none
    {"since": <epoch>, "at": <epoch>}  one is under way; told at ``at``

Only the start of the episode crosses: no target, no count, no rate. An
episode is taken for :data:`FRESH_S` after it was last told, so an agent
that stops, or a lead that cannot be reached, ends it. In quiet hours the
row does not change and nothing is written.
"""

from __future__ import annotations

import os
import sqlite3

from common.spool import DEFAULT_PATH, Spool

KEY = "loss_episode"
#: How long an episode last told stays one: two rounds of traces. Heartbeats
#: come every minute, and some are lost while the network loses packets.
FRESH_S = 600


def put(path: str, watched: bool, since: float | None, now: float) -> None:
    """Keep what the lead just answered. Never creates the spool: with none
    yet, no path meter writes here either. Raises OSError or sqlite3.Error."""
    if not os.path.exists(path):
        return
    value = None if not watched else {"since": None} if since is None else {
        "since": int(since), "at": int(now)}
    spool = Spool(path)
    try:
        if spool.recall(KEY) != value:
            spool.remember(KEY, value)
    finally:
        spool.close()


def get(now: float, env=os.environ) -> tuple[bool, float | None]:
    """(whether the lead says when an episode is under way, the start of the
    one under way now or None)."""
    path = env.get("SPOOL_PATH") or DEFAULT_PATH
    if not os.path.exists(path):
        return False, None
    spool = Spool(path)
    try:
        value = spool.recall(KEY)
    except (OSError, sqlite3.Error):
        return False, None
    finally:
        spool.close()
    if not isinstance(value, dict):
        return False, None
    since, at = value.get("since"), value.get("at")
    if not isinstance(since, int) or not isinstance(at, int) or not 0 <= now - at <= FRESH_S:
        return True, None
    return True, float(since)
