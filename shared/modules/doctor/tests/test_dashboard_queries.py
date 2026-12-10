"""Tests for dashboard-queries-run.

Grafana is a fake answering from a dict, so nothing reaches the network.
Each failure the check exists for is shown to fire: a panel whose query
errors, a variable that errors or offers nothing, a dead link, a repository
dashboard Grafana does not provision.
"""

from __future__ import annotations

import json
import pathlib
import tempfile

import pytest

from doctor import dashboard_queries as dq
from doctor.report import Status


def _frame(values):
    return {"schema": {"fields": [{"name": "_value"}]}, "data": {"values": [values]}}


class FakeGrafana:
    """Dashboards by uid; ds/query answered by the first matching substring."""

    def __init__(self, dashboards, answers=None, user_uids=()):
        self.dashboards = dashboards
        self.answers = answers or {}
        self.user_uids = set(user_uids)
        self.calls: list[tuple[str, str, dict | None]] = []
        self.queries: list[str] = []
        self.sent: list[dict] = []
        self.no_datasources = False
        self.search_status = 200

    def request(self, method, path, body=None, timeout=10.0):
        self.calls.append((method, path, body))
        if path.startswith("/api/search"):
            if self.search_status != 200:
                return self.search_status, {"message": "nope"}
            return 200, [{"uid": uid, "title": d.get("title")}
                         for uid, d in self.dashboards.items()]
        if path == "/api/datasources":
            if self.no_datasources:
                return 500, None
            return 200, [{"uid": "clickhouse", "name": "ClickHouse",
                          "type": "grafana-clickhouse-datasource"},{"uid": "influxdb", "name": "InfluxDB", "type": "influxdb",
                          "isDefault": True}]
        if path.startswith("/api/dashboards/uid/"):
            uid = path.rsplit("/", 1)[1]
            return 200, {"dashboard": self.dashboards[uid],
                         "meta": {"provisioned": uid not in self.user_uids}}
        if path == "/api/ds/query":
            query = body["queries"][0]
            self.sent.append(query)
            text = query.get("query") or query.get("rawSql") or ""
            self.queries.append(text)
            ref = query["refId"]
            for needle, answer in self.answers.items():
                if needle in text:
                    if answer == "timeout":
                        raise dq.Timeout()
                    if answer == "down":
                        raise dq.Unreachable()
                    if answer == "html":
                        return 502, None
                    if isinstance(answer, str):
                        return 400, {"results": {ref: {"error": answer, "status": 400}}}
                    return 200, {"results": {ref: {"frames": [_frame(answer)]}}}
            return 200, {"results": {ref: {"frames": [_frame([1.0])]}}}
        return 404, None


def _panel(title, query, **extra):
    return {"type": "timeseries", "title": title, "datasource": {"uid": "influxdb"},
            "targets": [{"refId": "A", "query": query}], **extra}


def _dash(uid, panels=(), variables=(), annotations=(), **extra):
    return {"uid": uid, "title": uid.title(), "time": {"from": "now-6h", "to": "now"},
            "panels": list(panels), "templating": {"list": list(variables)},
            "annotations": {"list": list(annotations)}, **extra}


# A sysfs with a wireless interface: the tests that are not about Wi-Fi
# never depend on the machine they run on, and send no history query.
_WIFI_SYS_NET = pathlib.Path(tempfile.mkdtemp()) / "net"
(_WIFI_SYS_NET / "wlan0" / "phy80211").mkdir(parents=True)


def _run(grafana, **kwargs):
    kwargs.setdefault("timezone", "America/Chicago")
    kwargs.setdefault("sys_net", _WIFI_SYS_NET)
    return dq.check_dashboard_queries_run(grafana=grafana, **kwargs)


def test_a_healthy_grafana_passes_and_states_its_time():
    g = FakeGrafana({"a": _dash("a", [_panel("Latency", "from(bucket)")])})
    res = _run(g)
    assert res.status is Status.OK, res.findings
    assert "1 provisioned dashboards, 1 queries in" in res.summary
    assert res.summary.split(" in ")[1].split(" ")[1] == "s"


def test_a_query_limit_refusal_is_named_as_one():
    """Refused by InfluxDB's query limits: a FAIL that says so and what to
    do, not "query fails", and nothing like an empty panel."""
    g = FakeGrafana({"y": _dash("y", [_panel("A year", "year query")])},
                    {"year query": "memory allocation limit reached: limit 134217728 "
                                   "bytes, allocated: 134000000, wanted: 400000"})
    res = _run(g)
    assert res.status is Status.FAIL
    message = res.findings[0].message
    assert "refused by InfluxDB's query limits" in message
    assert "INFLUXD_QUERY_MEMORY_BYTES" in message and "query fails" not in message
    assert "empty" not in res.summary


def test_an_erroring_panel_fails_with_grafanas_message():
    g = FakeGrafana({"w": _dash("w", [_panel("Top services", "pivot cdn")])},
                    {"pivot cdn": "pivot: specified row key column does not exist: cdn"})
    res = _run(g)
    assert res.status is Status.FAIL
    assert "'Top services' (A): query fails: pivot: specified row key column" \
        in res.findings[0].message
    assert res.findings[0].where == "W"


def test_an_empty_variable_fails():
    var = {"type": "query", "name": "cpe", "datasource": {"uid": "influxdb"},
           "query": "tagValues cpe"}
    g = FakeGrafana({"c": _dash("c", [_panel("RTT", "r.cpe == \"${cpe}\"")], [var])},
                    {"tagValues cpe": []})
    res = _run(g)
    assert res.status is Status.FAIL
    assert "variable $cpe offers no value in now-6h to now" in res.findings[0].message


def test_a_variable_whose_query_errors_fails():
    var = {"type": "query", "name": "t", "datasource": {"uid": "influxdb"},
           "query": "broken var"}
    g = FakeGrafana({"c": _dash("c", [], [var])}, {"broken var": "compile error"})
    res = _run(g)
    assert res.status is Status.FAIL
    assert "variable $t: query fails: compile error" in res.findings[0].message


