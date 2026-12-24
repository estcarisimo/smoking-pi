"""``common`` importable, as the image's PYTHONPATH=/opt/smoking-pi makes it,
and no sink setting leaking in from the shell running the tests."""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

SCRUBBED = ("MEASUREMENT_SINK", "SPOOL_PATH", "ANYCAST_CENSUS", "ANYCAST_CENSUS_URL")


@pytest.fixture(autouse=True)
def _scrub_env(monkeypatch):
    for name in SCRUBBED:
        monkeypatch.delenv(name, raising=False)
