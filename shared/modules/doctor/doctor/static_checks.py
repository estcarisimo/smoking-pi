"""Static instrumentation checks — repository only, no running stack.

Each check compares what one stage of the pipeline produces against what the
next stage expects, and each one exists because the corresponding failure
actually happened on this deployment:

    exporter source -> dashboard query -> datasource -> provisioning -> Grafana

These run in CI. The checks that need live data (is this target actually
producing points? does this query return rows?) live in the live checks and
run on the Pi.
"""

from __future__ import annotations

import ast
import importlib.util
import ipaddress
import json
import os
import pathlib
import re
import sys

import yaml

from . import influx_limits, sources
from .report import CheckResult, Finding, Status, result, skipped

# The two dashboard trees, and the datasource each is provisioned alongside.
INFLUX_TREE = "dashboards"
CLICKHOUSE_TREE = "dashboards-clickhouse"
# A fleet lead's Grafana also provisions this tree, beside INFLUX_TREE
# (docs/fleet.md, "Seeing the fleet"): its dashboards are checked as
# InfluxDB ones, and their uids must not collide with that tree's.
FLEET_TREE = "dashboards-fleet"
# Where the .deb installs the command (packaging/deb/build.sh).
PACKAGED_CLI_DIR = pathlib.Path("/usr/lib/smoking-pi")


class Repo:
    """Paths into a checked-out repository."""

    def __init__(self, root: pathlib.Path):
        self.root = root
        self.grafana = root / "shared/modules/grafana"
        self.provisioning = self.grafana / "provisioning"
        self.datasources_dir = self.provisioning / "datasources"
        self.exporters = root / "shared/modules/smokeping-exporters"
        # Other modules that write InfluxDB points of their own.
        self.writers = (self.exporters, root / "shared/modules/netmeter",
                        root / "shared/modules/inference",
                        root / "shared/modules/pathmeter",
                        # loss_incident (incident_history.py)
                        root / "shared/modules/alerter",
                        # a fleet lead's node directory (fleet/directory.py)
                        root / "shared/modules/fleet/fleet",
                        # watchdog_event, as line protocol from the host
                        self.cli_dir(root) / "lib/watchdog.sh",
                        # upgrade (the upgrade's start and end), the same way
                        self.cli_dir(root) / "lib/lifecycle.sh")
        self.alerter = root / "shared/modules/alerter"
        # Shared code copied into the alerter image; it reads env too.
        self.common = root / "shared/modules/common"
        self.pro = root / "editions/pro"
        self.compose = self.pro / "docker-compose.yml"
        self.env_template = self.pro / ".env.template"
        self.alerting_doc = root / "docs/alerting.md"
        self.mcp_server = root / "shared/modules/mcp-server/server.py"
        self.mcp_doc = root / "docs/mcp-server.md"
        self.env_templates = sorted(root.glob("editions/*/.env.template"))
        self.config_manager = root / "shared/modules/config-manager"

    @staticmethod
    def cli_dir(root: pathlib.Path) -> pathlib.Path:
        """Where the command's ``lib/`` modules live. A clone has them at
        ``cli/`` beside ``shared/``; the package puts ``/opt/smoking-pi``
        (no ``cli/``) next to ``/usr/lib/smoking-pi``, and the command
        says where it runs from through ``SMOKING_PI_CLI_DIR``. Looking
        under the root only made every package install report
        ``watchdog_event`` as a measurement nothing writes."""
        candidates = [root / "cli"]
        env = os.environ.get("SMOKING_PI_CLI_DIR")
        if env:
            candidates.append(pathlib.Path(env))
        candidates.append(PACKAGED_CLI_DIR)
        for candidate in candidates:
            if (candidate / "lib/watchdog.sh").is_file():
                return candidate
        return candidates[0]

    def exists(self) -> bool:
        return self.provisioning.is_dir()


def run_all(repo: Repo) -> list[CheckResult]:
    if not repo.exists():
        return [
            skipped(
                "repository",
                f"no provisioning tree under {repo.provisioning} — wrong --repo-root?",
            )
        ]

    standalone, influx_broken = sources.load_dashboards(repo.provisioning, INFLUX_TREE)
    fleet, fleet_broken = sources.load_dashboards(repo.provisioning, FLEET_TREE)
    # The Fleet tree is InfluxDB dashboards too, provisioned with the
    # standalone tree on a lead: every InfluxDB check reads both.
    influx = standalone + fleet
    clickhouse, ch_broken = sources.load_dashboards(
        repo.provisioning, CLICKHOUSE_TREE
    )
    dashboards = influx + clickhouse
    broken = influx_broken + fleet_broken + ch_broken
    datasources, ds_broken = sources.load_datasources(repo.datasources_dir)

    return [
        check_dashboards_parse(dashboards, broken),
        check_provisioning_yaml_parses(repo, ds_broken),
        check_dashboard_uids_unique(influx, clickhouse),
        check_one_default_datasource(repo, datasources),
        check_datasource_uids_resolve(influx, datasources),
        check_datasource_plugins_installed(repo, datasources),
        check_dashboards_are_scanned(repo, influx, clickhouse),
        check_panel_measurements_are_written(repo, influx),
        check_panel_tags_are_written(repo, influx, clickhouse),
        check_text_stats_name_their_field(influx),
        check_overrides_match_a_series(influx),
        check_links_name_provisioned_dashboards(repo, influx),
        check_alerter_env_defaults_match(repo),
        check_dashboard_definitions_match(repo, dashboards),
        check_alerter_env_declared(repo),
        check_mcp_tools_documented(repo),
        check_settings_schema(repo),
        check_influxdb_query_limits(repo),
        check_service_taxonomy(repo),
    ]


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def check_dashboards_parse(dashboards, broken) -> CheckResult:
    findings = [
        Finding(f"invalid dashboard JSON: {error}", where=str(path))
        for path, error in broken
    ]
    return result(
        "dashboards-parse",
        findings,
        f"{len(dashboards)} dashboards parse",
    )


