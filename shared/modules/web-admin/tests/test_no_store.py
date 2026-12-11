"""A probe that keeps no database (docs/fleet.md, "A probe with no store":
`smoking-pi role probe --no-store`) runs no InfluxDB. Its pages say where
this host's history is instead of showing an empty graph, its assistant's
tools answer that instead of querying a database that is not there, and
everything that configures what is measured is unchanged.
"""

import pytest
from markupsafe import escape

from conftest import login
from test_ai import fake_anthropic, text_response

from app.routes import dashboard as dashboard_module
from app.services import ai_tools, store

NODE_ID = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
LEAD_GRAFANA = "http://lead.example.net:3000"
NODE_VIEW = f"{LEAD_GRAFANA}/d/fleet-node-overview-v1?var-node=node-{NODE_ID}"
TARGETS = {"custom": [{"name": "Google", "host": "www.google.com", "probe": "FPing"}]}


@pytest.fixture()
def probe_no_store(monkeypatch):
    """This host as `role probe --no-store` leaves it, with the lead's
    Grafana address set."""
    monkeypatch.setenv("SMOKING_PI_ROLE", "probe")
    monkeypatch.setenv("MEASUREMENT_SINK", "spool")
    monkeypatch.setenv("FLEET_NODE_ID", NODE_ID)
    monkeypatch.setenv("FLEET_LEAD_GRAFANA_URL", LEAD_GRAFANA)


def _dashboard(client, monkeypatch):
    gw = dashboard_module.config_api
    monkeypatch.setattr(gw, "get_targets_config",
                        lambda: {"active_targets": TARGETS, "metadata": {}})
    monkeypatch.setattr(gw, "get_service_status",
                        lambda: {"smokeping": {"running": True}, "using_database": True})
    for name in ("get_measurements", "get_budget", "get_traffic",
                 "get_recommendations"):
        monkeypatch.setattr(gw, name, lambda: {"available": False, "reason": "stubbed"})
    monkeypatch.setattr(gw, "get_dns_observer", lambda: {"available": False})
    login(client)
    return client.get("/").get_data(as_text=True)


# -- the one decision: the role AND the sink (cli/lib/core.sh probe_sink) ----


@pytest.mark.parametrize("role,sink,expected", [
    ("probe", "spool", True),
    ("probe", "influxdb", False),   # a light probe that stores here
    ("probe", "", False),           # unset: as before this existed
    ("all", "spool", False),        # the sink means nothing off a light probe
    ("lead", "spool", False),
    ("", "spool", False),
])
def test_only_a_light_probe_with_the_spool_keeps_no_store(monkeypatch, role, sink, expected):
    monkeypatch.setenv("SMOKING_PI_ROLE", role)
    monkeypatch.setenv("MEASUREMENT_SINK", sink)
    assert store.no_store() is expected


def test_a_host_that_set_neither_keeps_a_store(monkeypatch):
    monkeypatch.delenv("SMOKING_PI_ROLE", raising=False)
    monkeypatch.delenv("MEASUREMENT_SINK", raising=False)
    assert store.no_store() is False
    assert store.notice() is None


# -- the pages ---------------------------------------------------------------


def test_the_dashboard_says_where_the_history_is_and_links_the_lead(
        client, monkeypatch, probe_no_store):
    html = _dashboard(client, monkeypatch)
    assert 'id="no-store-notice"' in html
    # As the browser shows it: "its fleet's lead" is escaped by Jinja.
    assert str(escape(store.NOTICE)) in html
    assert f'href="{NODE_VIEW}"' in html
    assert "smoking-pi links --lead-grafana" not in html
    # The page still does its own job: the targets and SmokePing's graphs.
    assert "Google" in html and "smokeping-link" in html


def test_without_the_leads_address_the_dashboard_gives_the_command(
        client, monkeypatch, probe_no_store):
    monkeypatch.delenv("FLEET_LEAD_GRAFANA_URL")
    html = _dashboard(client, monkeypatch)
    assert 'id="no-store-notice"' in html
    assert "smoking-pi links --lead-grafana URL" in html
    assert 'id="no-store-lead-link"' not in html
    assert "lead.example.net" not in html


def test_the_assistant_page_says_it_too(client, monkeypatch, probe_no_store):
    login(client)
    html = client.get("/ai/chat").get_data(as_text=True)
    assert 'id="no-store-notice"' in html
    assert f'href="{NODE_VIEW}"' in html