def test_an_empty_panel_warns_and_is_listed():
    g = FakeGrafana({"a": _dash("a", [_panel("IPv6", "v6 only"), _panel("v4", "v4")])},
                    {"v6 only": []})
    res = _run(g)
    assert res.status is Status.WARN
    assert "1 empty panel(s)" in res.summary
    assert "'IPv6'" in res.findings[0].message
    assert "'v4'" not in res.findings[0].message


def test_collapsed_row_and_no_value_panels_are_not_warned():
    row = {"type": "row", "title": "Driver extras", "collapsed": True,
           "panels": [_panel("Noise", "noise")]}
    quiet = _panel("Changes", "changes",
                   fieldConfig={"defaults": {"noValue": "No change in range"}})
    g = FakeGrafana({"a": _dash("a", [row, quiet])}, {"noise": [], "changes": []})
    res = _run(g)
    assert res.status is Status.OK, res.findings
    # Still run: an error inside a collapsed row is still an error.
    assert "noise" in g.queries


def test_an_error_inside_a_collapsed_row_still_fails():
    row = {"type": "row", "collapsed": True, "panels": [_panel("Noise", "noise")]}
    g = FakeGrafana({"a": _dash("a", [row])}, {"noise": "runtime error"})
    assert _run(g).status is Status.FAIL


def test_user_dashboards_are_skipped_and_counted():
    g = FakeGrafana({"mine": _dash("mine", [_panel("X", "user query")]),
                     "a": _dash("a", [_panel("Y", "ours")])},
                    {"user query": "would fail"}, user_uids={"mine"})
    res = _run(g)
    assert res.status is Status.OK, res.findings
    assert "1 user dashboard(s) skipped" in res.summary
    assert "user query" not in g.queries


def test_a_timeout_is_reported_not_raised():
    g = FakeGrafana({"a": _dash("a", [_panel("Slow", "slow"), _panel("Fast", "fast")])},
                    {"slow": "timeout"})
    res = _run(g)
    assert res.status is Status.WARN
    assert "'Slow' (A): no answer in 10 s" in res.findings[0].message
    assert "fast" in g.queries  # the next query still ran


def test_the_budget_stops_the_run_with_a_warning():
    ticks = iter(range(0, 1000, 50))
    g = FakeGrafana({"a": _dash("a", [_panel(f"P{i}", f"q{i}") for i in range(10)])})
    res = _run(g, clock=lambda: next(ticks), budget=120)
    assert res.status is Status.WARN
    assert any("stopped at the 120 s budget" in f.message for f in res.findings)
    assert len(g.queries) < 10


def test_a_dead_dashboard_link_fails():
    panel = _panel("Go", "q", links=[{"url": "/d/gone-v1/x?${__url_time_range}"}])
    g = FakeGrafana({"a": _dash("a", [panel]),
                     "b": _dash("b", links=[{"url": "/d/a/y"}])})
    res = _run(g)
    assert res.status is Status.FAIL
    assert [f.message for f in res.findings] == [
        "links to /d/gone-v1, which this Grafana does not have"]


class Repo:
    def __init__(self, root):
        self.root = pathlib.Path(root)
        self.provisioning = self.root / "shared/modules/grafana/provisioning"


def _repo_with(tmp_path, tree, uids):
    repo = Repo(tmp_path)
    for uid in uids:
        path = repo.provisioning / tree / "Folder" / f"{uid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"uid": uid}))
    return repo


def test_a_repo_dashboard_grafana_does_not_provision_fails(tmp_path):
    repo = _repo_with(tmp_path, "dashboards", ["a", "new-v1"])
    _repo_with(tmp_path, "dashboards-clickhouse", ["ch-only"])
    g = FakeGrafana({"a": _dash("a", [_panel("P", "q")])})
    res = _run(g, repo=repo)
    assert res.status is Status.FAIL
    assert [f.message.split(" is not")[0] for f in res.findings] == [
        "dashboards/Folder/new-v1.json (uid new-v1)"]


def test_clickhouse_mode_compares_the_clickhouse_tree(tmp_path):
    repo = _repo_with(tmp_path, "dashboards", ["influx-only"])
    _repo_with(tmp_path, "dashboards-clickhouse", ["a"])
    env = tmp_path / "env"
    env.write_text("TSDB_TYPE=clickhouse\n")
    res = _run(FakeGrafana({"a": _dash("a", [_panel("P", "q")])}), repo=repo, env_file=env)
    assert res.status is Status.OK, res.findings


def test_variables_substitute_in_every_syntax():
    var = {"type": "query", "name": "target", "datasource": {"uid": "influxdb"},
           "query": "list targets", "current": {"value": "Netflix"}}
    query = ('a="${target}" b="[[target]]" c="$target" d=${target:sqlstring} '
             'e=${target:queryparam} tz=${__timezone} f=$__from u=${unknown}')
    g = FakeGrafana({"a": _dash("a", [_panel("P", query)], [var])},
                    {"list targets": ["Google", "O'Neil"]})
    _run(g, now=lambda: 1_000_000)
    sent = g.queries[-1]
    # The saved value is gone, so the first offered one is used, as on open.
    assert ('a="Google" b="Google" c="Google" d=\'Google\' e=var-target=Google '
            'tz=America/Chicago f=978400000 u=${unknown}') == sent


def test_the_saved_value_is_kept_when_still_offered():
    var = {"type": "query", "name": "cpe", "datasource": {"uid": "influxdb"},
           "query": "list cpe", "current": {"value": "10.0.0.1"}}
    g = FakeGrafana({"a": _dash("a", [_panel("P", "x=${cpe:sqlstring}")], [var])},
                    {"list cpe": ["10.0.0.9", "O'Neil", "10.0.0.1"]})
    _run(g)
    assert g.queries[-1] == "x='10.0.0.1'"


