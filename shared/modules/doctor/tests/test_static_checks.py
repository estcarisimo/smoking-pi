"""Tests for the static instrumentation checks.

Every check here is proved by REINTRODUCING the bug it exists for and
asserting the doctor fails. A doctor that only ever passes on a healthy tree
is indistinguishable from a doctor that does nothing — which is the exact
failure mode (a green signal produced without doing the work) that this tool
was written to catch elsewhere in the stack.
"""

from __future__ import annotations

import json
import pathlib
import textwrap

import pytest
import yaml

from doctor import sources, static_checks
from doctor.report import Report, Status

# config-manager's real taxonomy, copied into the synthetic repo.
_REAL_CM = pathlib.Path(__file__).resolve().parents[2] / "config-manager"

# ---------------------------------------------------------------------------
# A minimal but faithful synthetic repository
# ---------------------------------------------------------------------------

EXPORTER_SOURCE = '''
from influxdb_client import Point

DNS_DIRS = ("resolvers", "DNS_Resolvers")


def measurement_for(rrd_file, rrd_dir):
    return "dns_latency" if rrd_file in DNS_DIRS else "latency"


def build(rrd_file, rrd_dir, rows):
    measurement = measurement_for(rrd_file, rrd_dir)
    return (Point(measurement)
            .tag("target", "x")
            .tag("category", "y")
            .tag("probe_type", "z"))
'''

CPE_EXPORTER_SOURCE = '''
from influxdb_client import Point


def build(ip):
    return (Point("cpe_latency")
            .tag("target", ip)
            .tag("protocol", "ipv4")
            .tag("category", "cpe"))
'''

# A faithful miniature of rrd2clickhouse.py's classifiers: one returns
# literals, the other maps RRD directory names through a table.
CLICKHOUSE_EXPORTER_SOURCE = '''
DNS_DIRS = ("resolvers", "DNS_Resolvers")

CATEGORY_MAP = {
    "websites": "topsites",
    "DNS_Resolvers": "dns",
    "resolvers": "dns",
}


def measurement_type_for(rrd_file, rrd_dir):
    if rrd_file in DNS_DIRS:
        return "dns_latency"
    return "latency"


def category_for(rrd_file, rrd_dir):
    directory = rrd_file
    return CATEGORY_MAP.get(directory, "unknown")
'''

GOOD_SQL = (
    "SELECT DISTINCT target FROM smokeping.latency "
    "WHERE category = 'dns' AND measurement_type = 'dns_latency' ORDER BY target"
)

GRAFANA_DOCKERFILE = """
FROM grafana/grafana:12.4.3
RUN grafana cli --pluginsDir /var/lib/grafana/plugins \\
        plugins install grafana-clickhouse-datasource
"""

# A faithful miniature of the alerter's env handling: a DEFAULT_ constant read
# through a helper, the `get(...) or DEFAULT` idiom, and one knob that is only
# documented in the docs table.
ALERTER_SOURCE = '''
import os

DEFAULT_DOWN_WINDOW = 1200
DEFAULT_STALE_WINDOW = 1200
DEFAULT_OPENCLAW_CHANNEL = "telegram"
DEFAULT_STATE_FILE = "/var/lib/alerter/state.json"


def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def windows():
    return (
        _env_int("DOWN_WINDOW", DEFAULT_DOWN_WINDOW),
        _env_int("STALE_WINDOW", DEFAULT_STALE_WINDOW),
    )


def channel():
    return os.environ.get("OPENCLAW_CHANNEL") or DEFAULT_OPENCLAW_CHANNEL


def state_file():
    return os.environ.get("ALERT_STATE_FILE", DEFAULT_STATE_FILE)
'''

ALERTER_COMPOSE = {
    "services": {
        "alerter": {
            "environment": [
                "DOWN_WINDOW=${DOWN_WINDOW:-1200}",
                "STALE_WINDOW=${STALE_WINDOW:-1200}",
                "OPENCLAW_CHANNEL=${OPENCLAW_CHANNEL:-telegram}",
                "INFLUX_TOKEN=${INFLUX_TOKEN}",
            ]
        },
        # influxdb-query-limits: the limits as the real compose file sets them.
        "influxdb": {
            "environment": {
                "INFLUXD_QUERY_MEMORY_BYTES": "${INFLUXD_QUERY_MEMORY_BYTES:-67108864}",
                "INFLUXD_QUERY_MAX_MEMORY_BYTES": "${INFLUXD_QUERY_MAX_MEMORY_BYTES:-134217728}",
                "INFLUXD_QUERY_INITIAL_MEMORY_BYTES": 4194304,
                "INFLUXD_QUERY_CONCURRENCY": "${INFLUXD_QUERY_CONCURRENCY:-4}",
                "INFLUXD_QUERY_QUEUE_SIZE": "${INFLUXD_QUERY_QUEUE_SIZE:-1024}",
                "GOMEMLIMIT": "${INFLUXD_GOMEMLIMIT:-805306368}",
            }
        },
    }
}

ALERTER_ENV_TEMPLATE = (
    "## Alerts\n#: int min=300\nDOWN_WINDOW=\nSTALE_WINDOW=\n"
    "## Time-series backend\n"
    "#: int min=16777216 allow=0\nINFLUXD_QUERY_MEMORY_BYTES=67108864\n"
    "#: int min=134217728 allow=0\nINFLUXD_QUERY_MAX_MEMORY_BYTES=134217728\n"
    "#: int min=1 max=16\nINFLUXD_QUERY_CONCURRENCY=4\n"
    "#: int min=1\nINFLUXD_QUERY_QUEUE_SIZE=1024\n"
    "#: int min=268435456\nINFLUXD_GOMEMLIMIT=805306368\n"
)

ALERTING_DOC = """
## Environment reference

| Variable | Default | Meaning |
|---|---|---|
| `DOWN_WINDOW` | `1200` | target_down window |
| `STALE_WINDOW` | `1200` | exporter_stale window |
| `OPENCLAW_CHANNEL` | `telegram` | delivery channel |
| `ALERT_STATE_FILE` | `/var/lib/alerter/state.json` | incident state |
"""

MCP_SERVER_SOURCE = '''
mcp = FastMCP("smokeping")


@mcp.tool()
def list_targets() -> dict:
    return {}


@mcp.tool()
@logged_tool
def mute_alerts(target=None, rule=None, hours=2.0) -> dict:
    return {}


def not_a_tool() -> None:
    return None
'''

MCP_DOC = """
## Tools

| Tool | What it does |
|---|---|
| `list_targets()` | All monitoring targets |
| `mute_alerts(target, rule, hours)` | Stop sending alerts for a while |
"""


def _dashboard(uid, title, query, datasource_uid="influxdb"):
    return {
        "uid": uid,
        "title": title,
        "panels": [
            {
                "title": "Latency",
                "datasource": {"uid": datasource_uid},
                "targets": [{"refId": "A", "queryType": "flux", "query": query}],
            }
        ],
        "templating": {"list": []},
    }


def _clickhouse_dashboard(uid, variable_sql):
    """A ClickHouse dashboard whose panel filters on its $target variable:
    a variable that returns nothing blanks every panel."""
    return {
        "uid": uid,
        "title": "DNS (ClickHouse)",
        "panels": [
            {
                "title": "Latency",
                "datasource": {"uid": "clickhouse"},
                "targets": [{
                    "refId": "A",
                    "rawSql": (
                        "SELECT avg(avg_latency) FROM smokeping.latency "
                        "WHERE target IN (${target:sqlstring}) "
                        "AND category = 'dns' AND measurement_type = 'dns_latency'"
                    ),
                }],
            }
        ],
        "templating": {"list": [{
            "name": "target",
            "type": "query",
            "datasource": {"uid": "clickhouse"},
            "query": variable_sql,
        }]},
    }


GOOD_QUERY = (
    'from(bucket:"smokeping") |> range(start:v.timeRangeStart) '
    '|> filter(fn:(r)=> r._measurement == "latency" and r.category == "topsites")'
)


