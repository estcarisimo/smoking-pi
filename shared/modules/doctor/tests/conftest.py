"""Shared fixtures for the doctor's tests."""

import pytest

# Read by the live checks' Docker wrapper (live_checks.PROJECT_ENV); a value
# from the shell running the tests must not scope their lookups.
# SMOKING_PI_ROLE (live_checks.host_role) and SMOKING_PI_ENV_FILE (the env
# file it falls back to) likewise must not make a test a dedicated lead.
SCRUBBED_ENV = ("SMOKING_PI_COMPOSE_PROJECT", "SMOKING_PI_ROLE", "SMOKING_PI_ENV_FILE")


@pytest.fixture(autouse=True)
def _scrub_env(monkeypatch):
    for name in SCRUBBED_ENV:
        monkeypatch.delenv(name, raising=False)
