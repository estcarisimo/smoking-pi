"""Pytest setup for the shared package. No test resolves a name or
downloads a table: every lookup is a fake passed in."""

import sys
from pathlib import Path

MODULES = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(MODULES))  # shared/modules: `common` as a package

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_sink_from_the_shell(monkeypatch):
    """Where points go is each test's to say, never the shell's."""
    for name in ("MEASUREMENT_SINK", "SPOOL_PATH", "ANYCAST_CENSUS", "ANYCAST_CENSUS_URL"):
        monkeypatch.delenv(name, raising=False)
