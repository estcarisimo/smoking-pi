#!/usr/bin/env python3
"""What the Pi actually sends and receives on its uplink, every five minutes.

The measurement budget (config-manager/budget.py) is an *estimate*: the
configured probes times a per-sample cost measured once. This is the
meter beside it: the kernel's byte counters for the interface the default
route leaves through (wifi_link.uplink_interface), read from /proc/net/dev.
The smokeping container runs on the host network, so those are the Pi's
own counters. When a VPN owns the default route (a Tailscale exit node,
WireGuard), the interface is the tunnel and the figure is the traffic
inside it, not what leaves the radio.

It counts everything the Pi does on that interface, not only the
measurements: the DNS observer, the microcut detector's pings to the
router, apt, image pulls, an assistant on the same host, the tunnels. When
the meter reads far above the estimate, that is where the rest went.

Writes:

* ``uplink_traffic`` (tag ``interface``): ``rx_bytes``, ``tx_bytes`` and
  ``seconds`` for each interval, and ``mb_per_day``, the interval's rate
  as decimal megabytes a day. Only with TSDB_TYPE=influxdb.
* ``/config/uplink_traffic.json`` (UPLINK_TRAFFIC_STATE): the last 24 h of
  intervals and the last counter reading, which config-manager's /budget
  reads to report the measured figure beside the estimate, and ``days``,
  the traffic ledger (/traffic): bytes in and out per local date (TZ) for
  the last KEEP_DAYS days. Kept on the config volume, so a container
  restart picks the counters up where they were instead of losing an
  interval.

An interval is dropped, not guessed, when a counter went backwards (the
host rebooted, the driver reset) or the interface changed. Pro edition.

One backwards step is not a reset: a NIC driver that exposes 32-bit
counters wraps them at 2^32 bytes (4.29 GB), which a busy uplink passes in
minutes, while /proc/net/dev shows the same 64-bit field. A counter below
2^32 that went backwards with no link event between the readings
(``carrier_changes`` unchanged; without it, from the upper half of the
range), on the same boot (the kernel's ``boot_id``) and the same interface
(its ``ifindex``: a re-created one starts its counters again), has wrapped
once and gets 2^32 added, unless that makes more bytes than the link could
carry in the time elapsed (its ``speed``, else LINK_CAP_BPS): then it is a
reset after all, and the interval is dropped. A changed boot or interface
drops the interval in any case. More than one wrap in an
interval cannot be seen in the counter, so from the first wrap on, that
interface's figures are a lower bound: the state says so (``counters_32bit``),
each interval and ledger day carries ``lower_bound``, and `smoking-pi
traffic`, the Overview and the doctor (``uplink-counters``) say it. A
reading above 2^32 proves the counters 64-bit and clears it. The
netmeter's counters (nftables, 64-bit) are not affected.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path

import wifi_link

log = logging.getLogger("uplink_traffic")

INTERVAL = 300
KEEP_SECONDS = 86_400 + 2 * INTERVAL
# A reading older than this is not a baseline: the gap would average an
# outage of the exporter into one interval.
MAX_GAP = 3 * INTERVAL
PROC_NET_DEV = Path("/proc/net/dev")
SYS_NET = Path("/sys/class/net")
# The kernel's id of this boot. The smokeping container runs on the host
# network with the host's kernel: /proc/sys is the host's, so a reboot
# changes it even when the monotonic clock happens to read further on
# (a reboot within minutes of the last reading).
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
WRAP = 2 ** 32
# When the interface does not say its speed (Wi-Fi, a virtual one): more
# than any link a Pi or a small server has, so a real wrap is never
# refused, while a "wrap" that would mean more is.
LINK_CAP_BPS = 2_500_000_000
# Headroom over the nominal speed: framing counted in the bytes, a speed
# renegotiated between readings.
LINK_SLACK = 1.25
DEFAULT_STATE = "/config/uplink_traffic.json"
# The ledger: a year and a month, so this month can be set beside the same
# month a year ago. About 60 bytes a day.
KEEP_DAYS = 400
# A wall clock before this is a Pi without a real-time clock that has not
# synced yet: its intervals are real, their dates are not, so they stay
# out of the ledger (2020-01-01 UTC).
LEDGER_EPOCH = 1_577_836_800


def read_counters(name: str, path: Path = PROC_NET_DEV) -> tuple[int, int] | None:
    """(rx_bytes, tx_bytes) of one interface, from /proc/net/dev."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None
    for line in lines[2:]:
        iface, sep, rest = line.partition(":")
        if not sep or iface.strip() != name:
            continue
        fields = rest.split()
        if len(fields) < 9:
            return None
        try:
            return int(fields[0]), int(fields[8])
        except ValueError:
            return None
    return None


