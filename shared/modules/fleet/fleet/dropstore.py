"""``python -m fleet.dropstore [--force] [--drained | --remaining BYTES]``:
stop sending this node's data to its fleet store, and stay in the fleet.

For a node that becomes its fleet's lead (docs/fleet-reference.md, "The
lead roster and the epoch"): its data is then the lead's own bucket, and
its replication to the former lead's store has to go, or it would keep
copying every measurement to a lead that no longer serves. Nothing a
person runs on its own yet: the command that moves the lead role runs it,
the way ``smoking-pi fleet leave`` runs ``fleet.leave``: after
``fleet.drain`` let the running agent empty the queue, with the agent
stopped (so the two never write the same files).

1. Only an enrolled node (a revoked, corrupt or expired one has nothing
   to keep: ``fleet leave``).
2. Data still queued: nothing is removed unless ``--force`` (deleting the
   replication discards its queue).
3. The replication, then the remote, are deleted from the node's InfluxDB.
4. The store and any history-copy request leave ``enrollment.json``, then
   the store's write token and the copy's progress are removed. The key,
   the certificate, the root and the lead list stay: the node is still in
   its fleet, and a lead that has a store for it gives it a new one at the
   next heartbeat (a lead never gives its own installation one).

The node's measurements are never touched. Output: sentences on stderr,
``{"dropped": bool}`` on stdout. Exit 0 dropped (or no store), 1 refused.

A probe with no store (``MEASUREMENT_SINK=spool``) cannot become a lead: a
lead keeps its fleet's data in its own InfluxDB, which such a probe does not
run. It is refused, and nothing is touched.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone

from . import dataplane, nodestate, settings, statefile
from .agent import assess
from .drain import human
from .layout import NodePaths, node_paths
from .nodeinflux import Influx, InfluxError

#: The enrollment's keys that belong to the store (nodestate.save_store,
#: save_seed).
STORE_KEYS = ("store", "seed_requested")


def drop_store(cfg: settings.Settings, paths: NodePaths, force: bool, say,
               plane: dataplane.DataPlane | None = None, drained: bool | None = None,
               remaining: int | None = None) -> tuple[int, dict]:
    local = assess(cfg, paths, datetime.now(timezone.utc))
    if local.state != "enrolled":
        say(f"This node is not enrolled in a fleet ({local.state}): it has no fleet store "
            "to stop sending to. Nothing was changed.")
        return 1, {"dropped": False}
    enrollment = local.enrollment
    if plane is not None and drained is None and remaining is None:
        try:
            rep = plane.influx.find_replication()
        except InfluxError as err:
            if not force:
                say(f"This node's InfluxDB cannot be asked about the replication "
                    f"({err.reason}). Nothing was changed: try again once it answers.")
                return 1, {"dropped": False}
            rep = None
        if rep is not None and not rep.remaining_known and not force:
            say("This node's InfluxDB does not say how much is queued for the fleet store. "
                "Nothing was changed.")
            return 1, {"dropped": False}
        remaining = rep.remaining_bytes if rep is not None and rep.remaining_known else 0
    remaining = remaining or 0
    drained = bool(drained) or remaining == 0
    if not drained and not force:
        say(f"{human(remaining)} of measurements are still queued for the fleet store, and "
            "removing the replication would drop them. Nothing was changed.")
        return 1, {"dropped": False}
    if plane is not None:
        try:
            plane.teardown()
        except InfluxError as err:
            say(f"This node's InfluxDB cannot be asked to stop the replication "
                f"({err.reason}). Nothing was changed: try again once it answers.")
            return 1, {"dropped": False}
    # The enrollment first, so an agent started now finds no store to set up.
    nodestate.write_enrollment(paths, {k: v for k, v in enrollment.items()
                                       if k not in STORE_KEYS})
    statefile.remove(paths.store_token)
    statefile.remove(paths.seed)
    statefile.remove(paths.reconcile)
    if plane is not None and not drained:
        say(f"The replication is removed; {human(remaining)} that had not reached the store "
            "were dropped from its queue (they stay in this node's own data).")
    say("This node no longer sends its data to a fleet store; it is still in its fleet, and "
        "its measurements are untouched.")
    return 0, {"dropped": True}


def main(argv: list[str] | None = None, *, stdout=None, stderr=None,
         paths: NodePaths | None = None, influx_http=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr
    force = "--force" in argv
    drained = True if "--drained" in argv else None
    remaining = None
    if "--remaining" in argv:
        i = argv.index("--remaining")
        value = argv[i + 1] if i + 1 < len(argv) else ""
        if not (value.isascii() and value.isdigit()):
            print("--remaining takes a number of bytes", file=stderr)
            return 2
        remaining, drained = int(value), False

    def say(text: str) -> None:
        print(text, file=stderr)

    data = settings.load_data()
    plane = None
    if data.capable and data.spool:
        say("This node keeps no store of its own (MEASUREMENT_SINK=spool): it cannot become "
            "a lead, so its store stays. Nothing was changed.")
        print(json.dumps({"dropped": False}), file=stdout)
        return 1
    if data.capable:
        influx = Influx(data.influx_url, data.token, data.org, data.bucket, influx_http)
        plane = dataplane.DataPlane(data, influx, time.time)
    try:
        code, result = drop_store(settings.load(), paths or node_paths(), force, say, plane,
                                  drained, remaining)
    except OSError as err:
        say(f"The enrollment could not be rewritten ({type(err).__name__}).")
        code, result = 1, {"dropped": False}
    print(json.dumps(result), file=stdout)
    return code


if __name__ == "__main__":
    sys.exit(main())
