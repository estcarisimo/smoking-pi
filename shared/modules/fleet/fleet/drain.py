"""``python -m fleet.drain [--timeout SECONDS]``: wait for the replication
queue to empty, before ``fleet leave`` deletes it. On a probe with no store
(``MEASUREMENT_SINK=spool``) the queue is the spool: drained is no row left
to send (:func:`drain_spool`; dead letters are not waited for, they are
never sent).

**On a host that keeps a store, this waits for the replication only.** Rows
a stint with no store left in the spool are not waited for here, and do not
hold up a ``smoking-pi role`` switch: the agent ships them beside the
replication whichever role the host takes next (fleet/shipper.py,
``leftover``), and nothing deletes the spool, so the wait would buy
nothing. What such a switch must not do is leave them unsendable, which is
why the agent mounts the spool volume in every role.

Deleting a replication discards its queue at once (spike 3k), and there is
no pause. So ``smoking-pi fleet leave`` first runs this inside the running
agent's container (``compose exec``: the forwarder there is what empties
the queue), then stops the agent and runs ``fleet.leave``.

Read-only: it only reads the replication's ``remainingBytesToBeSynced``
every POLL_SECONDS. Progress goes to stderr (the terminal), one line per
change; the result to stdout: ``{"drained": bool, "remaining_bytes": int,
"replication": bool}``. ``drained`` is true as soon as one look sees 0
(measurements keep arriving, so the queue only touches 0 between them).
Exit 0 when drained (or nothing to drain), 1 otherwise.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Callable

from . import settings
from .nodeinflux import Influx, InfluxError

POLL_SECONDS = 2.0
DEFAULT_TIMEOUT = 900


def human(n: int) -> str:
    for unit, size in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if n >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n} bytes"


def drain(influx: Influx, timeout: float, say: Callable[[str], None],
          clock: Callable[[], float] = time.monotonic,
          sleep: Callable[[float], None] = time.sleep) -> dict:
    deadline = clock() + timeout
    said = None
    first = None
    while True:
        rep = influx.find_replication()
        if rep is None:
            return {"drained": True, "remaining_bytes": 0, "replication": False}
        if not rep.remaining_known:
            line = "  the queue's size is not reported yet"
            if line != said:
                say(line)
                said = line
            if clock() >= deadline:
                return {"drained": False, "remaining_bytes": None, "replication": True}
            sleep(POLL_SECONDS)
            continue
        if rep.remaining_bytes == 0:
            if first is not None:
                say("The queue is empty: everything this node measured has reached the store.")
            return {"drained": True, "remaining_bytes": 0, "replication": True}
        if first is None:
            first = rep.remaining_bytes
        line = (f"  {human(rep.remaining_bytes)} still to send (of {human(first)}); "
                f"the store's last answer: "
                + (str(rep.latest_response_code) if rep.latest_response_code
                   else "none (it cannot be reached)" if rep.latest_error else "none yet"))
        if line != said:
            say(line)
            said = line
        if clock() >= deadline:
            return {"drained": False, "remaining_bytes": rep.remaining_bytes,
                    "replication": True}
        sleep(POLL_SECONDS)


def drain_spool(pending: Callable[[], int], timeout: float, say: Callable[[str], None],
                clock: Callable[[], float] = time.monotonic,
                sleep: Callable[[float], None] = time.sleep) -> dict:
    """Wait for the shipper (in the running agent) to send every row."""
    deadline = clock() + timeout
    said = None
    first = None
    while True:
        left = pending()
        if left == 0:
            if first is not None:
                say("The spool is empty: everything this node measured has reached the store.")
            return {"drained": True, "remaining_bytes": 0, "replication": False,
                    "spool": True}
        if first is None:
            first = left
        line = f"  {human(left)} of the spool still to send (of {human(first)})"
        if line != said:
            say(line)
            said = line
        if clock() >= deadline:
            return {"drained": False, "remaining_bytes": left, "replication": False,
                    "spool": True}
        sleep(POLL_SECONDS)


def spool_pending(path: str) -> int:
    from common.spool import Spool
    s = Spool(path)
    try:
        return s.stats().pending_bytes
    finally:
        s.close()


def main(argv: list[str] | None = None, *, stdout=None, stderr=None,
         influx: Influx | None = None, sleep=time.sleep, clock=time.monotonic) -> int:
    argv = sys.argv[1:] if argv is None else argv
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr
    timeout = float(DEFAULT_TIMEOUT)
    if "--timeout" in argv:
        i = argv.index("--timeout")
        value = argv[i + 1] if i + 1 < len(argv) else ""
        if not (value.isascii() and value.isdigit()):
            print("--timeout takes whole seconds", file=stderr)
            return 2
        timeout = float(value)

    def say(text: str) -> None:
        print(text, file=stderr, flush=True)

    if influx is None:
        data = settings.load_data()
        if data.capable and data.spool:
            path = data.spool_path
            try:
                result = drain_spool(lambda: spool_pending(path), timeout, say, clock, sleep)
            except Exception as err:  # noqa: BLE001 -- sqlite3 or OSError: say it, never hide it
                say(f"The spool could not be read ({type(err).__name__}).")
                result = {"drained": False, "remaining_bytes": None, "replication": False,
                          "spool": True}
            print(json.dumps(result), file=stdout)
            return 0 if result["drained"] else 1
        if not data.capable:
            print(json.dumps({"drained": True, "remaining_bytes": 0, "replication": False}),
                  file=stdout)
            return 0
        influx = Influx(data.influx_url, data.token, data.org, data.bucket)
    try:
        result = drain(influx, timeout, say, clock, sleep)
    except InfluxError as err:
        say(f"The queue could not be read: {err.reason}.")
        result = {"drained": False, "remaining_bytes": None, "replication": None}
    print(json.dumps(result), file=stdout)
    return 0 if result["drained"] else 1


if __name__ == "__main__":
    sys.exit(main())
