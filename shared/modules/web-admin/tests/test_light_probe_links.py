"""A light probe's pages (docs/fleet.md, "A light probe"): it runs no
Grafana, so no link may point at this host's :3000. The menu goes to this
node on the lead's Fleet views when the lead's address is set, and is
hidden otherwise; the per-category Grafana buttons are hidden."""

from conftest import login

from app.routes import dashboard as dashboard_module

NODE_ID = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
TARGETS = {"custom": [{"name": "Google", "host": "www.google.com", "probe": "FPing"}]}


def _dashboard(client, monkeypatch):
    gw = dashboard_module.config_api
    monkeypatch.setattr(gw, "get_targets_config",
                        lambda: {"active_targets": TARGETS, "metadata": {}})
    monkeypatch.setattr(gw, "get_service_status",
                        lambda: {"smokeping": {"running": True}, "using_database": True})
    for name in ("get_measurements", "get_budget", "get_traffic"):
        monkeypatch.setattr(gw, name, lambda: {"available": False, "reason": "stubbed"})
    monkeypatch.setattr(gw, "get_dns_observer", lambda: {"available": False})
    login(client)
    return client.get("/").get_data(as_text=True)


def test_with_the_role_all_the_pages_link_this_hosts_grafana(client, monkeypatch):
    html = _dashboard(client, monkeypatch)
    assert 'id="grafana-home-link"' in html
    assert "grafana-link" in html and 'data-category="custom"' in html
    assert "grafana-lead-link" not in html


def test_a_light_probe_without_the_leads_address_shows_no_grafana_link(client, monkeypatch):
    monkeypatch.setenv("SMOKING_PI_ROLE", "probe")
    monkeypatch.setenv("FLEET_NODE_ID", NODE_ID)
    html = _dashboard(client, monkeypatch)
    assert 'id="grafana-home-link"' not in html
    assert "grafana-lead-link" not in html
    assert 'class="btn btn-sm btn-outline-secondary grafana-link"' not in html
    # The page still works: its target and SmokePing's own graph are there.
    assert "Google" in html and "smokeping-link" in html


def test_a_light_probe_links_its_node_on_the_leads_grafana(client, monkeypatch):
    monkeypatch.setenv("SMOKING_PI_ROLE", "probe")
    monkeypatch.setenv("FLEET_NODE_ID", NODE_ID)
    monkeypatch.setenv("FLEET_LEAD_GRAFANA_URL", "http://lead.example.net:3000")
    html = _dashboard(client, monkeypatch)
    assert 'id="grafana-lead-link"' in html
    assert ('href="http://lead.example.net:3000/d/fleet-node-overview-v1'
            f'?var-node=node-{NODE_ID}"') in html
    assert 'id="grafana-home-link"' not in html
    assert 'class="btn btn-sm btn-outline-secondary grafana-link"' not in html