def read_link(name: str, sys_net: Path = SYS_NET, boot_id: Path = BOOT_ID) -> dict:
    """What tells a wrap from a reset: the link's event count, the
    interface's index, its speed (Mbit/s) and the boot. Missing: None."""
    def num(leaf):
        try:
            return int((sys_net / name / leaf).read_text().strip())
        except (OSError, ValueError):
            return None
    try:
        boot = boot_id.read_text().strip() or None
    except OSError:
        boot = None
    speed = num("speed")
    return {"carrier_changes": num("carrier_changes"), "ifindex": num("ifindex"),
            "speed": speed if speed and speed > 0 else None, "boot_id": boot}


def _plausible(delta: int, elapsed: float, speed_mbps: int | None) -> bool:
    """At most what the link could carry in ``elapsed`` seconds."""
    bps = speed_mbps * 1_000_000 if speed_mbps else LINK_CAP_BPS
    return delta <= bps / 8 * elapsed * LINK_SLACK


def _wrapped(old: int, new: int, same_link: bool | None) -> bool:
    """Whether a counter that went from ``old`` back to ``new`` wrapped at
    2^32 rather than reset. ``same_link``: no link event between the two
    readings (None: unknown)."""
    if not 0 <= new < old < WRAP:
        return False
    if same_link is None:
        # Without carrier_changes, only a step from the upper half: a
        # reset lands near zero from wherever it was, a wrap from near
        # the top is the likelier reading.
        return old >= WRAP // 2
    return same_link


def _read_state(path: str) -> tuple[dict | None, bool]:
    """(state, damaged): None and False when there is no file."""
    try:
        with open(path) as f:
            state = json.load(f)
    except FileNotFoundError:
        return None, False
    except (OSError, ValueError):
        return None, True
    if not isinstance(state, dict) or not isinstance(state.get("intervals"), list):
        return None, True
    return state, False


def load_state(path: str) -> dict:
    """The state file. A damaged one is set aside as ``.corrupt``, not
    overwritten, and the copy save_state kept of the one before (``.bak``)
    is used instead: the file holds the traffic ledger, up to 400 days
    that nothing else keeps."""
    state, damaged = _read_state(path)
    if damaged:
        log.warning("state file damaged, kept as %s.corrupt; using the previous copy", path)
        try:
            os.replace(path, f"{path}.corrupt")
        except OSError:
            pass
    if state is None:
        state, _ = _read_state(f"{path}.bak")
    return state if state is not None else {"intervals": []}


def save_state(path: str, state: dict) -> None:
    """Write, flush to the card, keep the previous file as ``.bak``, then
    put the new one in place. A crash between the two renames leaves only
    the ``.bak``, which load_state reads."""
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        os.replace(path, f"{path}.bak")
    os.replace(tmp, path)


def local_day(t: float) -> str:
    """The local date (the container's TZ) an interval ending at ``t``
    belongs to. An interval that straddles midnight counts for the day it
    ends in: at most five minutes on the wrong side."""
    return time.strftime("%Y-%m-%d", time.localtime(t))


