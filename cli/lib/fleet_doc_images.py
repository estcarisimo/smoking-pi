"""Regenerate the Fleet docs' dashboard images from invented data.

The internals of ``smoking-pi fleet doc-images`` (cli/lib/fleet.sh), which
checks that it runs in a repository clone and calls this with ``--root``;
never run on its own. The real fleet's dashboards show private host names,
sites, addresses and networks, so the docs' pictures are never captures of
it. This brings up a THROWAWAY InfluxDB and Grafana on loopback (compose
project ``fleet-doc-images``, nothing shared with an installed stack),
provisions the repository's Fleet dashboards, writes a week of synthetic
measurements for three invented nodes at two invented sites, captures each
view with headless Chromium at a fixed window size, and tears everything
down (containers, volumes, network).

Needs Docker with Compose, Chromium (``--chromium`` or $CHROMIUM) and
ImageMagick (``magick``) to quantize the PNGs. Writes docs/img/fleet-*.png.

Every value is invented: the nodes (Lead Pi and Office at "Home", Cabin at
"Lake"), documentation addresses (RFC 5737) and documentation AS numbers
(RFC 5398), and the shapes: an evening loss episode at Home seen by both of
its nodes, a latency step on Cabin, Cabin powered off for a few hours, and
a backlog that Cabin queued while it could not reach the lead. The fleet
rows (``fleet_node``, ``fleet_quality``, ``fleet_category``,
``fleet_target``) are made by the lead's own code (fleet/directory.py), so
they have the schema a lead writes.

The data is seeded (random.Random), so a rerun draws the same shapes; the
time axis is the week before the run, so the PNGs are never byte-identical.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _root(argv: list[str]) -> Path:
    """The clone the command runs in (``--root``): its Fleet dashboards, its
    Dockerfiles' images, its docs/img, its fleet/directory.py."""
    for i, arg in enumerate(argv):
        if arg == "--root" and i + 1 < len(argv):
            return Path(argv[i + 1]).resolve()
        if arg.startswith("--root="):
            return Path(arg.split("=", 1)[1]).resolve()
    raise SystemExit("run by `smoking-pi fleet doc-images`, which passes --root")


ROOT = _root(sys.argv[1:])
sys.path.insert(0, str(ROOT / "shared/modules/fleet"))

from fleet import directory  # noqa: E402  (standard library only)

PROJECT = "fleet-doc-images"
INFLUX_PORT = 18086
GRAFANA_PORT = 13000
ORG = "smokeping"
LOCAL = "smokeping"
IMG = ROOT / "docs/img"
FLEET_DASHBOARDS = ROOT / "shared/modules/grafana/provisioning/dashboards-fleet"

#: The window every capture is taken at, and the range the views show.
WINDOW = (1600, 1200)
DAYS = 7

P = directory.Point

# ---------------------------------------------------------------------------
# The invented fleet
# ---------------------------------------------------------------------------

LEAD = "0b1e2f3a-5c6d-4e7f-8a9b-0c1d2e3f4a5b"
CABIN = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
OFFICE = "7a2b3c4d-5e6f-4a70-8b1c-2d3e4f5a6b7c"

#: ICMP targets: (name, category, base latency in ms at Home).
TARGETS = (("Google", "topsites", 9.0), ("Cloudflare", "topsites", 7.5),
           ("Wikipedia", "topsites", 24.0), ("Amazon", "topsites", 15.0),
           ("Netflix_OCA_1", "netflix", 6.0), ("Netflix_OCA_2", "netflix", 11.0),
           ("Quad9", "dns", 12.0), ("Cloudflare_DNS", "dns", 7.0),
           ("ISP_gateway", "cpe", 2.0))
#: The other layers, fewer targets: (measurement, name, category, base ms).
OTHER = (("tcp_latency", "Google_tcp443", "topsites", 10.0),
         ("tcp_latency", "Cloudflare_tcp443", "topsites", 8.0),
         ("http_latency", "Google_h2", "topsites", 48.0),
         ("http_latency", "Wikipedia_h2", "topsites", 95.0),
         ("dns_latency", "Quad9_dns", "dns", 14.0),
         ("dns_latency", "Cloudflare_dns", "dns", 9.0))
