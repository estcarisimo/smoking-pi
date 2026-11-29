"""Shared fixtures for the doctor's tests."""

import pytest

# Read by the live checks' Docker wrapper (live_checks.PROJECT_ENV); a value
# from the shell running the tests must not scope their lookups.
SCRUBBED_ENV = ("SMOKING_PI_COMPOSE_PROJECT",)


@pytest.fixture(autouse=True)
def _scrub_env(monkeypatch):
    for name in SCRUBBED_ENV:
        monkeypatch.delenv(name, raising=False)