def check_provisioning_yaml_parses(repo: Repo, ds_broken) -> CheckResult:
    findings = [
        Finding(f"invalid provisioning YAML: {error}", where=str(path))
        for path, error in ds_broken
    ]
    count = 0
    for path in sorted(repo.provisioning.rglob("*.yaml")):
        count += 1
        if any(path == broken_path for broken_path, _ in ds_broken):
            continue
        providers, provider_broken = sources.load_providers(path)
        findings.extend(
            Finding(f"invalid provisioning YAML: {error}", where=str(bad))
            for bad, error in provider_broken
        )
    return result(
        "provisioning-yaml-parses", findings, f"{count} provisioning files parse"
    )


# ---------------------------------------------------------------------------
# Dashboard identity
# ---------------------------------------------------------------------------


def check_dashboard_uids_unique(influx, clickhouse) -> CheckResult:
    """Duplicate UIDs inside one tree make Grafana drop a dashboard on load.

    The two trees are never provisioned together — influxdb mode scans only
    `dashboards/`, clickhouse mode builds a tree from `dashboards-clickhouse/`
    — so a UID shared ACROSS trees is fine and deliberate. A fleet lead adds
    `dashboards-fleet/` to the influxdb tree, so it counts as part of it.
    """
    findings = []
    total = 0
    for tree_name, tree in (("influxdb", influx), ("clickhouse", clickhouse)):
        seen: dict[str, str] = {}
        for dashboard in tree:
            total += 1
            uid = dashboard.uid
            if not uid:
                findings.append(
                    Finding(
                        "dashboard has no uid, so provisioning assigns a random one "
                        "and every deep link to it breaks on reprovision",
                        where=str(dashboard.path),
                    )
                )
                continue
            if uid in seen:
                findings.append(
                    Finding(
                        f"duplicate uid {uid!r} within the {tree_name} tree — "
                        f"also used by {seen[uid]}",
                        where=str(dashboard.path),
                    )
                )
            seen.setdefault(uid, str(dashboard.path))
    return result("dashboard-uids-unique", findings, f"{total} uids unique per tree")


# ---------------------------------------------------------------------------
# Datasources
# ---------------------------------------------------------------------------


def check_one_default_datasource(repo: Repo, datasources) -> CheckResult:
    """More than one isDefault in a provisioned directory and Grafana will not start.

    This is the v2.5.0 regression: `editions/pro` bind-mounts the whole
    datasources directory read-only, so every file in it is provisioned
    together, and the ClickHouse datasource was set isDefault alongside the
    InfluxDB one. Grafana refused to boot and a fresh install came up with no
    Grafana at all — with nothing in CI to catch it.
    """
    defaults = [d for d in datasources if d.is_default]
    findings = []
    if len(defaults) > 1:
        names = ", ".join(
            f"{d.name} ({pathlib.Path(d.path).name})" for d in defaults
        )
        findings.append(
            Finding(
                f"{len(defaults)} datasources claim isDefault: {names}. The whole "
                f"directory is provisioned at once, and Grafana refuses to start "
                f"when two datasources are default.",
                where=str(repo.datasources_dir),
            )
        )
    elif not defaults and datasources:
        findings.append(
            Finding(
                "no datasource is marked isDefault; panels that omit an explicit "
                "datasource will not resolve one",
                where=str(repo.datasources_dir),
            )
        )
    return result(
        "one-default-datasource",
        findings,
        f"exactly one of {len(datasources)} datasources is default",
    )


def check_datasource_uids_resolve(influx, datasources) -> CheckResult:
    """Every uid a dashboard references must exist in the provisioned set."""
    known = {d.uid for d in datasources if d.uid} | sources.BUILTIN_DATASOURCE_UIDS
    dashboard_uids = {d.uid for d in influx if d.uid}
    findings = []
    checked = 0
    for dashboard in influx:
        for where, uid in sources.iter_datasource_refs(dashboard):
            checked += 1
            if uid.startswith("${") or uid.startswith("$"):
                continue  # a dashboard variable, resolved at render time
            if uid in dashboard_uids:
                continue  # self-reference in a panel link, not a datasource
            if uid not in known:
                findings.append(
                    Finding(
                        f"references datasource uid {uid!r}, which no provisioned "
                        f"datasource declares (have: "
                        f"{', '.join(sorted(u for u in known if not u.startswith('-')))})",
                        where=f"{dashboard.rel} / {where}",
                    )
                )
    return result(
        "datasource-uids-resolve", findings, f"{checked} references resolve"
    )


def check_datasource_plugins_installed(repo: Repo, datasources) -> CheckResult:
    """A datasource whose plugin is not installed provisions but never queries."""
    installed = sources.installed_plugins(repo.grafana / "Dockerfile")
    findings = []
    for datasource in datasources:
        kind = datasource.type
        if not kind:
            findings.append(
                Finding(
                    f"datasource {datasource.name!r} declares no type",
                    where=str(datasource.path),
                )
            )
            continue
        if kind in sources.CORE_DATASOURCE_TYPES or kind in installed:
            continue
        findings.append(
            Finding(
                f"datasource {datasource.name!r} needs plugin {kind!r}, which the "
                f"Grafana image does not install "
                f"(installs: {', '.join(sorted(installed)) or 'none'})",
                where=str(datasource.path),
            )
        )
    return result(
        "datasource-plugins-installed",
        findings,
        f"{len(datasources)} datasources have a usable plugin",
    )


# ---------------------------------------------------------------------------
# Provisioning coverage
# ---------------------------------------------------------------------------


