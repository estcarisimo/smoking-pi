"""Pytest setup for Fleet. No test opens a socket or touches Docker."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # shared/modules: `common`

SCRUB_ENV_VARS = [
    "FLEET_NODE_ID",
    "FLEET_NODE_NAME",
    "FLEET_SITE_NAME",
    "FLEET_LEAD_URLS",
    "FLEET_LEAD_MODE",
    "FLEET_LEAD_INFLUX_USER",
    "FLEET_STATE_DIR",
    # The lead's store (fleet/store.py): the stack's InfluxDB settings and
    # its own.
    "TSDB_TYPE",
    "INFLUX_URL",
    "INFLUX_TOKEN",
    "INFLUX_ORG",
    "INFLUX_BUCKET",
    "FLEET_STORE_RETENTION_DAYS",
    "FLEET_STORE_QUEUE_MB",
    "FLEET_STORE_SEED_DAYS",
    "FLEET_LEAD_SHARE_HISTORY",
    # The node's data plane (fleet/settings.py load_data).
    "FLEET_SEED_KIBPS",
    # A probe with no store (fleet/shipper.py).
    "MEASUREMENT_SINK",
    "SPOOL_PATH",
    "COMPOSE_PROFILES",
    # The release a heartbeat reports, and the lead's own row (admin.lead_view).
    "SMOKING_PI_VERSION",
    # What this host is for: whether the lead's alerter runs at all
    # (fleet/settings.py lead_alerts).
    "SMOKING_PI_ROLE",
]


@pytest.fixture(autouse=True)
def _scrub_env(monkeypatch, tmp_path):
    for name in SCRUB_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # Test-only timings of verifying the lead's copy (fleet/reconcile.py).
    import os
    for name in [n for n in os.environ if n.startswith("FLEET_TEST_RECONCILE_")]:
        monkeypatch.delenv(name, raising=False)
    # The host's memory never decides a test (fleet/reconcile.py Guard).
    from fleet import reconcile
    monkeypatch.setattr(reconcile, "available_memory", lambda: None)
    # Nothing a test runs may write to the real /var/lib/fleet.
    monkeypatch.setenv("FLEET_STATE_DIR", str(tmp_path / "state"))
