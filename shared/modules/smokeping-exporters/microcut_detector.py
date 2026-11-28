#!/usr/bin/env python3
"""
Microcut Detector — high-frequency (5 pps) prober for CPE targets.

Reads CPE IPs from /tmp/cpe_state.json (written by cpe_discovery.py),
probes them with fping in 10-second windows, and writes per-window
latency/loss data to InfluxDB as measurement "cpe_latency".

Pro edition only (requires InfluxDB).

WRITES (2026-11): a cycle's points (IPv4 and IPv6) go to InfluxDB in one
request at the end of the cycle. Before, the client's background batching
writer flushed every 5 s, and the two probes finish ~10 s apart, so every
cycle cost two requests -- each its own queued entry and POST to the lead
under replication (Fleet). The points are unchanged: same tags and fields,
timestamped when their probe finished, second precision. A failed write is
kept and sent again with the next cycle's points for HOLD_SECONDS, which is
what the batching writer retried for (its max_retry_time); a request
InfluxDB refuses as malformed (400/413/422) is dropped at once, since
sending it again cannot succeed. The write never retries inside a cycle,
but it is synchronous: an InfluxDB that does not answer costs up to the
client's 10 s timeout, which the 20 s idle absorbs at the default
CPE_PROBE_IDLE; with an idle under 10 s it stretches the cycle by the rest.
"""

import json
import logging
import os
import statistics
import subprocess
import sys
import time

from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)

# ── config ───────────────────────────────────────────────────────
INFLUX_URL = os.getenv("INFLUX_URL")
INFLUX_TOKEN = os.getenv("INFLUX_TOKEN")
INFLUX_ORG = os.getenv("INFLUX_ORG")
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET")
PROBE_RATE = int(os.getenv("CPE_PROBE_RATE", "5"))          # packets/sec
PROBE_WINDOW = int(os.getenv("CPE_PROBE_WINDOW", "10"))     # seconds
# Idle between windows. Previously there was none: the loop slept
# PROBE_WINDOW - elapsed, and elapsed is ~PROBE_WINDOW, so it probed
# back-to-back forever — 5 packets/sec, ~432k/day, on a Pi that was thermally
# throttling. It also pressured the gateway's ICMP rate limiter, so part of the
# constant single-digit "loss floor" was self-inflicted. 20 s idle keeps
# microcut detection (windows are still 10 s of 5 pps) at a third of the cost.
PROBE_IDLE = int(os.getenv("CPE_PROBE_IDLE", "20"))         # seconds
STATE_FILE = "/tmp/cpe_state.json"
# How long a point that could not be written is kept and sent again.
HOLD_SECONDS = 180
# Statuses that say InfluxDB refused the content itself: never held.
REJECTED_STATUSES = (400, 413, 422)

TOTAL_PINGS = PROBE_RATE * PROBE_WINDOW   # 50
INTERVAL_MS = 1000 // PROBE_RATE          # 200 ms


# ── helpers ──────────────────────────────────────────────────────
def load_cpe_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def probe(ip: str, ipv6: bool = False) -> dict | None:
    """
    Run fping at PROBE_RATE pps for PROBE_WINDOW seconds.
    Returns dict with median, loss, min, max, jitter, and individual pings.
    """
    cmd = ["/usr/sbin/fping"]
    if ipv6:
        cmd.append("-6")
    cmd += [
        f"-C{TOTAL_PINGS}",
        f"-p{INTERVAL_MS}",
        "-q",
        ip,
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_WINDOW + 10)
    except subprocess.TimeoutExpired:
        log.warning("fping timed out for %s", ip)
        return None

    # fping -C output goes to stderr:
    # 1.2.3.4 : 12.5 14.2 - 13.1 ...   (- means lost)
    # 2001:558:100e:9e::2 : 12.5 14.2 - 13.1 ...
    output = result.stderr.strip()
    if not output:
        return None

    # Split on " : " to handle IPv6 addresses that contain colons
    parts = output.split(" : ", 1)
    if len(parts) < 2:
        return None

    tokens = parts[1].split()
    rtts = []
    lost = 0
    for t in tokens:
        if t == "-":
            lost += 1
        else:
            try:
                rtts.append(float(t))
            except ValueError:
                lost += 1

    total = len(tokens)
    loss_pct = (lost / total * 100.0) if total > 0 else 100.0

    if not rtts:
        return {
            "median": 0.0, "loss": 100.0, "min": 0.0, "max": 0.0,
            "jitter": 0.0, "pings": [], "total": total, "lost": lost,
        }

    rtts_sorted = sorted(rtts)
    median = statistics.median(rtts)
    jitter = statistics.stdev(rtts) if len(rtts) > 1 else 0.0

    return {
        "median": median,
        "loss": loss_pct,
        "min": rtts_sorted[0],
        "max": rtts_sorted[-1],
        "jitter": round(jitter, 3),
        "pings": rtts,
        "total": total,
        "lost": lost,
    }