def test_chained_variables_see_the_earlier_value():
    first = {"type": "query", "name": "category", "datasource": {"uid": "influxdb"},
             "query": "list categories"}
    second = {"type": "query", "name": "target", "datasource": {"uid": "influxdb"},
              "query": "targets in ${category}"}
    g = FakeGrafana({"a": _dash("a", [], [first, second])},
                    {"list categories": ["topsites"], "targets in": ["Google"]})
    _run(g)
    assert "targets in topsites" in g.queries


def test_annotations_run_and_their_errors_fail():
    anno = {"name": "Uplink changed", "enable": True, "datasource": {"uid": "influxdb"},
            "target": {"refId": "Anno", "query": "host_uplink"}}
    builtin = {"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
               "name": "Annotations & Alerts"}
    g = FakeGrafana({"a": _dash("a", annotations=[builtin, anno])},
                    {"host_uplink": "error in pivot"})
    res = _run(g)
    assert res.status is Status.FAIL
    assert "annotation 'Uplink changed': query fails" in res.findings[0].message


def test_nothing_but_reads_and_ds_queries():
    g = FakeGrafana({"a": _dash("a", [_panel("P", "q")])})
    _run(g)
    assert {m for m, p, _ in g.calls if p != "/api/ds/query"} == {"GET"}
    assert {m for m, p, _ in g.calls if p == "/api/ds/query"} == {"POST"}


class FakeDocker:
    def __init__(self, present=True, grafana="pro-grafana-1"):
        self.present, self.grafana = present, grafana

    def available(self):
        return self.present

    def container_for_service(self, service):
        return self.grafana if service == "grafana" else None


@pytest.mark.parametrize("docker, env, why", [
    (FakeDocker(present=False), "GF_SECURITY_ADMIN_PASSWORD=x\n", "docker is not"),
    (FakeDocker(grafana=None), "GF_SECURITY_ADMIN_PASSWORD=x\n", "no Grafana here"),
    (FakeDocker(), "GF_SECURITY_ADMIN_PASSWORD=\n", "no GF_SECURITY_ADMIN_PASSWORD"),
    (FakeDocker(), None, "cannot read"),
])
def test_skips_cleanly(tmp_path, docker, env, why):
    path = tmp_path / "env"
    if env is not None:
        path.write_text(env)
    res = dq.check_dashboard_queries_run(docker=docker, env_file=path)
    assert res.status is Status.SKIP
    assert why in res.summary


def test_grafana_not_answering_skips():
    class Down:
        def request(self, *a, **k):
            raise dq.Unreachable()

    res = _run(Down())
    assert res.status is Status.SKIP
    assert "not answering" in res.summary


def test_the_env_file_is_read_like_env_get(tmp_path):
    path = tmp_path / "env"
    path.write_text("# c\nGF_SECURITY_ADMIN_PASSWORD='a=b'\nGF_SECURITY_ADMIN_USER=\"ops\"\n")
    env = dq.read_env_file(path)
    assert env["GF_SECURITY_ADMIN_PASSWORD"] == "a=b"
    assert env["GF_SECURITY_ADMIN_USER"] == "ops"


def test_relative_ranges():
    now = 10_000_000_000
    assert dq._epoch_ms("now", now) == now
    assert dq._epoch_ms("now-24h", now) == now - 86_400_000
    assert dq._epoch_ms("now-7d", now) == now - 7 * 86_400_000


def test_the_interval_is_whole_seconds():
    # v.windowPeriod: 86.4 s reached Flux as `1m26.4s` and failed to compile.
    g = FakeGrafana({"a": dict(_dash("a", [_panel("P", "q")]),
                               time={"from": "now-24h", "to": "now"})})
    _run(g)
    sent = next(b for m, p, b in g.calls if p == "/api/ds/query")["queries"][0]
    assert sent["intervalMs"] % 1000 == 0
    assert sent["intervalMs"] == 86_000


def test_a_panel_s_max_data_points_widens_its_windows_as_grafana_does():
    # The DNS Wizard's median panel caps its points so a long range runs in
    # wide windows; run with the default 1000 it was measured at windows no
    # browser sends, and refused on a 247-target Pi (v2.67.0).
    g = FakeGrafana({"a": dict(_dash("a", [_panel("Capped", "capped", maxDataPoints=500),
                                           _panel("Plain", "plain")]),
                               time={"from": "now-7d", "to": "now"})})
    _run(g)
    capped, plain = g.sent
    assert capped["maxDataPoints"] == 500
    assert capped["intervalMs"] == 1_209_000  # 7 d / 500, whole seconds
    assert plain["maxDataPoints"] == dq.MAX_DATA_POINTS
    assert plain["intervalMs"] == 604_000


def test_a_panel_s_min_interval_is_a_floor():
    g = FakeGrafana({"a": dict(_dash("a", [_panel("Floor", "floor", interval="5m"),
                                           _panel("Odd", "odd", interval="$__auto")]),
                               time={"from": "now-24h", "to": "now"})})
    _run(g)
    floor, odd = g.sent
    assert floor["intervalMs"] == 300_000  # 24 h / 1000 = 86 s < 5 min
    assert odd["intervalMs"] == 86_000  # not a duration: the default


def test_grafana_going_away_mid_run_is_a_warning_not_a_crash():
    g = FakeGrafana({"a": _dash("a", [_panel("P1", "first"), _panel("P2", "dies")]),
                     "b": _dash("b", [_panel("P3", "never")])},
                    {"dies": "down"})
    res = _run(g)
    assert res.status is Status.WARN
    assert any("Grafana stopped answering after 2 queries: 2 dashboard(s) not fully"
               in f.message for f in res.findings)
    assert "never" not in g.queries


def test_a_non_json_5xx_is_a_failure_with_its_status():
    g = FakeGrafana({"a": _dash("a", [_panel("P", "proxy")])}, {"proxy": "html"})
    res = _run(g)
    assert res.status is Status.FAIL
    assert "query fails: HTTP 502" in res.findings[0].message