SERVICE = {"Google": "web_search", "Cloudflare": "cdn", "Wikipedia": "reference",
           "Amazon": "shopping", "Netflix_OCA_1": "video_streaming",
           "Netflix_OCA_2": "video_streaming", "Quad9": "dns_resolvers",
           "Cloudflare_DNS": "dns_resolvers", "ISP_gateway": "isp"}

HOME_ISP = {"ip": "203.0.113.10", "asn": 64500, "owner": "EXAMPLE-NET - Example Networks, US",
            "city": "Springfield", "region": "Example State", "country": "US"}
LAKE_ISP = {"ip": "198.51.100.24", "asn": 64501,
            "owner": "LAKENET - Lake Example Broadband, US",
            "city": "Lakeside", "region": "Example State", "country": "US"}

NODES = {
    LEAD: {"name": "Lead Pi", "site": "Home", "is_lead": True, "bucket": LOCAL,
           "iface": "wlan0", "kind": "wireless", "ssid": "HomeNet", "signal": -54.0,
           "offset": 0.0, "isp": HOME_ISP, "cpe": 3.1},
    OFFICE: {"name": "Office", "site": "Home", "is_lead": False, "bucket": f"node-{OFFICE}",
             "iface": "eno1", "kind": "wired", "ssid": None, "signal": None,
             "offset": 0.8, "isp": HOME_ISP, "cpe": 0.9},
    CABIN: {"name": "Cabin", "site": "Lake", "is_lead": False, "bucket": f"node-{CABIN}",
            "iface": "wlan0", "kind": "wireless", "ssid": "CabinNet", "signal": -66.0,
            "offset": 17.0, "isp": LAKE_ISP, "cpe": 4.2},
}


def episodes(start: int):
    """The week's events, as offsets from its start (seconds)."""
    day = 86400
    return {
        # An evening of loss at Home: the ISP's, so both Home nodes see it.
        "home_loss": (start + 2 * day + 19 * 3600, start + 2 * day + 21 * 3600 + 1800),
        # A shorter one on the last evening.
        "home_loss2": (start + 5 * day + 20 * 3600, start + 5 * day + 20 * 3600 + 2700),
        # Cabin's route to everything moves: +8 ms from here on.
        "cabin_step": start + 3 * day + 10 * 3600,
        # Cabin powered off (no measurement at all).
        "cabin_gap": (start + 4 * day + 1 * 3600, start + 4 * day + 9 * 3600 + 1800),
        # Cabin measures but cannot reach the lead: its queue grows, then drains.
        "cabin_queue": (start + 5 * day + 13 * 3600, start + 5 * day + 16 * 3600),
    }


def in_window(at: int, window: tuple[int, int]) -> bool:
    return window[0] <= at < window[1]


def evening(at: int) -> float:
    """0..1, peaking at 21:00 UTC: the busy hours' small latency hump."""
    hour = (at % 86400) / 3600
    return max(0.0, math.cos((hour - 21) / 24 * 2 * math.pi)) ** 3