def test_the_probes_page_says_the_lead_keeps_the_history(client, monkeypatch, probe_no_store):
    """The page configures probes, so it keeps no notice; but its one claim
    about where the history is must be true on this host."""
    from app.routes import probes as probes_module
    gw = probes_module.config_api
    monkeypatch.setattr(gw, "get_probes_from_db", lambda: {"probes": []})
    monkeypatch.setattr(gw, "get_budget", lambda: {"available": False})
    login(client)
    html = client.get("/probes/").get_data(as_text=True)
    assert "fleet lead keeps the full history" in html
    assert "Grafana keeps the" not in html
    assert "no-store-notice" not in html


def test_the_probes_page_is_unchanged_with_a_store(client, monkeypatch):
    from app.routes import probes as probes_module
    gw = probes_module.config_api
    monkeypatch.setattr(gw, "get_probes_from_db", lambda: {"probes": []})
    monkeypatch.setattr(gw, "get_budget", lambda: {"available": False})
    login(client)
    html = client.get("/probes/").get_data(as_text=True)
    assert "Grafana keeps the" in html
    assert "fleet lead keeps" not in html


def test_a_host_with_a_store_shows_no_notice(client, monkeypatch):
    html = _dashboard(client, monkeypatch)
    assert "no-store-notice" not in html
    login(client)
    assert "no-store-notice" not in client.get("/ai/chat").get_data(as_text=True)


def test_a_light_probe_that_stores_here_shows_no_notice(client, monkeypatch):
    monkeypatch.setenv("SMOKING_PI_ROLE", "probe")
    monkeypatch.setenv("FLEET_NODE_ID", NODE_ID)
    monkeypatch.setenv("FLEET_LEAD_GRAFANA_URL", LEAD_GRAFANA)
    html = _dashboard(client, monkeypatch)
    assert "no-store-notice" not in html
    # Its Grafana links still go to the lead, as a light probe's always did.
    assert 'id="grafana-lead-link"' in html


# -- the assistant's tools ---------------------------------------------------


@pytest.mark.parametrize("tool", sorted(ai_tools.TSDB_TOOLS))
def test_every_tool_that_reads_influxdb_answers_where_the_data_is(
        monkeypatch, probe_no_store, tool):
    def refuse(flux):
        raise AssertionError(f"{tool} queried InfluxDB on a host with none")

    monkeypatch.setattr(ai_tools, "query_influx", refuse)
    result = ai_tools.execute_tool(tool, {"hours": 24})
    assert result["reason"] == "no_store"
    assert result["available"] is False
    assert "on its fleet's lead" in result["message"]
    assert "error" not in result


def test_the_tools_answer_carries_no_url(probe_no_store):
    # The chat's tool results deliberately carry no links (routes/ai.py).
    assert "http" not in store.tool_answer()["message"]


def test_a_query_is_refused_rather_than_timing_out(probe_no_store):
    with pytest.raises(RuntimeError):
        ai_tools.query_influx("from(bucket: \"smokeping\")")


def test_with_a_store_the_tools_query_as_before(monkeypatch):
    monkeypatch.setattr(ai_tools, "query_influx", lambda flux: [
        {"target": "Google", "_measurement": "latency", "_value": 0.02}])
    result = ai_tools.execute_tool("get_latency_stats", {"hours": 6})
    assert result["stats"][0]["target"] == "Google"


def test_the_configuration_tools_work_on_a_probe_with_no_store(
        monkeypatch, probe_no_store):
    monkeypatch.setattr(ai_tools.gateway, "get_all_targets_from_db",
                        lambda: {"targets": [{"name": "Google", "host": "www.google.com"}]})
    result = ai_tools.execute_tool("list_targets", {})
    assert [t["name"] for t in result["targets"]] == ["Google"]


# -- what the chat is told up front ------------------------------------------


def _system_prompt_of_one_turn(client, monkeypatch):
    calls = fake_anthropic(monkeypatch, [text_response('ok')])
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-test')
    login(client)
    response = client.post('/ai/chat', json={'messages': [
        {'role': 'user', 'content': 'how was last night?'}]})
    assert response.status_code == 200
    return calls[0]['system']


def test_the_chat_is_told_the_record_is_not_here(client, monkeypatch, probe_no_store):
    system = _system_prompt_of_one_turn(client, monkeypatch)
    assert 'keeps no database of its own' in system
    assert 'do not retry them' in system


def test_a_host_with_a_store_tells_the_chat_nothing_of_the_kind(client, monkeypatch):
    assert 'keeps no database of its own' not in _system_prompt_of_one_turn(client, monkeypatch)


def test_a_lead_address_that_is_not_a_web_address_gives_no_link(monkeypatch, probe_no_store):
    from app.services import store
    monkeypatch.setenv("FLEET_LEAD_GRAFANA_URL", "javascript://alert(1)")
    assert store.lead_view_url() is None
    monkeypatch.setenv("FLEET_LEAD_GRAFANA_URL", "https://lead.example:3000")
    assert store.lead_view_url().startswith("https://lead.example:3000/")