def add_to_ledger(days: dict, interval: dict, keep: int = KEEP_DAYS) -> dict:
    """``days`` with one interval added to its local date, and only the
    newest ``keep`` dates kept."""
    out = {k: v for k, v in days.items() if isinstance(v, dict)}
    if interval["t"] < LEDGER_EPOCH:
        return out
    key = local_day(interval["t"])
    day = dict(out.get(key) or {})
    day["rx"] = int(day.get("rx") or 0) + int(interval["rx"])
    day["tx"] = int(day.get("tx") or 0) + int(interval["tx"])
    day["seconds"] = round(float(day.get("seconds") or 0) + float(interval["seconds"]), 1)
    if interval.get("lower_bound"):
        day["lower_bound"] = True
    if interval.get("interface") and interval["interface"] not in day.get("interfaces", []):
        day["interfaces"] = sorted([*day.get("interfaces", []), interval["interface"]])
    out[key] = day
    for old in sorted(out)[:-keep]:
        del out[old]
    return out


def step(state: dict, interface: str | None, counters: tuple[int, int] | None,
         now: float, mono: float | None = None, carrier: int | None = None,
         link: dict | None = None) -> tuple[dict, dict | None]:
    """Advance the state by one reading; return it and the new interval
    (``{"t", "interface", "rx", "tx", "seconds"}``) or None.

    ``mono`` is CLOCK_MONOTONIC, which is system-wide and survives a
    container restart (not a reboot, which resets the counters anyway).
    Elapsed time comes from it when both readings have it, so NTP stepping
    the clock of a Pi without an RTC does not stretch or shrink an
    interval; the wall clock only stamps it."""
    last = state.get("last")
    interval = None
    flag = state.get("counters_32bit") if isinstance(state.get("counters_32bit"), dict) else None
    link = dict(link or {})
    if carrier is not None:
        link["carrier_changes"] = carrier
    carrier = link.get("carrier_changes")
    if interface and counters:
        elapsed = None
        if last and last.get("interface") == interface:
            if mono is not None and last.get("mono") is not None:
                elapsed = mono - last["mono"]
            else:
                elapsed = now - last.get("t", 0)
        if max(counters) >= WRAP and flag and flag.get("interface") == interface:
            log.info("%s's counters passed 2^32: they are 64-bit, its figures are "
                     "whole again", interface)
            flag = None
        def changed(key):
            # Known on both readings and different.
            return (link.get(key) is not None and last.get(key) is not None
                    and link[key] != last[key])

        if elapsed is not None and 0 < elapsed <= MAX_GAP and not (
                changed("boot_id") or changed("ifindex")):
            same_link = (None if carrier is None or last.get("carrier_changes") is None
                         else carrier == last["carrier_changes"])
            deltas, wraps = [], 0
            for new, old in zip(counters, (last.get("rx", 0), last.get("tx", 0))):
                d = new - old
                if (d < 0 and _wrapped(old, new, same_link)
                        and _plausible(d + WRAP, elapsed, link.get("speed"))):
                    d, wraps = d + WRAP, wraps + 1
                deltas.append(d)
            if wraps and min(deltas) >= 0:
                # Only for an interval kept: a wrap on one counter beside a
                # reset on the other is a reset, and says nothing.
                if not flag or flag.get("interface") != interface:
                    log.warning("%s's byte counters wrapped at 2^32: its driver exposes "
                                "32-bit counters, and from now on its traffic figures are "
                                "a lower bound", interface)
                    flag = {"interface": interface, "first": int(now), "wraps": 0}
                flag = dict(flag, last=int(now), wraps=int(flag.get("wraps") or 0) + wraps)
            if min(deltas) >= 0:
                interval = {"t": int(now), "interface": interface, "rx": deltas[0],
                            "tx": deltas[1], "seconds": round(elapsed, 1)}
                if wraps:
                    interval["wraps"] = wraps
                if flag and flag.get("interface") == interface:
                    interval["lower_bound"] = True
        new_last = {"t": now, "mono": mono, "interface": interface,
                    "rx": counters[0], "tx": counters[1], "carrier_changes": carrier,
                    "ifindex": link.get("ifindex"), "boot_id": link.get("boot_id")}
    else:
        new_last = None
    # The last day, and nothing stamped in the future: a clock stepped
    # back would otherwise keep those rows until it caught up.
    kept = [i for i in state.get("intervals", [])
            if -INTERVAL <= now - i.get("t", 0) <= KEEP_SECONDS]
    days = state.get("days") if isinstance(state.get("days"), dict) else {}
    if interval:
        kept.append(interval)
        days = add_to_ledger(days, interval)
    out = {"last": new_last, "intervals": kept, "days": days, "updated": int(now)}
    if flag:
        out["counters_32bit"] = flag
    return out, interval