def check_dashboards_are_scanned(repo: Repo, influx, clickhouse) -> CheckResult:
    """A dashboard file in a directory no provider scans is simply never loaded.

    This is how the entire ClickHouse dashboard set stayed invisible: the JSON
    was on disk and looked fine.
    """
    findings = []
    trees = {INFLUX_TREE: [], FLEET_TREE: []}
    for dashboard in influx:
        trees.setdefault(dashboard.tree, []).append(dashboard)
    for tree, dashboards in ((INFLUX_TREE, trees[INFLUX_TREE]),
                             (FLEET_TREE, trees[FLEET_TREE]),
                             (CLICKHOUSE_TREE, clickhouse)):
        directory = repo.provisioning / tree
        provider_file = directory / "dashboard.yaml"
        providers, _ = sources.load_providers(provider_file)
        if not dashboards:
            continue
        if not providers:
            findings.append(
                Finding(
                    f"{len(dashboards)} dashboards here but {provider_file.name} "
                    f"declares no provider, so none of them are ever loaded",
                    where=str(directory),
                )
            )
            continue
        # The provider path is a container path; what matters is that it ends
        # at this tree, so the recursive walk reaches these files.
        if not any(p.scan_path.rstrip("/").endswith(tree) for p in providers):
            scanned = ", ".join(p.scan_path for p in providers) or "nothing"
            findings.append(
                Finding(
                    f"{len(dashboards)} dashboards here, but the provider scans "
                    f"{scanned} — these files are never loaded",
                    where=str(directory),
                )
            )
    return result(
        "dashboards-are-scanned",
        findings,
        f"{len(influx) + len(clickhouse)} dashboards sit under a scanned path",
    )


# ---------------------------------------------------------------------------
# Vocabulary: what panels ask for vs what exporters write
# ---------------------------------------------------------------------------


def check_panel_measurements_are_written(repo: Repo, influx) -> CheckResult:
    """A panel filtering on a measurement nothing writes charts nothing, silently."""
    vocab = sources.exporter_vocabulary(*repo.writers)
    if not vocab.measurements:
        return skipped(
            "panel-measurements-written",
            f"no Point() literals found under {repo.exporters}",
        )
    findings = []
    checked = 0
    for dashboard in influx:
        for where, query in sources.iter_queries(dashboard):
            for measurement in sources.measurements_in(query):
                checked += 1
                if measurement not in vocab.measurements:
                    findings.append(
                        Finding(
                            f"queries measurement {measurement!r}, which no exporter "
                            f"writes (written: "
                            f"{', '.join(sorted(vocab.measurements))})",
                            where=f"{dashboard.rel} / {where}",
                        )
                    )
    return result(
        "panel-measurements-written",
        findings,
        f"{checked} measurement predicates match {', '.join(vocab.sources)}",
    )


def check_panel_tags_are_written(repo: Repo, influx, clickhouse=()) -> CheckResult:
    """Same for tag names: `r.measurement_type` is a filter that can never match.

    ClickHouse has columns, not tags, so a predicate there is always a valid
    name; what goes wrong is the value. ``category = 'DNS_Resolvers'`` (the
    RRD directory) where the exporter writes ``dns`` matched nothing, in a
    template variable, from v2.5.0 until this check read SQL too. Every
    ``category``/``measurement_type`` literal a ClickHouse query compares
    against must be one the exporter's ``*_for()`` classifiers can return.
    """
    vocab = sources.exporter_vocabulary(*repo.writers)
    ch_vocab = sources.clickhouse_vocabulary(repo.exporters)
    if not vocab.tag_names and not ch_vocab:
        return skipped(
            "panel-tags-written", f"no .tag() literals found under {repo.exporters}"
        )
    findings = []
    checked = 0
    for dashboard in influx if vocab.tag_names else ():
        for where, query in sources.iter_queries(dashboard):
            for tag in sources.tag_refs_in(query):
                checked += 1
                if tag not in vocab.tag_names:
                    findings.append(
                        Finding(
                            f"filters on tag {tag!r}, which no exporter writes "
                            f"(written: {', '.join(sorted(vocab.tag_names))})",
                            where=f"{dashboard.rel} / {where}",
                        )
                    )
    ch_exporters = sorted(repo.exporters.glob("*clickhouse*.py"))
    if ch_exporters and not ch_vocab:
        findings.append(
            Finding(
                "no `<column>_for()` classifier returns a literal, so ClickHouse "
                "predicates cannot be checked",
                where=", ".join(p.name for p in ch_exporters),
            )
        )
    ch_checked = 0
    for dashboard in clickhouse if ch_vocab else ():
        for where, query in sources.iter_queries(dashboard):
            for column, value in sorted(sources.sql_values_in(query, ch_vocab)):
                ch_checked += 1
                if value not in ch_vocab[column]:
                    findings.append(
                        Finding(
                            f"compares {column} to {value!r}, which the ClickHouse "
                            f"exporter never writes (written: "
                            f"{', '.join(sorted(ch_vocab[column]))})",
                            where=f"{dashboard.rel} / {where}",
                        )
                    )
    parts = []
    if vocab.tag_names:
        parts.append(f"{checked} tag references match {', '.join(vocab.sources)}")
    if ch_vocab:
        parts.append(f"{ch_checked} ClickHouse column values match the exporter")
    return result("panel-tags-written", findings, "; ".join(parts))


def check_text_stats_name_their_field(influx) -> CheckResult:
    """A stat reduces numeric fields only, unless ``reduceOptions.fields``
    names one: a query answering with text (an SSID, an address, a network)
    then shows its ``noValue`` ("unknown", "not collected yet") over data
    that is there. The Overview's whole first row did that from v2.14.0 to
    v2.15.6; the query answered correctly the entire time."""
    findings = []
    checked = 0
    for dashboard in influx:
        for panel in sources.iter_stat_panels(dashboard):
            queries = [
                t.get("query")
                for t in panel.get("targets") or []
                if isinstance(t, dict) and isinstance(t.get("query"), str)
            ]
            if not any(sources.shows_text(q) for q in queries):
                continue
            checked += 1
            reduce = (panel.get("options") or {}).get("reduceOptions") or {}
            if not reduce.get("fields"):
                findings.append(
                    Finding(
                        "stat answers with text but reduceOptions.fields is "
                        "empty, so it shows noValue; name the field "
                        '(e.g. "/^Value$/")',
                        where=f"{dashboard.rel} / {panel.get('title')}",
                    )
                )
    return result(
        "text-stats-name-their-field",
        findings,
        f"{checked} text stats name the field they show",
    )