def test_a_variable_that_times_out_warns_and_skips_its_panels():
    var = {"type": "query", "name": "cpe", "datasource": {"uid": "influxdb"},
           "query": "slow var"}
    g = FakeGrafana({"c": _dash("c", [_panel("Uses", "x=${cpe}"),
                                      _panel("Free", "no var")], [var])},
                    {"slow var": "timeout"})
    res = _run(g)
    assert res.status is Status.WARN
    assert [f.message for f in res.findings] == ["variable $cpe: no answer in 10 s"]
    assert "no var" in g.queries
    assert not any("${cpe}" in q for q in g.queries)


def test_an_empty_variable_is_one_failure_not_one_per_panel():
    var = {"type": "query", "name": "cpe", "datasource": {"uid": "influxdb"},
           "query": "tagValues cpe"}
    panels = [_panel(f"P{i}", "r.cpe == \"[[cpe]]\"") for i in range(5)]
    g = FakeGrafana({"c": _dash("c", panels, [var])}, {"tagValues cpe": []})
    res = _run(g)
    assert len(res.findings) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_refused_credentials_warn(status):
    g = FakeGrafana({})
    g.search_status = status
    res = _run(g)
    assert res.status is Status.WARN
    assert "refused the admin credentials" in res.summary


def test_a_failing_search_skips():
    g = FakeGrafana({})
    g.search_status = 500
    assert _run(g).status is Status.SKIP


def test_no_provisioned_dashboard_warns():
    res = _run(FakeGrafana({}))
    assert res.status is Status.WARN
    assert "provisions no dashboard" in res.findings[0].message


def test_an_unreadable_datasource_list_is_said():
    g = FakeGrafana({"a": _dash("a", [{"type": "stat", "title": "Default",
                                       "targets": [{"refId": "A", "query": "q"}]}])})
    g.no_datasources = True
    res = _run(g)
    assert res.status is Status.WARN
    assert any("could not read Grafana's datasource list" in f.message for f in res.findings)


def test_mixed_panels_use_each_targets_datasource():
    panel = {"type": "timeseries", "title": "Mixed",
             "datasource": {"uid": "-- Mixed --"},
             "targets": [{"refId": "A", "query": "a", "datasource": {"uid": "influxdb"}},
                         {"refId": "B", "rawSql": "b", "datasource": {"uid": "clickhouse"}}]}
    g = FakeGrafana({"a": _dash("a", [panel])})
    _run(g)
    assert [q["datasource"]["uid"] for q in g.sent] == ["influxdb", "clickhouse"]


def test_a_clickhouse_variable_is_sent_as_the_plugin_expects():
    var = {"type": "query", "name": "t", "datasource": {"uid": "clickhouse"},
           "query": "SELECT DISTINCT target"}
    g = FakeGrafana({"a": _dash("a", [], [var])})
    _run(g)
    assert g.sent[0]["format"] == 1 and g.sent[0]["queryType"] == "sql"
    assert g.sent[0]["rawSql"] == "SELECT DISTINCT target"


def test_a_variable_whose_query_is_not_text_does_not_crash():
    var = {"type": "query", "name": "t", "datasource": {"uid": "influxdb"},
           "query": {"query": {"nested": True}}}
    res = _run(FakeGrafana({"a": _dash("a", [_panel("P", "x")], [var])}))
    assert res.status is Status.WARN
    assert "not text" in res.findings[0].message


def test_an_unexpected_exception_is_contained():
    class Broken(FakeGrafana):
        def request(self, method, path, body=None, timeout=10.0):
            if path == "/api/ds/query":
                raise RuntimeError("boom")
            return super().request(method, path, body, timeout)

    res = _run(Broken({"a": _dash("a", [_panel("P", "q")])}))
    assert res.status is Status.WARN
    assert "RuntimeError" in res.findings[0].message


def test_prose_and_other_sites_are_not_dashboard_links():
    panel = _panel("P", "q", description="see docs.google.com/d/abc or read/d/x",
                   links=[{"url": "/d-solo/gone/x"}])
    res = _run(FakeGrafana({"a": _dash("a", [panel])}))
    assert [f.message for f in res.findings] == [
        "links to /d/gone, which this Grafana does not have"]


def test_multi_value_formats_keep_their_shape():
    assert dq.substitute("${x:json}", {"x": "a"}, {"x"}) == '["a"]'
    assert dq.substitute("${x:regex}", {"x": "a.b"}, {"x"}) == "(a\\.b)"
    assert dq.substitute("${x:json}", {"x": "a"}) == '"a"'


def test_a_custom_all_value_is_sent_as_written_in_any_format():
    """Grafana does not format a custom all value: ``${x:regex}`` on "All"
    with allValue ``.*`` sends ``.*``. Escaped like a value, it put
    ``\\.\\*`` inside a Flux string and every Internet Topology panel
    failed to compile here (v2.49.0-rc.1) while the browser drew them."""
    every = dq.AllValue(".*")
    assert dq.substitute('"^(?i)(${x:regex})$"', {"x": every}, {"x"}) == '"^(?i)(.*)$"'
    assert dq.substitute("${x:pipe} ${x:json} ${x}", {"x": every}, {"x"}) == ".* .* .*"
    assert dq.substitute("${x:text}", {"x": every}, {"x"}) == "All"
    assert dq.substitute("${x:percentencode}", {"x": every}, {"x"}) == ".%2A"
    for fmt in ("sqlstring", "queryparam", "doublequote", "singlequote", "glob", "csv"):
        assert dq.substitute("${x:" + fmt + "}", {"x": every}, {"x"}) == ".*", fmt


def test_a_picked_value_is_regex_escaped_as_grafana_does():
    # Grafana escapes \ ^ $ * + ? . ( ) | [ ] { } / only: a dash or a space stays.
    assert dq.substitute("${x:regex}", {"x": "a-b c/d.e"}) == "a-b c\\/d\\.e"