def node_lines(node_id: str, start: int, now: int, rng: random.Random) -> list[str]:
    """A week of one node's measurements, as its exporters write them."""
    node = NODES[node_id]
    ev = episodes(start)
    out: list[str] = []
    seen_rows: list[tuple[int, list[dict]]] = []
    step = 300
    for at in range(start, now + 1, step):
        if node_id == CABIN and in_window(at, ev["cabin_gap"]):
            seen_rows.append((at, []))
            continue
        rows = []
        lossy = node["site"] == "Home" and (in_window(at, ev["home_loss"])
                                             or in_window(at, ev["home_loss2"]))
        shift = node["offset"] + (8.0 if node_id == CABIN and at >= ev["cabin_step"] else 0.0)
        for name, category, base in TARGETS:
            if category == "cpe":
                ms = node["cpe"] * (1 + 0.15 * rng.random())
            else:
                ms = (base + shift) * (1 + 0.04 * rng.gauss(0, 1) + 0.12 * evening(at))
                if rng.random() < 0.02:
                    ms *= 1.6
            p_loss = 0.0002
            if lossy and category != "cpe":
                p_loss = 0.12 + 0.18 * rng.random()
            lost = sum(rng.random() < p_loss for _ in range(10))
            loss = lost / 10
            out.append(P("latency").tag("target", name).tag("category", category)
                       .tag("probe_type", "fping").field("median", round(ms / 1000, 6))
                       .field("loss", float(loss)).field("pings", 10).field("step", step)
                       .line(at))
            rows.append({"_field": "median", "_value": str(ms / 1000), "target": name,
                         "category": category})
            rows.append({"_field": "loss", "_value": str(loss), "target": name,
                         "category": category})
        for measurement, name, category, base in OTHER:
            ms = (base + shift) * (1 + 0.05 * rng.gauss(0, 1) + 0.1 * evening(at))
            loss = 0.0 if not lossy else float(rng.random() < 0.3) * 0.2
            out.append(P(measurement).tag("target", name).tag("category", category)
                       .field("median", round(ms / 1000, 6)).field("loss", loss)
                       .field("step", step).line(at))
        seen_rows.append((at, rows))
        out.append(P("host_uplink").field("interface", node["iface"]).field("kind", node["kind"])
                   .field("family", 4).line(at))
    # The gateway every minute (ms, loss in percent), the radio every minute.
    rx = 1_000_000
    for at in range(start, now + 1, 60):
        if node_id == CABIN and in_window(at, ev["cabin_gap"]):
            continue
        out.append(P("cpe_latency").tag("protocol", "ipv4")
                   .field("median", round(node["cpe"] * (1 + 0.2 * rng.random()), 3))
                   .field("loss", 0.0).line(at))
        if node["ssid"]:
            rx += 900 + rng.randrange(300)
            out.append(P("wifi_link").tag("interface", node["iface"]).tag("ssid", node["ssid"])
                       .field("associated", 1).field("uplink", 1)
                       .field("signal_dbm", round(node["signal"] + rng.gauss(0, 1.5)))
                       .field("rx_packets", rx).field("carrier_down_count", 0).line(at))
    # Where it is connected, the last few hours.
    isp = node["isp"]
    for at in range(now - 3 * 3600, now + 1, 600):
        pt = P("public_ip").tag("family", "ipv4")
        for key, value in isp.items():
            pt.field(key, value)
        out.append(pt.line(at))
        out.append(P("dns_resolver").tag("path", "router")
                   .field("owner", f"AS{isp['asn']} {isp['owner']}").line(at))
    for name, category, _base in TARGETS:
        out.append(P("target_labels").tag("target", name)
                   .field("categories", SERVICE[name]).field("service", SERVICE[name])
                   .field("kind", "content_network").field("label_source", "taxonomy")
                   .line(start))
    node["_rows"] = seen_rows
    return [line for line in out if line]


def fleet_lines(start: int, now: int) -> list[str]:
    """The lead's directory, with the lead's own code: who is in the fleet,
    each node's headline every 5 minutes, its targets, its queue."""
    ev = episodes(start)
    out: list[str] = []
    for node_id, node in NODES.items():
        for at, rows in node["_rows"]:
            fields, _newest = directory.quality(rows)
            pt = P("fleet_quality").tag("node_id", node_id)
            for key, value in fields.items():
                pt.field(key, value)
            out.append(pt.line(at))
            for category, summary in directory.by_category(rows).items():
                cpt = P("fleet_category").tag("node_id", node_id).tag("category", category)
                for key, value in summary.items():
                    cpt.field(key, value)
                out.append(cpt.line(at))
        last_rows = node["_rows"][-1][1]
        target_rows = [dict(r, _measurement="latency") for r in last_rows
                       if r["_field"] == "median"]
        target_rows += [{"_measurement": "latency", "_field": "step", "_value": "300",
                         "target": r["target"], "category": r["category"]}
                        for r in target_rows]
        target_rows += [{"_measurement": m, "_field": f, "_value": "300" if f == "step" else "0.01",
                         "target": name, "category": category}
                        for m, name, category, _b in OTHER for f in ("median", "step")]
        for at in (now - 3000, now - 600):
            out += [p.line(at) for p in directory.target_points(node_id, target_rows)]
        # The queue: zero, except Cabin's backlog while it could not reach the lead.
        if not node["is_lead"]:
            for at in range(start, now + 1, 300):
                if node_id == CABIN and in_window(at, ev["cabin_gap"]):
                    continue
                queued = 0
                if node_id == CABIN and in_window(at, ev["cabin_queue"]):
                    queued = int((at - ev["cabin_queue"][0]) / 300 * 96 * 1024)
                elif node_id == CABIN and in_window(at, (ev["cabin_queue"][1],
                                                         ev["cabin_queue"][1] + 900)):
                    queued = int(3.3 * 1024 * 1024 * (1 - (at - ev["cabin_queue"][1]) / 900))
                out.append(P("fleet_node").tag("node_id", node_id)
                           .field("queue_bytes", max(0, queued)).line(at))
    return [line for line in out if line]