def check_overrides_match_a_series(influx) -> CheckResult:
    """An override matched ``byName`` on a ``yield(name:)`` value never
    applies: Grafana names a Flux series by its field and tags. The CPE
    microcuts' failures axis and six Wi-Fi Link overrides (units, axes, a
    0-100 scale) were dead this way; the panels drew, just wrongly."""
    findings = []
    checked = 0
    for dashboard in influx:
        for panel in sources.iter_panels(dashboard):
            config = panel.get("fieldConfig") or {}
            renamed = panel.get("transformations") or any(
                prop.get("id") == "displayName"
                for override in config.get("overrides") or []
                for prop in (override or {}).get("properties") or []
            )
            if (config.get("defaults") or {}).get("displayName") or renamed:
                continue  # names come from displayName or a transformation
            queries = [
                t.get("query")
                for t in panel.get("targets") or []
                if isinstance(t, dict) and isinstance(t.get("query"), str)
            ]
            yielded: set[str] = set()
            produced: set[str] = set()
            for query in queries:
                yielded |= sources.yield_names_in(query)
                produced |= sources.series_names_in(query)
            for override in config.get("overrides") or []:
                matcher = (override or {}).get("matcher") or {}
                if matcher.get("id") != "byName":
                    continue
                name = matcher.get("options")
                checked += 1
                if name in yielded and name not in produced:
                    findings.append(
                        Finding(
                            f"override byName {name!r} matches a yield(name:), "
                            "which Grafana never uses as a series name; match "
                            "the query instead (byFrameRefID)",
                            where=f"{dashboard.rel} / {panel.get('title')}",
                        )
                    )
    return result(
        "overrides-match-a-series",
        findings,
        f"{checked} byName overrides name a series a query can produce",
    )


__all__ = ["Repo", "run_all", "Status"]


# ---------------------------------------------------------------------------
# Module defaults vs deployed defaults
# ---------------------------------------------------------------------------


