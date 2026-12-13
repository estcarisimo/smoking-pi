"""Suite-wide guards for the MCP server tests.

system_status() reads the wifi_link measurement, so any test that calls it
would open a real InfluxDB connection unless the query layer is stubbed.
AGENTS.md forbids that, and a stub scoped to one test file protects only
that file -- so it lives here, for every file in the suite. Tests that want
wifi data patch over it.
"""

import os

import pytest

# Before server is imported: it builds its MCP app from these, and a
# developer's exported value would turn connector sign-in on for every test.
for _name in ("MCP_PUBLIC_URL", "MCP_CONNECTOR_STATE", "MCP_API_TOKEN",
              "MCP_INCIDENT_FEED", "MCP_TRANSPORT"):
    os.environ.pop(_name, None)

import backends  # noqa: E402
import server  # noqa: E402


@pytest.fixture(autouse=True)
def no_wifi_influx(monkeypatch):
    monkeypatch.setattr(backends, "query_influx", lambda flux: [])
    monkeypatch.setattr(server, "query_influx", lambda flux: [])
    monkeypatch.delenv("WIFI_WEAK_DBM", raising=False)
    for name in ("WIDESPREAD_PCT", "WIDESPREAD_LOSS_PCT", "VERDICT_BROAD_PCT",
                 "WIFI_WEAK_SAMPLES"):
        monkeypatch.delenv(name, raising=False)
    # The microcut threshold too: a developer's exported value would move
    # every cut/floor assertion in the suite.
    monkeypatch.delenv("MICROCUT_LOSS_PCT", raising=False)
    # The alerter's state file and the notification ledger beside it: an
    # exported value would read a real ledger.
    monkeypatch.delenv("ALERT_STATE_FILE", raising=False)
    monkeypatch.delenv("ALERT_INTERVAL", raising=False)
    # The messages' zone and the weekly's day: get_updates_since and
    # get_weekly_summary print times in it and pick weeks by it.
    for name in ("DIGEST_TZ", "TZ", "WEEKLY_DAY"):
        monkeypatch.delenv(name, raising=False)
