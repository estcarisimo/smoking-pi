"""``python -m fleet.deadletters list`` and ``... requeue``: the spool's
dead letters, and sending them again by hand.

A line the lead's InfluxDB refuses as content (400 or 422) can never be
stored by sending it again as it is, and holding it at the head of the
spool would stop every later measurement. The shipper keeps it apart
instead (``common/spool.py``, the ``dead`` table): out of the sending
order, still on the disk, counted in `fleet status` and in the doctor's
``fleet-probe-verified``, **never deleted**. Each one is an hour the lead's
copy lacks.

Sometimes the reason goes away. A field that arrived as a string where the
lead's bucket holds floats is refused until someone fixes the series, and
then the same lines would be taken. This module is how a person looks and
decides:

* ``list`` groups them by the hour their points start in and the status the
  lead gave, with how many lines and bytes, since when they have waited,
  and how many times the lead has refused them.
* ``requeue --all``, or ``requeue --hour <ISO>`` for one hour at a time,
  puts those rows back at the end of the sending order, bodies, precision
  and refusal count unchanged. The agent picks them up on its own: the
  shipper looks at the spool every few seconds while it has something to
  send (in store mode, the leftover shipper looks again within 5 minutes
  once it was empty), so nothing is restarted.

Refused again, a line comes back to the dead letters with one more try to
its name and the new status. **Nothing requeues anything by itself**: a
line the lead can never store would otherwise cost the same requests for
as long as the host runs.

Read for ``list``, one transaction for ``requeue``; nothing is ever
deleted, and no spool file is created (a host with no spool has no dead
letters). Output is one JSON object on stdout, sentences on stderr. Exit 0
when the spool was read, 1 when it cannot be (a missing or damaged file),
2 for arguments that do not make sense.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

from common.spool import Spool

from . import settings
from .protocol import parse_time

#: What a damaged file or a failing disk raises (as fleet/shipper.py reads it).
READ_ERRORS = (sqlite3.Error, OSError)
USAGE = ("usage: python -m fleet.deadletters list\n"
         "       python -m fleet.deadletters requeue --all\n"
         "       python -m fleet.deadletters requeue --hour <YYYY-MM-DDTHH:MM:SSZ> ...")


def iso(ts: float | None) -> str | None:
    return None if ts is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts)))


def parse_hour(value: str) -> int | None:
    """An hour named as a UTC timestamp, floored to its hour (so the hour
    ``list`` printed, or any second inside it, names the same rows). None
    when it is not a timestamp this accepts."""
    try:
        return int(parse_time(value).timestamp()) // 3600 * 3600
    except (ValueError, OverflowError, OSError):
        return None


def listing(spool: Spool) -> dict:
    groups = spool.dead_groups()
    return {"groups": [{"hour": iso(g.hour), "status": g.status, "lines": g.lines,
                        "bytes": g.bytes, "held_since": iso(g.held_since), "tries": g.tries}
                       for g in groups],
            "lines": sum(g.lines for g in groups),
            "bytes": sum(g.bytes for g in groups)}


def requeued(spool: Spool, hours: list[int] | None) -> dict:
    lines, size, moved = spool.requeue(hours)
    return {"requeued_lines": lines, "requeued_bytes": size,
            "hours": [iso(h) for h in moved]}


def _say_listing(result: dict, say) -> None:
    if not result["groups"]:
        say("This host's spool holds no dead letters: the lead has taken every line it "
            "was sent.")
        return
    say(f"{result['lines']} line(s) of measurements, {result['bytes']} bytes, that the "
        f"lead refused as content and this host keeps:")
    for g in result["groups"]:
        say(f"  {g['hour']}  status {g['status']}  {g['lines']} line(s), {g['bytes']} "
            f"bytes, refused {g['tries']} time(s), waiting since {g['held_since']}")
    say("They are never deleted. 'requeue' sends an hour again once the reason the lead "
        "refused it is gone (docs/fleet.md, \"A probe with no store\").")


def _say_requeued(result: dict, say) -> None:
    if not result["requeued_lines"]:
        say("There was nothing to requeue: no dead letter matched.")
        return
    say(f"{result['requeued_lines']} line(s), {result['requeued_bytes']} bytes, are back in "
        f"the sending order ({len(result['hours'])} hour(s), oldest {result['hours'][0]}). "
        "The agent sends them within 5 minutes; refused again, they return to the dead "
        "letters and are not sent again by themselves.")


def main(argv: list[str] | None = None, *, stdout=None, stderr=None,
         path: str | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr

    def say(text: str) -> None:
        print(text, file=stderr)

    def fail(message: str, code: int) -> int:
        """One reason, on stderr and as the JSON's ``error``; the usage with
        it when the arguments were the trouble."""
        say(f"{message}\n{USAGE}" if code == 2 else message)
        print(json.dumps({"error": message}), file=stdout)
        return code

    command = argv[0] if argv else ""
    rest = argv[1:]
    hours: list[int] | None = []
    if command not in ("list", "requeue"):
        return fail(f"not a command: {command or '(none)'}", 2)
    if command == "list":
        if rest:
            return fail("list takes no arguments", 2)
    else:
        i = 0
        while i < len(rest):
            if rest[i] == "--all":
                if hours:
                    return fail("--all and --hour cannot be given together", 2)
                hours = None
            elif rest[i] == "--hour":
                if hours is None:
                    return fail("--all and --hour cannot be given together", 2)
                value = rest[i + 1] if i + 1 < len(rest) else ""
                hour = parse_hour(value)
                if hour is None:
                    return fail("--hour takes a UTC time like 2026-12-10T14:00:00Z, "
                                f"not {value!r}", 2)
                hours.append(hour)
                i += 1
            else:
                return fail(f"not an option: {rest[i]}", 2)
            i += 1
        if hours == []:
            return fail("requeue needs --all or at least one --hour: it never guesses "
                        "which hours to send again", 2)

    if path is None:
        path = settings.load_data().spool_path
    if not Path(path).exists():
        # Not an empty spool: on a host that never kept its measurements in
        # one there is nothing to look at, and a path that is wrong (the
        # wrong container, SPOOL_PATH changed) must not read as "none".
        return fail(f"There is no spool at {path}: this host has no dead letters to show "
                    "(only a host that measured without a store of its own has a spool).", 1)
    spool = Spool(path)
    try:
        result = listing(spool) if command == "list" else requeued(spool, hours)
    except READ_ERRORS as err:
        return fail(f"The spool {path} cannot be read ({type(err).__name__}): see "
                    "smoking-pi logs fleet-agent.", 1)
    finally:
        spool.close()
    (_say_listing if command == "list" else _say_requeued)(result, say)
    print(json.dumps(result), file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