def _same_value(module_value: object, compose_value: str) -> bool:
    """Compare a Python constant with a Compose default string.

    Numerically where both sides parse as numbers, so ``20.0`` and ``"20"``
    agree, and textually otherwise.
    """
    try:
        return float(module_value) == float(compose_value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(module_value) == compose_value


UID_IN_CODE_RE = re.compile(r"""["']([a-z0-9_]+(?:-[a-z0-9_]+)*-v\d+)["']""")
DASHBOARD_LINK_RE = re.compile(r"/d/([A-Za-z0-9_-]+)")


def check_links_name_provisioned_dashboards(repo: Repo, influx) -> CheckResult:
    """A dashboard uid named in common/links.py or the web admin's category
    map is a deep link every alert and assistant answer carries; one that no
    provisioned dashboard has (retired, renamed) opens Grafana's "not found"
    page. The retired SmokePing Latency twins were still the alerts' `graph`
    after their newer versions existed."""
    uids = {d.uid for d in influx if d.uid}
    findings = []
    checked = 0
    # Dashboards link each other too (the Overview's "Where to look next",
    # panel links): a /d/<uid> in any dashboard must resolve as well.
    for dashboard in influx:
        for uid in sorted(set(DASHBOARD_LINK_RE.findall(json.dumps(dashboard.data)))):
            checked += 1
            if uid not in uids:
                findings.append(
                    Finding(
                        f"links /d/{uid}, which no dashboard in the InfluxDB tree "
                        f"carries",
                        where=dashboard.rel,
                    )
                )
    for path in (
        repo.common / "links.py",
        repo.root / "shared/modules/web-admin/app/templates/dashboard.html",
    ):
        if not path.is_file():
            continue
        for uid in sorted(set(UID_IN_CODE_RE.findall(path.read_text()))):
            checked += 1
            if uid not in uids:
                findings.append(
                    Finding(
                        f"names dashboard uid {uid!r}, which no dashboard in the "
                        f"InfluxDB tree carries",
                        where=str(path.relative_to(repo.root)),
                    )
                )
    return result(
        "links-name-provisioned-dashboards",
        findings,
        f"{checked} dashboard uids linked from links.py, the web admin and the "
        f"dashboards are provisioned",
    )


# The shared definitions a dashboard cannot import and so restates: a loss
# event (lost pings summed in a window against EVENT_LOST_PINGS), a microcut
# window (cpe_latency loss above MICROCUT_LOSS_PCT) and weak Wi-Fi (a
# signal threshold at WIFI_WEAK_DBM).
_EVENT_FLUX_RE = re.compile(r"r\._value >= ([0-9.]+) then 1\.0")
_EVENT_SQL_RE = re.compile(r"coalesce\(packets_sent[^)]*\)\)\)\s*>=\s*([0-9.]+)")
_CUT_FLUX_RE = re.compile(r"r\._value > ([0-9.]+)\)")
_CUT_LINE_RE = re.compile(r"_time: v\.timeRangeStart, _value: ([0-9.]+)\}")


def _shared_constants(repo: Repo) -> dict[str, object]:
    constants: dict[str, object] = {}
    for name in ("cadence.py", "microcuts.py", "definitions.py"):
        path = repo.common / name
        try:
            constants.update(sources._module_constants(ast.parse(path.read_text())))
        except (OSError, SyntaxError):
            continue
    return constants


def _threshold_values(panel: dict) -> set[float]:
    steps = ((((panel.get("fieldConfig") or {}).get("defaults") or {})
              .get("thresholds") or {}).get("steps") or [])
    return {float(step["value"]) for step in steps
            if isinstance(step, dict) and isinstance(step.get("value"), (int, float))}


_DEAF_FIELDS = 'r._field=="rx_packets"'
_DEAF_CHAIN_START = '|>keep(columns:["_time","_field","_value","interface"])'
_DEAF_FILTER_START = "|>filter(fn:(r)=>r.uplink==1"


def _squeezed(flux: str) -> str:
    """Flux without whitespace: the panels write ``range(start:x)``, common/
    writes ``range(start: x)``, and neither difference changes a query."""
    return re.sub(r"\s+", "", flux)


def _deaf_definition(repo: Repo) -> list[str]:
    """The pieces of common/microcuts.uplink_flux a dashboard restating the
    deaf definition must contain, whitespace removed (:func:`_squeezed`):
    the fields it reads (a panel may fold them into its measurement
    filter), the chain from keep() to the counter's difference(), and the
    deaf filter. Empty when the module cannot be loaded or no longer has
    that shape."""
    from . import live_checks

    flux = _squeezed(live_checks._deaf_flux(repo) or "")
    marks = [flux.find(m) for m in (_DEAF_FIELDS, _DEAF_CHAIN_START, _DEAF_FILTER_START)]
    if -1 in marks or not marks[0] < marks[1] < marks[2]:
        return []
    fields, chain, deaf = marks
    end = flux.find("|>", deaf + 2)
    if end == -1:
        return []
    # The fields' predicate ends at the filter's closing parenthesis.
    return [flux[fields:chain - 1], flux[chain:deaf], flux[deaf:end]]


def check_dashboard_definitions_match(repo: Repo, dashboards) -> CheckResult:
    """A dashboard literal that restates a shared definition must equal it.

    The alerts, the MCP server, the web admin's chat, the digest and the AI
    report read a loss event, a microcut and weak Wi-Fi from common/ (one
    definition, 2026-10-14). A dashboard cannot import Python, so its Flux
    and its thresholds carry the numbers as literals: 1.5 pings' worth, a
    window above 50%, -75 dBm; and a panel counting this Pi's deaf radio
    restates the Flux of common/microcuts.uplink_flux. Retuning one in
    common/ would leave the panels saying the old thing while every answer
    says the new one."""
    constants = _shared_constants(repo)
    event = constants.get("EVENT_LOST_PINGS")
    cut = constants.get("DEFAULT_LOSS_PCT")
    weak = constants.get("DEFAULT_WIFI_WEAK_DBM")
    if event is None or cut is None or weak is None:
        return skipped("dashboard-definitions-match",
                       f"no shared definitions under {repo.common}")
    findings: list[Finding] = []
    checked = 0
    deaf_parts: list[str] | None = None

    def compare(dashboard, title, what, found, want, name):
        nonlocal checked
        checked += 1
        if float(found) != float(want):
            findings.append(Finding(
                f"panel {title!r}: {what} is {found}, but {name} is {want} "
                f"in common/ — the panel and every answer disagree",
                where=dashboard.rel))

    for dashboard in dashboards:
        for panel in sources.iter_panels(dashboard):
            title = panel.get("title") or "<untitled panel>"
            queries = [q for t in panel.get("targets") or [] if isinstance(t, dict)
                       for q in (t.get("query") or t.get("rawSql"),)
                       if isinstance(q, str)]
            for query in queries:
                if '"pings"' in query:
                    for value in _EVENT_FLUX_RE.findall(query):
                        compare(dashboard, title, "the loss-event bar", value,
                                event, "EVENT_LOST_PINGS")
                for value in _EVENT_SQL_RE.findall(query):
                    compare(dashboard, title, "the loss-event bar", value,
                            event, "EVENT_LOST_PINGS")
                if "cpe_latency" in query and '"loss"' in query:
                    for value in _CUT_FLUX_RE.findall(query):
                        compare(dashboard, title, "the cut-window bar", value,
                                cut, "MICROCUT_LOSS_PCT")
            # The drawn threshold line named for the cut (a "watch" line
            # next to it is the panel's own, not a definition).
            for query in queries:
                if 'value: "cut window' in query:
                    for value in _CUT_LINE_RE.findall(query):
                        compare(dashboard, title, "the cut-window line", value,
                                cut, "MICROCUT_LOSS_PCT")
            # A panel counting this Pi's deaf radio (Target Detail's "Monitor
            # deaf in range") restates common/microcuts.uplink_flux: its chain
            # up to the counter's difference and its deaf filter, verbatim.
            for query in queries:
                squeezed = _squeezed(query)
                if '"wifi_link"' in squeezed and "r.rx_packets==0" in squeezed:
                    if deaf_parts is None:
                        deaf_parts = _deaf_definition(repo)
                    checked += 1
                    if not deaf_parts:
                        findings.append(Finding(
                            f"panel {title!r} restates the deaf-radio definition, "
                            f"but common/microcuts.uplink_flux could not be read "
                            f"to compare", where=dashboard.rel))
                    elif not all(part in squeezed for part in deaf_parts):
                        findings.append(Finding(
                            f"panel {title!r}: its deaf Wi-Fi samples are not "
                            f"common/microcuts.uplink_flux's (the chain up to "
                            f"difference() and the deaf filter must be the same "
                            f"Flux, spacing aside) — the panel and every answer "
                            f"disagree",
                            where=dashboard.rel))
            if any("signal_dbm" in q for q in queries):
                values = {v for v in _threshold_values(panel) if v < 0}
                if values:
                    checked += 1
                    if float(weak) not in values:
                        findings.append(Finding(
                            f"panel {title!r}: signal thresholds "
                            f"{sorted(values)} do not include WIFI_WEAK_DBM "
                            f"({weak} in common/)", where=dashboard.rel))
    return result(
        "dashboard-definitions-match",
        findings,
        f"{checked} dashboard literals match the shared loss-event, microcut, "
        f"weak Wi-Fi and deaf-radio definitions",
    )


def check_alerter_env_defaults_match(repo: Repo) -> CheckResult:
    """A Compose ``${VAR:-x}`` default must equal the module's DEFAULT_ constant.

    This exists because of a specific, expensive bug. A flapping incident was
    fixed by raising ``DEFAULT_DOWN_WINDOW`` from 900 to 1200 — but
    docker-compose.yml pinned ``DOWN_WINDOW=${DOWN_WINDOW:-900}``, so every
    deployed container kept the old value and the fix did nothing. Both files
    read as correct on their own; only the pair is wrong, and nothing compared
    them.
    """
    if not repo.compose.is_file():
        return skipped(
            "alerter-env-defaults-match", f"no compose file at {repo.compose}"
        )
    env = sources.module_env(repo.alerter, repo.common)
    if not env.usages:
        return skipped(
            "alerter-env-defaults-match", f"no alerter source under {repo.alerter}"
        )

    declared = sources.compose_service_env(repo.compose, "alerter")
    findings: list[Finding] = []
    compared = 0
    for name, compose_default in sorted(declared.items()):
        if compose_default is None or name not in env.names():
            continue
        const, module_default = env.default_for(name)
        if const is None or module_default is None:
            continue
        compared += 1
        if not _same_value(module_default, compose_default):
            findings.append(
                Finding(
                    f"{name}: compose defaults to {compose_default!r} but "
                    f"{const} is {module_default!r} — the compose value wins, "
                    f"so the module default is dead code",
                    where="editions/pro/docker-compose.yml",
                )
            )
    return result(
        "alerter-env-defaults-match",
        findings,
        f"{compared} compose defaults match their module constants",
    )


def check_alerter_env_declared(repo: Repo) -> CheckResult:
    """Every env var the alerter reads should be discoverable by an operator.

    A knob that exists only in Python is one nobody can find: not in compose,
    not in .env.template, not in the docs table. Warn rather than fail — an
    undiscoverable setting is a documentation gap, not a broken deployment.
    """
    env = sources.module_env(repo.alerter, repo.common)
    if not env.usages:
        return skipped(
            "alerter-env-declared", f"no alerter source under {repo.alerter}"
        )

    known = (
        set(sources.compose_service_env(repo.compose, "alerter"))
        | sources.env_template_keys(repo.env_template)
        | sources.doc_env_keys(repo.alerting_doc)
    )
    findings = [
        Finding(
            f"{name} is read by the alerter but appears in neither "
            f"docker-compose.yml, .env.template, nor docs/alerting.md",
            where=next(u.where for u in env.usages if u.name == name),
        )
        for name in sorted(env.names() - known)
    ]
    return result(
        "alerter-env-declared",
        findings,
        f"{len(env.names())} alerter env vars are documented",
        status=Status.WARN,
    )


def check_mcp_tools_documented(repo: Repo) -> CheckResult:
    """The MCP tool table must list every tool the server registers, and no others.

    An assistant only calls what its client advertises, so an undocumented
    tool is one nobody knows to ask for, and a documented tool that no longer
    exists is worse: it reads as a promise. This check exists because the four
    alert-control tools (``mute_alerts``, ``unmute_alerts``, ``ack_incident``,
    ``list_alert_state``) shipped with the alerting work and were described in
    docs/alerting.md, while the MCP server's own table — the page someone
    reads to find out what the server can do — kept listing eleven.
    """
    tools = sources.mcp_tool_names(repo.mcp_server)
    if not tools:
        return skipped(
            "mcp-tools-documented", f"no @mcp.tool functions under {repo.mcp_server}"
        )
    documented = sources.doc_tool_names(repo.mcp_doc)
    if not documented and not repo.mcp_doc.is_file():
        return skipped("mcp-tools-documented", f"no {repo.mcp_doc}")
    # A doc that exists but yields no rows is the worst case, not a reason to
    # skip: a table deleted or reformatted past recognition leaves every tool
    # undocumented, and skipping says "nothing to check here" while the exit
    # code stays zero. Fall through and report all of them.

    findings = [
        Finding(
            f"{name}() is registered with @mcp.tool but is not a row of the "
            f"tool table — clients will offer it, the docs will not explain it",
            where="docs/mcp-server.md",
        )
        for name in sorted(tools - documented)
    ]
    findings += [
        Finding(
            f"{name}() is a row of the tool table but no longer exists in the "
            f"server — the docs promise a tool nothing registers",
            where="docs/mcp-server.md",
        )
        for name in sorted(documented - tools)
    ]
    return result(
        "mcp-tools-documented",
        findings,
        f"{len(tools)} MCP tools, all in the tool table",
    )


# The types `smoking-pi config set` knows how to check (validate_setting in
# cli/lib/config.sh), and the flags it reads.
SETTING_TYPES = {"int", "float", "bool", "time", "date", "tz", "url", "origin", "ipv4", "reader"}
SETTING_FLAGS = {"secret", "install"}
# The name patterns the command also applies, as a net (is_secret_key,
# is_install_key): a key they catch must say so in the template too.
_SECRET_NAME = re.compile(r"TOKEN|PASSWORD|SECRET|_KEY$|^ALERT_WEBHOOK_URL$")
_INSTALL_NAME = re.compile(
    r"^(POSTGRES_|INFLUX_|DOCKER_INFLUXDB_|CLICKHOUSE_|GF_SECURITY_)"
    r"|^(WEB_ADMIN_PASSWORD|SECRET_KEY|CONFIG_API_TOKEN|MCP_API_TOKEN|TSDB_TYPE)$"
)
_NUMBER = re.compile(r"^[-+]?([0-9]+(\.[0-9]*)?|\.[0-9]+)$")
_BOUNDS = ("min=", "gt=", "max=", "allow=")


def _meta_problems(meta: tuple[str, ...]) -> list[str]:
    problems: list[str] = []
    types = [w for w in meta if w in SETTING_TYPES or w.startswith("enum:")]
    for word in meta:
        if word in SETTING_TYPES or word in SETTING_FLAGS:
            continue
        if word.startswith("enum:") and all(word[5:].split("|")):
            continue
        if word.startswith(_BOUNDS) and _NUMBER.match(word.split("=", 1)[1]):
            if not set(types) & {"int", "float"}:
                problems.append(f"{word} needs int or float")
            continue
        problems.append(f"unknown word {word!r}")
    if len(types) > 1:
        problems.append(f"more than one type ({' '.join(types)})")
    bounds = _bounds(meta)
    low = bounds.get("min", bounds.get("gt"))
    if low is not None and "max" in bounds and low > bounds["max"]:
        problems.append(f"its lower bound {low:g} is above its max {bounds['max']:g}")
    return problems


def _bounds(meta: tuple[str, ...]) -> dict[str, float]:
    out: dict[str, float] = {}
    for word in meta:
        name, _, number = word.partition("=")
        if word.startswith(_BOUNDS) and _NUMBER.match(number):
            out[name] = float(number)
    return out


def _value_fits(meta: tuple[str, ...], value: str) -> bool:
    """Whether a template's own value passes its declared type."""
    if not value:
        return True
    for word in meta:
        if word in ("int", "float"):
            if not (re.match(r"^[-+]?[0-9]+$", value) if word == "int" else _NUMBER.match(value)):
                return False
            b, v = _bounds(meta), float(value)
            if "allow" in b and v == b["allow"]:
                return True
            return not (("min" in b and v < b["min"]) or ("gt" in b and v <= b["gt"])
                        or ("max" in b and v > b["max"]))
        if word == "bool":
            return value in ("true", "false", "1", "0")
        if word.startswith("enum:"):
            return value in word[5:].split("|")
        if word == "origin":
            return re.match(r"^https://[^/\s?#]+/?$", value) is not None
        if word == "url":
            return re.match(r"^https?://\S+$", value) is not None
        if word == "ipv4":
            try:
                return ipaddress.IPv4Address(value) is not None
            except ValueError:
                return False
        if word == "time":
            return re.match(r"^([01]?[0-9]|2[0-3]):[0-5][0-9]$", value) is not None
    return True


def check_settings_schema(repo: Repo) -> CheckResult:
    """Every .env.template key sits in a section, and its `#:` line is valid.

    The template is the settings' schema for `smoking-pi config` (list by
    section, describe, and the type check `config set` runs before writing).
    A key outside every section lists under "Other"; a misspelled type
    silently turns validation off; a credential without `secret` relies on
    the command's name patterns alone. Each of those is a finding here.
    """
    if not repo.env_templates:
        return skipped("settings-schema", "no editions/*/.env.template found")
    findings: list[Finding] = []
    total = 0
    for template in repo.env_templates:
        rel = template.relative_to(repo.root)
        settings, orphans = sources.env_template_settings(template)
        total += len(settings)
        for number, text in orphans:
            findings.append(Finding(f"'#: {text}' is not directly above a key", where=f"{rel}:{number}"))
        for s in settings:
            where = f"{rel}:{s.line}"
            if not s.section:
                findings.append(Finding(f"{s.key} is in no section (add a '## Name' line above it)", where=where))
            for problem in _meta_problems(s.meta):
                findings.append(Finding(f"{s.key}: {problem}", where=where))
            if _SECRET_NAME.search(s.key) and "secret" not in s.meta:
                findings.append(Finding(f"{s.key} looks like a credential but its '#:' line lacks 'secret'", where=where))
            if _INSTALL_NAME.search(s.key) and not s.key.endswith("_PORT") and "install" not in s.meta:
                findings.append(Finding(f"{s.key} is fixed at install but its '#:' line lacks 'install'", where=where))
            if not _value_fits(s.meta, s.value):
                findings.append(Finding(f"{s.key}={s.value} does not pass its own type", where=where))
    return result(
        "settings-schema",
        findings,
        f"{total} settings in {len(repo.env_templates)} templates, all in a section and well-typed",
    )


def _int(text: str | None) -> int | None:
    return int(text) if text is not None and re.fullmatch(r"[0-9]+", text) else None


def check_influxdb_query_limits(repo: Repo) -> CheckResult:
    """Every edition that runs InfluxDB gives it the query limits.

    Without them one heavy Flux query may take all the memory a 4 GB Pi
    has left, and the watchdog resets the host (2026-12-08). Each limit is
    a setting: the compose file reads it as ``${SETTING:-default}``, the
    template declares it with the same default and an ``int`` type. And
    influxd refuses to start on a query configuration it finds
    inconsistent (concurrency x initial reservation above the total), so
    the defaults, and the worst case the schema's bounds allow, must pass
    influxd's own rule: a ``config set`` that leaves InfluxDB down is a
    trap this check closes.
    """
    name = "influxdb-query-limits"
    findings: list[Finding] = []
    checked = 0
    for compose in sorted(repo.root.glob("editions/*/docker-compose.yml")):
        try:
            data = yaml.safe_load(compose.read_text())
        except (OSError, yaml.YAMLError):
            continue
        service = ((data or {}).get("services") or {}).get("influxdb")
        if not isinstance(service, dict):
            continue
        checked += 1
        rel = compose.relative_to(repo.root)
        env = service.get("environment") or {}
        if isinstance(env, list):
            env = dict(e.split("=", 1) for e in env if isinstance(e, str) and "=" in e)
        template = compose.parent / ".env.template"
        settings = {s.key: s for s in sources.env_template_settings(template)[0]}
        defaults: dict[str, int] = {}
        for variable, setting in influx_limits.SETTINGS.items():
            raw = str(env.get(variable, "")).strip()
            match = re.fullmatch(r"\$\{([A-Za-z0-9_]+):-([^}]*)\}", raw)
            if not match or match.group(1) != setting:
                findings.append(Finding(
                    f"influxdb sets no {variable} from ${{{setting}:-default}}",
                    where=str(rel)))
                continue
            default = _int(match.group(2))
            s = settings.get(setting)
            if default is None:
                findings.append(Finding(f"{variable}: its default {match.group(2)!r} is not bytes or a count", where=str(rel)))
            elif s is None:
                findings.append(Finding(f"{setting} is read by influxdb but {template.relative_to(repo.root)} does not declare it", where=str(rel)))
            elif "int" not in s.meta:
                findings.append(Finding(f"{setting}: its '#:' line must say int", where=f"{template.relative_to(repo.root)}:{s.line}"))
            elif _int(s.value) != default:
                findings.append(Finding(f"{setting}: the template says {s.value!r}, the compose file {default}", where=f"{template.relative_to(repo.root)}:{s.line}"))
            if default is not None:
                defaults[variable] = default
        initial = _int(str(env.get(influx_limits.INITIAL, "")).strip())
        if initial is None or initial == 0:
            findings.append(Finding(f"influxdb must fix {influx_limits.INITIAL} to a small literal", where=str(rel)))
            continue
        if len(defaults) < len(influx_limits.SETTINGS):
            continue
        problem = influx_limits.controller_problem(
            defaults["INFLUXD_QUERY_MEMORY_BYTES"], defaults["INFLUXD_QUERY_MAX_MEMORY_BYTES"],
            initial, defaults["INFLUXD_QUERY_CONCURRENCY"], defaults["INFLUXD_QUERY_QUEUE_SIZE"])
        if problem:
            findings.append(Finding(f"influxd would refuse to start with the defaults: {problem}", where=str(rel)))
        # The worst case the schema lets `config set` write.
        bounds = {v: _bounds(settings[k].meta) for v, k in influx_limits.SETTINGS.items() if k in settings}
        most = bounds.get("INFLUXD_QUERY_CONCURRENCY", {}).get("max")
        least = bounds.get("INFLUXD_QUERY_MAX_MEMORY_BYTES", {}).get("min")
        if most is None or least is None:
            findings.append(Finding("the concurrency needs a max= and the total memory a min= in the template, "
                                    "or `config set` can write values influxd refuses to start with", where=str(rel)))
        elif most != influx_limits.MAX_CONCURRENCY:
            findings.append(Finding(f"the concurrency's max={most:g} differs from the live check's "
                                    f"ceiling (influx_limits.MAX_CONCURRENCY = "
                                    f"{influx_limits.MAX_CONCURRENCY}): change both", where=str(rel)))
        elif most * initial > least:
            findings.append(Finding(f"concurrency up to {most:g} x initial {initial} exceeds the smallest total "
                                    f"memory the template accepts ({least:g}): influxd would refuse to start", where=str(rel)))
        per_query = bounds.get("INFLUXD_QUERY_MEMORY_BYTES", {}).get("min")
        if per_query is None or per_query < initial:
            findings.append(Finding("the per-query memory's min= must be at least the initial reservation", where=str(rel)))
    if not checked:
        return skipped(name, "no edition runs InfluxDB")
    return result(name, findings,
                  f"{checked} compose file(s) give InfluxDB its query limits, consistent with the template")


# ---------------------------------------------------------------------------
# Service taxonomy (docs/taxonomy.md)
# ---------------------------------------------------------------------------


def _load_taxonomy_module(path: pathlib.Path):
    """config-manager's taxonomy.py, by path: the one validator and resolver."""
    spec = importlib.util.spec_from_file_location("_cm_taxonomy", path)
    if spec is None or spec.loader is None or not path.is_file():
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except (SyntaxError, ImportError, OSError, NameError, AttributeError, ValueError):
        sys.modules.pop(spec.name, None)
        return None
    return module


def check_service_taxonomy(repo: Repo) -> CheckResult:
    """templates/taxonomy.yaml validates, and every shipped target has a label.

    The taxonomy says what kind of service a target is beside its technical
    category. A rule naming a category the vocabulary lacks, or a match with
    two keys, would make config-manager answer "unknown" for every target
    the file covers; a seed target without a label is the first thing a new
    install shows as unknown. Both are a file edit away from shipping, and
    nothing else reads the file before a Pi does.
    """
    name = "service-taxonomy"
    module = _load_taxonomy_module(repo.config_manager / "taxonomy.py")
    tax_file = repo.config_manager / "templates/taxonomy.yaml"
    if module is None or not tax_file.is_file():
        return skipped(name, f"no taxonomy under {repo.config_manager}")
    where = "shared/modules/config-manager/templates/taxonomy.yaml"
    try:
        tax = module.load(tax_file)
    except module.TaxonomyError as exc:
        return result(name, [Finding(p, where=where) for p in exc.problems], "")
    findings: list[Finding] = []
    targets_file = repo.config_manager / "templates/targets.yaml"
    try:
        import yaml

        seed = yaml.safe_load(targets_file.read_text()) or {}
    except (OSError, ImportError, ValueError) as exc:
        return result(name, [Finding(f"cannot read the seed targets: {exc}",
                                     where="templates/targets.yaml")], "")
    count = 0
    for bucket, entries in (seed.get("active_targets") or {}).items():
        for t in entries or []:
            count += 1
            label = tax.resolve(t.get("name"), t.get("host"),
                                t.get("category") or bucket, t.get("title"))
            if label["categories"] == [module.UNKNOWN]:
                findings.append(Finding(
                    f"seed target {t.get('name')} ({t.get('host')}) resolves to "
                    "unknown: add a rule for it", where=where))
    return result(
        name, findings,
        f"taxonomy v{tax.version}: {len(tax.categories)} categories, "
        f"{len(tax.rules)} rules; all {count} seed targets labeled",
    )