@pytest.fixture()
def repo(tmp_path):
    """A synthetic repo that passes every check, ready to be broken."""
    provisioning = tmp_path / "shared/modules/grafana/provisioning"
    (provisioning / "dashboards/overview").mkdir(parents=True)
    (provisioning / "dashboards-clickhouse").mkdir(parents=True)
    (provisioning / "datasources").mkdir(parents=True)
    exporters = tmp_path / "shared/modules/smokeping-exporters"
    exporters.mkdir(parents=True)

    (exporters / "rrd2influx.py").write_text(EXPORTER_SOURCE)
    (exporters / "microcut_detector.py").write_text(CPE_EXPORTER_SOURCE)
    (exporters / "rrd2clickhouse.py").write_text(CLICKHOUSE_EXPORTER_SOURCE)
    (tmp_path / "shared/modules/grafana/Dockerfile").write_text(GRAFANA_DOCKERFILE)

    alerter = tmp_path / "shared/modules/alerter"
    alerter.mkdir(parents=True)
    (alerter / "evaluator.py").write_text(ALERTER_SOURCE)
    common = tmp_path / "shared/modules/common"
    common.mkdir(parents=True)
    for name, text in _SHARED.items():
        (common / name).write_text(text)
    pro = tmp_path / "editions/pro"
    pro.mkdir(parents=True)
    (pro / "docker-compose.yml").write_text(yaml.safe_dump(ALERTER_COMPOSE))
    (pro / ".env.template").write_text(ALERTER_ENV_TEMPLATE)
    (tmp_path / "docs").mkdir(parents=True)
    (tmp_path / "docs/alerting.md").write_text(ALERTING_DOC)
    mcp = tmp_path / "shared/modules/mcp-server"
    mcp.mkdir(parents=True)
    (mcp / "server.py").write_text(MCP_SERVER_SOURCE)
    (tmp_path / "docs/mcp-server.md").write_text(MCP_DOC)
    # config-manager's real taxonomy and seed targets (service-taxonomy).
    cm = tmp_path / "shared/modules/config-manager"
    (cm / "templates").mkdir(parents=True)
    (cm / "taxonomy.py").write_text((_REAL_CM / "taxonomy.py").read_text())
    for name in ("taxonomy.yaml", "targets.yaml"):
        (cm / "templates" / name).write_text(
            (_REAL_CM / "templates" / name).read_text())

    (provisioning / "dashboards/overview/latency.json").write_text(
        json.dumps(_dashboard("lat-v1", "Latency", GOOD_QUERY))
    )
    (provisioning / "dashboards-clickhouse/dns.json").write_text(
        json.dumps(_clickhouse_dashboard("ch-dns-v1", GOOD_SQL))
    )
    (provisioning / "dashboards/dashboard.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": 1,
                "providers": [
                    {
                        "name": "SmokePing",
                        "type": "file",
                        "options": {
                            "path": "/etc/grafana/provisioning/dashboards",
                            "foldersFromFilesStructure": True,
                        },
                    }
                ],
            }
        )
    )
    (provisioning / "dashboards-clickhouse/dashboard.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": 1,
                "providers": [
                    {
                        "name": "SmokePing ClickHouse",
                        "type": "file",
                        "options": {
                            "path": "/etc/grafana/provisioning/dashboards-clickhouse"
                        },
                    }
                ],
            }
        )
    )
    (provisioning / "datasources/influxdb.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": 1,
                "datasources": [
                    {
                        "name": "InfluxDB",
                        "uid": "influxdb",
                        "type": "influxdb",
                        "isDefault": True,
                    }
                ],
            }
        )
    )
    (provisioning / "datasources/clickhouse.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": 1,
                "datasources": [
                    {
                        "name": "ClickHouse",
                        "uid": "clickhouse",
                        "type": "grafana-clickhouse-datasource",
                        "isDefault": False,
                    }
                ],
            }
        )
    )
    return static_checks.Repo(tmp_path)


def run(repo) -> dict:
    return {r.name: r for r in static_checks.run_all(repo)}


def _write_dashboard(repo, name, data):
    path = repo.provisioning / "dashboards/overview" / name
    path.write_text(json.dumps(data))
    return path


# ---------------------------------------------------------------------------
# The healthy baseline
# ---------------------------------------------------------------------------


def test_healthy_repo_passes_everything(repo):
    results = run(repo)
    failing = {n: r.summary for n, r in results.items() if r.status is not Status.OK}
    assert not failing, failing


def test_exporter_vocabulary_resolves_indirect_measurements(repo):
    """Point(measurement) via a helper must still yield latency/dns_latency."""
    from doctor.sources import exporter_vocabulary

    vocab = exporter_vocabulary(repo.exporters)
    assert vocab.measurements == {"latency", "dns_latency", "cpe_latency"}
    assert vocab.tag_names == {"target", "category", "probe_type", "protocol"}


# ---------------------------------------------------------------------------
# Each check, proved by reintroducing its bug
# ---------------------------------------------------------------------------


def test_catches_two_datasources_claiming_default(repo):
    """The v2.5.0 regression: Grafana refuses to start with two defaults."""
    path = repo.datasources_dir / "clickhouse.yaml"
    data = yaml.safe_load(path.read_text())
    data["datasources"][0]["isDefault"] = True
    path.write_text(yaml.safe_dump(data))

    check = run(repo)["one-default-datasource"]
    assert check.status is Status.FAIL
    rendered = " ".join(f.render() for f in check.findings)
    assert "2 datasources claim isDefault" in rendered
    assert "refuses to start" in rendered


def test_catches_no_default_datasource(repo):
    path = repo.datasources_dir / "influxdb.yaml"
    data = yaml.safe_load(path.read_text())
    data["datasources"][0]["isDefault"] = False
    path.write_text(yaml.safe_dump(data))

    assert run(repo)["one-default-datasource"].status is Status.FAIL


def test_catches_a_dangling_datasource_uid(repo):
    """The eight dashboards that pointed at a `clickhouse-alt` that never existed."""
    _write_dashboard(
        repo,
        "dangling.json",
        _dashboard("dang-v1", "Dangling", GOOD_QUERY, datasource_uid="clickhouse-alt"),
    )
    check = run(repo)["datasource-uids-resolve"]
    assert check.status is Status.FAIL
    assert "clickhouse-alt" in check.findings[0].render()


def test_builtin_and_variable_datasources_are_not_dangling(repo):
    _write_dashboard(
        repo,
        "builtin.json",
        _dashboard("builtin-v1", "Builtin", GOOD_QUERY, datasource_uid="-- Mixed --"),
    )
    _write_dashboard(
        repo,
        "variable.json",
        _dashboard("var-v1", "Var", GOOD_QUERY, datasource_uid="${DS_INFLUX}"),
    )
    assert run(repo)["datasource-uids-resolve"].status is Status.OK


def test_catches_a_missing_plugin(repo):
    """A datasource provisions fine and then cannot answer a single query."""
    (repo.grafana / "Dockerfile").write_text("FROM grafana/grafana:12.4.3\n")
    check = run(repo)["datasource-plugins-installed"]
    assert check.status is Status.FAIL
    assert "grafana-clickhouse-datasource" in check.findings[0].render()


def test_catches_duplicate_uids_within_a_tree(repo):
    _write_dashboard(repo, "clone.json", _dashboard("lat-v1", "Clone", GOOD_QUERY))
    check = run(repo)["dashboard-uids-unique"]
    assert check.status is Status.FAIL
    assert "duplicate uid 'lat-v1'" in check.findings[0].render()


def test_the_same_uid_across_the_two_trees_is_fine(repo):
    """influxdb and clickhouse trees are never provisioned together."""
    (repo.provisioning / "dashboards-clickhouse/latency.json").write_text(
        json.dumps(_dashboard("lat-v1", "Latency (ClickHouse)", GOOD_QUERY))
    )
    assert run(repo)["dashboard-uids-unique"].status is Status.OK


def test_catches_a_dashboard_with_no_uid(repo):
    data = _dashboard("x", "No UID", GOOD_QUERY)
    del data["uid"]
    _write_dashboard(repo, "nouid.json", data)
    check = run(repo)["dashboard-uids-unique"]
    assert check.status is Status.FAIL
    assert "no uid" in check.findings[0].render()


def test_catches_dashboards_nobody_scans(repo):
    """The entire ClickHouse dashboard set, on disk and never loaded."""
    (repo.provisioning / "dashboards-clickhouse/ch.json").write_text(
        json.dumps(_dashboard("ch-v1", "ClickHouse", GOOD_QUERY))
    )
    provider = repo.provisioning / "dashboards-clickhouse/dashboard.yaml"
    data = yaml.safe_load(provider.read_text())
    data["providers"][0]["options"]["path"] = "/etc/grafana/provisioning/somewhere-else"
    provider.write_text(yaml.safe_dump(data))

    check = run(repo)["dashboards-are-scanned"]
    assert check.status is Status.FAIL
    assert "never loaded" in check.findings[0].render()


def test_catches_a_measurement_nothing_writes(repo):
    """A panel charting `cpe_microcuts` when the exporter writes `cpe_latency`."""
    query = 'filter(fn:(r)=> r._measurement == "cpe_microcuts")'
    _write_dashboard(repo, "typo.json", _dashboard("typo-v1", "Typo", query))
    check = run(repo)["panel-measurements-written"]
    assert check.status is Status.FAIL
    assert "cpe_microcuts" in check.findings[0].render()


def test_catches_a_tag_nothing_writes(repo):
    """`r.measurement_type` on DNS panels — a filter that can never match."""
    query = (
        'filter(fn:(r)=> r._measurement == "dns_latency" '
        'and r.measurement_type == "latency")'
    )
    _write_dashboard(repo, "vocab.json", _dashboard("vocab-v1", "Vocab", query))
    check = run(repo)["panel-tags-written"]
    assert check.status is Status.FAIL
    assert "measurement_type" in check.findings[0].render()


def _write_clickhouse_dashboard(repo, variable_sql):
    (repo.provisioning / "dashboards-clickhouse/dns.json").write_text(
        json.dumps(_clickhouse_dashboard("ch-dns-v1", variable_sql))
    )