def test_an_all_value_feeds_the_next_variable_and_a_custom_one():
    target = {"type": "query", "name": "target", "datasource": {"uid": "influxdb"},
              "query": "list targets", "multi": True, "includeAll": True,
              "allValue": ".*", "current": {"value": ["$__all"]}}
    chained = {"type": "query", "name": "hop", "datasource": {"uid": "influxdb"},
               "query": 'hops of "${target:regex}"', "current": {"value": "1"}}
    custom = {"type": "custom", "name": "kind", "query": "cdn,transit", "includeAll": True,
              "allValue": "any", "current": {"value": "$__all"}}
    g = FakeGrafana({"a": _dash("a", [_panel("P", '"${target:regex}" ${hop} ${kind}')],
                                [target, chained, custom])},
                    {"list targets": ["Google"], "hops of": ["1"]})
    res = _run(g)
    assert res.status is Status.OK, res.findings
    assert 'hops of ".*"' in g.queries
    assert g.queries[-1] == '".*" 1 any'


def test_regex_all_value_reaches_the_query_unescaped():
    target = {"type": "query", "name": "target", "datasource": {"uid": "influxdb"},
              "query": "list targets", "multi": True, "includeAll": True,
              "allValue": ".*", "current": {"value": ["$__all"]}}
    g = FakeGrafana({"a": _dash("a", [_panel("P", 'dest = regexp.compile(v: "^(?i)(${target:regex})$")')],
                                [target])},
                    {"list targets": ["Google"]})
    res = _run(g)
    assert res.status is Status.OK, res.findings
    assert g.queries[-1] == 'dest = regexp.compile(v: "^(?i)(.*)$")'


def test_rounded_ranges():
    now = 2 * 86_400_000 + 3_600_000  # day 2, 01:00 UTC
    assert dq._epoch_ms("now/d", now) == 2 * 86_400_000
    assert dq._epoch_ms("now-1d/d", now) == 86_400_000


class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_the_real_http_layer_maps_errors(monkeypatch):
    import io
    import urllib.error

    g = dq.Grafana("admin", "secret", "http://grafana.invalid:3000")
    seen = {}

    def ok(req, timeout):
        seen["auth"] = req.get_header("Authorization")
        return _Resp(200, b'{"x": 1}')

    monkeypatch.setattr(dq.urllib.request, "urlopen", ok)
    assert g.request("GET", "/api/search") == (200, {"x": 1})
    assert seen["auth"] == "Basic YWRtaW46c2VjcmV0"

    def http_error(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 400, "bad", {},
                                     io.BytesIO(b'{"message": "m"}'))

    monkeypatch.setattr(dq.urllib.request, "urlopen", http_error)
    assert g.request("POST", "/api/ds/query", {}) == (400, {"message": "m"})

    for exc, mapped in [(TimeoutError(), dq.Timeout),
                        (urllib.error.URLError(TimeoutError()), dq.Timeout),
                        (urllib.error.URLError(ConnectionRefusedError()), dq.Unreachable),
                        (ConnectionResetError(), dq.Unreachable)]:
        def boom(req, timeout, exc=exc):
            raise exc
        monkeypatch.setattr(dq.urllib.request, "urlopen", boom)
        with pytest.raises(mapped):
            g.request("GET", "/api/search")


def test_a_custom_all_value_is_sent_when_saved_on_all():
    # Service category (docs/taxonomy.md): "All" is the sentinel __all, and
    # an install with no label point yet offers no category but still opens.
    cats = {"type": "query", "name": "service_category", "datasource": {"uid": "influxdb"},
            "query": "list categories", "multi": True, "includeAll": True,
            "allValue": "__all", "current": {"value": ["$__all"]}}
    names = {"type": "query", "name": "service_targets", "datasource": {"uid": "influxdb"},
             "query": 'names for "${service_category:pipe}"', "multi": True,
             "includeAll": True, "current": {"value": ["$__all"]}}
    g = FakeGrafana({"a": _dash("a", [_panel("P", "r.target =~ /^(${service_targets:pipe})$/")],
                                [cats, names])},
                    {"list categories": [], "names for": [".*"]})
    res = _run(g)
    assert res.status is Status.OK, res.findings
    assert 'names for "__all"' in g.queries
    assert g.queries[-1] == "r.target =~ /^(.*)$/"


def test_a_fleet_lead_also_compares_the_fleet_tree(tmp_path):
    # docs/fleet.md, "Seeing the fleet": a lead on InfluxDB provisions the
    # Fleet tree beside the standalone one; a node or a standalone does not.
    repo = _repo_with(tmp_path, "dashboards", ["a"])
    _repo_with(tmp_path, "dashboards-fleet", ["fleet-nodes-v1"])
    env = tmp_path / "env"
    env.write_text("COMPOSE_PROFILES=influxdb,fleet\n")
    res = _run(FakeGrafana({"a": _dash("a", [_panel("P", "q")])}), repo=repo, env_file=env)
    assert res.status is Status.OK, res.findings
    env.write_text("COMPOSE_PROFILES=influxdb,fleet,fleet-lead\n")
    res = _run(FakeGrafana({"a": _dash("a", [_panel("P", "q")])}), repo=repo, env_file=env)
    assert [f.message.split(" is not")[0] for f in res.findings] == [
        "dashboards-fleet/Folder/fleet-nodes-v1.json (uid fleet-nodes-v1)"]
    # A ClickHouse lead has no store, and no Fleet folder.
    _repo_with(tmp_path, "dashboards-clickhouse", ["a"])
    env.write_text("TSDB_TYPE=clickhouse\nCOMPOSE_PROFILES=clickhouse,fleet-lead\n")
    res = _run(FakeGrafana({"a": _dash("a", [_panel("P", "q")])}), repo=repo, env_file=env)
    assert res.status is Status.OK, res.findings


