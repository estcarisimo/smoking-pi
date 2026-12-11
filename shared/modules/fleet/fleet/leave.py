"""``python -m fleet.leave [--force] [--drained | --remaining BYTES]``: take
this node out of its fleet.

Run by ``smoking-pi fleet leave`` inside the fleet image, after the command
has let the running agent empty the replication queue (``fleet.drain``,
whose result it passes as ``--drained`` or ``--remaining``) and then
stopped the agent (so the two never write the same files).

1. The replication: deleting it discards its queue (there is no pause), so
   with data still queued nothing is removed unless ``--force``.
2. ``POST /fleet/leave`` over mTLS to each lead in order, saying whether the
   queue drained; if none answers, nothing is removed unless ``--force``
   (the lead then keeps listing the node until its operator revokes it with
   ``smoking-pi fleet revoke`` on the lead).
3. The replication, then the remote, are deleted from the node's InfluxDB.
4. Every file of the enrollment is removed: key, chain, root, store token,
   seed progress, ``enrollment.json``.

The node's measurements live in its InfluxDB bucket and are never touched.

A revoked node is not announced (the lead already has it out). A corrupt
enrollment, another node's, or an expired certificate cannot speak to the
lead: they are cleared with ``--force``.

Output: sentences on stderr, ``{"left": bool, "told_lead": bool}`` on
stdout. Exit 0 left (or nothing to leave), 1 refused.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone

from . import dataplane, nodestate, protocol, settings
from .agent import Agent, assess
from .drain import human
from .nodeinflux import Influx, InfluxError
from .layout import NodePaths, node_paths
from .transport import HttpsTransport, Transport


def _stop_replication(plane: dataplane.DataPlane | None, force: bool, say) -> bool:
    """Delete the replication and the remote; False (and a sentence) when
    InfluxDB cannot be asked and ``force`` is not given."""
    if plane is None:
        return True
    try:
        plane.teardown()
        return True
    except InfluxError as err:
        if force:
            say(f"The replication could not be removed from this node's InfluxDB "
                f"({err.reason}); leaving anyway (--force). Remove the remote and the "
                "replication named 'smoking-pi-fleet' once InfluxDB answers: "
                "'smoking-pi fleet leave --force' again does it.")
            return True
        say(f"This node's InfluxDB cannot be asked to stop the replication ({err.reason}). "
            "Nothing was removed: try again once it answers.")
        return False


def leave(cfg: settings.Settings, paths: NodePaths, transport: Transport, force: bool,
          say, plane: dataplane.DataPlane | None = None, drained: bool | None = None,
          remaining: int | None = None, unknown: bool = False) -> tuple[int, dict]:
    """``unknown``: what is still to send could not be read (a spool that
    cannot be opened, with --force): the lead is told "not drained"."""
    local = assess(cfg, paths, datetime.now(timezone.utc))
    if local.state in ("no_identity", "not_enrolled"):
        # Leftovers of an interrupted join or leave, if any.
        if not _stop_replication(plane, True, say):
            return 1, {"left": False, "told_lead": False}
        nodestate.remove_all(paths)
        say("This node is not in a fleet: nothing to leave.")
        return 0, {"left": True, "told_lead": False}
    if local.state == "revoked":
        if not _stop_replication(plane, force, say):
            return 1, {"left": False, "told_lead": False}
        nodestate.remove_all(paths)
        say("This node had been revoked; its enrollment is removed here.")
        return 0, {"left": True, "told_lead": False}
    if local.state != "enrolled":
        why = {"state_corrupt": "its enrollment or credentials are corrupt",
               "identity_mismatch": "the enrollment here belongs to another node id",
               "cert_expired": "its certificate has expired"}.get(local.state, local.state)
        if not force:
            say(f"This node cannot tell the lead it leaves: {why}. Nothing was removed. "
                "'smoking-pi fleet leave --force' removes the enrollment here anyway; the "
                "lead keeps listing the node until its operator revokes it ('smoking-pi "
                "fleet revoke' on the lead).")
            return 1, {"left": False, "told_lead": False}
        _stop_replication(plane, True, say)
        nodestate.remove_all(paths)
        say(f"Enrollment removed here ({why}); the lead was not told.")
        return 0, {"left": True, "told_lead": False}

    # What is still queued for the store. The command passes what its wait
    # saw; without it (the agent was not running), InfluxDB says.
    if plane is not None and drained is None and remaining is None:
        try:
            rep = plane.influx.find_replication()
        except InfluxError as err:
            if not force:
                say(f"This node's InfluxDB cannot be asked about the replication "
                    f"({err.reason}). Nothing was removed: try again once it answers, or "
                    "'smoking-pi fleet leave --force'.")
                return 1, {"left": False, "told_lead": False}
            rep = None
        if rep is not None and not rep.remaining_known:
            if not force:
                say("This node's InfluxDB does not say how much is queued for the fleet "
                    "store. Nothing was removed: with the agent running ('smoking-pi up'), "
                    "'smoking-pi fleet leave' waits for the queue; '--force' leaves now.")
                return 1, {"left": False, "told_lead": False}
            rep = None
        remaining = rep.remaining_bytes if rep is not None else 0
    remaining = remaining or 0
    drained = not unknown and (bool(drained) or remaining == 0)
    if not drained and not force and plane is None:
        # Only a spool has something to send with no plane (main).
        say(f"{human(remaining)} of measurements in this node's spool have not reached the "
            "fleet store; leaving now would stop sending them (they stay in the spool, "
            "never deleted). Nothing was removed. With the agent running ('smoking-pi up'), "
            "'smoking-pi fleet leave' waits for the spool; 'smoking-pi fleet leave --force' "
            "leaves now.")
        return 1, {"left": False, "told_lead": False}
    if not drained and not force:
        say(f"{human(remaining)} of measurements are still queued for the fleet store, and "
            "removing the replication would drop them. Nothing was removed. With the agent "
            "running ('smoking-pi up'), 'smoking-pi fleet leave' waits for the queue; "
            "'smoking-pi fleet leave --force' leaves now (the lead can copy the gap again "
            "if this node re-joins).")
        return 1, {"left": False, "told_lead": False}

    agent = Agent(cfg, paths, transport)
    agent.local = local
    message = protocol.LeaveRequest(
        protocol=protocol.PROTOCOL_MAX, protocol_min=protocol.PROTOCOL_MIN,
        node_id=cfg.node_id, instance_id=agent.instance_id, drained=drained,
        remaining_bytes=0 if drained else min(remaining, 2**53))
    out = agent.exchange("/fleet/leave", message, protocol.LeaveResponse)
    told = out.kind in ("ok", "revoked")
    if not told and not force:
        what = (f"the lead answered '{out.code}'" if out.code else "no lead answered")
        say(f"The node could not tell the lead it leaves ({what}). Nothing was removed. "
            "Try again, or 'smoking-pi fleet leave --force' to leave anyway: the lead then "
            "keeps listing this node until its operator revokes it ('smoking-pi fleet "
            "revoke' on the lead).")
        return 1, {"left": False, "told_lead": False}
    if not _stop_replication(plane, force, say):
        if told:
            say("The lead already has this node as left and refuses its writes; here it "
                "is still enrolled, its replication waiting. Run 'smoking-pi fleet leave' "
                "again once this node's InfluxDB answers (or --force now: the replication "
                "then stays on InfluxDB until a later 'smoking-pi fleet leave --force').")
        return 1, {"left": False, "told_lead": told}
    nodestate.remove_all(paths)
    fleet = local.enrollment.get("fleet_id", "?")
    if plane is not None and not drained:
        say(f"The replication is removed; {human(remaining)} that had not reached the store "
            "were dropped from the queue (they stay in this node's own data).")
    elif plane is None and remaining:
        say(f"{human(remaining)} that had not reached the store stay in this node's spool; "
            "nothing sends them now, and the exporters keep adding to it until "
            "MEASUREMENT_SINK is unset or the node joins a fleet again.")
    if told:
        say(f"Left fleet {fleet}: the lead was told, and the key and certificate are removed.")
    else:
        say(f"Left fleet {fleet} without telling the lead (--force): the key and certificate "
            "are removed here; the lead keeps listing this node until its operator revokes "
            "it ('smoking-pi fleet revoke' on the lead).")
    return 0, {"left": True, "told_lead": told}


def main(argv: list[str] | None = None, *, stdout=None, stderr=None,
         transport: Transport | None = None, paths: NodePaths | None = None,
         influx_http=None) -> int:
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
    unknown = False
    if data.capable and data.spool:
        # A probe with no store: no replication to delete. What is still to
        # send is the spool's, which stays on this node whatever happens.
        if drained is None and remaining is None:
            from .drain import spool_pending
            try:
                remaining = spool_pending(str(data.spool_path))
            except Exception:  # noqa: BLE001 -- unreadable: as unknown, leave refuses
                if not force:
                    say("This node's spool cannot be read, so what is still to send is not "
                        "known. Nothing was removed: try again, or 'smoking-pi fleet leave "
                        "--force'.")
                    print(json.dumps({"left": False, "told_lead": False}), file=stdout)
                    return 1
                remaining, drained, unknown = 0, False, True
            else:
                drained = remaining == 0
    elif data.capable:
        influx = Influx(data.influx_url, data.token, data.org, data.bucket, influx_http)
        plane = dataplane.DataPlane(data, influx, time.time)
    try:
        code, result = leave(settings.load(), paths or node_paths(),
                             transport or HttpsTransport(), force, say, plane, drained,
                             remaining, unknown)
    except OSError as err:
        say(f"Leaving failed: the enrollment files could not be removed "
            f"({type(err).__name__}).")
        code, result = 1, {"left": False, "told_lead": False}
    print(json.dumps(result), file=stdout)
    return code


if __name__ == "__main__":
    sys.exit(main())