def build_point(ip: str, protocol: str, data: dict, ts: int) -> Point:
    """The cpe_latency point for one probe, timestamped ``ts`` (seconds)."""
    pt = (
        Point("cpe_latency")
        .tag("target", ip)
        .tag("protocol", protocol)
        .tag("category", "cpe")
        .field("median", data["median"])
        .field("loss", data["loss"])
        .field("min", data["min"])
        .field("max", data["max"])
        .field("jitter", data["jitter"])
        .time(ts, WritePrecision.S)
    )

    # Add individual pings (up to 50)
    for i, rtt in enumerate(data["pings"], 1):
        pt.field(f"ping{i}", rtt)
    return pt


class CycleWriter:
    """Writes each cycle's points in one request. Points a failed request
    carried are kept and sent with the next cycle's while they are younger
    than ``hold`` seconds, then dropped with an error; at most a few
    cycles' points are ever held, so an InfluxDB that stays down costs no
    growing backlog. A request InfluxDB refuses (REJECTED_STATUSES) is
    dropped, not held: held, it would take every later good point down
    with it until it aged out."""

    def __init__(self, write, hold: int = HOLD_SECONDS):
        self.write = write
        self.hold = hold
        self.held: list[tuple[int, Point]] = []

    def __call__(self, points: list[tuple[int, Point]], now: float) -> bool:
        kept = [(ts, pt) for ts, pt in self.held if ts >= now - self.hold]
        if len(kept) < len(self.held):
            log.error("InfluxDB write failed for %ds: %d CPE point(s) dropped",
                      self.hold, len(self.held) - len(kept))
        batch = kept + list(points)
        if not batch:
            self.held = []
            return True
        try:
            self.write([pt for _, pt in batch])
        except Exception as e:
            if getattr(e, "status", None) in REJECTED_STATUSES:
                log.error("InfluxDB refused %d CPE point(s), dropped: %s", len(batch), e)
                self.held = []
                return False
            log.error("InfluxDB write failed for %d CPE point(s), kept for the next "
                      "cycle: %s", len(batch), e)
            self.held = batch
            return False
        self.held = []
        return True


def run_cycle(state: dict, writer: CycleWriter, probe_fn=None, clock=time.time) -> int:
    """Probe the CPE addresses in ``state`` and write their points in one
    request; returns how many probes produced a point."""
    probe_fn = probe_fn or probe
    points = []
    for key, protocol, ipv6 in (("ipv4", "ipv4", False), ("ipv6", "ipv6", True)):
        ip = state.get(key)
        if not ip:
            continue
        data = probe_fn(ip, ipv6=ipv6)
        if not data:
            continue
        # Stamped when its probe finished, as when each point was written
        # on its own.
        ts = int(clock())
        points.append((ts, build_point(ip, protocol, data, ts)))
        log.info(
            "CPE %s (%s): median=%.1fms loss=%.1f%% jitter=%.1fms [%d/%d]",
            ip, protocol, data["median"], data["loss"], data["jitter"],
            data["total"] - data["lost"], data["total"],
        )
    writer(points, clock())
    return len(points)


# ── main loop ────────────────────────────────────────────────────
def main() -> int:
    missing = [
        name
        for name, value in (
            ("INFLUX_URL", INFLUX_URL),
            ("INFLUX_TOKEN", INFLUX_TOKEN),
            ("INFLUX_ORG", INFLUX_ORG),
            ("INFLUX_BUCKET", INFLUX_BUCKET),
        )
        if not value
    ]
    if missing:
        log.error("Missing required environment variables: %s", ", ".join(missing))
        return 1

    client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG,
                            timeout=10_000)
    write_api = client.write_api(write_options=SYNCHRONOUS)
    writer = CycleWriter(lambda points: write_api.write(bucket=INFLUX_BUCKET, record=points))

    log.info(
        "Microcut detector started (rate=%d pps, window=%ds, total=%d pings/cycle)",
        PROBE_RATE, PROBE_WINDOW, TOTAL_PINGS,
    )

    # Wait for CPE discovery to populate state
    for _ in range(30):
        state = load_cpe_state()
        if state.get("ipv4") or state.get("ipv6"):
            break
        log.info("Waiting for CPE discovery...")
        time.sleep(10)

    while True:
        cycle_start = time.time()
        state = load_cpe_state()

        ipv4 = state.get("ipv4")
        ipv6 = state.get("ipv6")

        if not ipv4 and not ipv6:
            log.warning("No CPE targets available, sleeping %ds", PROBE_WINDOW)
            time.sleep(PROBE_WINDOW)
            continue

        run_cycle(state, writer)

        # Idle until the next window. The cycle is PROBE_WINDOW of probing plus
        # PROBE_IDLE of quiet, so set CPE_PROBE_IDLE=0 to restore the old
        # continuous behavior.
        elapsed = time.time() - cycle_start
        remaining = max(0, (PROBE_WINDOW + PROBE_IDLE) - elapsed)
        if remaining > 0:
            time.sleep(remaining)


if __name__ == "__main__":
    sys.exit(main())