def test_a_dedicated_lead_compares_the_fleet_tree_only(tmp_path, monkeypatch):
    # docs/fleet.md, "A dedicated lead": its Grafana provisions the Fleet
    # folder and nothing else (the entrypoint leaves the local provider out),
    # so a local dashboard it does not have is no failure there.
    repo = _repo_with(tmp_path, "dashboards", ["a"])
    _repo_with(tmp_path, "dashboards-fleet", ["fleet-nodes-v1"])
    env = tmp_path / "env"
    env.write_text("COMPOSE_PROFILES=influxdb,fleet-lead\nSMOKING_PI_ROLE=lead\n")
    fleet = FakeGrafana({"fleet-nodes-v1": _dash("fleet-nodes-v1", [_panel("P", "q")])})
    res = _run(fleet, repo=repo, env_file=env)
    assert res.status is Status.OK, res.findings
    # ...whether the role comes from the env file or from `smoking-pi doctor`.
    env.write_text("COMPOSE_PROFILES=influxdb,fleet-lead\n")
    monkeypatch.setenv("SMOKING_PI_ROLE", "lead")
    res = _run(FakeGrafana({"fleet-nodes-v1": _dash("fleet-nodes-v1", [_panel("P", "q")])}),
               repo=repo, env_file=env)
    assert res.status is Status.OK, res.findings
    # The same Grafana on a lead that measures (role all) misses the local tree.
    monkeypatch.setenv("SMOKING_PI_ROLE", "all")
    res = _run(FakeGrafana({"fleet-nodes-v1": _dash("fleet-nodes-v1", [_panel("P", "q")])}),
               repo=repo, env_file=env)
    assert res.status is Status.FAIL
    assert "dashboards/Folder/a.json (uid a) is not provisioned" in res.findings[0].message


def test_host_role_defaults_to_all():
    assert dq.host_role({}, environ={}) == "all"
    assert dq.host_role({"SMOKING_PI_ROLE": "lead"}, environ={}) == "lead"
    # What `smoking-pi doctor` passes wins over the file.
    assert dq.host_role({"SMOKING_PI_ROLE": "lead"}, environ={"SMOKING_PI_ROLE": "all"}) == "all"


def test_named_groups_pick_the_value_as_grafana_does():
    # The Fleet views' node picker: "<bucket>|<name> · <site>" shows the
    # name and sends the bucket.
    regex = "/^(?<value>[^|]+)\\|(?<text>.*)$/"
    assert dq._apply_regex(["node-6f1c|Kitchen Pi · Home", "fleet|", "smokeping|Lead · Home"],
                           regex) == ["node-6f1c", "fleet", "smokeping"]
    assert dq._apply_regex(["a|b"], "/(?<text>[^|]+)\\|/") == ["a"]


# -- the Fleet dashboards, as a lead's Grafana provisions them ---------------------------

_FLEET = (pathlib.Path(__file__).resolve().parents[2]
          / "grafana/provisioning/dashboards-fleet/Fleet")


def _fleet_grafana(entries, targets, categories, measuring=None, extra=None):
    dashboards = {}
    for path in sorted(_FLEET.glob("*.json")):
        data = json.loads(path.read_text())
        dashboards[data["uid"]] = data
    # First matching needle wins: the most specific queries first.
    answers = dict(extra or {})
    answers.update({
        "picked = strings.split": (measuring if measuring is not None else entries)[:1]
        or ["fleet|"],
        "contains(value: r.node_id, set: measuring)": measuring if measuring is not None
        else entries,
        'distinct(column: "target")': targets,
        'distinct(column: "category")': categories,
        'r._field == "entry")': entries,
        'tag: "target"': ["Google"],
    })
    return FakeGrafana(dashboards, answers)


def test_custom_variables_send_the_value_of_text_colon_value():
    var = {"type": "custom", "name": "layer", "query": "ICMP : latency, TCP handshake : tcp_latency",
           "current": {"text": "ICMP", "value": "latency"}}
    g = FakeGrafana({"a": _dash("a", [_panel("P", 'm =~ /^${layer}$/')], [var])})
    _run(g)
    assert g.queries[-1] == "m =~ /^latency$/"
    var["current"] = {}
    _run(g)
    assert g.queries[-1] == "m =~ /^latency$/"


def test_a_fleet_lead_with_a_node_runs_every_fleet_query_with_real_values():
    g = _fleet_grafana(["smokeping|Lead Pi · Home", "node-6f1c|Cabin · Lake"],
                       ["Google"], ["topsites"])
    res = _run(g)
    assert res.status is Status.OK, [f.message for f in res.findings]
    sent = "\n".join(g.queries)
    assert 'r.layer == "latency"' in sent and "r._measurement =~ /^latency$/" in sent
    assert 'from(bucket: "smokeping")' in sent  # the node picker's value, not its text
    assert "${" not in sent


def test_a_fleet_lead_with_no_node_yet_warns_once_and_fails_nothing():
    g = _fleet_grafana([], [], [])
    res = _run(g)
    assert res.status is Status.WARN, [f.message for f in res.findings]
    fleet = [f for f in res.findings if f.message.startswith("Fleet: no node with data")]
    assert len(fleet) == 1
    for name in ("$node", "$target", "$category"):
        assert name in fleet[0].message
    assert not any("query fails" in f.message for f in res.findings)


def test_a_node_that_just_joined_warns_until_its_targets_are_listed():
    g = _fleet_grafana(["smokeping|Lead Pi · Home", "node-6f1c|Cabin · Lake"], [], [])
    res = _run(g)
    assert res.status is Status.WARN
    assert [f.message for f in res.findings
            if "fail" in f.message or "invalid token" in f.message] == []
    assert any("Fleet – Compare ($target)" in f.message for f in res.findings)


def test_the_first_seconds_of_a_lead_before_its_fleet_bucket_exists():
    missing = 'failed to initialize execute state: could not find bucket "fleet"'
    g = _fleet_grafana([], [], [], extra={'from(bucket: "fleet")': missing})
    res = _run(g)
    assert res.status is Status.WARN, [f.message for f in res.findings]
    assert not any("query fails" in f.message for f in res.findings)


