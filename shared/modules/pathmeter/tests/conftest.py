"""Pytest setup for the path meter. No test runs scamper, resolves a name
or reaches InfluxDB: the runner, the resolver, the query and the writer are
all passed in as fakes."""

import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))  # shared/modules: `common` as a package

SCRUB_ENV_VARS = [
    "PATHMETER_INTERVAL", "PATHMETER_PPS", "PATHMETER_STATE_DIR", "TSDB_TYPE",
    "PATHMETER_EPISODE_TRACES_PER_HOUR", "WIDESPREAD_PCT", "WIDESPREAD_LOSS_PCT",
    "INFLUX_URL", "INFLUX_TOKEN", "INFLUX_ORG", "INFLUX_BUCKET",
    "MEASUREMENT_SINK", "SPOOL_PATH", "PATHMETER_TARGETS",
]


@pytest.fixture(autouse=True)
def _scrub_env(monkeypatch, tmp_path):
    for name in SCRUB_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATHMETER_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture(autouse=True)
def _no_reverse_dns(monkeypatch):
    """The cycle asks for routers' PTR names; no test resolves anything."""
    import names

    monkeypatch.setattr(names, "reverse", lambda ip: f"r-{ip.replace('.', '-')}.example.net")
    # And should anything still reach dnspython, it fails instead of asking
    # (CI installs tests/requirements.txt, without dnspython: then nothing can).
    try:
        import dns.resolver
    except ImportError:
        pass
    else:
        def no_dns(*args, **kwargs):
            raise AssertionError("a test reached real DNS")
        monkeypatch.setattr(dns.resolver.Resolver, "resolve", no_dns)
    real_init = names.Names.__init__

    def init(self, clock=names.time.time, resolve=None):
        real_init(self, clock, resolve or names.reverse)
    monkeypatch.setattr(names.Names, "__init__", init)
