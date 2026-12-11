"""Shared fixtures for the doctor's tests."""

import pytest

# Read by the live checks' Docker wrapper (live_checks.PROJECT_ENV); a value
# from the shell running the tests must not scope their lookups.
# SMOKING_PI_ROLE (live_checks.host_role), MEASUREMENT_SINK
# (live_checks.measurement_sink) and SMOKING_PI_ENV_FILE (the env file both
# fall back to) likewise must not make a test a dedicated lead or a probe
# with no store.
SCRUBBED_ENV = ("SMOKING_PI_COMPOSE_PROJECT", "SMOKING_PI_ROLE", "SMOKING_PI_ENV_FILE",
                "MEASUREMENT_SINK")


@pytest.fixture(autouse=True)
def _scrub_env(monkeypatch):
    for name in SCRUBBED_ENV:
        monkeypatch.delenv(name, raising=False)