def test_outside_the_fleet_folder_an_empty_variable_still_fails():
    var = {"type": "query", "name": "node", "datasource": {"uid": "influxdb"},
           "query": "list nodes"}
    g = FakeGrafana({"a": _dash("a", [_panel("P", "${node}")], [var], tags=["smokeping"])},
                    {"list nodes": []})
    assert _run(g).status is Status.FAIL


# A lead's per-node views on a node that stopped sending: the Overview's "now"
# tables join nothing (staging, PR #479). A warning naming the node, once its
# bucket confirms nothing recent; a real error still fails.
_EMPTY_JOIN = ("runtime error @5:1-5:400: join.left: error preparing left side of join: "
               "cannot join on an empty table")
_PROBE = 'limit(n: 1) |> keep(columns: ["_time"])'


def test_a_silent_node_on_a_lead_is_a_warning_that_names_it():
    g = _fleet_grafana(["node-6f1c|Cabin · Lake"], ["Google"], ["topsites"],
                       extra={_PROBE: [], "join.left(left: now": _EMPTY_JOIN})
    res = _run(g)
    assert res.status is Status.WARN, [f.message for f in res.findings]
    silent = [f.message for f in res.findings if "no recent data from" in f.message]
    assert len(silent) == 1
    assert silent[0].startswith("Fleet: no recent data from Cabin · Lake:")
    assert "Fleet – Node overview" in silent[0]
    assert not any("query fails" in f.message for f in res.findings)
    # The bucket was asked once, by its value, not its name.
    probes = [q for q in g.queries if _PROBE in q]
    assert len(probes) == 1 and 'from(bucket: "node-6f1c")' in probes[0]
    assert "range(start: -15m)" in probes[0]


def test_an_empty_join_on_a_node_with_recent_data_still_fails():
    g = _fleet_grafana(["node-6f1c|Cabin · Lake"], ["Google"], ["topsites"],
                       extra={_PROBE: [1.0], "join.left(left: now": _EMPTY_JOIN})
    res = _run(g)
    assert res.status is Status.FAIL
    assert any("query fails" in f.message and "empty table" in f.message
               for f in res.findings)
    assert not any("no recent data" in f.message for f in res.findings)


def test_any_other_error_on_a_lead_still_fails():
    g = _fleet_grafana(["node-6f1c|Cabin · Lake"], ["Google"], ["topsites"],
                       extra={_PROBE: [], "join.left(left: now": "type error @3:1: missing column"})
    res = _run(g)
    assert res.status is Status.FAIL
    assert not any("no recent data" in f.message for f in res.findings)


def test_a_probe_that_cannot_answer_leaves_the_failure():
    g = _fleet_grafana(["node-6f1c|Cabin · Lake"], ["Google"], ["topsites"],
                       extra={_PROBE: "bucket not readable", "join.left(left: now": _EMPTY_JOIN})
    assert _run(g).status is Status.FAIL


def test_a_standalone_overview_on_a_pi_that_stopped_still_fails():
    # Outside the Fleet folder nothing changes: a Pi that stopped measuring
    # is a failure, as before.
    g = FakeGrafana({"o": _dash("o", [_panel("Most loss first", "join.left(left: now")],
                                tags=["overview"])},
                    {"join.left(left: now": _EMPTY_JOIN, _PROBE: []})
    res = _run(g)
    assert res.status is Status.FAIL
    assert not any(_PROBE in q for q in g.queries)


# ── absent by design: no wireless interface, a profile that is off ──────

REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]


class _Root:
    root = REPO_ROOT


def _wifi_and_paths():
    wifi_var = {"type": "query", "name": "interface", "datasource": {"uid": "influxdb"},
                "query": 'v1.tagValues(predicate: (r) => r._measurement == "wifi_link", '
                         'tag: "interface")'}
    focus_var = {"type": "query", "name": "focus", "datasource": {"uid": "influxdb"},
                 "query": 'schema.tagValues(tag: "target", predicate: (r) => '
                          'r._measurement == "path_trace")'}
    wifi = _dash("wifi", [
        _panel("Signal", 'r._measurement == "wifi_link" and r.interface == "${interface}"'),
        _panel("Roams", 'r._measurement == "wifi_link" and r._field == "roams"'),
    ], [wifi_var], title="Wi-Fi Link")
    topo = _dash("topo", [_panel("AS map", 'r._measurement == "path_hop" and "${focus}"')],
                 [focus_var], title="Internet Topology (experimental)")
    return FakeGrafana({"wifi": wifi, "topo": topo},
                       {"wifi_link": [], "path_trace": [], "path_hop": []})


def _env(tmp_path, profiles):
    path = tmp_path / "env"
    path.write_text(f"COMPOSE_PROFILES={profiles}\n")
    return path


def _sys_net(tmp_path, wireless):
    net = tmp_path / "net"
    (net / "eth0").mkdir(parents=True)
    if wireless:
        (net / "wlan0" / "phy80211").mkdir(parents=True)
    return net


def test_a_wired_host_without_pathmeter_is_not_a_failure(tmp_path):
    # The first install on a wired server (v2.62.0): "27 ok, 0 warn, 1 fail"
    # for two dashboards whose data cannot exist there.
    res = _run(_wifi_and_paths(), repo=_Root(), env_file=_env(tmp_path, "influxdb,alerts"),
               sys_net=_sys_net(tmp_path, wireless=False))
    assert res.status is Status.OK, res.findings
    assert "not applicable here: Internet Topology (experimental) (the pathmeter " \
           "profile is off), Wi-Fi Link (no wireless interface on this host)" in res.summary
    # 'Roams' reads only wifi_link: empty by design, so not listed either.
    assert "empty panel" not in res.summary


