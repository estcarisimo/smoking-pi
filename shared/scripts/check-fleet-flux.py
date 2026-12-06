#!/usr/bin/env python3
"""Run every Flux query of the Fleet views against a real InfluxDB 2.

Maintainer tool (docs/fleet.md, "Seeing the fleet"). No unit test can run
Flux, and three staging rounds of PR #479 were spent on queries that only
InfluxDB itself refuses (a schema collision, a pivot row key dropped by
sum()). This runs, in one go:

- every query the lead runs itself (fleet/directory.py: quality,
  freshness, targets), on every node bucket;
- every query of the Fleet dashboards (panels, annotations, and the
  variables, resolved in order as Grafana does), with the Compare view's
  node selection set to all nodes, one node and none, and each per-node
  view (a ``node`` picker) once for every node bucket: a node with no data,
  one with no Wi-Fi, inference or traces, not only the first in the list.

Two modes:

    INFLUX_TOKEN=... python3 shared/scripts/check-fleet-flux.py --fixture
        On a THROWAWAY InfluxDB 2.9 (never a real lead: it refuses when a
        ``fleet`` bucket exists): creates the ``fleet`` bucket, two node
        buckets and the lead's ``smokeping`` bucket when absent, writes a
        small fixture with the awkward cases (a lead with no queue, seed or
        last-heartbeat fields; a node with no data yet; a node whose points
        have no ``step``; names in Spanish and Japanese; hourly traces on the
        lead and one node, none on the other; a lead on Wi-Fi and a node on
        a wired uplink with no Wi-Fi sample), runs everything,
        and deletes the buckets it created. Then the same again on a second
        fixture: a lead that no node has joined yet (the lead's own directory
        row, nothing else: no summary, no target, no queue anywhere), what
        ``smoking-pi fleet init`` leaves until the first probe joins.

    INFLUX_TOKEN=... python3 shared/scripts/check-fleet-flux.py
        Read-only, on a lead as it is: runs everything, writes nothing.

--url (default http://127.0.0.1:8086) and --org (default smokeping) say
where. The token is read from INFLUX_TOKEN, never an argument. Exit 0 when
every query ran, 1 when one failed (each failure is listed with
InfluxDB's message), 2 on usage or connection errors.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "shared/modules/fleet"))

from fleet import directory  # noqa: E402  (standard library only)

FLEET_DASHBOARDS = ROOT / "shared/modules/grafana/provisioning/dashboards-fleet/Fleet"
NODE_A = "node-5a1d0c2e-1111-4222-8333-444455556666"
NODE_B = "node-7b2e1d3f-2222-4333-8444-555566667777"
LOCAL = "smokeping"

#: The range Grafana's v.* stand for: the dashboards' default, 24 hours.
RANGE_S = 86400


def grafana_v(now: float | None = None) -> dict[str, str]:
    """What Grafana sends as v.* when it runs a panel: the range as TIMES
    (RFC 3339 literals), never durations. A duration compiles in range()
    but not in a comparison: `r._time >= v.timeRangeStart` (the Upgrades
    annotation) failed here, and only once a row reached it, while it runs
    in Grafana."""
    now = int(time.time() if now is None else now)
    stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
    return {"v.timeRangeStart": stamp(now - RANGE_S), "v.timeRangeStop": stamp(now),
            "v.windowPeriod": "5m"}

# ---------------------------------------------------------------------------
# HTTP (one seam: request(method, path, body, content_type) -> (status, text))
# ---------------------------------------------------------------------------


class Client:
    def __init__(self, url: str, token: str, org: str):
        self.url = url.rstrip("/")
        self.token = token
        self.org = org

    def request(self, method: str, path: str, body: bytes | None = None,
                content_type: str = "application/json") -> tuple[int, str]:
        req = urllib.request.Request(self.url + path, data=body, method=method, headers={
            "Authorization": "Token " + self.token, "Content-Type": content_type,
            "Accept": "application/csv, application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode("utf-8", "replace")

    def query(self, flux: str) -> tuple[str | None, list[dict[str, str]]]:
        """(error, rows)."""
        body = json.dumps({"query": flux, "type": "flux", "dialect": {
            "header": True, "annotations": [], "delimiter": ","}}).encode()
        status, text = self.request("POST", "/api/v2/query?org="
                                    + urllib.parse.quote(self.org), body)
        if status != 200:
            try:
                return json.loads(text).get("message") or text[:300], []
            except ValueError:
                return f"HTTP {status}: {text[:300]}", []
        from fleet.influx import parse_csv
        rows = parse_csv(text.encode())
        for row in rows:
            if "error" in row and "_value" not in row:
                return row["error"], []
        return None, rows


# ---------------------------------------------------------------------------
# The fixture
# ---------------------------------------------------------------------------


#: The fixtures --fixture runs, one after the other: a fleet with nodes, and a
#: lead no node has joined yet.
SCENARIOS = ("fleet", "lone-lead")


def fixture_lines(now: int, scenario: str = "fleet") -> dict[str, list[str]]:
    """bucket -> line protocol. "fleet": NODE_B has a bucket and no
    measurement. "lone-lead": the lead's own directory row and nothing else
    in the fleet bucket, as on a lead before its first probe joins."""
    P = directory.Point
    lead_id, a_id, b_id = ("0b1e2f3a-5c6d-4e7f-8a9b-0c1d2e3f4a5b",
                           NODE_A[5:], NODE_B[5:])
    fleet: list[str] = []
    for k in range(0, 6):
        at = now - k * 60
        # The lead: no queue, seed or last_seen fields at all.
        fleet.append(P("fleet_node").tag("node_id", lead_id).field("name", "Lead Pi")
                     .field("site", "Home").field("label", "Lead Pi · Home")
                     .field("entry", f"{LOCAL}|Lead Pi · Home").field("bucket", LOCAL)
                     .field("state", "not_joined").field("state_text", "this lead")
                     .field("is_lead", True)
                     .field("data_state", "local").field("data_text", "local bucket")
                     .field("newest_point", now - 120).line(at))
    if scenario == "lone-lead":
        return {"fleet": [line for line in fleet if line], LOCAL: _node_points(P, now, True)}
    for k in range(0, 6):
        at = now - k * 60
        fleet.append(P("fleet_node").tag("node_id", a_id).field("name", "Cabaña Ñandú")
                     .field("site", "Río").field("label", "Cabaña Ñandú · Río")
                     .field("entry", f"{NODE_A}|Cabaña Ñandú · Río").field("bucket", NODE_A)
                     .field("state", "active").field("state_text", "active")
                     .field("is_lead", False).field("last_seen", now - 30).field("version", "2.56.0")
                     .field("data_state", "replicating").field("data_text", "replicating")
                     .field("queue_bytes", 3 << 20).field("queue_max_bytes", 256 << 20)
                     .field("queue_full", False).field("last_code", 204)
                     .field("seed_state", "done").field("seed_progress", 1.0)
                     .field("newest_point", now - 300).line(at))
        fleet.append(P("fleet_node").tag("node_id", b_id).field("name", "東京 Pi")
                     .field("site", "日本").field("label", "東京 Pi · 日本")
                     .field("entry", f"{NODE_B}|東京 Pi · 日本").field("bucket", NODE_B)
                     .field("state", "active").field("state_text", "active")
                     .field("is_lead", False).field("last_seen", now - 40).field("data_state", "token_sent")
                     .field("data_text", "token sent").line(at))
    for k in range(0, 24):
        at = now - k * 300
        for node_id, latency in ((lead_id, 0.0088), (a_id, 0.0091)):
            fleet.append(P("fleet_quality").tag("node_id", node_id).field("latency", latency)
                         .field("loss", 0.0).field("targets", 2).line(at))
            fleet.append(P("fleet_category").tag("node_id", node_id)
                         .tag("category", "topsites").field("latency", latency)
                         .field("loss", 0.0).field("targets", 2).line(at))
        fleet.append(P("fleet_quality").tag("node_id", b_id).field("targets", 0).line(at))
    for node_id, step in ((lead_id, 300), (a_id, None)):
        for layer, target in (("latency", "Google"), ("http_latency", "Google_h2")):
            fleet.append(P("fleet_target").tag("node_id", node_id).tag("layer", layer)
                         .tag("target", target).tag("category", "topsites")
                         .field("measured", True).field("step", step).line(now - 600))

    return {"fleet": [line for line in fleet if line], LOCAL: _node_points(P, now, True),
            NODE_A: _node_points(P, now, False), NODE_B: []}


def _node_points(P, now: int, with_step: bool) -> list[str]:
    """The lead's points (``with_step``) come from a Pi on Wi-Fi; a node's
    from a host on a wired uplink, with no Wi-Fi sample at all."""
    out = []
    for k in range(0, 24):
        at = now - k * 300
        for measurement, target, value in (("latency", "Google", 0.009),
                                           ("latency", "Quad9", 0.012),
                                           ("http_latency", "Google_h2", 0.08),
                                           ("dns_latency", "Quad9", 0.02)):
            pt = (P(measurement).tag("target", target).tag("category", "topsites")
                  .tag("probe_type", "fping").field("median", value)
                  .field("loss", 0.0).field("pings", 10))
            if with_step:
                pt.field("step", 300)
            out.append(pt.line(at))
    # One `smoking-pi upgrade` window (cli/lib/lifecycle.sh): the Overview's
    # Upgrades annotation only runs its last filter when a marker exists.
    for phase, at, result in (("start", now - 3600, None), ("end", now - 3540, "ok")):
        pt = (P("upgrade").tag("phase", phase).tag("from_version", "2.56.0")
              .tag("to_version", "2.57.0").field("value", 1.0))
        if result:
            pt.tag("result", result)
        out.append(pt.line(at))
    if with_step:
        out += _inference_points(P, now)
    return out + _uplink_points(P, now, wireless=with_step) + _trace_points(P, now)


def _inference_points(P, now: int) -> list[str]:
    """Periods as the inference module writes them (stamped at the start, an
    integer ``end`` in seconds), on the lead only: the node has none, as one
    whose module is off. Connectivity & Quality's episodes timeline draws the
    periods on one and its explanatory empty row on the other."""
    start = now - 6 * 3600
    return [
        P("loss_degradation").tag("target", "Google").tag("category", "topsites")
        .field("end", start + 3600).field("mean_loss_pct", 3.2).field("peak_pct", 8.0)
        .field("coverage", 0.98).line(start),
        P("persistent_congestion").tag("target", "Quad9").tag("category", "topsites")
        .field("end", start + 7200).field("jump_ms", 4.1).field("confidence", 0.91)
        .field("coverage", 1.0).line(start + 1800),
        P("shared_degradation").field("end", start + 2700).field("scope", "shared")
        .field("mean_loss_pct", 2.5).field("voters", 2).line(start + 900),
    ]


def _uplink_points(P, now: int, wireless: bool) -> list[str]:
    """host_uplink every minute for an hour (wifi_link.py writes it on every
    host), and on a wireless uplink, wifi_link samples: what the Overview's
    Wi-Fi tiles read to tell a wired host from a radio with no signal."""
    out = []
    for k in range(0, 60):
        at = now - k * 60
        out.append(P("host_uplink").field("interface", "wlan0" if wireless else "eno1")
                   .field("kind", "wireless" if wireless else "wired").field("family", 4)
                   .line(at))
        if wireless:
            out.append(P("wifi_link").tag("interface", "wlan0").tag("ssid", "Casa")
                       .field("associated", 1).field("uplink", 1).field("signal_dbm", -58.0)
                       .field("rx_packets", 1000 + k).field("carrier_down_count", 2)
                       .line(at))
    return out


#: Two traced destinations, as the path meter writes them (pathmeter/store.py):
#: hop 01 a private address with no AS, hop 02 an AS with a name, the last
#: hop the destination's.
_TRACES = (("Google", "142.250.0.1", (("192.168.1.1", None, None, 1.2),
                                      ("100.64.0.1", 64500, "EXAMPLE-ISP - Example ISP, US", 6.5),
                                      ("142.250.0.1", 15169, "GOOGLE - Google LLC, US", 9.0))),
           ("Quad9", "9.9.9.9", (("192.168.1.1", None, None, 1.1),
                                 ("100.64.0.1", 64500, "EXAMPLE-ISP - Example ISP, US", 6.4),
                                 ("9.9.9.9", 19281, "QUAD9-AS-1 - Quad9, CH", 12.0))))


def _trace_points(P, now: int) -> list[str]:
    """Hourly traces of the two destinations over 24 h (one path change on
    Google), one episode round (tagged trigger=episode), and the targets'
    labels: what Internet Topology's queries read, so they run on rows and
    not only on an empty measurement."""
    out = []
    for target, dst, hops in _TRACES:
        out.append(P("target_labels").tag("target", target).field("service", "web_search")
                   .field("categories", "top_sites").field("label_source", "taxonomy")
                   .field("taxonomy_version", 2).field("operator", hops[-1][2].split(" - ")[0])
                   .field("kind", "content_network").field("asn", hops[-1][1]).line(now - 86000))
        for k in range(0, 25):
            at = now - k * 3600
            episode = k == 25 // 2
            changed = target == "Google" and k == 6
            path = "|".join(h[0] for h in hops)
            trace = P("path_trace").tag("target", target).tag("category", "topsites")
            if episode:
                trace.tag("trigger", "episode").field("episode", now - 50000)
            out.append(trace.field("dst", dst).field("hops", len(hops)).field("reached", True)
                       .field("path", path).field("path_hash", f"h{len(path)}")
                       .field("as_path", " ".join(str(h[1]) for h in hops if h[1]))
                       .field("changed", changed).field("as_changed", False)
                       .field("dst_changed", False).field("first_hop", 1).line(at - 30))
            for ttl, (addr, asn, name, rtt) in enumerate(hops, start=1):
                hop = P("path_hop").tag("target", target).tag("category", "topsites")
                if episode:
                    hop.tag("trigger", "episode")
                hop.tag("ttl", f"{ttl:02d}").field("addr", addr)
                if asn:
                    hop.field("asn", asn).field("as_name", name)
                out.append(hop.field("rtt_ms", rtt).line(at - 30))
    return out


def _org_id(client: Client) -> str:
    status, text = client.request("GET", "/api/v2/orgs?org=" + urllib.parse.quote(client.org))
    orgs = (json.loads(text).get("orgs") or []) if status == 200 else []
    if not orgs:
        raise SystemExit(f"organization {client.org!r} not found (HTTP {status})")
    return orgs[0]["id"]


def _bucket_id(client: Client, org_id: str, name: str) -> str | None:
    status, text = client.request("GET", f"/api/v2/buckets?orgID={org_id}&name="
                                  + urllib.parse.quote(name))
    for b in (json.loads(text).get("buckets") or []) if status == 200 else []:
        if b.get("name") == name:
            return b["id"]
    return None


def load_fixture(client: Client, scenario: str = "fleet",
                 created: list[str] | None = None) -> list[str]:
    """Create and fill the buckets; the ids of those created (to delete).
    Each id goes into ``created`` as soon as its bucket exists, so a caller
    that passes its own list can delete them even when a later step fails."""
    org_id = _org_id(client)
    if _bucket_id(client, org_id, "fleet"):
        raise SystemExit("a 'fleet' bucket exists: this looks like a real lead. --fixture is "
                         "for a throwaway InfluxDB; run without it to check read-only.")
    created = [] if created is None else created
    now = int(time.time())
    for bucket, lines in fixture_lines(now, scenario).items():
        bid = _bucket_id(client, org_id, bucket)
        if bid is None:
            status, text = client.request("POST", "/api/v2/buckets", json.dumps(
                {"orgID": org_id, "name": bucket, "retentionRules": []}).encode())
            if status not in (200, 201):
                raise SystemExit(f"could not create bucket {bucket} (HTTP {status})")
            created.append(json.loads(text)["id"])
        if lines:
            status, text = client.request(
                "POST", f"/api/v2/write?orgID={org_id}&bucket={urllib.parse.quote(bucket)}"
                "&precision=s", ("\n".join(lines) + "\n").encode(), "text/plain; charset=utf-8")
            if status != 204:
                raise SystemExit(f"could not write the fixture to {bucket}: HTTP {status} {text}")
    return created


def drop_buckets(client: Client, ids: list[str]) -> None:
    for bid in ids:
        client.request("DELETE", f"/api/v2/buckets/{bid}")


# ---------------------------------------------------------------------------
# Grafana's part: variables and substitution
# ---------------------------------------------------------------------------

_VAR = re.compile(r"\$\{([A-Za-z0-9_]+)(?::([A-Za-z0-9_]+))?\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def substitute(text: str, values: dict[str, list[tuple[str, str]]]) -> str:
    """Grafana's ${x}, ${x:csv|json|text|regex|raw} and $x, for these values
    ((value, text) pairs; several for a multi-value variable)."""
    def one(match):
        name = match.group(1) or match.group(3)
        fmt = match.group(2)
        if name not in values:
            return match.group(0)
        picked = values[name]
        if fmt == "text":
            return " + ".join(t for _v, t in picked)
        if fmt == "json":
            return json.dumps([v for v, _t in picked])
        if fmt == "csv":
            return ",".join(v for v, _t in picked)
        if fmt == "regex":
            # Grafana: one value escaped, several as an alternation.
            escaped = [re.escape(v) for v, _t in picked]
            return escaped[0] if len(escaped) == 1 else "(" + "|".join(escaped) + ")"
        return picked[0][0] if picked else ""
    text = _VAR.sub(one, text)
    for key, value in grafana_v().items():
        text = text.replace(key, value)
    return text


def apply_regex(raw: list[str], pattern: str) -> list[tuple[str, str]]:
    if not pattern:
        return [(v, v) for v in raw]
    body = pattern[1:pattern.rindex("/")] if pattern.startswith("/") else pattern
    compiled = re.compile(re.sub(r"\(\?<([A-Za-z_]\w*)>", r"(?P<\1>", body))
    out = []
    for value in raw:
        found = compiled.search(value)
        if not found:
            continue
        groups = compiled.groupindex
        v = found.group("value") if "value" in groups else (
            found.group(1) if compiled.groups else value)
        t = found.group("text") if "text" in groups else v
        out.append((v, t))
    return out


def iter_queries(dash: dict):
    """(where, flux) of every panel target and annotation."""
    for panel in dash.get("panels") or []:
        for each in [panel] + (panel.get("panels") or []):
            for target in each.get("targets") or []:
                if isinstance(target, dict) and target.get("query"):
                    yield f"{each.get('title')!r} ({target.get('refId')})", target["query"]
    for ann in (dash.get("annotations") or {}).get("list") or []:
        query = (ann.get("target") or {}).get("query") if isinstance(ann, dict) else None
        if query:
            yield f"annotation {ann.get('name')!r}", query


# ---------------------------------------------------------------------------


class Report:
    def __init__(self):
        self.ran = 0
        self.failed: list[str] = []
        self.lines: list[str] = []
        #: Which fixture the queries ran on ("" read-only on a lead).
        self.prefix = ""

    def record(self, where: str, error: str | None, rows: int) -> None:
        self.ran += 1
        where = f"[{self.prefix}] {where}" if self.prefix else where
        if error:
            self.failed.append(f"FAIL {where}: {error}")
        self.lines.append(f"{'FAIL' if error else 'ok  '} {where}"
                          + (f": {error}" if error else f" ({rows} rows)"))


def run_lead_queries(client: Client, report: Report, buckets: list[str]) -> None:
    for name in ("QUALITY_FLUX", "FRESHNESS_FLUX", "TARGETS_FLUX"):
        for bucket in buckets:
            flux = getattr(directory, name).format(
                bucket=bucket, days=directory.FRESHNESS_LOOKBACK_DAYS)
            error, rows = client.query(flux)
            report.record(f"lead {name} on {bucket}", error, len(rows))


def run_dashboard(client: Client, report: Report, dash: dict, selection: str,
                  node: str | None = None) -> None:
    """``node``: the bucket the ``node`` picker is set to (its first option
    when None, as Grafana opens the view)."""
    title = dash.get("title") + (f" [{node}]" if node else "")
    now_ms = int(time.time() * 1000)
    # Grafana's own variables, for the dashboard's default range (24 h).
    values: dict[str, list[tuple[str, str]]] = {
        name: [(value, value)] for name, value in (
            ("__timezone", "UTC"), ("__from", str(now_ms - 86400000)), ("__to", str(now_ms)),
            ("__interval", "5m"), ("__interval_ms", "300000"),
            ("__dashboard", dash.get("uid") or ""))}
    for var in (dash.get("templating") or {}).get("list") or []:
        name = var["name"]
        if var.get("type") == "custom":
            values[name] = [(o["value"], o["text"]) for o in var.get("options") or []][:1]
            continue
        if var.get("type") in ("textbox", "constant"):
            # Typed by the viewer (Connectivity & Quality's window), not a
            # query: its default, empty unless the dashboard sets one.
            current = (var.get("current") or {}).get("value") or var.get("query") or ""
            values[name] = [(str(current), str(current))]
            continue
        error, rows = client.query(substitute(var["query"], values))
        report.record(f"{title} [{selection}] variable ${name}", error, len(rows))
        options = apply_regex([r.get("_value", "") for r in rows], var.get("regex") or "")
        if name == "node" and node is not None:
            values[name] = [o for o in options if o[0] == node][:1] or [(node, node)]
        elif var.get("multi"):
            values[name] = {"all": options, "one": options[:1], "none": []}[selection]
        else:
            values[name] = options[:1]
    for where, query in iter_queries(dash):
        error, rows = client.query(substitute(query, values))
        report.record(f"{title} [{selection}] {where}", error, len(rows))


#: The Overview's Wi-Fi tiles (panel id: what the fixture must give) on each
#: fixture node: the lead on Wi-Fi, a node on a wired uplink (the sentinels
#: the value mappings turn into "wired / not measured"), a node with no data
#: (no row: Grafana's noValue). Values as InfluxDB's CSV writes them, which is
#: how Grafana's value mappings match them ("1", not "1.0").
WIFI_TILES = {3: "Wi-Fi network (SSID)", 20: "Wi-Fi signal", 35: "Wi-Fi drops"}
WIFI_EXPECTED = {LOCAL: {3: "Casa", 20: "-58", 35: "0"},
                 NODE_A: {3: "wired / not measured", 20: "1", 35: "-1"},
                 NODE_B: {3: None, 20: None, 35: None}}


def check_wifi_tiles(client: Client, report: Report) -> None:
    """Not only that the tiles run: what each one answers on each node."""
    dash = json.loads((FLEET_DASHBOARDS / "fleet_node_overview.json").read_text())
    panels = {p.get("id"): p for p in dash.get("panels") or []}
    for bucket, expected in WIFI_EXPECTED.items():
        for pid, want in expected.items():
            assert panels[pid]["title"] == WIFI_TILES[pid], panels[pid]["title"]
            error, rows = client.query(substitute(panels[pid]["targets"][0]["query"], {
                "node": [(bucket, bucket)], "__timezone": [("UTC", "UTC")]}))
            got = rows[0].get("_value") if rows else None
            if error is None and (got != want or len(rows) > 1):
                error = f"answered {[r.get('_value') for r in rows]}, expected {want!r}"
            report.record(f"Wi-Fi tile {WIFI_TILES[pid]!r} on {bucket}", error, len(rows))


def check(client: Client, buckets: list[str], report: Report | None = None) -> Report:
    report = report if report is not None else Report()
    run_lead_queries(client, report, buckets)
    for path in sorted(FLEET_DASHBOARDS.glob("*.json")):
        dash = json.loads(path.read_text())
        variables = (dash.get("templating") or {}).get("list") or []
        multi = any(v.get("multi") for v in variables)
        per_node = any(v.get("name") == "node" for v in variables)
        for selection in (("all", "one", "none") if multi else ("all",)):
            for node in (buckets if per_node else [None]):
                run_dashboard(client, report, dash, selection, node)
    return report


def main(argv: list[str] | None = None, client: Client | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", default="http://127.0.0.1:8086")
    parser.add_argument("--org", default="smokeping")
    parser.add_argument("--fixture", action="store_true",
                        help="load (and afterwards delete) the fixture: a throwaway InfluxDB only")
    parser.add_argument("--quiet", action="store_true", help="list failures only")
    args = parser.parse_args(argv)
    if client is None:
        token = os.environ.get("INFLUX_TOKEN", "")
        if not token:
            print("INFLUX_TOKEN is not set (the token is never an argument)", file=sys.stderr)
            return 2
        client = Client(args.url, token, args.org)
    created: list[str] = []
    try:
        if args.fixture:
            report = Report()
            for scenario in SCENARIOS:
                # Filled as each bucket is made: the finally below deletes
                # them even when loading fails halfway.
                load_fixture(client, scenario, created)
                report.prefix = scenario
                check(client, [LOCAL, NODE_A, NODE_B] if scenario == "fleet" else [LOCAL],
                      report)
                if scenario == "fleet":
                    check_wifi_tiles(client, report)
                drop_buckets(client, created)
                created.clear()
        else:
            error, rows = client.query(
                'from(bucket: "fleet") |> range(start: -10m) |> filter(fn: (r) => '
                'r._measurement == "fleet_node" and r._field == "bucket") |> last() '
                '|> group() |> keep(columns: ["_value"])')
            if error:
                print(f"cannot read the fleet bucket: {error}", file=sys.stderr)
                return 2
            buckets = sorted({r["_value"] for r in rows if r.get("_value")})
            report = check(client, buckets)
    except urllib.error.URLError as err:
        print(f"InfluxDB did not answer at {args.url} ({type(err).__name__})", file=sys.stderr)
        return 2
    finally:
        if created:
            drop_buckets(client, created)
    for line in (report.failed if args.quiet else report.lines):
        print(line)
    print(f"{report.ran} queries, {len(report.failed)} failed")
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
