"""SmokePing's Targets file, read the way the exporters read it.

``rrd2influx`` writes ``target_host`` from it, and a probe that keeps no
InfluxDB (``MEASUREMENT_SINK=spool``) gives pathmeter its destinations
from it directly, so both read one parser. The file the smokeping
container generates ``@include``s ``/config/CPE_Targets`` by absolute path:
a reader outside that container mounts the same volume at ``/config``.
"""

from __future__ import annotations

import os
import re

# Directory → category tag. Current names are what smokeping_targets.j2
# generates (websites, Netflix, DNS_Resolvers, Custom); legacy names are kept
# so old RRD trees keep exporting with the same tags.
CATEGORY_MAP = {
    "websites": "topsites",
    "Netflix": "netflix",
    "DNS_Resolvers": "dns",
    "Custom": "custom",
    "HTTP": "http",
    "TCP": "tcp",
    "DNS_Wizard": "dns_wizard",
    # cpe_discovery.py's own section (CPE_Targets, @included by Targets):
    # the ISP gateway over ICMP. Unmapped, it charted as "unknown".
    "CPE": "cpe",
    # legacy directory names
    "TopSites": "topsites",
    "resolvers": "dns",
}

SECTION_RE = re.compile(r"^(\+{1,})\s*(\S+)")
INCLUDE_RE = re.compile(r"^@include\s+(\S+)")
SETTING_RE = re.compile(r"^(host|title)\s*=\s*(.*?)\s*$")


def parse_targets(path: str, _seen=None) -> dict:
    """{target name: {"host", "title", "category"}} from a SmokePing Targets
    file and the files it @includes (CPE_Targets). A target is a section
    with a host; its category is the top-level section's, mapped the way
    the RRD directories are (CATEGORY_MAP). A missing file is no targets."""
    seen = _seen if _seen is not None else set()
    real = os.path.realpath(path)
    if real in seen:
        return {}
    seen.add(real)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return {}
    targets = {}
    top = None
    node = None
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        inc = INCLUDE_RE.match(line)
        if inc:
            child = inc.group(1)
            if not os.path.isabs(child):
                child = os.path.join(os.path.dirname(path), child)
            targets.update(parse_targets(child, seen))
            continue
        sec = SECTION_RE.match(line)
        if sec:
            depth, name = len(sec.group(1)), sec.group(2)
            if depth == 1:
                top, node = name, None
            else:
                node = {"name": name, "category": CATEGORY_MAP.get(top, "unknown")}
            continue
        setting = SETTING_RE.match(line)
        if setting and node is not None:
            node[setting.group(1)] = setting.group(2)
            if "host" in node:
                targets[node["name"]] = {
                    "host": node["host"], "title": node.get("title", ""),
                    "category": node["category"]}
    return targets