def mb_per_day(interval: dict) -> float:
    seconds = interval["seconds"] or 1
    return round((interval["rx"] + interval["tx"]) / seconds * 86_400 / 1e6, 3)


def point_for(interval: dict):
    from influxdb_client import Point, WritePrecision
    return (Point("uplink_traffic")
            .tag("interface", interval["interface"])
            .field("rx_bytes", int(interval["rx"]))
            .field("tx_bytes", int(interval["tx"]))
            .field("seconds", float(interval["seconds"]))
            .field("mb_per_day", mb_per_day(interval))
            # True when the interface's counters are 32-bit: more than one
            # wrap in the interval is not seen, so the bytes are a minimum.
            .field("lower_bound", bool(interval.get("lower_bound")))
            # Its own end, not the five-minute slot: after a restart mid-slot
            # a short interval would otherwise overwrite the previous one.
            .time(interval["t"], WritePrecision.S))


def influx_writer():
    """A write function, or None when this stack does not write InfluxDB."""
    if os.environ.get("TSDB_TYPE", "influxdb") != "influxdb":
        return None
    needed = ("INFLUX_URL", "INFLUX_TOKEN", "INFLUX_ORG", "INFLUX_BUCKET")
    if not all(os.getenv(n) for n in needed):
        log.warning("InfluxDB settings missing: the state file only")
        return None
    from influxdb_client import InfluxDBClient
    from influxdb_client.client.write_api import SYNCHRONOUS
    client = InfluxDBClient(url=os.environ["INFLUX_URL"], token=os.environ["INFLUX_TOKEN"],
                            org=os.environ["INFLUX_ORG"], timeout=10_000)
    api = client.write_api(write_options=SYNCHRONOUS)
    bucket = os.environ["INFLUX_BUCKET"]
    return lambda points: api.write(bucket=bucket, record=points)


class HeldWriter:
    """Writes each interval's point. A point whose write fails is kept and
    sent again with the next interval's, once: at most one waits, so an
    InfluxDB that stays down costs one point of memory, not a backlog. The
    netmeter's TrafficWriter does the same; before, a failed write here was
    lost from the series while the ledger kept it, so in InfluxDB the total
    could read below the netmeter's Internet part over the same months."""

    def __init__(self, write):
        self.write = write
        self.held: list = []

    def __call__(self, points: list) -> bool:
        retried = self.held
        try:
            self.write(retried + points)
        except Exception as exc:
            # The type only: an InfluxDB error's message can carry the token.
            log.error("traffic not written this cycle: %s; kept for the next one",
                      type(exc).__name__)
            if retried:
                log.warning("the interval held from the last attempt is dropped from "
                            "InfluxDB (the state file has it)")
            self.held = list(points)
            return False
        if retried:
            log.info("traffic written, with the interval held from the last attempt")
        self.held = []
        return True


def main() -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    path = os.environ.get("UPLINK_TRAFFIC_STATE") or DEFAULT_STATE
    influx = influx_writer()
    write = HeldWriter(influx) if influx else None
    state = load_state(path)
    log.info("uplink traffic meter started (every %ds, state %s)", INTERVAL, path)
    while True:
        started = time.time()
        interface = wifi_link.uplink_interface()
        counters = read_counters(interface) if interface else None
        link = read_link(interface) if interface else None
        state, interval = step(state, interface, counters, started, time.monotonic(),
                               link=link)
        try:
            save_state(path, state)
        except OSError as exc:
            log.warning("state not saved: %s", type(exc).__name__)
        if interval and write:
            write([point_for(interval)])
        # On the five-minute boundary, like SmokePing's step.
        time.sleep(max(1.0, INTERVAL - (time.time() % INTERVAL)))


if __name__ == "__main__":
    sys.exit(main())