def directory_lines(now: int) -> list[str]:
    """Each node's row as the lead writes it, every minute of the last ten:
    written right before the captures, so heartbeats read seconds old."""
    out: list[str] = []
    stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
    for node_id, node in NODES.items():
        for k in range(10):
            at = now - 20 - k * 60
            view = {"node_id": node_id, "node_name": node["name"], "site_name": node["site"],
                    "is_lead": node["is_lead"], "version": "2.65.0"}
            if node["is_lead"]:
                view["data"] = {"state": "local", "bucket_name": LOCAL}
            else:
                view.update({"state": "active", "stale": False,
                             "last_seen": stamp(at - (14 if node_id == OFFICE else 38)),
                             "data": {"state": "replicating", "bucket_name": node["bucket"]},
                             "replication": {"remaining_bytes": 0 if node_id == OFFICE
                                             else 2048,
                                             "max_queue_bytes": 256 << 20,
                                             "queue_full_seen": False,
                                             "latest_response_code": 204},
                             "seed": {"state": "done"}})
            newest = now - (70 if node_id == LEAD else 160 if node_id == OFFICE else 230)
            out.append(directory.node_point(view, newest).line(at))
    return [line for line in out if line]


# ---------------------------------------------------------------------------
# The throwaway stack
# ---------------------------------------------------------------------------


def _pin(dockerfile: Path) -> str:
    """The image the repository's own Dockerfile builds FROM: the scratch
    stack runs what an installed stack runs, and cannot drift from it."""
    for line in dockerfile.read_text().splitlines():
        if line.startswith("FROM "):
            return line.split()[1]
    raise SystemExit(f"no FROM in {dockerfile}")


def compose_files(work: Path, token: str) -> Path:
    """The compose file and Grafana's provisioning, in ``work``."""
    influx_image = _pin(ROOT / "shared/modules/influxdb/Dockerfile")
    grafana_image = _pin(ROOT / "shared/modules/grafana/Dockerfile")
    (work / "datasources").mkdir()
    (work / "datasources/influxdb.yaml").write_text(f"""apiVersion: 1
datasources:
  - name: InfluxDB
    uid: influxdb
    type: influxdb
    access: proxy
    url: http://influxdb:8086
    isDefault: true
    jsonData: {{version: Flux, organization: {ORG}, defaultBucket: {LOCAL}, httpMode: POST}}
    secureJsonData: {{token: {token}}}
""")
    (work / "dashboards").mkdir()
    shutil.copy(FLEET_DASHBOARDS / "dashboard.yaml", work / "dashboards/fleet.yaml")
    compose = work / "compose.yml"
    compose.write_text(f"""name: {PROJECT}
services:
  influxdb:
    image: {influx_image}
    ports: ["127.0.0.1:{INFLUX_PORT}:8086"]
    environment:
      DOCKER_INFLUXDB_INIT_MODE: setup
      DOCKER_INFLUXDB_INIT_USERNAME: docs
      DOCKER_INFLUXDB_INIT_PASSWORD: {secrets.token_hex(12)}
      DOCKER_INFLUXDB_INIT_ORG: {ORG}
      DOCKER_INFLUXDB_INIT_BUCKET: {LOCAL}
      DOCKER_INFLUXDB_INIT_ADMIN_TOKEN: {token}
  grafana:
    image: {grafana_image}
    ports: ["127.0.0.1:{GRAFANA_PORT}:3000"]
    depends_on: [influxdb]
    environment:
      GF_AUTH_ANONYMOUS_ENABLED: "true"
      GF_AUTH_ANONYMOUS_ORG_ROLE: Viewer
      GF_AUTH_DISABLE_LOGIN_FORM: "true"
      GF_USERS_DEFAULT_THEME: dark
      GF_PLUGINS_PREINSTALL_DISABLED: "true"
      GF_ANALYTICS_REPORTING_ENABLED: "false"
      GF_ANALYTICS_CHECK_FOR_UPDATES: "false"
      GF_NEWS_NEWS_FEED_ENABLED: "false"
    volumes:
      - ./datasources:/etc/grafana/provisioning/datasources:ro
      - ./dashboards:/etc/grafana/provisioning/dashboards:ro
      - {json.dumps(f"{FLEET_DASHBOARDS}:/etc/grafana/provisioning/dashboards-fleet:ro")}
""")
    return compose