def test_clickhouse_vocabulary_is_read_from_the_classifiers(repo):
    """Literal returns, and every value of a ``TABLE.get(key, default)``."""
    from doctor.sources import clickhouse_vocabulary

    assert clickhouse_vocabulary(repo.exporters) == {
        "measurement_type": {"dns_latency", "latency"},
        "category": {"topsites", "dns", "unknown"},
    }


def test_catches_a_clickhouse_variable_on_raw_directory_names(repo):
    """THE bug: the DNS dashboard's $target variable asked for the RRD
    directory (`DNS_Resolvers`) where the exporter writes `dns`, so the
    variable was empty and every panel filtering on it was blank."""
    _write_clickhouse_dashboard(
        repo,
        "SELECT DISTINCT target FROM smokeping.latency "
        "WHERE category = 'DNS_Resolvers' AND measurement_type = 'latency'",
    )
    check = run(repo)["panel-tags-written"]
    assert check.status is Status.FAIL
    assert len(check.findings) == 1
    assert "variable $target" in check.findings[0].where
    assert "'DNS_Resolvers'" in check.findings[0].render()


@pytest.mark.parametrize(
    "predicate",
    [
        "category != 'Netflix'",
        "category <> 'Netflix'",
        "l.category = 'Netflix'",
        "category IN ('dns', 'Netflix')",
        "category not in ('Netflix')",
        "measurement_type = 'tcp_latency'",
    ],
)
def test_catches_every_clickhouse_comparison_form(repo, predicate):
    _write_clickhouse_dashboard(
        repo, f"SELECT DISTINCT target FROM smokeping.latency l WHERE {predicate}"
    )
    check = run(repo)["panel-tags-written"]
    assert check.status is Status.FAIL, predicate


def test_quoted_grafana_variables_are_not_literals(repo):
    _write_clickhouse_dashboard(
        repo,
        "SELECT DISTINCT target FROM smokeping.latency "
        "WHERE category = '${cat}' AND measurement_type IN ('$mt', 'latency')",
    )
    assert run(repo)["panel-tags-written"].status is Status.OK


def test_clickhouse_panel_queries_are_checked_too(repo):
    data = _clickhouse_dashboard("ch-dns-v1", GOOD_SQL)
    data["panels"][0]["targets"][0]["rawSql"] = data["panels"][0]["targets"][0][
        "rawSql"
    ].replace("'dns_latency'", "'latency_dns'")
    (repo.provisioning / "dashboards-clickhouse/dns.json").write_text(
        json.dumps(data)
    )
    check = run(repo)["panel-tags-written"]
    assert check.status is Status.FAIL
    assert "'latency_dns'" in check.findings[0].render()


def test_postgres_variables_on_a_clickhouse_dashboard_are_not_checked(repo):
    """The status variable reads PostgreSQL, whose vocabulary is
    `dns_resolvers`; only queries over `smokeping.<table>` are ClickHouse."""
    _write_clickhouse_dashboard(
        repo,
        "SELECT t.name FROM targets t JOIN target_categories c "
        "ON t.category_id = c.id WHERE c.name = 'dns_resolvers' "
        "AND category = 'DNS_Resolvers'",
    )
    assert run(repo)["panel-tags-written"].status is Status.OK


def test_a_clickhouse_exporter_without_classifiers_fails(repo):
    """Renaming ``category_for`` must not quietly turn the check off."""
    (repo.exporters / "rrd2clickhouse.py").write_text("ROWS = []\n")
    check = run(repo)["panel-tags-written"]
    assert check.status is Status.FAIL
    assert "classifier" in check.findings[0].render()


def test_annotation_queries_are_checked_too(repo):
    """The "Uplink changed" annotation is a Flux query like any panel's; a
    typo in its measurement would show no annotation, silently."""
    data = _dashboard("anno-v1", "Anno", GOOD_QUERY)
    data["annotations"] = {"list": [{
        "name": "Uplink changed",
        "datasource": {"type": "influxdb", "uid": "influxdb"},
        "target": {"refId": "Anno", "query": 'filter(fn:(r)=> r._measurement == "host_uplnk")'},
    }]}
    _write_dashboard(repo, "anno.json", data)
    check = run(repo)["panel-measurements-written"]
    assert check.status is Status.FAIL
    assert "host_uplnk" in check.findings[0].render()


def test_template_variable_queries_are_checked_too(repo):
    """The DNS_Resolvers mistake lived in a variable query, not a panel."""
    data = _dashboard("tv-v1", "Template", GOOD_QUERY)
    data["templating"]["list"] = [
        {
            "name": "target",
            "type": "query",
            "query": 'filter(fn:(r)=> r._measurement == "not_a_measurement")',
        }
    ]
    _write_dashboard(repo, "tmpl.json", data)
    check = run(repo)["panel-measurements-written"]
    assert check.status is Status.FAIL
    assert "variable $target" in check.findings[0].where


def test_panels_nested_in_collapsed_rows_are_checked(repo):
    data = _dashboard("row-v1", "Rows", GOOD_QUERY)
    data["panels"].append(
        {
            "title": "Collapsed row",
            "type": "row",
            "collapsed": True,
            "panels": [
                {
                    "title": "Hidden",
                    "datasource": {"uid": "influxdb"},
                    "targets": [
                        {"query": 'filter(fn:(r)=> r._measurement == "ghost")'}
                    ],
                }
            ],
        }
    )
    _write_dashboard(repo, "rows.json", data)
    check = run(repo)["panel-measurements-written"]
    assert check.status is Status.FAIL
    assert "ghost" in check.findings[0].render()


def test_catches_invalid_dashboard_json(repo):
    (repo.provisioning / "dashboards/overview/broken.json").write_text("{not json")
    check = run(repo)["dashboards-parse"]
    assert check.status is Status.FAIL


def test_flux_builtin_columns_are_not_treated_as_tags(repo):
    query = (
        'filter(fn:(r)=> r._measurement == "latency" and r._field == "median") '
        "|> sort(columns:[\"_time\"]) |> map(fn:(r)=> ({r with _value: r._value}))"
    )
    _write_dashboard(repo, "builtins.json", _dashboard("bi-v1", "Builtins", query))
    assert run(repo)["panel-tags-written"].status is Status.OK


# ---------------------------------------------------------------------------
# Reporting and CLI
# ---------------------------------------------------------------------------


def test_report_exit_code_and_rendering(repo):
    path = repo.datasources_dir / "clickhouse.yaml"
    data = yaml.safe_load(path.read_text())
    data["datasources"][0]["isDefault"] = True
    path.write_text(yaml.safe_dump(data))

    report = Report(static_checks.run_all(repo))
    assert report.failed is True
    assert report.exit_code == 1
    text = report.render_text()
    assert "[FAIL] one-default-datasource" in text
    payload = json.loads(report.render_json())
    assert payload["ok"] is False
    failed = [c for c in payload["checks"] if c["status"] == "fail"]
    assert failed and failed[0]["findings"]


def test_healthy_report_exits_zero(repo):
    report = Report(static_checks.run_all(repo))
    assert report.exit_code == 0
    assert "0 fail" in report.render_text()