def test_the_same_variables_fail_where_their_data_should_exist(tmp_path):
    res = _run(_wifi_and_paths(), repo=_Root(),
               env_file=_env(tmp_path, "influxdb,pathmeter"),
               sys_net=_sys_net(tmp_path, wireless=True))
    assert res.status is Status.FAIL
    messages = sorted(f.message for f in res.findings if res.status is Status.FAIL)
    assert any("variable $interface offers no value" in m for m in messages)
    assert any("variable $focus offers no value" in m for m in messages)
    assert "not applicable" not in res.summary


def test_only_what_is_absent_is_excused(tmp_path):
    # Wireless here, pathmeter off: Wi-Fi Link must have data, the topology
    # need not.
    res = _run(_wifi_and_paths(), repo=_Root(), env_file=_env(tmp_path, "influxdb"),
               sys_net=_sys_net(tmp_path, wireless=True))
    assert res.status is Status.FAIL
    fails = [f for f in res.findings if "offers no value" in f.message]
    assert [f.where for f in fails] == ["Wi-Fi Link"]
    assert "Internet Topology (experimental) (the pathmeter profile is off)" in res.summary


def test_without_the_profiles_nothing_is_excused_by_profile(tmp_path):
    # No env file: which profiles are on is unknown, so a missing
    # path_trace is still a failure.
    res = _run(_wifi_and_paths(), repo=_Root(), sys_net=_sys_net(tmp_path, wireless=True))
    assert res.status is Status.FAIL
    assert len([f for f in res.findings if "offers no value" in f.message]) == 2


def test_a_variable_reading_a_present_measurement_too_still_fails(tmp_path):
    var = {"type": "query", "name": "t", "datasource": {"uid": "influxdb"},
           "query": 'r._measurement == "wifi_link" or r._measurement == "latency" mixed'}
    g = FakeGrafana({"m": _dash("m", [], [var])}, {"mixed": []})
    res = _run(g, repo=_Root(), env_file=_env(tmp_path, "influxdb"),
               sys_net=_sys_net(tmp_path, wireless=False))
    assert res.status is Status.FAIL


def test_profile_writers_name_the_compose_profiles_and_their_measurements():
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "editions/pro/docker-compose.yml").read_text())
    profiles = {p for svc in compose["services"].values() for p in svc.get("profiles") or []}
    for profile, path in dq.PROFILE_WRITERS.items():
        assert profile in profiles, profile
        assert dq.sources.exporter_vocabulary(REPO_ROOT / path).measurements, path
    absent = dq.absent_by_design(_Root(), {"COMPOSE_PROFILES": "influxdb"},
                                 pathlib.Path("/nonexistent"))
    assert {"path_trace", "path_hop", "wifi_link"} <= absent.keys()
    assert "latency" not in absent


@pytest.mark.parametrize("wireless, profiles, status", [
    (False, "influxdb", Status.OK),
    (True, "influxdb,pathmeter", Status.FAIL),
])
def test_the_shipped_wifi_and_topology_dashboards(tmp_path, wireless, profiles, status):
    tree = REPO_ROOT / "shared/modules/grafana/provisioning/dashboards"
    dashboards = {}
    for rel in ("Network/wifi_link.json", "Advanced/internet_topology.json"):
        data = json.loads((tree / rel).read_text())
        dashboards[data["uid"]] = data
    g = FakeGrafana(dashboards, {"wifi_link": [], "path_trace": [], "path_hop": []})
    res = _run(g, repo=_Root(), env_file=_env(tmp_path, profiles),
               sys_net=_sys_net(tmp_path, wireless=wireless))
    fails = [f.message for f in res.findings if "offers no value" in f.message]
    if status is Status.OK:
        assert not fails, res.findings
        assert "Wi-Fi Link (no wireless interface" in res.summary
        assert "Internet Topology (experimental) (the pathmeter profile is off)" \
            in res.summary
    else:
        assert res.status is Status.FAIL
        assert any("$interface" in m for m in fails)
        assert any("$focus" in m for m in fails)


# A radio whose driver dropped has no phy80211 either: the history decides.

def test_a_wifi_host_whose_radio_vanished_still_fails(tmp_path):
    g = _wifi_and_paths()
    g.answers = {"schema.measurements": ["latency", "wifi_link"], **g.answers}
    res = _run(g, repo=_Root(), env_file=_env(tmp_path, "influxdb"),
               sys_net=_sys_net(tmp_path, wireless=False))
    assert res.status is Status.FAIL
    fails = [f for f in res.findings if "offers no value" in f.message]
    assert [f.where for f in fails] == ["Wi-Fi Link"]
    assert "no wireless interface" not in res.summary
    sent = [q for q in g.queries if "schema.measurements" in q]
    assert sent and 'bucket: "smokeping", start: 1970-01-01T00:00:00Z' in sent[0]


def test_a_wired_host_that_never_wrote_wifi_is_excused(tmp_path):
    g = _wifi_and_paths()
    g.answers = {"schema.measurements": ["latency", "host_uplink"], **g.answers}
    res = _run(g, repo=_Root(), env_file=_env(tmp_path, "influxdb"),
               sys_net=_sys_net(tmp_path, wireless=False))
    assert res.status is Status.OK, res.findings
    assert "Wi-Fi Link (no wireless interface on this host)" in res.summary


@pytest.mark.parametrize("answer", ["compile error", "timeout"])
def test_an_unreadable_history_excuses_nothing(tmp_path, answer):
    g = _wifi_and_paths()
    g.answers = {"schema.measurements": answer, **g.answers}
    res = _run(g, repo=_Root(), env_file=_env(tmp_path, "influxdb"),
               sys_net=_sys_net(tmp_path, wireless=False))
    assert res.status is Status.FAIL
    assert any(f.where == "Wi-Fi Link" and "offers no value" in f.message
               for f in res.findings)


def test_a_host_with_wifi_sends_no_history_query(tmp_path):
    g = _wifi_and_paths()
    _run(g, repo=_Root(), env_file=_env(tmp_path, "influxdb"),
         sys_net=_sys_net(tmp_path, wireless=True))
    assert not any("schema.measurements" in q for q in g.queries)