def compose(work: Path, *args: str) -> None:
    subprocess.run(["docker", "compose", "-p", PROJECT, "-f", str(work / "compose.yml"), *args],
                   check=True)


#: The compose file and provisioning (it holds the scratch token): kept with
#: the stack by --keep, removed with it.
WORK = Path(tempfile.gettempdir()) / PROJECT


def down() -> bool:
    """Tear the project down (containers, its volumes, its network). Run
    from a neutral directory, with this tool's compose file when it is
    there: never a compose file of the directory it was started from.
    False (and said) when anything of the project is left."""
    compose_file = WORK / "compose.yml"
    cmd = ["docker", "compose", "-p", PROJECT]
    if compose_file.exists():
        cmd += ["-f", str(compose_file)]
    neutral = WORK if WORK.is_dir() else Path(tempfile.gettempdir())
    result = subprocess.run(cmd + ["down", "-v", "--remove-orphans"], cwd=neutral, check=False)
    left = subprocess.run(["docker", "ps", "-aq", "--filter",
                           f"label=com.docker.compose.project={PROJECT}"],
                          capture_output=True, text=True, check=False).stdout.split()
    if result.returncode != 0 or left:
        print(f"teardown of the compose project {PROJECT!r} failed: {len(left)} container(s) "
              f"left; see `docker ps -a --filter label=com.docker.compose.project={PROJECT}`",
              file=sys.stderr)
        return False
    shutil.rmtree(WORK, ignore_errors=True)
    return True


def wait_for(url: str, seconds: int = 120) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(2)
    raise SystemExit(f"{url} did not answer in {seconds} s")


def influx(token: str, method: str, path: str, body: bytes | None = None,
           ctype: str = "application/json") -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{INFLUX_PORT}{path}", data=body,
                                 method=method, headers={"Authorization": "Token " + token,
                                                         "Content-Type": ctype})
    with urllib.request.urlopen(req, timeout=120) as resp:
        text = resp.read().decode()
        return json.loads(text) if text else {}


def _org_id(token: str) -> str:
    return influx(token, "GET", "/api/v2/orgs?org=" + ORG)["orgs"][0]["id"]


def write(token: str, org_id: str, bucket: str, lines: list[str]) -> None:
    for i in range(0, len(lines), 20000):
        influx(token, "POST", f"/api/v2/write?orgID={org_id}&bucket="
               + urllib.parse.quote(bucket) + "&precision=s",
               ("\n".join(lines[i:i + 20000]) + "\n").encode(), "text/plain; charset=utf-8")


def seed(token: str) -> None:
    rng = random.Random(20261201)
    now = int(time.time()) // 60 * 60
    start = now - DAYS * 86400 - 3600
    org_id = _org_id(token)
    buckets: dict[str, list[str]] = {}
    for node_id, node in NODES.items():
        buckets[node["bucket"]] = node_lines(node_id, start, now, rng)
    buckets["fleet"] = fleet_lines(start, now)
    for bucket, lines in buckets.items():
        if bucket != LOCAL:
            influx(token, "POST", "/api/v2/buckets", json.dumps(
                {"orgID": org_id, "name": bucket, "retentionRules": []}).encode())
        write(token, org_id, bucket, lines)
        print(f"  {bucket}: {len(lines)} points")


def seed_directory(token: str) -> None:
    write(token, _org_id(token), "fleet", directory_lines(int(time.time())))


# ---------------------------------------------------------------------------
# The captures
# ---------------------------------------------------------------------------

#: (file, dashboard uid, extra query, height): each view as the docs show it, cut
#: at the bottom edge of its last panel (pixels, at the fixed width).
CAPTURES = (
    ("fleet-nodes.png", "fleet-nodes-v1", "", 1158),
    ("fleet-compare.png", "fleet-compare-v1",
     "&var-layer=latency&var-target=Google&var-nodes=$__all&var-category=topsites", 1090),
    ("fleet-node-overview.png", "fleet-node-overview-v1", f"&var-node=node-{OFFICE}", 1282),
    ("fleet-node-connectivity-quality.png", "fleet-node-connectivity-quality-v1",
     f"&var-node=node-{OFFICE}", 1014),
)