def test_cli_runs_against_a_repo_root(repo, capsys):
    from doctor.__main__ import main

    code = main(["--repo-root", str(repo.root), "--json"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_missing_repo_root_is_skipped_not_crashed(tmp_path, capsys):
    from doctor.__main__ import main

    assert main(["--repo-root", str(tmp_path)]) == 0
    assert "wrong --repo-root" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Alerter env: module defaults vs deployed defaults
# ---------------------------------------------------------------------------


def _set_compose_env(repo, entries):
    path = repo.pro / "docker-compose.yml"
    data = yaml.safe_load(path.read_text())
    data["services"]["alerter"]["environment"] = entries
    path.write_text(yaml.safe_dump(data))


def test_alerter_env_defaults_match_on_a_healthy_repo(repo):
    assert run(repo)["alerter-env-defaults-match"].status is Status.OK


def test_compose_default_overriding_a_module_default_fails(repo):
    """THE bug: a flap fix raised DEFAULT_DOWN_WINDOW to 1200, but compose
    still pinned 900, so the deployed container never saw the fix."""
    _set_compose_env(
        repo,
        [
            "DOWN_WINDOW=${DOWN_WINDOW:-900}",
            "STALE_WINDOW=${STALE_WINDOW:-1200}",
            "OPENCLAW_CHANNEL=${OPENCLAW_CHANNEL:-telegram}",
        ],
    )
    check = run(repo)["alerter-env-defaults-match"]
    assert check.status is Status.FAIL
    rendered = " ".join(f.render() for f in check.findings)
    assert "DOWN_WINDOW" in rendered
    assert "900" in rendered and "1200" in rendered


def test_a_mismatched_string_default_also_fails(repo):
    _set_compose_env(repo, ["OPENCLAW_CHANNEL=${OPENCLAW_CHANNEL:-slack}"])
    check = run(repo)["alerter-env-defaults-match"]
    assert check.status is Status.FAIL
    assert "OPENCLAW_CHANNEL" in " ".join(f.render() for f in check.findings)


def test_numeric_defaults_compare_by_value_not_text(repo):
    """20.0 in Python and "20" in compose are the same setting."""
    (repo.alerter / "evaluator.py").write_text(
        ALERTER_SOURCE + "\nDEFAULT_HIGH_LOSS_PCT = 20.0\n"
        "def loss():\n    return _env_int('HIGH_LOSS_PCT', DEFAULT_HIGH_LOSS_PCT)\n"
    )
    _set_compose_env(repo, ["HIGH_LOSS_PCT=${HIGH_LOSS_PCT:-20}"])
    assert run(repo)["alerter-env-defaults-match"].status is Status.OK


def test_negative_defaults_are_compared_too(repo):
    """``-75.0`` is a UnaryOp in the AST, not a Constant. Before this the
    scanner skipped it, the pairing silently vanished, and a compose file
    pinning -70 against a module default of -75 passed as OK."""
    (repo.alerter / "evaluator.py").write_text(
        ALERTER_SOURCE + "\nDEFAULT_WIFI_WEAK_DBM = -75.0\n"
        "def weak():\n    return _env_int('WIFI_WEAK_DBM', DEFAULT_WIFI_WEAK_DBM)\n"
    )
    _set_compose_env(repo, ["WIFI_WEAK_DBM=${WIFI_WEAK_DBM:--75}"])
    assert run(repo)["alerter-env-defaults-match"].status is Status.OK
    _set_compose_env(repo, ["WIFI_WEAK_DBM=${WIFI_WEAK_DBM:--70}"])
    check = run(repo)["alerter-env-defaults-match"]
    assert check.status is Status.FAIL
    assert "WIFI_WEAK_DBM" in " ".join(f.render() for f in check.findings)



def test_env_without_a_compose_default_is_not_compared(repo):
    """`${VAR}` supplies no default, so there is nothing to disagree with."""
    _set_compose_env(repo, ["DOWN_WINDOW=${DOWN_WINDOW}"])
    assert run(repo)["alerter-env-defaults-match"].status is Status.OK


def test_a_literal_default_does_not_shadow_the_real_constant(repo):
    """An inlined literal must not knock a variable out of the comparison.

    The alerter logs its InfluxDB URL at startup with its own fallback. That
    literal usage is scanned alongside the constant-backed one, and when the
    literal won, INFLUX_URL quietly stopped being compared against Compose --
    the check silently doing less work while still reporting ok.
    """
    (repo.alerter / "logging_extra.py").write_text(
        "import os\n\n"
        "def banner():\n"
        "    return os.environ.get('DOWN_WINDOW', '900')\n"
    )
    check = run(repo)["alerter-env-defaults-match"]
    assert check.status is Status.OK, [f.render() for f in check.findings]
    assert "3 compose defaults" in check.summary


def test_missing_alerter_source_skips_rather_than_passing(repo):
    """An empty module must not read as 16 matching defaults."""
    (repo.alerter / "evaluator.py").unlink()
    assert run(repo)["alerter-env-defaults-match"].status is Status.SKIP


# ---------------------------------------------------------------------------
# Alerter env: discoverability
# ---------------------------------------------------------------------------


def test_alerter_env_declared_on_a_healthy_repo(repo):
    """ALERT_STATE_FILE is absent from compose and .env.template but present
    in the docs table, which is enough to find it."""
    assert run(repo)["alerter-env-declared"].status is Status.OK


def test_an_undocumented_env_var_warns(repo):
    (repo.alerter / "evaluator.py").write_text(
        ALERTER_SOURCE
        + "\ndef secret():\n    return os.environ.get('ALERT_SECRET_KNOB', 'x')\n"
    )
    check = run(repo)["alerter-env-declared"]
    assert check.status is Status.WARN
    assert "ALERT_SECRET_KNOB" in " ".join(f.render() for f in check.findings)


def test_documenting_it_anywhere_clears_the_warning(repo):
    (repo.alerter / "evaluator.py").write_text(
        ALERTER_SOURCE
        + "\ndef secret():\n    return os.environ.get('ALERT_SECRET_KNOB', 'x')\n"
    )
    (repo.pro / ".env.template").write_text(
        ALERTER_ENV_TEMPLATE + "ALERT_SECRET_KNOB=\n"
    )
    assert run(repo)["alerter-env-declared"].status is Status.OK


def test_a_warning_does_not_fail_the_run(repo):
    """Discoverability is a documentation gap, not a broken deployment."""
    (repo.alerter / "evaluator.py").write_text(
        ALERTER_SOURCE
        + "\ndef secret():\n    return os.environ.get('ALERT_SECRET_KNOB', 'x')\n"
    )
    assert Report(static_checks.run_all(repo)).exit_code == 0


# ---------------------------------------------------------------------------
# The real repository
# ---------------------------------------------------------------------------


def _real_repo_root() -> pathlib.Path | None:
    here = pathlib.Path(__file__).resolve()
    for candidate in here.parents:
        if (candidate / "shared/modules/grafana/provisioning").is_dir():
            return candidate
    return None


def test_this_repository_is_clean():
    """The checks must hold against the actual deployment, not just fixtures."""
    root = _real_repo_root()
    if root is None:  # pragma: no cover - running outside a checkout
        pytest.skip("not inside a smoking-pi checkout")
    report = Report(static_checks.run_all(static_checks.Repo(root)))
    assert report.exit_code == 0, textwrap.indent(report.render_text(), "  ")


def test_panel_ids_are_unique_in_every_dashboard():
    """A collapsed row keeps its panels nested: a new panel can take an id
    that one of them already has, and Grafana then drops one or opens the
    wrong one on viewPanel. The jitter chart nearly shipped as a second 27."""
    root = _real_repo_root()
    if root is None:  # pragma: no cover - running outside a checkout
        pytest.skip("not inside a smoking-pi checkout")
    provisioning = root / "shared/modules/grafana/provisioning"

    def ids(panels):
        for p in panels:
            if p.get("id") is not None:
                yield p["id"]
            yield from ids(p.get("panels", []))

    clashes = {}
    for path in sorted(provisioning.glob("dashboards*/**/*.json")):
        found = list(ids(json.loads(path.read_text()).get("panels", [])))
        repeated = sorted({i for i in found if found.count(i) > 1})
        if repeated:
            clashes[str(path.relative_to(root))] = repeated
    assert clashes == {}


# ---------------------------------------------------------------------------
# The MCP tool table
# ---------------------------------------------------------------------------


def test_mcp_tools_documented_on_a_healthy_repo(repo):
    check = run(repo)["mcp-tools-documented"]
    assert check.status is Status.OK
    assert "2 MCP tools" in check.summary


def test_a_tool_missing_from_the_table_fails(repo):
    """THE drift: the four alert-control tools existed for releases while the
    MCP server's own table still listed eleven."""
    (repo.root / "docs/mcp-server.md").write_text(
        MCP_DOC.replace(
            "| `mute_alerts(target, rule, hours)` | Stop sending alerts for a while |\n",
            "",
        )
    )
    check = run(repo)["mcp-tools-documented"]
    assert check.status is Status.FAIL
    assert "mute_alerts" in " ".join(f.render() for f in check.findings)


def test_a_table_row_for_a_tool_that_no_longer_exists_fails(repo):
    (repo.root / "docs/mcp-server.md").write_text(
        MCP_DOC + "| `get_chart(target, hours)` | A chart |\n"
    )
    check = run(repo)["mcp-tools-documented"]
    assert check.status is Status.FAIL
    assert "get_chart" in " ".join(f.render() for f in check.findings)


def test_plain_functions_are_not_treated_as_tools(repo):
    """Only @mcp.tool counts; the module's helpers are not a documentation gap.

    Asserted on the count, not on the summary text: the summary never names a
    tool, so `"not_a_tool" not in summary` would hold however the AST walk
    behaved. If the undecorated helper counted, the summary would say three.
    """
    check = run(repo)["mcp-tools-documented"]
    assert check.status is Status.OK
    assert check.summary.startswith("2 MCP tools")


def test_an_explicit_decorator_name_is_the_one_documented(repo):
    """@mcp.tool(name="x") advertises x; the table must match what a client
    sees, not what the function happens to be called."""
    (repo.root / "shared/modules/mcp-server/server.py").write_text(
        MCP_SERVER_SOURCE.replace(
            "@mcp.tool()\ndef list_targets",
            '@mcp.tool(name="list_monitored")\ndef list_targets',
        )
    )
    check = run(repo)["mcp-tools-documented"]
    assert check.status is Status.FAIL
    rendered = " ".join(f.render() for f in check.findings)
    assert "list_monitored" in rendered   # registered, undocumented
    assert "list_targets" in rendered     # documented, no longer registered


def test_a_table_that_yields_no_rows_fails_rather_than_skips(repo):
    """The worst case, and the one a skip would hide: a table deleted or
    reformatted past recognition leaves every tool undocumented, and a skip
    keeps the exit code at zero."""
    (repo.root / "docs/mcp-server.md").write_text("## Tools\n\nSee the code.\n")
    check = run(repo)["mcp-tools-documented"]
    assert check.status is Status.FAIL
    rendered = " ".join(f.render() for f in check.findings)
    assert "list_targets" in rendered and "mute_alerts" in rendered


def test_a_repo_without_the_doc_at_all_is_skipped(repo):
    (repo.root / "docs/mcp-server.md").unlink()
    assert run(repo)["mcp-tools-documented"].status is Status.SKIP


def test_a_repo_without_an_mcp_server_is_skipped(repo):
    (repo.root / "shared/modules/mcp-server/server.py").unlink()
    assert run(repo)["mcp-tools-documented"].status is Status.SKIP


def test_pivoted_fields_are_columns_not_tag_filters():
    """After pivot(columnKey: ["_field"]), r.loss reads the loss field --
    the dashboards' pings-aware "unreachable" overlay does exactly that."""
    from doctor import sources

    pivoted = (
        'from(bucket:"smokeping") |> filter(fn:(r)=> r.target == "x" and '
        '(r._field == "loss" or r._field == "pings")) '
        '|> pivot(rowKey:["_time"], columnKey:["_field"], valueColumn:"_value") '
        '|> map(fn:(r)=> ({ r with _value: r.loss * float(v: r.pings) }))'
    )
    assert sources.tag_refs_in(pivoted) == {"target"}
    # Without the pivot, r.loss is a tag filter that can never match.
    plain = 'from(bucket:"s") |> filter(fn:(r)=> r._field == "loss" and r.loss > 0)'
    assert sources.tag_refs_in(plain) == {"loss"}


def test_a_pivot_over_a_tag_makes_its_selected_values_columns():
    """pivot(columnKey: ["path"]) turns r.path == "cache" into the column
    r.cache -- the DNS wizard's cache-share panel reads it that way. A value
    the query never selected is still flagged."""
    from doctor import sources

    query = (
        'from(bucket:"s") |> filter(fn:(r)=> r._measurement == "dns_resolution" and '
        'r._field == "count" and (r.path == "cache" or r.path == "upstreams")) '
        '|> pivot(rowKey: ["_time"], columnKey: ["path"], valueColumn: "_value") '
        '|> map(fn:(r)=> ({ _value: float(v: r.cache) / float(v: r.cache + r.upstreams + r.other) }))'
    )
    assert sources.tag_refs_in(query) == {"path", "other"}


def test_a_field_named_before_the_pivot_is_still_a_tag_filter():
    from doctor import sources

    query = (
        'from(bucket:"s") |> filter(fn:(r)=> r.loss > 0 and '
        '(r._field == "loss" or r._field == "pings")) '
        '|> pivot(rowKey: ["_time"], columnKey: [ "_field" ], valueColumn: "_value") '
        '|> map(fn:(r)=> ({ r with _value: r.loss * float(v: r.pings) }))'
    )
    assert sources.tag_refs_in(query) == {"loss"}


# Two streams joined by a second pivot: the Overview's gateway cut windows
# split by whether the Pi's radio was deaf.
JOINED_QUERY = (
    'cut = from(bucket:"s") |> filter(fn:(r) => r._field == "loss") |> group() '
    '|> set(key:"_field", value:"cut")\n'
    'deaf = from(bucket:"s") |> filter(fn:(r) => r.interface != "" and '
    '(r._field == "rx_packets" or r._field == "uplink")) '
    '|> keep(columns:["_time","_field","_value","interface"]) '
    '|> pivot(rowKey:["_time"], columnKey:["_field"], valueColumn:"_value") '
    '|> filter(fn:(r) => r.uplink == 1 and r.rx_packets == 0) '
    '|> map(fn:(r) => ({_time: r._time, _value: 1})) |> set(key:"_field", value:"deaf")\n'
    'union(tables:[cut, deaf]) |> group() '
    '|> pivot(rowKey:["_time"], columnKey:["_field"], valueColumn:"_value") '
    '|> filter(fn:(r) => exists r.cut) '
    '|> map(fn:(r) => ({_value: r.cut, series: if exists r.deaf then "radio" else "link"}))'
)


def test_every_pivot_exempts_the_columns_it_makes():
    """The second pivot makes r.cut and r.deaf from set(key: "_field"); the
    first made r.uplink and r.rx_packets. None of them is a tag filter."""
    from doctor import sources

    assert sources.tag_refs_in(JOINED_QUERY) == {"interface"}
    # r.cut ahead of the pivot that makes it is still a tag filter.
    early = JOINED_QUERY.replace('|> group() |> set', '|> filter(fn:(r) => r.cut > 0) |> set', 1)
    assert sources.tag_refs_in(early) == {"interface", "cut"}


def test_columns_a_map_or_elapsed_computes_are_not_tag_filters():
    """The Upgrades annotation pairs each end with the start before it:
    map() makes s, difference() keeps it, elapsed() makes elapsed. Read
    after those calls they are columns; read before, still tag filters."""
    from doctor import sources

    query = (
        'from(bucket:"s") |> filter(fn:(r) => r._measurement == "upgrade") |> group() '
        '|> map(fn: (r) => ({_time: r._time, to_version: r.to_version, '
        's: if r.phase == "start" then 1 else 0})) '
        '|> difference(columns: ["s"], keepFirst: true) |> elapsed(unit: 1s) '
        '|> filter(fn: (r) => r.s == -1) '
        '|> map(fn: (r) => ({r with text: "Upgrade, " + r.to_version + string(v: r.elapsed)}))'
    )
    assert sources.tag_refs_in(query) == {"phase", "to_version"}
    early = query.replace('|> group()', '|> filter(fn:(r) => r.s == 1) |> group()', 1)
    assert sources.tag_refs_in(early) == {"phase", "to_version", "s"}
    renamed = query.replace("elapsed(unit: 1s)", 'elapsed(unit: 1s, columnName: "gap")')
    assert sources.tag_refs_in(renamed) == {"phase", "to_version", "elapsed"}
    # A key spelled inside a string is text, not a column the map made.
    quoted = query.replace('"Upgrade, "', '"Upgrade, foo: "') + ' |> filter(fn: (r) => r.foo == "x")'
    assert sources.tag_refs_in(quoted) == {"phase", "to_version", "foo"}


def test_columns_a_reduce_a_histogram_or_a_join_makes_are_not_tag_filters():
    """Internet Topology folds rows with reduce(), counts traces per hop with
    histogram() (its le bound) and names networks with join.left(), whose r
    is the right-hand stream's row. None of those is a tag filter; a column
    read before the call that makes it still is."""
    from doctor import sources

    query = (
        'a = from(bucket:"s") |> filter(fn:(r) => r._measurement == "path_hop" and r.ttl == "01") '
        '|> group(columns: ["asn"]) '
        '|> reduce(identity: {n: 0, which: ""}, fn: (r, accumulator) => ({n: accumulator.n + 1, '
        'which: accumulator.which + r.target})) |> group() |> map(fn: (r) => ({r with m: r.n}))\n'
        'b = from(bucket:"s") |> filter(fn:(r) => r._measurement == "path_trace") |> toFloat() '
        '|> histogram(bins: [1.0, 2.0]) |> map(fn: (r) => ({hop: r.le}))\n'
        'join.left(left: a, right: b, on: (l, r) => l.own == r.own, '
        'as: (l, r) => ({x: l.which, y: r.name})) |> filter(fn: (r) => r.y != "")'
    )
    assert sources.tag_refs_in(query) == {"ttl", "target"}
    early = query.replace('|> group(columns: ["asn"])', '|> filter(fn: (r) => r.n > 0)', 1)
    assert sources.tag_refs_in(early) == {"ttl", "target", "n"}
    unbounded = query.replace("|> toFloat()", "|> filter(fn: (r) => r.le > 0.0) |> toFloat()")
    assert sources.tag_refs_in(unbounded) == {"ttl", "target", "le"}
    # A stream written inline as a join's left: or right: is still read.
    inline = query.replace("join.left(left: a,", 'join.left(left: from(bucket:"s") '
                           '|> filter(fn: (r) => r.nope == "x"),')
    assert sources.tag_refs_in(inline) == {"ttl", "target", "nope"}


def test_a_joined_query_answers_with_a_number():
    """The deaf stream's keep() names a tag, but it shapes a join, not the
    answer; and _value: r.cut reads a pivoted field."""
    from doctor import sources

    assert not sources.shows_text(JOINED_QUERY)
    # The answer itself still counts when it is text.
    assert sources.shows_text(JOINED_QUERY + ' |> map(fn:(r) => ({_value: r.series}))')
    assert sources.shows_text(JOINED_QUERY + ' |> keep(columns:["series"])')


def test_a_stored_field_read_after_a_pivot_can_still_be_text():
    """The Overview's Public address (IPv4): ``ip`` is a string field picked
    with r._field == "ip"; only columns the query named with set() are
    taken for numbers (review of #338)."""
    from doctor import sources

    query = (
        'from(bucket:"s") |> filter(fn:(r) => r._measurement == "public_ip" and '
        '(r._field == "ip" or r._field == "asn")) '
        '|> pivot(rowKey:["_time"], columnKey:["_field"], valueColumn:"_value") '
        '|> map(fn:(r) => ({_time: r._time, _value: r.ip}))'
    )
    assert sources.shows_text(query)


def test_a_keep_above_a_multi_line_map_is_the_answer():
    """A formatted query whose last lines sit inside a map()'s brackets: the
    keep() above them is still the final statement's."""
    from doctor import sources

    query = (
        'from(bucket:"s") |> filter(fn:(r) => r._measurement == "wifi_link")\n'
        '  |> keep(columns:["_time","ssid"]) |> map(fn:(r) => ({\n'
        '      r with n: 1\n'
        '  }))'
    )
    assert sources.shows_text(query)


# ---------------------------------------------------------------------------
# text-stats-name-their-field
# ---------------------------------------------------------------------------


def _stat(title, query, fields=""):
    return {
        "type": "stat",
        "title": title,
        "datasource": {"uid": "influxdb"},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": fields}},
        "targets": [{"refId": "A", "query": query}],
    }


UPLINK_QUERY = (
    'from(bucket:"smokeping") |> range(start:-1h) '
    '|> filter(fn:(r) => r._measurement == "cpe_latency" and r._field == "median") '
    '|> map(fn:(r) => ({_time: r._time, _value: if r.target == "" then "no route" '
    'else r.target + " (" + r.protocol + ")"})) |> keep(columns:["_time","_value"])'
)
SSID_QUERY = (
    'from(bucket:"smokeping") |> range(start:-5m) '
    '|> filter(fn:(r) => r._measurement == "cpe_latency") '
    '|> group() |> last() |> keep(columns:["_time","target"])'
)


@pytest.mark.parametrize("query", [UPLINK_QUERY, SSID_QUERY])
def test_catches_a_text_stat_that_reduces_numbers_only(repo, query):
    """The Overview's first row and the Wi-Fi SSID/BSSID: the query answered,
    the stat showed noValue, because fields "" means numeric fields only."""
    data = _dashboard("text-v1", "Text", GOOD_QUERY)
    data["panels"] = [_stat("Uplink", query)]
    _write_dashboard(repo, "text.json", data)
    check = run(repo)["text-stats-name-their-field"]
    assert check.status is Status.FAIL
    assert "Uplink" in check.findings[0].render()


def test_a_text_stat_naming_its_field_passes(repo):
    data = _dashboard("text-v1", "Text", GOOD_QUERY)
    data["panels"] = [
        _stat("Uplink", UPLINK_QUERY, fields="/^Value$/"),
        _stat("SSID", SSID_QUERY, fields="/^ssid$/"),
    ]
    _write_dashboard(repo, "text.json", data)
    check = run(repo)["text-stats-name-their-field"]
    assert check.status is Status.OK


@pytest.mark.parametrize(
    "query",
    [
        # numbers: a scaled value, a count, a keep of value columns only
        'map(fn:(r) => ({r with _value: r._value * 1000.0}))',
        'group() |> count() |> keep(columns:["_value"])',
        'count() |> rename(columns:{_value:"ICMP ping"}) |> keep(columns:["ICMP ping"])',
        'map(fn:(r) => ({_time: r._time, _value: if r._value > 1.0 then 1.0 else 0.0}))',
        'map(fn:(r) => ({_time: r._time, _value: r.loss * 100.0}))',
        'map(fn:(r) => ({_time: r._time, _value: r.median / r.usual}))',
    ],
)
def test_numeric_stats_are_left_alone(repo, query):
    data = _dashboard("num-v1", "Num", GOOD_QUERY)
    data["panels"] = [_stat("Latency", 'filter(fn:(r)=> r._measurement == "latency") |> ' + query)]
    _write_dashboard(repo, "num.json", data)
    check = run(repo)["text-stats-name-their-field"]
    assert check.status is Status.OK


# ---------------------------------------------------------------------------
# overrides-match-a-series
# ---------------------------------------------------------------------------


def _timeseries(queries, overrides, display_name=None):
    defaults = {"displayName": display_name} if display_name else {}
    return {
        "type": "timeseries",
        "title": "Wi-Fi",
        "datasource": {"uid": "influxdb"},
        "fieldConfig": {"defaults": defaults, "overrides": overrides},
        "targets": [
            {"refId": chr(65 + i), "query": q} for i, q in enumerate(queries)
        ],
    }


FAILURES_QUERY = (
    'from(bucket:"smokeping") |> filter(fn:(r) => r._measurement == "cpe_latency" '
    'and r._field == "loss") |> derivative(unit: 1s) |> yield(name:"tx failed/s")'
)


def _override(matcher_id, options):
    return {"matcher": {"id": matcher_id, "options": options},
            "properties": [{"id": "custom.axisPlacement", "value": "right"}]}


def _yielding(name, before=""):
    return FAILURES_QUERY.replace(
        '|> yield(name:"tx failed/s")', f'{before}|> yield(name:"{name}")'
    )


def _run_one(repo, panel):
    data = _dashboard("ov-v1", "Ov", GOOD_QUERY)
    data["panels"] = [panel]
    _write_dashboard(repo, "ov.json", data)
    return run(repo)["overrides-match-a-series"]


def test_catches_an_override_on_a_yield_name(repo):
    """The CPE failures axis and six Wi-Fi Link overrides never applied."""
    panel = _timeseries([FAILURES_QUERY], [_override("byName", "tx failed/s")])
    check = _run_one(repo, panel)
    assert check.status is Status.FAIL
    assert "tx failed/s" in check.findings[0].render()


@pytest.mark.parametrize("name", ["name", "columns", "value", "every"])
def test_a_yield_named_like_a_flux_keyword_is_still_caught(repo, name):
    """Record keys are read inside ({...}) only, so fn:, columns:, value:
    elsewhere in the query do not count as series names."""
    panel = _timeseries([_yielding(name)], [_override("byName", name)])
    assert _run_one(repo, panel).status is Status.FAIL


@pytest.mark.parametrize(
    "panel",
    [
        # matched by query
        _timeseries([FAILURES_QUERY], [_override("byFrameRefID", "A")]),
        # a regex matcher is not a byName match
        _timeseries([FAILURES_QUERY], [_override("byRegexp", "tx failed/s")]),
        # names come from displayName, which the check cannot evaluate
        _timeseries([FAILURES_QUERY], [_override("byName", "tx failed/s")],
                    display_name="${__field.labels.series}"),
        # the yield name is also the field it selects ("max", "loss")
        _timeseries([_yielding("loss")], [_override("byName", "loss")]),
        # a set(key:"_field") names the series
        _timeseries([_yielding("p10", '|> set(key:"_field", value:"p10") ')],
                    [_override("byName", "p10")]),
        # a rename of _value names the series
        _timeseries([_yielding("ICMP", '|> rename(columns:{_value:"ICMP"}) ')],
                    [_override("byName", "ICMP")]),
        # a map record key names the series
        _timeseries([_yielding("Loss", '|> map(fn:(r) => ({Loss: r._value})) ')],
                    [_override("byName", "Loss")]),
    ],
)
def test_overrides_that_do_match_pass(repo, panel):
    assert _run_one(repo, panel).status is Status.OK


def test_patterns_compile_on_python_310():
    """The doctor runs on the host's python3 (3.10 on Ubuntu 22.04): a
    possessive quantifier or an atomic group (3.11+) made v2.15.7-rc.1's
    doctor crash on import there. No module-level pattern may use them."""
    import re

    from doctor import live_checks, sources

    py311_only = re.compile(r"(?<!\\)[*+?}]\+|\(\?>")
    for module in (sources, static_checks, live_checks):
        for name, value in vars(module).items():
            if isinstance(value, re.Pattern):
                assert not py311_only.search(value.pattern), (
                    f"{module.__name__}.{name} uses 3.11-only regex syntax"
                )


def test_exporter_vocabulary_reads_every_writer(tmp_path):
    from doctor.sources import exporter_vocabulary

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "x.py").write_text('from influxdb_client import Point\nPoint("first")\n')
    (b / "y.py").write_text('def f():\n    from influxdb_client import Point\n'
                            '    return Point("second").tag("service", "s")\n')
    vocab = exporter_vocabulary(a, b, tmp_path / "missing")
    assert vocab.measurements == {"first", "second"}
    assert "service" in vocab.tag_names


def test_exporter_vocabulary_reads_a_shell_line_protocol_writer(tmp_path):
    """The host watchdog records ``watchdog_event`` with printf and the
    database container's CLI, not a Point(): the Diagnostics dashboard
    charts it, so the doctor must know the measurement and its tag."""
    from doctor.sources import exporter_vocabulary

    a = tmp_path / "a"
    a.mkdir()
    (a / "x.py").write_text('from influxdb_client import Point\nPoint("first")\n')
    script = tmp_path / "watchdog.sh"
    script.write_text(
        "wd_record() {\n"
        "    printf 'watchdog_event,area=%s message=\"%s\" %s%09d\\n' "
        "\"$area\" \"$msg\" \"$(wd_now)\" 0 | influx write\n"
        "    printf 'not line protocol: %s\\n' \"$1\"\n"
        "    printf 'export FOO=%s\\n' \"$1\"\n"
        "    printf 'untagged field=%s\\n' \"$1\"\n"
        "}\n"
    )
    vocab = exporter_vocabulary(a, script, tmp_path / "missing.sh")
    assert vocab.measurements == {"first", "watchdog_event"}
    assert vocab.tag_names == {"area"}
    assert "watchdog.sh" in vocab.sources


# --- settings-schema ---------------------------------------------------------


def _template(repo, text):
    repo.env_template.write_text(text)
    return run(repo)["settings-schema"]


def test_settings_schema_passes_a_sectioned_typed_template(repo):
    r = _template(repo, "## General\n#: tz\nTZ=UTC\n## Secrets\n#: secret install\nPOSTGRES_PASSWORD=\n")
    assert r.status is Status.OK, r.summary


def test_settings_schema_catches_a_key_in_no_section(repo):
    r = _template(repo, "TZ=UTC\n")
    assert r.status is Status.FAIL
    assert "TZ is in no section" in r.findings[0].message


def test_settings_schema_catches_a_misspelled_type_and_a_bound_without_a_number_type(repo):
    r = _template(repo, "## A\n#: integer\nX=1\n#: bool min=1\nY=true\n")
    messages = " ".join(f.message for f in r.findings)
    assert "unknown word 'integer'" in messages
    assert "min=1 needs int or float" in messages


def test_settings_schema_catches_an_orphan_meta_line(repo):
    r = _template(repo, "## A\n#: int\n\nX=1\n")
    assert any("not directly above a key" in f.message for f in r.findings)


def test_settings_schema_wants_credentials_flagged(repo):
    r = _template(repo, "## A\nIPINFO_TOKEN=\nPOSTGRES_USER=smokeping\nCLICKHOUSE_HTTP_PORT=8123\n")
    messages = " ".join(f.message for f in r.findings)
    assert "IPINFO_TOKEN looks like a credential" in messages
    assert "POSTGRES_USER is fixed at install" in messages
    assert "CLICKHOUSE_HTTP_PORT" not in messages


def test_settings_schema_checks_the_template_value_against_its_type(repo):
    r = _template(repo, "## A\n#: bool\nDIGEST_ENABLED=yes\n#: enum:off|on\nNETMETER=off\n")
    assert [f.message for f in r.findings] == ["DIGEST_ENABLED=yes does not pass its own type"]


def test_settings_schema_checks_bounds_and_their_order(repo):
    r = _template(repo, "## A\n#: int min=5 max=1\nX=\n#: float gt=0 max=1\nY=0\n#: int min=60 allow=0\nZ=0\n")
    messages = [f.message for f in r.findings]
    assert "X: its lower bound 5 is above its max 1" in messages
    assert "Y=0 does not pass its own type" in messages
    assert not any(m.startswith("Z") for m in messages)


REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("edition", ["basic", "standard", "pro"])
def test_the_command_and_the_doctor_read_the_templates_the_same_way(edition):
    """cli/lib/config.sh's settings_table and sources.env_template_settings
    are two parsers of one format; the check is only worth something if
    they agree on every real template."""
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if not bash:
        pytest.skip("no bash")
    out = subprocess.run(
        [bash, "-c", '. cli/lib/config.sh; settings_table'],
        cwd=REPO_ROOT, env={"EDITION_DIR": f"editions/{edition}", "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, check=True,
    ).stdout
    shell = [line.split("\037")[:4] for line in out.splitlines()]
    settings, orphans = sources.env_template_settings(REPO_ROOT / f"editions/{edition}/.env.template")
    python = [[s.key, s.section or "", " ".join(s.meta), s.value] for s in settings]
    assert not orphans
    assert shell == python


def test_cli_dir_follows_the_command_when_the_root_has_no_cli(tmp_path, monkeypatch):
    """A package install has /opt/smoking-pi without cli/ and the command at
    /usr/lib/smoking-pi: the doctor must read the watchdog's writes from
    where the command says it runs, or every package install fails the
    measurement check on watchdog_event (the v2.40.0-rc.1 Release run)."""
    root = tmp_path / "opt"
    root.mkdir()
    elsewhere = tmp_path / "usr-lib-smoking-pi"
    (elsewhere / "lib").mkdir(parents=True)
    (elsewhere / "lib/watchdog.sh").write_text("#!/bin/sh\n")
    packaged = tmp_path / "packaged"
    monkeypatch.setattr(static_checks, "PACKAGED_CLI_DIR", packaged)
    monkeypatch.delenv("SMOKING_PI_CLI_DIR", raising=False)
    assert static_checks.Repo.cli_dir(root) == root / "cli"  # nothing found: the clone layout
    monkeypatch.setenv("SMOKING_PI_CLI_DIR", str(elsewhere))
    assert static_checks.Repo.cli_dir(root) == elsewhere
    assert static_checks.Repo(root).writers[-2:] == (
        elsewhere / "lib/watchdog.sh", elsewhere / "lib/lifecycle.sh")
    # The variable names a directory without the writer: fall through to the
    # packaged path when it has one, else to the clone layout.
    monkeypatch.setenv("SMOKING_PI_CLI_DIR", str(tmp_path / "wrong"))
    assert static_checks.Repo.cli_dir(root) == root / "cli"
    (packaged / "lib").mkdir(parents=True)
    (packaged / "lib/watchdog.sh").write_text("#!/bin/sh\n")
    assert static_checks.Repo.cli_dir(root) == packaged
    # A clone's own cli/ wins over the environment.
    (root / "cli/lib").mkdir(parents=True)
    (root / "cli/lib/watchdog.sh").write_text("#!/bin/sh\n")
    assert static_checks.Repo.cli_dir(root) == root / "cli"


# ---------------------------------------------------------------------------
# dashboard-definitions-match
# ---------------------------------------------------------------------------

_SHARED = {
    "cadence.py": "EVENT_LOST_PINGS = 1.5\n",
    "microcuts.py": "DEFAULT_LOSS_PCT = 50.0  # MICROCUT_LOSS_PCT\n",
    "definitions.py": "DEFAULT_WIFI_WEAK_DBM = -75.0  # WIFI_WEAK_DBM\n",
}


def _definitions_repo(tmp_path):
    common = tmp_path / "shared/modules/common"
    common.mkdir(parents=True, exist_ok=True)
    for name, text in _SHARED.items():
        (common / name).write_text(text)
    return static_checks.Repo(tmp_path)


def _panel_dashboard(tmp_path, panel, tree="dashboards"):
    data = {"uid": "x-v1", "title": "X", "panels": [panel]}
    return sources.Dashboard(tmp_path / "x.json", tree, data)


_EVENT_FLUX = ('from(bucket:"smokeping") |> filter(fn: (r) => r._field == "loss" '
               'or r._field == "pings") |> map(fn:(r)=> ({ r with _value: if not '
               'exists r._value then 0.0 else if r._value >= {bar} then 1.0 else 0.0 }))')
_EVENT_SQL = ("SELECT if(sum(least(packet_loss, 100.0) / 100.0 * coalesce(packets_sent, "
              "if(measurement_type = 'latency', 10, 5))) >= {bar}, 1.0, 0.0) as lossy")
_CUT_FLUX = ('from(bucket:"smokeping") |> filter(fn:(r) => r._measurement == '
             '"cpe_latency" and r._field == "loss" and r._value > {bar})')
_CUT_LINE = ('import "array"\narray.from(rows: [{_time: v.timeRangeStart, _value: {bar}}, '
             '{_time: v.timeRangeStop, _value: {bar}}]) |> set(key: "_field", '
             'value: "cut window (> 50 %)")')


@pytest.mark.parametrize("query, good, bad", [
    (_EVENT_FLUX, "1.5", "2.0"),
    (_EVENT_SQL, "1.5", "2"),
    (_CUT_FLUX, "50.0", "40.0"),
    (_CUT_LINE, "50.0", "60.0"),
])
def test_dashboard_literals_must_equal_the_shared_definitions(tmp_path, query, good, bad):
    """A panel restating a loss event, a cut window or its line with another
    number than common/ says is a panel every answer contradicts."""
    repo = _definitions_repo(tmp_path)

    def run(bar):
        panel = {"title": "P", "targets": [{"refId": "A", "query": query.replace("{bar}", bar)}]}
        return static_checks.check_dashboard_definitions_match(
            repo, [_panel_dashboard(tmp_path, panel)])

    assert run(good).status == Status.OK
    failed = run(bad)
    assert failed.status == Status.FAIL
    assert "in common/" in failed.findings[0].message


def test_a_watch_line_beside_the_cut_is_not_a_definition(tmp_path):
    repo = _definitions_repo(tmp_path)
    watch = _CUT_LINE.replace("{bar}", "30.0").replace("cut window (> 50 %)", "watch (≥ 30 %)")
    panel = {"title": "P", "targets": [{"refId": "D", "query": watch}]}
    out = static_checks.check_dashboard_definitions_match(
        repo, [_panel_dashboard(tmp_path, panel)])
    assert out.status == Status.OK


def test_signal_thresholds_must_include_the_weak_wifi_bar(tmp_path):
    repo = _definitions_repo(tmp_path)

    def run(steps):
        panel = {"title": "Signal",
                 "targets": [{"refId": "A", "query": 'r._field == "signal_dbm"'}],
                 "fieldConfig": {"defaults": {"thresholds": {"steps": [
                     {"color": "red", "value": None},
                     *({"color": "x", "value": v} for v in steps)]}}}}
        return static_checks.check_dashboard_definitions_match(
            repo, [_panel_dashboard(tmp_path, panel)])

    assert run([-75, -67]).status == Status.OK
    assert run([-80, -67]).status == Status.FAIL


_REAL_COMMON = pathlib.Path(__file__).resolve().parents[2] / "common"
_REAL_DASHBOARDS = (pathlib.Path(__file__).resolve().parents[2]
                    / "grafana/provisioning/dashboards")


def _deaf_repo(tmp_path):
    """A repo whose common/ is the real one: the deaf comparison loads
    microcuts.uplink_flux from it."""
    import shutil

    shutil.copytree(_REAL_COMMON, tmp_path / "shared/modules/common",
                    ignore=shutil.ignore_patterns("tests", "__pycache__"))
    return static_checks.Repo(tmp_path)


def _deaf_tile():
    with open(_REAL_DASHBOARDS / "Targets/target_detail.json") as fh:
        data = json.load(fh)
    return next(p for p in sources.iter_panels(sources.Dashboard(
        pathlib.Path("target_detail.json"), "dashboards", data))
        if p.get("title") == "Monitor deaf in range")


def test_the_deaf_tile_reads_microcuts_own_samples(tmp_path):
    """Target Detail's "Monitor deaf in range" counts the samples the
    alerter, the doctor and the inference service call deaf, not periods."""
    repo = _deaf_repo(tmp_path)
    tile = _deaf_tile()
    out = static_checks.check_dashboard_definitions_match(
        repo, [_panel_dashboard(tmp_path, tile)])
    assert out.status == Status.OK
    assert out.summary.startswith("1 dashboard literals")  # the tile was compared
    query = tile["targets"][0]["query"]
    assert "monitor_deaf" not in query.split("\nfrom(")[1]
    assert '"loss_incident"' not in query


@pytest.mark.parametrize("old, new", [
    # A looser deaf filter: a radio that heard something counted as deaf.
    ("r.rx_packets == 0 or r.associated == 0", "r.rx_packets <= 5 or r.associated == 0"),
    # The default route ignored: a spare radio's silence counted.
    ("r.uplink == 1 and", "r.uplink >= 0 and"),
    # Another field read as the counter.
    ('r._field == "rx_packets" or', 'r._field == "tx_packets" or'),
])
def test_a_deaf_tile_that_drifts_from_microcuts_fails(tmp_path, old, new):
    repo = _deaf_repo(tmp_path)
    tile = json.loads(json.dumps(_deaf_tile()))
    query = tile["targets"][0]["query"]
    assert old in query
    tile["targets"][0]["query"] = query.replace(old, new)
    if "r.rx_packets == 0" not in tile["targets"][0]["query"]:
        # Still recognizably a deaf count: keep the marker the check keys on,
        # spaced differently, which the check must not depend on.
        tile["targets"][0]["query"] += "\n// r.rx_packets==0"
    out = static_checks.check_dashboard_definitions_match(
        repo, [_panel_dashboard(tmp_path, tile)])
    assert out.status == Status.FAIL
    assert "uplink_flux" in out.findings[0].message


def test_a_deaf_panel_without_a_readable_common_fails(tmp_path):
    repo = _definitions_repo(tmp_path)  # microcuts.py without uplink_flux
    out = static_checks.check_dashboard_definitions_match(
        repo, [_panel_dashboard(tmp_path, _deaf_tile())])
    assert out.status == Status.FAIL
    assert "could not be read" in out.findings[0].message


def test_dashboard_definitions_skip_without_common(tmp_path):
    out = static_checks.check_dashboard_definitions_match(
        static_checks.Repo(tmp_path), [])
    assert out.status == Status.SKIP


# ---------------------------------------------------------------------------
# The service taxonomy
# ---------------------------------------------------------------------------

@pytest.fixture()
def taxonomy_repo(repo):
    """The synthetic repo, which carries config-manager's real taxonomy."""
    return repo


def _taxonomy(repo):
    path = repo.config_manager / "templates/taxonomy.yaml"
    return path, yaml.safe_load(path.read_text())


def test_service_taxonomy_skips_without_config_manager(repo):
    (repo.config_manager / "taxonomy.py").unlink()
    assert run(repo)["service-taxonomy"].status is Status.SKIP


def test_service_taxonomy_passes_on_the_shipped_files(taxonomy_repo):
    check = run(taxonomy_repo)["service-taxonomy"]
    assert check.status is Status.OK, check.findings
    assert "seed targets labeled" in check.summary


def test_a_rule_category_outside_the_vocabulary_fails(taxonomy_repo):
    path, data = _taxonomy(taxonomy_repo)
    data["rules"][0]["categories"] = ["news"]
    path.write_text(yaml.safe_dump(data))
    check = run(taxonomy_repo)["service-taxonomy"]
    assert check.status is Status.FAIL
    assert any("news is not in the vocabulary" in f.message for f in check.findings)


def test_a_seed_target_without_a_rule_fails(taxonomy_repo):
    path, data = _taxonomy(taxonomy_repo)
    data["rules"] = [r for r in data["rules"]
                     if r["match"] != {"host_suffix": ["nytimes.com"]}]
    path.write_text(yaml.safe_dump(data))
    check = run(taxonomy_repo)["service-taxonomy"]
    assert check.status is Status.FAIL
    assert any("seed target NYT" in f.message for f in check.findings)


# ---------------------------------------------------------------------------
# influxdb-query-limits
# ---------------------------------------------------------------------------


def _limits(repo):
    return static_checks.check_influxdb_query_limits(repo)


def _edit_compose(repo, edit):
    data = yaml.safe_load(repo.compose.read_text())
    edit(data["services"]["influxdb"]["environment"])
    repo.compose.write_text(yaml.safe_dump(data))


def test_query_limits_pass_on_the_real_repository():
    result = static_checks.check_influxdb_query_limits(static_checks.Repo(REPO_ROOT))
    assert result.status is Status.OK, result.findings


def test_query_limits_missing_from_compose_fail(repo):
    _edit_compose(repo, lambda env: env.pop("INFLUXD_QUERY_MEMORY_BYTES"))
    result = _limits(repo)
    assert result.status is Status.FAIL
    assert "INFLUXD_QUERY_MEMORY_BYTES" in result.findings[0].message


def test_query_limit_default_must_match_the_template(repo):
    _edit_compose(repo, lambda env: env.update(
        INFLUXD_QUERY_CONCURRENCY="${INFLUXD_QUERY_CONCURRENCY:-8}"))
    result = _limits(repo)
    assert result.status is Status.FAIL
    assert "the template says '4', the compose file 8" in result.findings[0].message


def test_query_limit_setting_must_be_declared(repo):
    text = repo.env_template.read_text().replace(
        "#: int min=1\nINFLUXD_QUERY_QUEUE_SIZE=1024\n", "")
    repo.env_template.write_text(text)
    result = _limits(repo)
    assert result.status is Status.FAIL
    assert "does not declare it" in result.findings[0].message


def test_defaults_influxd_would_refuse_fail(repo):
    # 4 at once x 128 MiB reserved each is above a 256 MiB total.
    _edit_compose(repo, lambda env: env.update(INFLUXD_QUERY_INITIAL_MEMORY_BYTES=134217728))
    messages = [f.message for f in _limits(repo).findings]
    assert any("refuse to start with the defaults" in m for m in messages)


def test_concurrency_ceiling_matches_the_live_check(repo):
    # config set could write 128 at once: 128 x 4 MiB is above 256 MiB.
    text = repo.env_template.read_text().replace("#: int min=1 max=16\n", "#: int min=1 max=128\n")
    repo.env_template.write_text(text)
    messages = [f.message for f in _limits(repo).findings]
    assert any("max=128 differs" in m for m in messages)


def test_schema_bounds_influxd_would_refuse_fail(repo, monkeypatch):
    from doctor import influx_limits

    monkeypatch.setattr(influx_limits, "MAX_CONCURRENCY", 128)
    text = repo.env_template.read_text().replace("#: int min=1 max=16\n", "#: int min=1 max=128\n")
    repo.env_template.write_text(text)
    messages = [f.message for f in _limits(repo).findings]
    assert any("concurrency up to 128" in m for m in messages)


def test_unbounded_concurrency_fails(repo):
    text = repo.env_template.read_text().replace("#: int min=1 max=16\n", "#: int min=1\n")
    repo.env_template.write_text(text)
    messages = [f.message for f in _limits(repo).findings]
    assert any("needs a max=" in m for m in messages)


def test_no_influxdb_service_skips(repo):
    data = yaml.safe_load(repo.compose.read_text())
    del data["services"]["influxdb"]
    repo.compose.write_text(yaml.safe_dump(data))
    assert _limits(repo).status is Status.SKIP


@pytest.mark.parametrize("args, problem", [
    ((134217728, 268435456, 4194304, 4, 1024), None),
    ((0, 0, 0, 4, 1024), None),
    ((134217728, 268435456, 0, 4, 1024), "under concurrency"),
    ((134217728, 268435456, 4194304, 0, 1024), "unlimited queue"),
    ((134217728, 0, 4194304, 4, 0), "queue of at least 1"),
])
def test_controller_problem_follows_influxd(args, problem):
    from doctor import influx_limits

    found = influx_limits.controller_problem(*args)
    assert (found is None) if problem is None else (problem in found)