def _give_back(path: Path) -> None:
    """Under sudo, the PNG belongs to whoever ran sudo, not root: they are
    files of that person's clone (the command needs no sudo, only Docker)."""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if os.geteuid() == 0 and uid and gid and uid.isdigit() and gid.isdigit():
        os.chown(path, int(uid), int(gid))


def capture(chromium: str, out_dir: Path) -> None:
    profile = Path(tempfile.mkdtemp(prefix="fleet-doc-images-chromium-"))
    try:
        for name, uid, extra, height in CAPTURES:
            url = (f"http://127.0.0.1:{GRAFANA_PORT}/d/{uid}?orgId=1&from=now-{DAYS}d&to=now"
                   f"&timezone=utc&theme=dark&kiosk{extra}")
            raw = profile / name
            subprocess.run([chromium, "--headless=new", "--no-sandbox", "--disable-gpu",
                            "--hide-scrollbars", f"--user-data-dir={profile / 'p'}",
                            f"--window-size={WINDOW[0]},{height + 200}",
                            "--virtual-time-budget=30000", f"--screenshot={raw}", url],
                           check=True, env=dict(os.environ, TZ="UTC"),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # Taller than kept, then cut at the panel edge (Grafana's footer floats
            # at the window's bottom); a 256-color palette: a fraction of the
            # size, no visible change on a dashboard.
            subprocess.run(["magick", str(raw), "-crop", f"{WINDOW[0]}x{height}+0+0", "+repage",
                            "-strip", "-dither", "None", "-colors", "256",
                            f"PNG8:{out_dir / name}"], check=True)
            _give_back(out_dir / name)
            print(f"  {out_dir / name}: {(out_dir / name).stat().st_size // 1024} KB")
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="smoking-pi fleet doc-images",
                                     description=__doc__.split("\n")[0])
    parser.add_argument("--root", type=Path, required=True, help="the repository clone")
    parser.add_argument("--keep", action="store_true",
                        help=f"leave the stack up (http://127.0.0.1:{GRAFANA_PORT}) after capturing")
    parser.add_argument("--down", action="store_true", help="only tear a kept stack down")
    parser.add_argument("--out", type=Path, default=IMG, help="where the PNGs go")
    parser.add_argument("--chromium", default=os.environ.get("CHROMIUM") or shutil.which(
        "chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome"))
    args = parser.parse_args(argv)
    # A kill (SIGTERM) unwinds like Ctrl-C does, through the teardown below.
    signal.signal(signal.SIGTERM, lambda _sig, _frame: sys.exit(143))
    if not shutil.which("docker"):
        print("needs Docker with Compose (no `docker` on the PATH)", file=sys.stderr)
        return 2
    if args.down:
        return 0 if down() else 1
    if not args.chromium or not shutil.which("magick"):
        print("needs Chromium (--chromium) and ImageMagick (magick)", file=sys.stderr)
        return 2
    token = secrets.token_hex(24)
    if not down():  # a kept stack from an earlier run
        return 1
    work = WORK
    work.mkdir(mode=0o700)
    try:
        compose_files(work, token)
        compose(work, "up", "-d", "--quiet-pull")
        wait_for(f"http://127.0.0.1:{INFLUX_PORT}/health")
        print("seeding a week of invented measurements")
        seed(token)
        wait_for(f"http://127.0.0.1:{GRAFANA_PORT}/api/health")
        for _name, uid, _extra, _height in CAPTURES:  # the provider's first scan
            wait_for(f"http://127.0.0.1:{GRAFANA_PORT}/api/dashboards/uid/{uid}")
        print("capturing")
        seed_directory(token)
        capture(args.chromium, args.out)
    finally:
        torn_down = args.keep or down()
    if args.keep:
        print(f"left up at http://127.0.0.1:{GRAFANA_PORT}; "
              "`smoking-pi fleet doc-images --down` removes it")
    return 0 if torn_down else 1


if __name__ == "__main__":
    sys.exit(main())
