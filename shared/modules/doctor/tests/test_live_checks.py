"""Tests for the live checks.

Docker is injected as a fake, so these run in CI with no daemon. Each check
is tested twice: that it passes on a healthy stack, and — more importantly —
that it actually CATCHES the failure it was written for. A check that cannot
be shown to fire is decoration.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import pathlib

import pytest
import yaml

from doctor import live_checks
from doctor.report import Status


class FakeDocker:
    """Scripted docker. `responses` maps a joined argv to (rc, stdout)."""

    def __init__(self, responses: dict[str, tuple[int, str]], present: bool = True):
        self.responses = responses
        self.present = present
        self.calls: list[str] = []

    def available(self) -> bool:
        return self.present

    def run(self, args):
        key = " ".join(args)
        self.calls.append(key)
        for pattern, value in self.responses.items():
            if key.startswith(pattern):
                return value
        return 1, ""

    def service_for_container(self, container):
        code, out = self.run([
            "inspect", "-f",
            '{{index .Config.Labels "com.docker.compose.service"}}',
            container,
        ])
        name = out.strip() if code == 0 else ""
        return name if name and name != "<no value>" else None

    def container_for_service(self, service):
        code, out = self.run([
            "ps", "--filter",
            f"label=com.docker.compose.service={service}",
            "--format", "{{.Names}}",
        ])
        names = [n for n in out.split() if n] if code == 0 else []
        return names[0] if names else None


class Repo:
    def __init__(self, root):
        self.root = pathlib.Path(root)
        # container-dns-fresh reads the compose `dns:` blocks to tell a
        # deliberate pin from an abandoned resolver. Absent by default, which
        # is the "nothing pinned" case most of these tests want.
        self.compose = self.root / "editions/pro/docker-compose.yml"


@pytest.fixture
def repo(tmp_path):
    """A repo with one deployed module and the shared common package."""
    alerter = tmp_path / "shared/modules/alerter"
    common = tmp_path / "shared/modules/common"
    alerter.mkdir(parents=True)
    common.mkdir(parents=True)
    (alerter / "main.py").write_text("print('main')\n")
    (alerter / "digest.py").write_text("print('digest')\n")
    (alerter / "test_ignored.py").write_text("# tests are not deployed\n")
    (common / "links.py").write_text("print('links')\n")
    return Repo(tmp_path)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _hashes_for(repo, names_and_text):
    return "\n".join(f"{_sha(t)}  {n}" for n, t in names_and_text)


# Deliberately NOT `pro-alerter-1`: the container name depends on the compose
# project, so the checks resolve it by service label instead.
ALERTER_PS = "ps --filter label=com.docker.compose.service=alerter"
MCP_PS = "ps --filter label=com.docker.compose.service=mcp-server"


def _healthy_alerter(repo, container="pro-alerter-1"):
    return {
        # The daemon probe, so a reachable docker is distinguishable from
        # "nothing is running".
        "ps --format": (0, f"{container}\n"),
        ALERTER_PS: (0, f"{container}\n"),
        MCP_PS: (0, "\n"),
        "exec pro-alerter-1 sh -c cd /app ": (
            0,
            _hashes_for(repo, [("main.py", "print('main')\n"),
                               ("digest.py", "print('digest')\n")]),
        ),
        "exec pro-alerter-1 sh -c cd /app/common ": (
            0,
            _hashes_for(repo, [("links.py", "print('links')\n")]),
        ),
    }


# ---------------------------------------------------------------------------
# deployed-code-current
# ---------------------------------------------------------------------------


def test_matching_code_passes(repo):
    docker = FakeDocker(_healthy_alerter(repo))
    res = live_checks.check_deployed_code_current(repo, docker)
    assert res.status is Status.OK
    assert "3 deployed files" in res.summary


def test_stale_container_is_caught(repo):
    """The failure this check exists for: dde5e36, and today's stale image."""
    responses = _healthy_alerter(repo)
    responses["exec pro-alerter-1 sh -c cd /app "] = (
        0,
        _hashes_for(repo, [("main.py", "print('OLD')\n"),
                           ("digest.py", "print('digest')\n")]),
    )
    res = live_checks.check_deployed_code_current(repo, FakeDocker(responses))
    assert res.status is Status.FAIL
    assert len(res.findings) == 1
    assert "main.py" in res.findings[0].render()
    assert "docker compose build alerter" in res.findings[0].render()


def test_a_file_missing_from_the_image_is_caught(repo):
    """A new module in the repo but not the image — exactly PR 4's situation."""
    responses = _healthy_alerter(repo)
    responses["exec pro-alerter-1 sh -c cd /app "] = (
        0, _hashes_for(repo, [("main.py", "print('main')\n")]),
    )
    res = live_checks.check_deployed_code_current(repo, FakeDocker(responses))
    assert res.status is Status.FAIL
    assert "digest.py" in res.findings[0].render()
    assert "predates it" in res.findings[0].render()


SMOKEPING_PS = "ps --filter label=com.docker.compose.service=smokeping"


def test_exporters_baked_into_the_smokeping_image_are_checked(repo):
    """Packaged mode runs the exporters copied into the smokeping image at
    /exporters (no source mount), so a stale smokeping image is the same
    invisible failure as a stale alerter image -- and the exporters image
    carries no common/ package, so none is demanded of it."""
    exporters = repo.root / "shared/modules/smokeping-exporters"
    exporters.mkdir(parents=True)
    (exporters / "rrd2influx.py").write_text("print('rrd')\n")
    responses = _healthy_alerter(repo)
    responses[SMOKEPING_PS] = (0, "pro-smokeping-1\n")
    responses["exec pro-smokeping-1 sh -c cd /exporters "] = (
        0, _hashes_for(repo, [("rrd2influx.py", "print('stale')\n")]),
    )
    docker = FakeDocker(responses)
    res = live_checks.check_deployed_code_current(repo, docker)
    assert res.status is Status.FAIL
    assert len(res.findings) == 1
    assert "/exporters/rrd2influx.py" in res.findings[0].where
    assert "docker compose build smokeping" in res.findings[0].message  # the service, not the module dir
    # No /exporters/common lookup was made.
    assert not any("cd /exporters/common" in c for c in docker.calls)
    responses["exec pro-smokeping-1 sh -c cd /exporters "] = (
        0, _hashes_for(repo, [("rrd2influx.py", "print('rrd')\n")]),
    )
    docker = FakeDocker(responses)
    res = live_checks.check_deployed_code_current(repo, docker)
    assert res.status is Status.OK
    assert "4 deployed files" in res.summary
    assert not any("cd /exporters/common" in c for c in docker.calls)


def test_a_package_module_is_checked_in_every_service_that_runs_its_image(repo):
    """Fleet: one image, a package (fleet/fleet/), two services. Each running
    service is compared on its own, the package at /app/fleet and common at
    /app/common (not /app/fleet/common)."""
    package = repo.root / "shared/modules/fleet/fleet"
    package.mkdir(parents=True)
    (package / "agent.py").write_text("print('agent')\n")
    (repo.root / "shared/modules/fleet/write_reference.py").write_text("# not deployed\n")
    responses = _healthy_alerter(repo)
    links = _hashes_for(repo, [("links.py", "print('links')\n")])
    responses["ps --filter label=com.docker.compose.service=fleet-agent"] = (0, "pro-fleet-agent-1\n")
    responses["ps --filter label=com.docker.compose.service=fleet-lead"] = (0, "pro-fleet-lead-1\n")
    responses["exec pro-fleet-agent-1 sh -c cd /app/fleet "] = (
        0, _hashes_for(repo, [("agent.py", "print('agent')\n")]))
    responses["exec pro-fleet-agent-1 sh -c cd /app/common "] = (0, links)
    responses["exec pro-fleet-lead-1 sh -c cd /app/fleet "] = (
        0, _hashes_for(repo, [("agent.py", "print('OLD')\n")]))
    responses["exec pro-fleet-lead-1 sh -c cd /app/common "] = (0, links)
    docker = FakeDocker(responses)
    res = live_checks.check_deployed_code_current(repo, docker)
    assert res.status is Status.FAIL
    assert [f.where for f in res.findings] == ["pro-fleet-lead-1:/app/fleet/agent.py"]
    assert "docker compose build fleet-lead" in res.findings[0].message
    assert not any("cd /app/fleet/common" in c for c in docker.calls)


def test_drift_in_the_shared_common_package_is_caught(repo):
    responses = _healthy_alerter(repo)
    responses["exec pro-alerter-1 sh -c cd /app/common "] = (
        0, _hashes_for(repo, [("links.py", "print('STALE')\n")]),
    )
    res = live_checks.check_deployed_code_current(repo, FakeDocker(responses))
    assert res.status is Status.FAIL
    assert "/app/common/links.py" in res.findings[0].where


def test_unreadable_container_reports_uncertainty_not_drift(repo):
    """Claiming drift we did not measure would be the same class of bug."""
    responses = _healthy_alerter(repo)
    responses["exec pro-alerter-1 sh -c cd /app "] = (1, "")
    res = live_checks.check_deployed_code_current(repo, FakeDocker(responses))
    assert res.status is Status.FAIL
    assert "cannot verify" in res.findings[0].render()


def test_a_stopped_container_is_not_drift(repo):
    """A profile that is off is a deployment choice, not a fault."""
    docker = FakeDocker({
        "ps --format": (0, "other-container\n"),
        ALERTER_PS: (0, "\n"),
        MCP_PS: (0, "\n"),
    })
    assert live_checks.check_deployed_code_current(repo, docker).status is Status.SKIP


def test_no_docker_skips(repo):
    docker = FakeDocker({}, present=False)
    res = live_checks.check_deployed_code_current(repo, docker)
    assert res.status is Status.SKIP
    assert "docker" in res.summary


def test_tests_are_not_compared(repo):
    """test_*.py lives in the repo but never in the image; comparing it would
    report permanent, unfixable drift."""
    docker = FakeDocker(_healthy_alerter(repo))
    res = live_checks.check_deployed_code_current(repo, docker)
    assert res.status is Status.OK


# ---------------------------------------------------------------------------
# container-dns-fresh
# ---------------------------------------------------------------------------


@pytest.fixture
def host_resolv(tmp_path):
    p = tmp_path / "resolv.conf"
    p.write_text("search lan\nnameserver 192.168.86.1\n")
    return p


def _dns_docker(container_resolv: dict[str, str], services: dict | None = None):
    responses = {"ps --format {{.Names}}": (0, "\n".join(container_resolv) + "\n")}
    services = services or {}
    for name, text in container_resolv.items():
        responses[f"exec {name} cat /etc/resolv.conf"] = (0, text)
        # Compose stamps the service label; strip the project prefix by default.
        label = services.get(name, name.replace("pro-", "").rsplit("-", 1)[0])
        responses[f"inspect -f {{{{index .Config.Labels \"com.docker.compose.service\"}}}} {name}"] = (0, label + "\n")
    return FakeDocker(responses)


def test_matching_resolver_passes(repo, host_resolv):
    docker = _dns_docker({"c1": "nameserver 192.168.86.1\n"})
    res = live_checks.check_container_dns_fresh(repo, docker, host_resolv)
    assert res.status is Status.OK


def test_dockers_embedded_resolver_is_not_stale(repo, host_resolv):
    """127.0.0.11 is on every compose container and forwards to the daemon.

    Flagging it fired on all six healthy containers when this check was first
    run for real — which is how a check gets ignored.
    """
    docker = _dns_docker({"c1": "nameserver 127.0.0.11\noptions ndots:0\n"})
    res = live_checks.check_container_dns_fresh(repo, docker, host_resolv)
    assert res.status is Status.OK
    assert res.findings == []


def test_frozen_tailscale_resolver_is_caught(repo, host_resolv):
    """The ten-day outage: MagicDNS frozen at container creation, then dead."""
    docker = _dns_docker({
        "pro-smokeping-1": (
            "nameserver 100.100.100.100\n"
            "nameserver fd7a:115c:a1e0::53\n"
            "search tailnet-example.ts.net lan\n"
        ),
        "healthy": "nameserver 192.168.86.1\n",
    })
    res = live_checks.check_container_dns_fresh(repo, docker, host_resolv)
    assert res.status is Status.WARN
    finding = res.findings[0].render()
    assert "100.100.100.100" in finding
    assert "pro-smokeping-1" in res.findings[0].where
    assert "force-recreate" in finding
    # SERVICE name, not the container name: `docker compose up` would
    # fail with "no such service" if given pro-smokeping-1.
    assert "--no-deps smokeping" in finding
    assert "--no-deps pro-smokeping-1" not in finding


def test_a_shell_less_image_is_skipped_not_flagged(repo, host_resolv):
    docker = FakeDocker({
        "ps --format {{.Names}}": (0, "distroless\n"),
        "exec distroless cat /etc/resolv.conf": (1, ""),
    })
    res = live_checks.check_container_dns_fresh(repo, docker, host_resolv)
    assert res.status is Status.SKIP


# -- a dedicated lead (docs/fleet.md, "A dedicated lead") ----------------------------------


@pytest.mark.parametrize("name", sorted(live_checks.LEAD_ABSENT))
def test_a_dedicated_lead_excuses_what_it_does_not_run(repo, name, monkeypatch):
    """Each check of a service a lead lacks by design is skipped with the
    reason, and never run: no SmokePing, config API, PostgreSQL or traffic
    meter there to fail on."""
    def must_not_run(*args, **kwargs):
        raise AssertionError(f"{name} ran on a dedicated lead")
    function = "check_" + name.replace("-", "_")
    monkeypatch.setattr(live_checks, function, must_not_run)
    results = {r.name: r for r in live_checks.run_all(
        repo, FakeDocker({}, present=False), environ={"SMOKING_PI_ROLE": "lead"})}
    assert results[name].status is Status.SKIP
    assert results[name].summary.startswith("absent by design on a dedicated lead (")


def test_a_dedicated_lead_keeps_every_other_check(repo, monkeypatch):
    lead = live_checks.run_all(repo, FakeDocker({}, present=False),
                               environ={"SMOKING_PI_ROLE": "lead"})
    every = live_checks.run_all(repo, FakeDocker({}, present=False), environ={})
    # The same checks, in the same order: only the reasons differ.
    assert [r.name for r in lead] == [r.name for r in every]
    for result in lead:
        if result.name in live_checks.LEAD_ABSENT:
            continue
        assert "dedicated lead" not in result.summary, result.name
    # Every Fleet check still runs on a lead.
    assert {"fleet-lead-role", "fleet-lead-credential", "fleet-node-certificates",
            "fleet-probe-sending",
            "fleet-probe-renewal", "dashboard-queries-run"} <= {r.name for r in lead}
    assert not any(n.startswith("fleet-") for n in live_checks.LEAD_ABSENT)
    # With the role `all` nothing is excused.
    assert not any("dedicated lead" in r.summary for r in every)


# -- a light probe (docs/fleet.md, "A light probe") ----------------------------------------

PROBE_NODE = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
PS_GRAFANA = "ps --filter label=com.docker.compose.service=grafana --format {{.Names}}"
PS_FLEET_AGENT = "ps --filter label=com.docker.compose.service=fleet-agent --format {{.Names}}"
CAT_AGENT = "exec pro-fleet-agent-1 cat /var/lib/fleet/status.json"


def _probe_repo(tmp_path, extra=""):
    env = tmp_path / "editions/pro/.env"
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text(f"SMOKING_PI_ROLE=probe\nFLEET_NODE_ID={PROBE_NODE}\n{extra}")
    return type("R", (), {"root": tmp_path})()


def _probe_agent(last_heartbeat):
    return FakeDocker({PS_FLEET_AGENT: (0, "pro-fleet-agent-1\n"),
                       CAT_AGENT: (0, json.dumps({"state": "enrolled",
                                                  "last_heartbeat": last_heartbeat}))})


PROBE_NOW = 1_765_000_000.0


def _iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def test_a_light_probe_excuses_the_dashboard_queries(repo, monkeypatch):
    every = live_checks.run_all(repo, FakeDocker({}, present=False), environ={})

    def must_not_run(*args, **kwargs):
        raise AssertionError("dashboard-queries-run ran on a light probe")
    monkeypatch.setattr(live_checks.dashboard_queries, "check_dashboard_queries_run",
                        must_not_run)
    results = {r.name: r for r in live_checks.run_all(
        repo, FakeDocker({}, present=False), environ={"SMOKING_PI_ROLE": "probe"})}
    res = results["dashboard-queries-run"]
    assert res.status is Status.SKIP
    assert res.summary.startswith("absent by design on a light probe (no Grafana here")
    # Every other check runs as on any host: a probe measures.
    assert [r.name for r in results.values()] == [r.name for r in every]
    for name in live_checks.LEAD_ABSENT:
        assert "absent by design" not in results[name].summary, name


def test_light_probe_check_skips_on_every_other_role(tmp_path):
    repo = _probe_repo(tmp_path)
    for role in ("all", "lead"):
        res = live_checks.check_light_probe(repo, _probe_agent(_iso(PROBE_NOW)),
                                            environ={"SMOKING_PI_ROLE": role}, now=lambda: PROBE_NOW)
        assert res.status is Status.SKIP
        assert res.summary.startswith("not a light probe")


def test_light_probe_says_where_its_dashboards_are(tmp_path):
    repo = _probe_repo(tmp_path, "FLEET_LEAD_GRAFANA_URL=http://lead.example.net:3000/\n")
    res = live_checks.check_light_probe(repo, _probe_agent(_iso(PROBE_NOW - 600)), environ={},
                                        now=lambda: PROBE_NOW)
    assert res.status is Status.OK
    assert "no dashboards here by design (a light probe)" in res.summary
    assert (f"on its lead: http://lead.example.net:3000/d/fleet-node-overview-v1"
            f"?var-node=node-{PROBE_NODE}") in res.summary
    # Without the lead's Grafana address: the lead still, and how to set it.
    repo = _probe_repo(tmp_path)
    res = live_checks.check_light_probe(repo, _probe_agent(_iso(PROBE_NOW - 600)), environ={},
                                        now=lambda: PROBE_NOW)
    assert res.status is Status.OK
    assert "smoking-pi links --lead-grafana URL" in res.summary


def test_light_probe_warns_when_it_has_not_reached_its_lead_for_hours(tmp_path):
    repo = _probe_repo(tmp_path)
    quiet = PROBE_NOW - live_checks.LIGHT_PROBE_SILENT - 3600
    res = live_checks.check_light_probe(repo, _probe_agent(_iso(quiet)), environ={},
                                        now=lambda: PROBE_NOW)
    assert res.status is Status.WARN
    text = " ".join(f.message for f in res.findings)
    assert "has not reached its lead since" in text and "(7 h)" in text
    assert "nothing is lost, but nothing shows them" in text
    assert "no dashboards here by design" in text
    # Within the limit: no warning (a short outage is ordinary).
    res = live_checks.check_light_probe(
        repo, _probe_agent(_iso(PROBE_NOW - live_checks.LIGHT_PROBE_SILENT + 60)), environ={},
        now=lambda: PROBE_NOW)
    assert res.status is Status.OK
    # Never reached it since the agent started.
    res = live_checks.check_light_probe(repo, _probe_agent(None), environ={}, now=lambda: PROBE_NOW)
    assert res.status is Status.WARN
    assert "since the agent started" in res.findings[0].message


def test_light_probe_warns_without_its_agent_or_with_a_grafana(tmp_path):
    repo = _probe_repo(tmp_path)
    res = live_checks.check_light_probe(repo, FakeDocker({}), environ={}, now=lambda: PROBE_NOW)
    assert res.status is Status.WARN
    assert "the fleet agent is not running" in res.findings[0].message
    docker = _probe_agent(_iso(PROBE_NOW))
    docker.responses[PS_GRAFANA] = (0, "pro-grafana-1\n")
    res = live_checks.check_light_probe(repo, docker, environ={}, now=lambda: PROBE_NOW)
    assert res.status is Status.WARN
    assert "a Grafana container runs on this light probe" in res.findings[0].message
    # No docker at all: skipped, not passed.
    res = live_checks.check_light_probe(repo, FakeDocker({}, present=False), environ={},
                                        now=lambda: PROBE_NOW)
    assert res.status is Status.SKIP


# -- a probe that keeps no database (MEASUREMENT_SINK=spool) ------------------------------


def _no_store_repo(tmp_path, sink="spool"):
    return _probe_repo(tmp_path, f"MEASUREMENT_SINK={sink}\n")


@pytest.mark.parametrize("name", sorted(live_checks.NO_STORE_ABSENT))
def test_a_probe_with_no_store_excuses_what_needs_influxdb(tmp_path, name, monkeypatch):
    """Each check that asks the local InfluxDB is skipped with the reason,
    and never run: there is no InfluxDB here by design, and the series it
    would read are in the spool and on the lead."""
    def must_not_run(*args, **kwargs):
        raise AssertionError(f"{name} ran on a probe with no store")
    monkeypatch.setattr(live_checks, "check_" + name.replace("-", "_"), must_not_run)
    results = {r.name: r for r in live_checks.run_all(
        _no_store_repo(tmp_path), FakeDocker({}, present=False), environ={})}
    assert results[name].status is Status.SKIP
    assert results[name].summary.startswith("absent by design on a probe with no store (")
    assert live_checks.NO_STORE_ABSENT[name] in results[name].summary


def test_a_probe_with_no_store_keeps_every_other_check(tmp_path):
    spool = live_checks.run_all(_no_store_repo(tmp_path), FakeDocker({}, present=False),
                                environ={})
    every = live_checks.run_all(_no_store_repo(tmp_path, sink="influxdb"),
                                FakeDocker({}, present=False), environ={})
    # The same checks, in the same order: only the reasons differ.
    assert [r.name for r in spool] == [r.name for r in every]
    for res in spool:
        if res.name in live_checks.NO_STORE_ABSENT:
            continue
        assert "probe with no store" not in res.summary, res.name
    # Still a probe: what a light probe lacks is excused as before, and the
    # measuring checks (SmokePing, the config API, the traffic meter) run.
    by_name = {r.name: r for r in spool}
    assert by_name["dashboard-queries-run"].summary.startswith(
        "absent by design on a light probe")
    for name in ("targets-measured", "targets-labeled", "config-manager-database",
                 "uplink-counters", "disk-free"):
        assert "absent by design" not in by_name[name].summary, name
    # A probe with a store (the sink unset, or influxdb) is unchanged: every
    # InfluxDB check runs and says for itself why it could not.
    assert not any("probe with no store" in r.summary for r in every)
    assert not any("probe with no store" in r.summary for r in live_checks.run_all(
        _probe_repo(tmp_path), FakeDocker({}, present=False), environ={}))


def test_measurement_sink_from_the_command_or_the_env_file(tmp_path):
    env = tmp_path / "editions/pro/.env"
    env.parent.mkdir(parents=True)
    repo = type("R", (), {"root": tmp_path})()
    env.write_text("SMOKING_PI_ROLE=probe\n")
    assert live_checks.measurement_sink(repo, environ={}) == "influxdb"
    env.write_text("SMOKING_PI_ROLE=probe\nMEASUREMENT_SINK=spool\n")
    assert live_checks.measurement_sink(repo, environ={}) == "spool"
    # What the command passes wins over the file, and anything but `spool`
    # is the InfluxDB every existing host writes.
    assert live_checks.measurement_sink(repo, environ={"MEASUREMENT_SINK": "influxdb"}) \
        == "influxdb"
    env.write_text("SMOKING_PI_ROLE=probe\nMEASUREMENT_SINK=  \n")
    assert live_checks.measurement_sink(repo, environ={}) == "influxdb"
    env.write_text("SMOKING_PI_ROLE=probe\nMEASUREMENT_SINK=spol\n")
    assert live_checks.measurement_sink(repo, environ={}) == "influxdb"
    other = tmp_path / "elsewhere.env"
    other.write_text("SMOKING_PI_ROLE=probe\nMEASUREMENT_SINK='spool'\n")
    assert live_checks.measurement_sink(
        repo, environ={"SMOKING_PI_ENV_FILE": str(other)}) == "spool"
    # The role too, as cli/lib/core.sh probe_sink reads it: only a light
    # probe's overlay leaves InfluxDB out, so the setting alone changes
    # nothing on a host whose InfluxDB runs.
    for role in ("all", "lead"):
        env.write_text(f"SMOKING_PI_ROLE={role}\nMEASUREMENT_SINK=spool\n")
        assert live_checks.measurement_sink(repo, environ={}) == "influxdb"
        assert not any("probe with no store" in r.summary for r in live_checks.run_all(
            repo, FakeDocker({}, present=False), environ={}))


def test_light_probe_says_a_spool_keeps_what_has_not_reached_the_lead(tmp_path):
    repo = _no_store_repo(tmp_path)
    quiet = PROBE_NOW - live_checks.LIGHT_PROBE_SILENT - 3600
    res = live_checks.check_light_probe(repo, _probe_agent(_iso(quiet)), environ={},
                                        now=lambda: PROBE_NOW)
    assert res.status is Status.WARN
    text = " ".join(f.message for f in res.findings)
    assert "kept in its spool, which the agent ships to the lead" in text
    assert "nothing is lost, but nothing shows them" in text
    # A probe with its own database says what it said before.
    res = live_checks.check_light_probe(_probe_repo(tmp_path), _probe_agent(_iso(quiet)),
                                        environ={}, now=lambda: PROBE_NOW)
    assert "kept here and queued for the lead" in res.findings[0].message


def test_host_role_from_the_command_or_the_env_file(tmp_path):
    env = tmp_path / "editions/pro/.env"
    env.parent.mkdir(parents=True)
    repo = type("R", (), {"root": tmp_path})()
    assert live_checks.host_role(repo, environ={}) == "all"
    env.write_text("SMOKING_PI_ROLE=lead\n")
    assert live_checks.host_role(repo, environ={}) == "lead"
    assert live_checks.host_role(repo, environ={"SMOKING_PI_ROLE": "all"}) == "all"
    other = tmp_path / "elsewhere.env"
    other.write_text("SMOKING_PI_ROLE='lead'\n")
    env.write_text("SMOKING_PI_ROLE=all\n")
    assert live_checks.host_role(repo, environ={"SMOKING_PI_ENV_FILE": str(other)}) == "lead"


def test_unreadable_host_resolv_skips(repo, tmp_path):
    docker = _dns_docker({"c1": "nameserver 1.1.1.1\n"})
    missing = tmp_path / "nope.conf"
    res = live_checks.check_container_dns_fresh(repo, docker, missing)
    assert res.status is Status.SKIP


def test_run_all_returns_every_check(repo, host_resolv):
    results = live_checks.run_all(repo, FakeDocker({}, present=False))
    assert [r.name for r in results] == [
        "deployed-code-current",
        "container-dns-fresh",
        "config-manager-database",
        "targets-measured",
        "targets-labeled",
        "silent-series",
        "targets-in-tsdb",
        "monitor-radio",
        "uplink-interface",
        "public-address",
        "listen-address",
        "uplink-counters",
        "avahi-host-name",
        "disk-free",
        "grafana-access-login",
        "influxdb-query-limits",
        "fleet-lead-role",
        "fleet-lead-credential",
        "fleet-probe-sending",
        "fleet-probe-verified",
        "fleet-probe-renewal",
        "fleet-node-certificates",
        "spool-health",
        "spool-shared",
        "pathmeter-targets",
        "light-probe",
        "grafana-data-sources-read-only",
        "dashboard-queries-run",
    ]
    # Without a daemon the two Docker checks skip rather than report a broken
    # deployment. uplink-interface asks the kernel, not Docker, so it answers
    # on any Linux host and is not part of that guarantee.
    by_name = {r.name: r for r in results}
    assert by_name["deployed-code-current"].status is Status.SKIP
    assert by_name["container-dns-fresh"].status is Status.SKIP
    assert by_name["uplink-interface"].status is not Status.FAIL


def test_a_custom_compose_project_name_is_still_found(repo):
    """The container name depends on the compose project, so it is not a key.

    Hardcoding `pro-alerter-1` meant `COMPOSE_PROJECT_NAME=home` made this
    check report "nothing is running" while the alerter was up — a drift
    check that silently stops checking, which is worse than not having one.
    """
    responses = {
        k.replace("pro-alerter-1", "home-alerter-1"): v
        for k, v in _healthy_alerter(repo, container="home-alerter-1").items()
    }
    res = live_checks.check_deployed_code_current(repo, FakeDocker(responses))
    assert res.status is Status.OK, [f.render() for f in res.findings]
    assert "3 deployed files" in res.summary


def test_a_broken_docker_daemon_does_not_read_as_nothing_running(repo):
    """`docker` on PATH says nothing about the daemon being reachable.

    container_for_service() returns None for both "no match" and "command
    failed", so a dead daemon or a user outside the docker group reported a
    clean SKIP meaning "nothing deployed" — hiding an inability to verify,
    which is the failure this check exists to catch wearing a disguise.
    """
    docker = FakeDocker({"ps": (1, "")})
    res = live_checks.check_deployed_code_current(repo, docker)
    assert res.status is Status.SKIP
    assert "docker ps failed" in res.summary
    assert "cannot verify" in res.summary


def test_a_systemd_resolved_host_does_not_flag_every_container(host_resolv, repo, tmp_path):
    """The most common Linux DNS setup must not light up the whole stack.

    On systemd-resolved, /etc/resolv.conf is just `nameserver 127.0.0.53`.
    Docker never hands that to a container — it substitutes the real
    upstreams — so comparing against the stub marked every container stale.
    """
    stub = tmp_path / "stub-resolv.conf"
    stub.write_text("nameserver 127.0.0.53\noptions edns0\n")
    docker = _dns_docker({"pro-grafana-1": "nameserver 192.168.86.1\n"})
    res = live_checks.check_container_dns_fresh(repo, docker, stub)
    assert res.status is Status.SKIP, [f.render() for f in res.findings]
    assert "non-loopback" in res.summary


def _compose_with_dns(repo, service: str, entries: list[str]) -> None:
    repo.compose.parent.mkdir(parents=True, exist_ok=True)
    body = "services:\n  %s:\n    dns:\n%s" % (
        service, "".join(f"      - {e}\n" for e in entries)
    )
    repo.compose.write_text(body)


def test_a_deliberately_pinned_resolver_is_not_stale(repo, host_resolv):
    """smokeping pins public resolvers on purpose; that is not drift.

    Without this, the pin introduced to STOP the container inheriting a
    resolver that later evaporates would itself warn on every run — and a
    check that always warns is one nobody reads, which costs exactly the
    silent outage this exists to catch.
    """
    _compose_with_dns(repo, "smokeping", ["1.1.1.1", "8.8.8.8"])
    docker = _dns_docker(
        {"pro-smokeping-1": "nameserver 1.1.1.1\nnameserver 8.8.8.8\n"}
    )
    res = live_checks.check_container_dns_fresh(repo, docker, host_resolv)
    assert res.status is Status.OK
    assert res.findings == []


def test_a_pin_expressed_as_a_compose_default_is_honoured(repo, host_resolv):
    """The real file writes ${SMOKEPING_DNS:-1.1.1.1}, not a bare literal."""
    _compose_with_dns(
        repo, "smokeping",
        ["${SMOKEPING_DNS:-1.1.1.1}", "${SMOKEPING_DNS_FALLBACK:-8.8.8.8}"],
    )
    docker = _dns_docker(
        {"pro-smokeping-1": "nameserver 1.1.1.1\nnameserver 8.8.8.8\n"}
    )
    assert live_checks.check_container_dns_fresh(
        repo, docker, host_resolv).status is Status.OK


def test_a_pin_does_not_excuse_an_unpinned_resolver(repo, host_resolv):
    """The pin must not become a blanket amnesty.

    This is the failure mode of the fix: silence the warning so thoroughly
    that the frozen-VPN resolver stops being reported too. Same container,
    same pin — but the resolver it actually holds is neither pinned nor the
    host's, which is the ten-day outage.
    """
    _compose_with_dns(repo, "smokeping", ["1.1.1.1"])
    docker = _dns_docker(
        {"pro-smokeping-1": "nameserver 100.100.100.100\n"}
    )
    res = live_checks.check_container_dns_fresh(repo, docker, host_resolv)
    assert res.status is Status.WARN
    assert "100.100.100.100" in res.findings[0].message


def test_a_pin_on_one_service_does_not_cover_another(repo, host_resolv):
    """Pins are per-service; smokeping's must not excuse grafana's."""
    _compose_with_dns(repo, "smokeping", ["1.1.1.1"])
    docker = _dns_docker({"pro-grafana-1": "nameserver 1.1.1.1\n"})
    res = live_checks.check_container_dns_fresh(repo, docker, host_resolv)
    assert res.status is Status.WARN


# ---------------------------------------------------------------------------
# uplink-interface
# ---------------------------------------------------------------------------


def _route(tmp_path, rows):
    """A /proc/net/route: rows of (iface, destination, metric)."""
    p = tmp_path / "route"
    p.write_text(
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
        + "".join(
            f"{i}\t{d}\t0156A8C0\t0003\t0\t0\t{m}\t00000000\n" for i, d, m in rows
        )
    )
    return p


def _route6(tmp_path, rows):
    """A /proc/net/ipv6_route: rows of (iface, dest, prefixlen, metric, flags)."""
    zeros = "0" * 32
    p = tmp_path / "ipv6_route"
    p.write_text(
        "".join(
            f"{d} {plen} {zeros} 00 {zeros} {m} 00000001 00000000 {f}    {i}\n"
            for i, d, plen, m, f in rows
        )
    )
    return p


def _sysnet(tmp_path, interfaces):
    """/sys/class/net: {name: is_wireless}."""
    root = tmp_path / "sysnet"
    for name, wireless in interfaces.items():
        d = root / name
        d.mkdir(parents=True)
        if wireless:
            (d / "phy80211").mkdir()
    return root


def test_a_wireless_uplink_is_named(tmp_path):
    """The reference Pi: eth0 dark, everything measured through wlan0."""
    res = live_checks.check_uplink_interface(
        _route(tmp_path, [("wlan0", "00000000", 600)]),
        tmp_path / "no-ipv6",
        _sysnet(tmp_path, {"eth0": False, "wlan0": True}),
    )
    assert res.status is Status.OK
    assert "wlan0" in res.summary and "wireless" in res.summary


def test_a_wired_uplink_says_so(tmp_path):
    """Otherwise an empty Wi-Fi dashboard looks like a broken collector."""
    res = live_checks.check_uplink_interface(
        _route(tmp_path, [("eth0", "00000000", 100)]),
        tmp_path / "no-ipv6",
        _sysnet(tmp_path, {"eth0": False, "wlan0": True}),
    )
    assert res.status is Status.OK
    assert "eth0" in res.summary and "wired" in res.summary


def test_both_up_names_the_one_the_kernel_uses(tmp_path):
    res = live_checks.check_uplink_interface(
        _route(tmp_path, [("wlan0", "00000000", 600), ("eth0", "00000000", 100)]),
        tmp_path / "no-ipv6",
        _sysnet(tmp_path, {"eth0": False, "wlan0": True}),
    )
    assert "eth0" in res.summary


def test_both_up_names_the_standby(tmp_path):
    """A cable plugged into a Wi-Fi Pi: normal, so OK, but the day the cable
    goes every series moves to wlan0, and the line says so beforehand."""
    res = live_checks.check_uplink_interface(
        _route(tmp_path, [("wlan0", "00000000", 600), ("eth0", "00000000", 100)]),
        tmp_path / "no-ipv6",
        _sysnet(tmp_path, {"eth0": False, "wlan0": True}),
    )
    assert res.status is Status.OK
    assert res.summary.startswith("measuring over eth0 (wired, IPv4)")
    assert "wlan0 also has a default route" in res.summary


def test_a_virtual_standby_is_not_named(tmp_path):
    """Tailscale's own default route (exit node off) is not an uplink."""
    res = live_checks.check_uplink_interface(
        _route(tmp_path, [("wlan0", "00000000", 600), ("tailscale0", "00000000", 5000)]),
        tmp_path / "no-ipv6",
        _sysnet(tmp_path, {"wlan0": True}),
    )
    assert res.summary == "measuring over wlan0 (wireless, IPv4)"


def test_a_tunnel_carrying_the_default_route_warns(tmp_path):
    """THE failure: the numbers describe the tunnel, and the Wi-Fi verdict is
    off because no wireless interface carries the default route."""
    res = live_checks.check_uplink_interface(
        _route(tmp_path, [("tailscale0", "00000000", 50)]),
        tmp_path / "no-ipv6",
        _sysnet(tmp_path, {"tailscale0": False, "wlan0": True}),
    )
    assert res.status is Status.WARN
    assert "tailscale0" in res.findings[0].message


def test_a_docker_bridge_warns_too(tmp_path):
    res = live_checks.check_uplink_interface(
        _route(tmp_path, [("docker0", "00000000", 0)]),
        tmp_path / "no-ipv6",
        _sysnet(tmp_path, {"docker0": False}),
    )
    assert res.status is Status.WARN


def test_no_default_route_at_all_warns(tmp_path):
    res = live_checks.check_uplink_interface(
        _route(tmp_path, [("wlan0", "0056A8C0", 600)]),
        _route6(tmp_path, []),
        _sysnet(tmp_path, {"wlan0": True}),
    )
    assert res.status is Status.WARN
    assert "no default route" in res.findings[0].message


def test_a_v6_only_host_falls_back_to_the_v6_route(tmp_path):
    res = live_checks.check_uplink_interface(
        _route(tmp_path, []),
        _route6(tmp_path, [("wlan0", "0" * 32, "00", "00000400", "00000003")]),
        _sysnet(tmp_path, {"wlan0": True}),
    )
    assert res.status is Status.OK
    assert "wlan0" in res.summary and "IPv6" in res.summary


def test_the_unreachable_lo_entries_are_not_an_uplink(tmp_path):
    """::/0 appears twice on lo as a reject route; matching the destination
    alone would report lo as the interface being measured."""
    zeros = "0" * 32
    res = live_checks.check_uplink_interface(
        _route(tmp_path, []),
        _route6(tmp_path, [("lo", zeros, "00", "ffffffff", "00200200")] * 2),
        _sysnet(tmp_path, {"lo": False}),
    )
    assert res.status is Status.WARN
    assert "no default route" in res.findings[0].message


def test_a_gateway_less_v6_default_route_still_names_the_uplink(tmp_path):
    """wg-quick installs `default dev wg0` with no via. Observed on a real
    kernel: flags 0x00000001 — RTF_UP and NOT RTF_GATEWAY. Requiring a
    gateway turned "your uplink is a tunnel" into "no default route"."""
    res = live_checks.check_uplink_interface(
        _route(tmp_path, []),
        _route6(tmp_path, [("wg0", "0" * 32, "00", "00000064", "00000001")]),
        _sysnet(tmp_path, {"wg0": False, "wlan0": True}),
    )
    assert res.status is Status.WARN
    assert "wg0" in res.findings[0].message
    assert "tunnel" in res.findings[0].message


def test_an_unreachable_v4_default_route_is_not_an_interface(tmp_path):
    """`ip route add unreachable default` is listed with the interface name
    literally "*" (observed: flags 0201). Reporting "*" as the interface
    being measured would be worse than reporting nothing."""
    p = tmp_path / "route"
    p.write_text(
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
        "*\t00000000\t00000000\t0201\t0\t0\t100\t00000000\n"
        "wlan0\t00000000\t0156A8C0\t0003\t0\t0\t600\t00000000\n"
    )
    res = live_checks.check_uplink_interface(
        p, tmp_path / "no-ipv6", _sysnet(tmp_path, {"wlan0": True})
    )
    assert res.status is Status.OK
    assert "wlan0" in res.summary


def test_a_host_without_proc_net_is_skipped(tmp_path):
    res = live_checks.check_uplink_interface(
        tmp_path / "none", tmp_path / "none6", tmp_path / "sysnet"
    )
    assert res.status is Status.SKIP


# -- config-manager-database -----------------------------------------------------

PS_CM = "ps --filter label=com.docker.compose.service=config-manager --format {{.Names}}"
EXEC_CM = "exec pro-config-manager-1 python -c"


def _cm(mode: str, rc: int = 0) -> FakeDocker:
    return FakeDocker({PS_CM: (0, "pro-config-manager-1\n"), EXEC_CM: (rc, mode + "\n")})


def test_config_manager_on_its_database_is_ok():
    assert live_checks.check_config_manager_database(_cm("db")).status == Status.OK


def test_config_manager_in_yaml_mode_with_a_database_configured_fails():
    # v2.13.0-2.13.6: SQLAlchemy 2.1 picked a driver the image lacks.
    res = live_checks.check_config_manager_database(_cm("yaml:ModuleNotFoundError"))
    assert res.status == Status.FAIL
    assert "ModuleNotFoundError" in res.findings[0].message


def test_no_database_configured_is_ok():
    assert live_checks.check_config_manager_database(_cm("no-url")).status == Status.OK


def test_unanswered_probe_warns_and_missing_docker_skips():
    assert live_checks.check_config_manager_database(_cm("", rc=1)).status == Status.WARN
    assert live_checks.check_config_manager_database(
        FakeDocker({}, present=False)).status == Status.SKIP
    assert live_checks.check_config_manager_database(FakeDocker({PS_CM: (0, "")})).status == Status.SKIP


# -- targets-measured ---------------------------------------------------------------


def _measured(body, rc: int = 0) -> FakeDocker:
    out = body if isinstance(body, str) else json.dumps(body)
    return FakeDocker({PS_CM: (0, "pro-config-manager-1\n"), EXEC_CM: (rc, out + "\n")})


def _rows(**states):
    return [{"name": f"{state}{i}", "state": state}
            for state, n in states.items() for i in range(n)]


def test_every_target_fresh_is_ok():
    res = live_checks.check_targets_measured(
        _measured({"available": True, "targets": _rows(fresh=78)}))
    assert res.status == Status.OK
    assert res.summary == "all 78 configured targets are measured"


def test_sample_config_race_fails_and_names_the_restart():
    # #303/#304: 22 of 22 configured targets without an RRD, doctor green.
    res = live_checks.check_targets_measured(
        _measured({"available": True, "targets": _rows(missing=22)}))
    assert res.status == Status.FAIL
    assert "none of the 22 configured targets" in res.findings[0].message
    assert "restart smokeping" in res.findings[0].message


def test_some_missing_and_stale_targets_fail_by_name():
    res = live_checks.check_targets_measured(_measured(
        {"available": True, "targets": _rows(fresh=5, missing=1, stale=2)}))
    assert res.status == Status.FAIL
    assert [f.message for f in res.findings] == [
        "1 configured target(s) never got SmokePing data: missing0",
        "2 target(s) stopped getting SmokePing data: stale0, stale1",
    ]


def test_a_stack_inside_its_first_steps_is_not_a_failure():
    # /measurements calls a target pending until two steps after SmokePing
    # (or the target) started.
    res = live_checks.check_targets_measured(
        _measured({"available": True, "targets": _rows(pending=22)}))
    assert res.status == Status.OK
    assert "22 waiting for their first step" in res.summary


def test_long_lists_are_cut():
    res = live_checks.check_targets_measured(_measured(
        {"available": True, "targets": _rows(fresh=1, stale=20)}))
    assert res.findings[0].message.endswith(" ...")
    assert res.findings[0].message.count("stale") == live_checks.MEASURED_SHOWN


def test_unanswered_or_unavailable_warns_and_absent_skips():
    assert live_checks.check_targets_measured(_measured("", rc=1)).status == Status.WARN
    assert live_checks.check_targets_measured(_measured("<html>")).status == Status.WARN
    res = live_checks.check_targets_measured(
        _measured({"available": False, "reason": "no generated Targets file yet"}))
    assert res.status == Status.WARN
    assert "no generated Targets file yet" in res.findings[0].message
    assert live_checks.check_targets_measured(
        FakeDocker({}, present=False)).status == Status.SKIP
    assert live_checks.check_targets_measured(FakeDocker({PS_CM: (0, "")})).status == Status.SKIP


def test_no_configured_target_is_not_all_measured():
    res = live_checks.check_targets_measured(_measured({"available": True, "targets": []}))
    assert res.status == Status.WARN
    assert "no configured target" in res.findings[0].message


def test_the_token_stays_in_the_container():
    # The exact argv: no -e, nothing but the probe, which reads the token from
    # the container's own environment.
    docker = _measured({"available": True, "targets": _rows(fresh=1)})
    live_checks.check_targets_measured(docker)
    assert docker.calls[-1] == " ".join(
        ["exec", "pro-config-manager-1", "python", "-c", live_checks._MEASUREMENTS_PROBE])
    assert "os.environ.get('CONFIG_API_TOKEN')" in live_checks._MEASUREMENTS_PROBE


# -- targets-measured on Basic (no config-manager) ----------------------------------

REAL_REPO = Repo(pathlib.Path(__file__).resolve().parents[4])
PS_SP = "ps --filter label=com.docker.compose.service=smokeping --format {{.Names}}"
EXEC_SP = "exec smokeping-basic sh -c"
INSPECT_SP = "inspect -f {{.State.StartedAt}} smokeping-basic"
BASIC_TARGETS = """*** Targets ***
probe = FPing
+ websites
++ Google
host = www.google.com
++ NYT
host = www.nytimes.com
"""


def _basic(rrds: dict[str, float], started: float, rc: int = 0,
           targets: str = BASIC_TARGETS) -> FakeDocker:
    """A Basic host: SmokePing only. `rrds` maps an RRD path to its age in
    seconds; `started` is how long ago the container started."""
    import time
    now = time.time()
    found = "".join(f"{now - age:.1f} {path}\n" for path, age in rrds.items())
    split = live_checks._SPLIT
    out = f"{targets}{split}\n{split}\n{split}\n{found}"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.123456789Z", time.gmtime(now - started))
    return FakeDocker({PS_SP: (0, "smokeping-basic\n"), EXEC_SP: (rc, out),
                       INSPECT_SP: (0, stamp + "\n")})


def test_basic_every_target_fresh_is_ok():
    docker = _basic({"websites/Google.rrd": 100, "websites/NYT.rrd": 200}, started=86400)
    res = live_checks.check_targets_measured(docker, REAL_REPO)
    assert res.status == Status.OK, res.findings
    assert res.summary == "all 2 configured targets are measured"


def test_basic_measuring_nothing_fails():
    # #320: a Basic SmokePing that never wrote an RRD read 19 ok / 0 fail.
    res = live_checks.check_targets_measured(_basic({}, started=3600), REAL_REPO)
    assert res.status == Status.FAIL
    assert "none of the 2 configured targets" in res.findings[0].message


def test_basic_stale_and_missing_fail():
    docker = _basic({"websites/Google.rrd": 7200}, started=86400)
    res = live_checks.check_targets_measured(docker, REAL_REPO)
    assert res.status == Status.FAIL
    assert [f.message for f in res.findings] == [
        "1 configured target(s) never got SmokePing data: NYT",
        "1 target(s) stopped getting SmokePing data: Google",
    ]


def test_basic_just_started_is_pending_not_missing():
    res = live_checks.check_targets_measured(_basic({}, started=60), REAL_REPO)
    assert res.status == Status.OK
    assert "2 waiting for their first step" in res.summary


def test_basic_unreadable_or_no_freshness_module_warns():
    assert live_checks.check_targets_measured(
        _basic({}, started=60, rc=1), REAL_REPO).status == Status.WARN
    res = live_checks.check_targets_measured(
        _basic({}, started=60), Repo(pathlib.Path("/nonexistent")))
    assert res.status == Status.WARN
    assert "freshness.py is missing or unreadable" in res.findings[0].message


def test_basic_targets_without_a_final_newline_still_split():
    docker = _basic({"websites/Google.rrd": 100, "websites/NYT.rrd": 200}, started=86400,
                    targets=BASIC_TARGETS.rstrip("\n"))
    res = live_checks.check_targets_measured(docker, REAL_REPO)
    assert res.status == Status.OK, res.findings


def test_a_smokeping_that_exited_fails_and_none_at_all_skips():
    ps_all = "ps -a --filter label=com.docker.compose.service=smokeping"
    exited = FakeDocker({PS_SP: (0, ""), ps_all: (0, "smokeping-basic Exited (1) 3 hours ago\n")})
    res = live_checks.check_targets_measured(exited, REAL_REPO)
    assert res.status == Status.FAIL
    assert "Exited (1)" in res.findings[0].message
    none = FakeDocker({PS_SP: (0, ""), ps_all: (0, "")})
    assert live_checks.check_targets_measured(none, REAL_REPO).status == Status.SKIP


def test_a_freshness_module_that_does_not_load_warns(tmp_path):
    broken = tmp_path / live_checks.FRESHNESS
    broken.parent.mkdir(parents=True)
    broken.write_text("this is not python\n")
    res = live_checks.check_targets_measured(_basic({}, started=60), Repo(tmp_path))
    assert res.status == Status.WARN


# -- silent-series ------------------------------------------------------------------

PS_INFLUX = "ps --filter label=com.docker.compose.service=influxdb --format {{.Names}}"
EXEC_INFLUX = "exec pro-influxdb-1 sh -c"
CSV_HEAD = "#group,false,false,false\n#datatype,string,long,string\n#default,_result,,\n,result,table,target\n"


PS_SMOKEPING = "ps --filter label=com.docker.compose.service=smokeping --format {{.Names}}"
CAT_TARGETS = "exec pro-smokeping-1 cat /config/Targets"


CAT_CPE = "exec pro-smokeping-1 cat /config/CPE_Targets"


def _influx(targets, rc=0, written=True, measured=None, targets_rc=0, cpe=None):
    """`measured` is the Targets file's content, `cpe` the CPE_Targets it
    includes (None: not written yet); no `measured` means no SmokePing."""
    rows = list(targets) + ([live_checks.ANY_POINT] if written else [])
    body = CSV_HEAD + "".join(f",,0,{t}\n" for t in rows)
    responses = {PS_INFLUX: (0, "pro-influxdb-1\n"), EXEC_INFLUX: (rc, body)}
    if measured is not None:
        responses[PS_SMOKEPING] = (0, "pro-smokeping-1\n")
        responses[CAT_TARGETS] = (targets_rc, measured)
        if cpe is not None:
            responses[CAT_CPE] = (0, cpe)
    return FakeDocker(responses)


TARGETS = """*** Targets ***
probe = FPing
menu = Top
+ topsites
menu = Top sites
++ Amazon
host = www.amazon.com
+ websites
probe = Curl
++ W_hbo_com_h1
host = hbo.com

@include /config/CPE_Targets
"""
CPE_TARGETS = """+ CPE
menu = Gateway
++ CPE_IPv4
host = 192.168.1.1
"""


def test_nothing_written_in_a_day_is_not_every_series_answering():
    """An empty answer used to read as all clear: nothing silent, nothing written."""
    res = live_checks.check_silent_series(_influx([], written=False))
    assert res.status == Status.WARN
    assert "no latency point" in res.findings[0].message
    assert "every series answered" not in res.summary


def test_every_series_answering_is_ok():
    res = live_checks.check_silent_series(_influx([]))
    assert res.status == Status.OK and "every series answered" in res.summary


def test_silent_targets_and_adopted_layers_are_named_apart():
    res = live_checks.check_silent_series(_influx(["Amazon", "W_hbo_com_h1", "W_hbo_com_h3"]))
    assert res.status == Status.WARN
    configured, adopted = (f.message for f in res.findings)
    assert "1 target(s)" in configured and "Amazon" in configured
    # Counted, not `in`: CodeQL reads a host `in` a string as URL sanitizing.
    assert configured.count("www.amazon.com") == 1
    assert "2 layer(s)" in adopted and "smoking-pi dns adopt" in adopted


def test_targets_no_longer_measured_are_not_silent():
    """`dns adopt` deactivated W_hbo_com_h3 an hour ago: its dead points stay in
    the 24 h window, and advising `dns adopt` again would be wrong for ~8 h."""
    docker = _influx(["Amazon", "W_hbo_com_h1", "W_hbo_com_h3"], measured=TARGETS)
    res = live_checks.check_silent_series(docker)
    assert res.status == Status.WARN
    configured, adopted = (f.message for f in res.findings)
    assert "1 target(s)" in configured and "Amazon" in configured
    assert "1 layer(s)" in adopted and "W_hbo_com_h1" in adopted
    assert "W_hbo_com_h3" not in adopted


def test_every_silent_target_deactivated_is_ok():
    res = live_checks.check_silent_series(_influx(["W_hbo_com_h3"], measured=TARGETS))
    assert res.status == Status.OK


def test_a_silent_gateway_in_the_included_cpe_targets_is_still_reported():
    """CPE_IPv4 is in CPE_Targets, which Targets @includes, not in Targets."""
    res = live_checks.check_silent_series(
        _influx(["CPE_IPv4", "W_hbo_com_h3"], measured=TARGETS, cpe=CPE_TARGETS))
    assert res.status == Status.WARN
    (configured,) = (f.message for f in res.findings)
    assert "1 target(s)" in configured and "CPE_IPv4" in configured


def test_a_missing_cpe_targets_file_is_not_an_unreadable_targets_file():
    """Before cpe_discovery first runs the include is absent: Targets still counts."""
    res = live_checks.check_silent_series(_influx(["W_hbo_com_h3"], measured=TARGETS))
    assert res.status == Status.OK


@pytest.mark.parametrize("docker", [
    pytest.param(lambda s: _influx(s), id="no-smokeping-container"),
    pytest.param(lambda s: _influx(s, measured=TARGETS, targets_rc=1), id="cat-fails"),
    pytest.param(lambda s: _influx(s, measured="*** Targets ***\nprobe = FPing\n"),
                 id="no-target-lines"),
])
def test_unreadable_or_empty_targets_keeps_every_finding(docker):
    """Not knowing what is measured is not "nothing is measured"."""
    res = live_checks.check_silent_series(docker(["Amazon", "W_hbo_com_h3"]))
    assert len(res.findings) == 2


def test_targets_are_read_only_when_something_is_silent():
    docker = _influx([], measured=TARGETS)
    live_checks.check_silent_series(docker)
    assert not any(c.startswith(CAT_TARGETS) for c in docker.calls)


def test_the_token_never_reaches_this_hosts_command_line():
    docker = _influx([])
    live_checks.check_silent_series(docker)
    call = next(c for c in docker.calls if c.startswith(EXEC_INFLUX))
    assert "$DOCKER_INFLUXDB_INIT_ADMIN_TOKEN" in call  # expanded inside the container
    assert "r.n >= 200" in call  # a target added this morning is new, not silent


def test_no_influx_skips_and_a_failed_query_warns():
    assert live_checks.check_silent_series(FakeDocker({PS_INFLUX: (0, "")})).status == Status.SKIP
    assert live_checks.check_silent_series(FakeDocker({}, present=False)).status == Status.SKIP
    assert live_checks.check_silent_series(_influx([], rc=1)).status == Status.WARN


def _proc(tmp_path, titles):
    for pid, title in titles.items():
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(title.encode())
    (tmp_path / "self").mkdir()
    return tmp_path


AVAHI = "avahi-daemon: running [{}]\0"


@pytest.mark.parametrize("hostname,title", [
    ("smokingpi", "smokingpi.local"),
    ("SmokingPi.lan", "smokingpi.local"),   # FQDN, mixed case
    ("rack-2", "rack-2.local"),             # a hostname that ends in -2
])
def test_avahi_answering_for_the_hostname_is_ok(tmp_path, hostname, title):
    proc = _proc(tmp_path, {1: "/sbin/init\0", 689: AVAHI.format(title)})
    res = live_checks.check_avahi_host_name(proc, hostname=hostname)
    assert res.status.value == "ok" and title in res.summary


@pytest.mark.parametrize("hostname,title", [
    ("smokingpi", "smokingpi-2.local"),
    ("rack-2", "rack-2-2.local"),
])
def test_avahi_renamed_after_a_conflict_warns_with_the_fix(tmp_path, hostname, title):
    proc = _proc(tmp_path, {689: AVAHI.format(title), 690: "avahi-daemon: chroot helper\0"})
    res = live_checks.check_avahi_host_name(proc, hostname=hostname)
    assert res.status.value == "warn"
    msg = res.findings[0].message
    assert f"{title}, not {hostname}.local" in msg
    assert "systemctl restart avahi-daemon" in msg and "smoking-pi.local" in msg


@pytest.mark.parametrize("title", ["pi.local", "smokingpi.lan"])
def test_a_configured_name_is_reported_not_judged(tmp_path, title):
    proc = _proc(tmp_path, {689: AVAHI.format(title)})
    res = live_checks.check_avahi_host_name(proc, hostname="smokingpi")
    assert res.status.value == "ok" and "set in its configuration" in res.summary


def test_avahi_answers_whatever_its_state_word(tmp_path):
    """The reference Pi's title stayed at "registering [smokingpi.local]"
    with Avahi running and answering: the name, not the word, is the check."""
    proc = _proc(tmp_path, {689: "avahi-daemon: registering [smokingpi.local]\0",
                            690: "avahi-daemon: chroot helper\0"})
    res = live_checks.check_avahi_host_name(proc, hostname="smokingpi")
    assert res.status.value == "ok" and "smokingpi.local" in res.summary


def test_a_renamed_name_warns_in_any_state_and_a_title_without_a_name_is_skipped(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    proc = _proc(tmp_path / "a", {689: "avahi-daemon: registering [smokingpi-2.local]\0"})
    assert live_checks.check_avahi_host_name(proc, hostname="smokingpi").status.value == "warn"
    proc = _proc(tmp_path / "b", {689: "avahi-daemon: collision\0"})
    assert live_checks.check_avahi_host_name(proc, hostname="smokingpi").status.value == "skip"


def test_no_avahi_is_skipped(tmp_path):
    res = live_checks.check_avahi_host_name(_proc(tmp_path, {1: "/sbin/init\0"}),
                                            hostname="x")
    assert res.status.value == "skip" and "not running" in res.summary


def test_hidden_processes_skip_with_their_own_reason(tmp_path):
    # hidepid: the pid directories are listed, their cmdline is not readable.
    (tmp_path / "689").mkdir()
    res = live_checks.check_avahi_host_name(tmp_path, hostname="x")
    assert res.status.value == "skip" and "hidepid" in res.summary


# --- disk-free ------------------------------------------------------------

GB = 10**9
REG = "ghcr.io/estcarisimo/smoking-pi"
INFO_ROOT = "info -f {{.DockerRootDir}}"
PS_IMAGES = "ps -a --format {{.Image}}"
IMAGE_LS = f"image ls --filter reference={REG}/* --format"


class Stat:
    def __init__(self, total: int, free: int, frsize: int = 4096):
        self.f_frsize = frsize
        self.f_blocks = total // frsize
        self.f_bavail = free // frsize


def _disk(total, free, images="", used=f"{REG}/alerter:2.38.2\n"):
    docker = FakeDocker({
        INFO_ROOT: (0, "/var/lib/docker\n"),
        PS_IMAGES: (0, used),
        IMAGE_LS: (0, images),
    })
    seen = {}
    def statvfs(path):
        seen["path"] = path
        return Stat(total, free)
    res = live_checks.check_disk_free(
        docker, statvfs=statvfs, ismount=lambda p: p == "/", registry=REG)
    return res, seen


def test_plenty_of_space_is_ok_and_names_the_mount_and_the_free_space():
    res, seen = _disk(117 * GB, 74 * GB)
    assert res.status is Status.OK
    # The mount is what is read: /var/lib/docker itself is root's, 0710, so a
    # docker-group user without sudo could not statvfs it and got a skip.
    assert seen["path"] == "/"
    assert res.summary == "/ (Docker's data root) has 74 GB free of 117 GB (63%)"


@pytest.mark.parametrize("free", [9 * GB, 4 * GB])
def test_under_ten_percent_or_five_gigabytes_warns(free):
    # 9 GB of 117 is 8 %; 4 GB of 50 is 8 % too, and under 5 GB regardless.
    total = 117 * GB if free == 9 * GB else 50 * GB
    res, _ = _disk(total, free)
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert "/ (Docker's data root) has" in msg
    assert "InfluxDB keeps refusing writes until its container is restarted" in msg


def test_five_gigabytes_on_a_small_card_warns_even_above_ten_percent():
    res, _ = _disk(32 * GB, 4.5 * GB)   # 14 %, but under 5 GB
    assert res.status is Status.WARN
    assert "4.5 GB free of 32 GB (14%)" in res.findings[0].message


def test_under_two_percent_or_one_gigabyte_fails():
    res, _ = _disk(117 * GB, 2 * GB)
    assert res.status is Status.FAIL
    assert "2.0 GB free of 117 GB (2%)" in res.findings[0].message
    res, _ = _disk(32 * GB, 0.7 * GB)   # 2.2 %, but under 1 GB
    assert res.status is Status.FAIL


def test_old_image_tags_are_named_with_the_command_that_removes_them():
    images = (f"{REG}/alerter:2.38.2\n{REG}/alerter:2.38.1\n{REG}/grafana:2.38.1\n"
              f"{REG}/grafana:2.37.0\n{REG}/config-manager:<none>\n")
    res, _ = _disk(117 * GB, 3 * GB, images=images)
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert "images of 3 other release(s) are on disk (tags 2.37.0, 2.38.1, <none>)" in msg
    assert "`smoking-pi upgrade` removes them" in msg
    # And on a healthy disk the summary still says so.
    res, _ = _disk(117 * GB, 74 * GB, images=images)
    assert res.status is Status.OK and "`smoking-pi upgrade` removes them" in res.summary


def test_only_the_running_release_on_disk_says_nothing_about_upgrade():
    res, _ = _disk(117 * GB, 74 * GB, images=f"{REG}/alerter:2.38.2\n")
    assert "upgrade" not in res.summary


def test_with_no_container_of_the_project_every_tag_is_not_old():
    images = f"{REG}/alerter:2.38.2\n{REG}/alerter:2.38.1\n"
    res, _ = _disk(117 * GB, 74 * GB, images=images, used="cloudflare/cloudflared:latest\n")
    assert res.status is Status.OK and "upgrade" not in res.summary


def test_the_mount_point_is_the_first_mounted_ancestor():
    docker = FakeDocker({INFO_ROOT: (0, "/mnt/ssd/docker\n"), PS_IMAGES: (0, "")})
    res = live_checks.check_disk_free(
        docker, statvfs=lambda p: Stat(500 * GB, 300 * GB),
        ismount=lambda p: p in ("/", "/mnt/ssd"), registry=REG)
    assert res.summary.startswith("/mnt/ssd (Docker's data root) has 300 GB free of 500 GB")


def test_the_data_root_itself_being_unreadable_does_not_matter():
    docker = FakeDocker({INFO_ROOT: (0, "/var/lib/docker\n"), PS_IMAGES: (0, "")})
    def statvfs(path):
        if path == "/var/lib/docker":
            raise PermissionError(13, "denied")
        return Stat(117 * GB, 74 * GB)
    res = live_checks.check_disk_free(
        docker, statvfs=statvfs, ismount=lambda p: p == "/", registry=REG)
    assert res.status is Status.OK


def test_no_docker_or_no_daemon_or_unreadable_filesystem_skips():
    assert live_checks.check_disk_free(FakeDocker({}, present=False)).status is Status.SKIP
    assert live_checks.check_disk_free(FakeDocker({INFO_ROOT: (1, "")})).status is Status.SKIP
    def boom(path):
        raise OSError("gone")
    res = live_checks.check_disk_free(
        FakeDocker({INFO_ROOT: (0, "/var/lib/docker\n")}), statvfs=boom, registry=REG)
    assert res.status is Status.SKIP and "/var/lib/docker" in res.summary


# -- targets-labeled ------------------------------------------------------------

EXEC_TAXONOMY = "exec pro-config-manager-1 python taxonomy.py unknown --json"


def _unknown(body, rc: int = 0) -> FakeDocker:
    out = body if isinstance(body, str) else json.dumps(body)
    return FakeDocker({PS_CM: (0, "pro-config-manager-1\n"), EXEC_TAXONOMY: (rc, out)})


def test_every_target_labeled_is_ok():
    res = live_checks.check_targets_labeled(_unknown({"version": 1, "targets": []}))
    assert res.status == Status.OK


def test_unknown_targets_warn_and_are_named():
    targets = [{"name": f"T{i}"} for i in range(14)]
    res = live_checks.check_targets_labeled(_unknown({"version": 1, "targets": targets}))
    assert res.status == Status.WARN  # unknown is allowed: never a failure
    assert res.summary.startswith("14 active target(s)")
    assert "T0, T1" in res.findings[0].message
    assert "and 2 more" in res.findings[0].message


KIND_HEAD = ("#group,false,false,false,false\n#datatype,string,long,string,string\n"
             "#default,_result,,,\n,result,table,_value,target\n")


EXEC_LIST = "exec pro-config-manager-1 python taxonomy.py list --json"


def _with_kinds(docker: FakeDocker, kinds: dict[str, str] | None, rc: int = 0,
                active: list[dict] | None = None) -> FakeDocker:
    """``active``: the targets config-manager lists (default: every one in
    ``kinds``, active, with a name for a host)."""
    if kinds is not None:
        body = KIND_HEAD + "".join(f",,0,{k},{t}\n" for t, k in kinds.items())
        docker.responses[PS_INFLUX] = (0, "pro-influxdb-1\n")
        docker.responses[EXEC_INFLUX] = (rc, body)
        if active is None:
            active = [{"name": t, "host": f"{t.lower()}.example", "is_active": True}
                      for t in kinds]
        docker.responses[EXEC_LIST] = (0, json.dumps({"version": 1, "targets": active}))
    return docker


def test_unidentified_delivery_warns_never_fails():
    docker = _with_kinds(_unknown({"version": 1, "targets": []}),
                         {"YouTube": "content_network", "V6only": "unknown",
                          "Gateway": "local"})
    res = live_checks.check_targets_labeled(docker)
    assert res.status == Status.WARN
    assert "some have no delivery network" in res.summary
    assert res.findings[0].message.startswith("1 of 3 labeled target(s)")
    assert "V6only" in res.findings[0].message
    assert any("target_labels" in c and '"kind"' in c for c in docker.calls)


def test_both_unlabeled_and_unidentified_are_reported():
    docker = _with_kinds(_unknown({"version": 1, "targets": [{"name": "home_nas"}]}),
                         {"home_nas": "unknown"})
    res = live_checks.check_targets_labeled(docker)
    assert res.status == Status.WARN and res.summary.startswith("1 active target(s)")
    assert len(res.findings) == 2


def test_only_active_targets_with_an_ipv4_path_count():
    kinds = {"Renamed": "unknown", "Off": "unknown", "V6": "unknown", "YouTube": "cdn"}
    active = [{"name": "YouTube", "host": "www.youtube.com", "is_active": True},
              {"name": "Off", "host": "off.example", "is_active": False},
              {"name": "V6", "host": "2001:db8::1", "is_active": True}]
    docker = _with_kinds(_unknown({"version": 1, "targets": []}), kinds, active=active)
    assert live_checks.check_targets_labeled(docker).status == Status.OK
    # Without the target list there is nothing to compare with: no warning.
    del docker.responses[EXEC_LIST]
    assert live_checks.check_targets_labeled(docker).status == Status.OK


def test_every_network_identified_or_none_written_yet_is_ok():
    for kinds in ({"YouTube": "cdn", "Gateway": "local"}, {}):
        docker = _with_kinds(_unknown({"version": 1, "targets": []}), kinds)
        assert live_checks.check_targets_labeled(docker).status == Status.OK
    failed = _with_kinds(_unknown({"version": 1, "targets": []}), {"X": "unknown"}, rc=1)
    assert live_checks.check_targets_labeled(failed).status == Status.OK


def test_an_old_image_or_no_config_manager_skips():
    assert live_checks.check_targets_labeled(_unknown("", rc=2)).status == Status.SKIP
    assert live_checks.check_targets_labeled(_unknown("not json")).status == Status.SKIP
    assert live_checks.check_targets_labeled(
        FakeDocker({PS_CM: (0, "")})).status == Status.SKIP
    assert live_checks.check_targets_labeled(
        FakeDocker({}, present=False)).status == Status.SKIP


class _RecordingDocker(live_checks.Docker):
    """The real lookup, with `docker` answered from a table of containers
    as (name, service, project), filtered as the daemon would."""

    def __init__(self, containers, **kwargs):
        super().__init__(**kwargs)
        self.containers = containers
        self.calls = []

    def run(self, args):
        self.calls.append(args)
        labels = [args[i + 1].removeprefix("label=")
                  for i, a in enumerate(args) if a == "--filter"]
        names = []
        for name, service, project in self.containers:
            have = {f"{live_checks.COMPOSE_SERVICE_LABEL}={service}",
                    f"{live_checks.COMPOSE_PROJECT_LABEL}={project}"}
            if all(label in have for label in labels):
                names.append(name)
        return 0, "\n".join(names) + "\n"


def test_a_service_is_looked_up_in_this_installation_s_project_only(monkeypatch):
    """Another Compose project on the host with an `influxdb` service of its
    own was listed first, and monitor-radio read it (staging, v2.56.0-rc.1)."""
    containers = [("other-influxdb-1", "influxdb", "other"),
                  ("pro-influxdb-1", "influxdb", "pro")]
    monkeypatch.setenv(live_checks.PROJECT_ENV, "pro")
    docker = _RecordingDocker(containers)
    assert docker.container_for_service("influxdb") == "pro-influxdb-1"
    assert f"label={live_checks.COMPOSE_PROJECT_LABEL}=pro" in docker.calls[-1]
    # This project has no such service running: none, not the other's.
    assert docker.container_for_service("grafana") is None
    # The project unknown (the doctor run by hand): the service alone, as before.
    monkeypatch.delenv(live_checks.PROJECT_ENV)
    docker = _RecordingDocker(containers)
    assert docker.container_for_service("influxdb") == "other-influxdb-1"
    assert not any(live_checks.COMPOSE_PROJECT_LABEL in a for a in docker.calls[-1])


# -- fleet-lead-role -----------------------------------------------------------------

PS_LEAD = "ps --filter label=com.docker.compose.service=fleet-lead --format {{.Names}}"
EXEC_LEAD = "exec pro-fleet-lead-1 cat /var/lib/fleet/status.json"


def _lead(lead: dict | None, state: str = "serving", rc: int = 0) -> FakeDocker:
    report = {"role": "lead", "state": state, "lead": lead}
    return FakeDocker({PS_LEAD: (0, "pro-fleet-lead-1\n"),
                       EXEC_LEAD: (rc, json.dumps(report) if rc == 0 else "")})


def test_the_current_lead_is_ok():
    res = live_checks.check_fleet_lead_role(_lead({"role": "active", "epoch": 4,
                                                   "superseded": None, "nodes_ahead": 0}))
    assert res.status == Status.OK and "epoch 4" in res.summary


def test_a_superseded_lead_that_still_runs_fails():
    res = live_checks.check_fleet_lead_role(_lead({
        "role": "active", "epoch": 4, "nodes_ahead": 1,
        "superseded": {"epoch": 5, "lead_id": "9e8d7c6b-5a49-4382-a716-151413121110",
                       "at": "2027-01-15T08:00:00Z", "node_id": "n"}}))
    assert res.status == Status.FAIL
    assert "replaced" in res.findings[0].message and "epoch 5" in res.findings[0].message


def test_an_unsaved_supersede_says_a_restart_would_serve_again():
    res = live_checks.check_fleet_lead_role(_lead({
        "role": "active", "epoch": 4,
        "superseded": {"epoch": 5, "lead_id": "x", "at": "t", "saved": False}}))
    assert res.status == Status.FAIL and "restart would serve again" in res.findings[0].message


def test_a_recent_refused_catch_up_warns_with_when_and_which_probe():
    lead = {"role": "active", "epoch": 2, "superseded": None, "nodes_ahead": 0,
            "catch_up_refused": 3,
            "catch_up_refused_last": {"at": "2027-01-15T08:00:00Z", "node_id": "6f1c2a3b",
                                      "epoch": 900}}
    at = live_checks._epoch("2027-01-15T08:00:00Z")
    res = live_checks.check_fleet_lead_role(_lead(lead), now=lambda: at + 3600)
    assert res.status == Status.WARN
    msg = res.findings[0].message
    assert "2027-01-15T08:00:00Z" in msg and "6f1c2a3b" in msg and "epoch 900" in msg
    assert "fleet lead catch-up" in msg
    # A day later it no longer warns: one bad heartbeat is not a standing problem.
    res = live_checks.check_fleet_lead_role(_lead(lead), now=lambda: at + 25 * 3600)
    assert res.status == Status.OK


def test_a_lead_missing_from_its_roster_fails():
    res = live_checks.check_fleet_lead_role(_lead({"role": "unlisted", "epoch": 2}))
    assert res.status == Status.FAIL


def test_probes_ahead_of_the_lead_warn():
    res = live_checks.check_fleet_lead_role(_lead({"role": "active", "epoch": 2,
                                                   "superseded": None, "nodes_ahead": 2}))
    assert res.status == Status.WARN and "2 probe(s)" in res.findings[0].message


def test_a_refused_move_above_the_replaced_leads_list_is_not_called_a_backup():
    at = "2027-01-15T08:00:00Z"
    lead = {"role": "active", "epoch": 9, "superseded": None, "nodes_ahead": 0,
            "catch_up_refused": 1,
            "catch_up_refused_last": {"at": at, "node_id": "6f1c2a3b", "epoch": 9, "own": 9,
                                      "lead_id": "0ca55c2b-0000-4000-8000-000000000001"}}
    res = live_checks.check_fleet_lead_role(_lead(lead), now=lambda: live_checks._epoch(at))
    msg = res.findings[0].message
    assert res.status == Status.WARN and "which this lead took the role from" in msg
    assert "claimed this lead's own lead list" not in msg and "backup" not in msg


def test_a_replaced_lead_still_publishing_fails_and_says_what_to_do():
    at = "2027-01-15T08:00:00Z"
    both = {"at": at, "node_id": "6f1c2a3b", "epoch": 12, "own": 11, "moves": 3,
            "lead_id": "0ca55c2b-0000-4000-8000-000000000001", "nodes": ["6f1c2a3b"]}
    # The real state: the old lead has not said it stepped down either.
    lead = {"role": "active", "epoch": 11, "superseded": None, "nodes_ahead": 0,
            "replaced_publishing": both,
            "unplanned": {"at": at, "as_of": at, "unconfirmed": [both["lead_id"]]}}
    res = live_checks.check_fleet_lead_role(_lead(lead), now=lambda: live_checks._epoch(at))
    msg = res.findings[0].message
    assert res.status == Status.FAIL and "Two leads serve this fleet" in msg
    assert "1 probe(s) (6f1c2a3b" in msg and "fleet revoke" in msg
    assert "sudo smoking-pi disable fleet-lead" in msg and "fleet lead remove" in msg
    # A day later without another report: the unplanned warning again.
    day_after = live_checks._epoch(at) + live_checks.FLEET_REFUSAL_RECENT + 1
    res = live_checks.check_fleet_lead_role(_lead(lead), now=lambda: day_after)
    assert res.status == Status.WARN and "have not said they stepped down" in \
        res.findings[0].message


def test_once_two_leads_resolved_the_fail_clears_and_differences_warn():
    """The winner, after the other stepped down by itself: no replaced lead
    publishing any more (the record went when it confirmed), no lead
    awaited: no FAIL. What the other had is a WARN with the commands; when
    nothing differs, OK."""
    at = "2027-01-15T08:00:00Z"
    lead = {"role": "active", "epoch": 12, "superseded": None, "nodes_ahead": 0,
            "replaced_publishing": None,
            "unplanned": {"at": at, "as_of": at, "unconfirmed": []},
            "differences": [{
                "lead_id": "0ca55c2b-0000-4000-8000-000000000001", "at": at,
                "unknown_here": [{"node_id": "7a8b9c0d-1e2f-4a3b-8c4d-5e6f7a8b9c0d",
                                  "node_name": "Garage Pi", "site_name": None}],
                "unknown_here_not_listed": 0,
                "state_there": [{"node_id": "2b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d6e",
                                 "node_name": "Attic Pi", "state": "revoked"}],
                "state_there_not_listed": 0, "named_there": [], "named_there_not_listed": 1,
                "malformed": 2, "refused": None}]}
    res = live_checks.check_fleet_lead_role(_lead(lead), now=lambda: live_checks._epoch(at))
    msg = res.findings[0].message
    assert res.status == Status.WARN and "Two leads serve this fleet" not in msg
    assert "1 probe(s) enrolled there and unknown here" in msg and "must join again" in msg
    assert "sudo smoking-pi fleet revoke 2b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d6e" in msg
    assert "1 named differently there" in msg and "2 entries not shown: malformed" in msg
    assert "fleet lead dismiss-differences" in msg and "nothing of it was applied" in msg
    res = live_checks.check_fleet_lead_role(_lead(dict(lead, differences=[])),
                                            now=lambda: live_checks._epoch(at))
    assert res.status == Status.OK


def test_a_lead_that_stepped_down_by_the_rule_says_why():
    lead = {"role": "retired", "epoch": 12, "superseded": None,
            "stepped_down": {"at": "2027-01-15T08:00:00Z", "epoch": 12,
                             "lead_id": "0ca55c2b-0000-4000-8000-000000000001",
                             "rule": {"own": 4, "theirs": 5},
                             "term": {"enrolled": [{"node_id": "x", "node_name": "a"}],
                                      "enrolled_not_listed": 0, "revoked": [],
                                      "revoked_not_listed": 0}}}
    res = live_checks.check_fleet_lead_role(_lead(lead))
    msg = res.findings[0].message
    assert res.status == Status.WARN and "stepped down by itself" in msg
    assert "lead list epoch 5, this lead's 4" in msg and "1 probe(s) enrolled" in msg
    assert "Two leads serve" in msg


def test_two_leads_that_do_not_resolve_fail_and_say_why():
    at = "2027-01-15T08:00:00Z"
    t0 = live_checks._epoch(at)
    base = {"role": "active", "epoch": 12, "superseded": None, "nodes_ahead": 0}
    refused = dict(base, two_leads=[{"lead_id": "0ca55c2b-0000-4000-8000-000000000001",
                                     "why": "list_far_above", "since": at, "own": 5,
                                     "theirs": 21}])
    res = live_checks.check_fleet_lead_role(_lead(refused), now=lambda: t0 + 60)
    msg = res.findings[0].message
    assert res.status == Status.FAIL and "does not resolve by itself" in msg
    assert "more than 8 versions above" in msg and "fleet lead remove" in msg
    # The lead that keeps the role: nothing for 10 minutes (the other steps
    # down when it asks), then a failure (it does not).
    keep = dict(base, two_leads=[{"lead_id": "0ca55c2b-0000-4000-8000-000000000001",
                                  "why": "keep", "since": at, "own": 6, "theirs": 5}])
    assert live_checks.check_fleet_lead_role(_lead(keep), now=lambda: t0 + 60).status == \
        Status.OK
    res = live_checks.check_fleet_lead_role(
        _lead(keep), now=lambda: t0 + live_checks.FLEET_TWO_LEADS_KEEP + 1)
    assert res.status == Status.FAIL and "has not stepped down in 10 minutes" in \
        res.findings[0].message
    # Resolved: the line is gone.
    assert live_checks.check_fleet_lead_role(_lead(dict(base, two_leads=[])),
                                             now=lambda: t0).status == Status.OK


def test_a_lead_that_stepped_down_says_when_its_notice_is_not_delivered():
    lead = {"role": "retired", "epoch": 12, "superseded": None,
            "stepped_down": {"at": "2027-01-15T08:00:00Z", "epoch": 12, "notice": "pending",
                             "lead_id": "0ca55c2b-0000-4000-8000-000000000001",
                             "rule": {"own": 4, "theirs": 5}}}
    res = live_checks.check_fleet_lead_role(_lead(lead))
    assert res.status == Status.WARN and "has not yet been able to tell that lead" in \
        res.findings[0].message


def test_probes_on_another_leads_list_at_this_epoch_warn():
    res = live_checks.check_fleet_lead_role(_lead({"role": "active", "epoch": 5,
                                                   "superseded": None, "nodes_ahead": 0,
                                                   "nodes_other_list": 3}))
    assert res.status == Status.WARN
    assert "3 probe(s) hold another lead's lead list at this lead's own epoch (5)" in \
        res.findings[0].message
    # A lead of v2.60.0 or older reports no such count: nothing changes.
    res = live_checks.check_fleet_lead_role(_lead({"role": "active", "epoch": 5,
                                                   "superseded": None, "nodes_ahead": 0}))
    assert res.status == Status.OK


def test_a_standby_names_old_lead_gone_only_after_an_hour_of_failed_copies():
    at = live_checks._epoch("2027-01-15T08:00:00Z")

    def standby(failures, age):
        return live_checks.check_fleet_lead_role(_lead({
            "role": "standby", "epoch": 3, "superseded": None,
            "copy": {"state": "failing", "taken_at": "2027-01-15T08:00:00Z",
                     "failures": failures, "last_error": "https://lead:8443: timed out"}}),
            now=lambda: at + age)
    # A blip (a restart, an upgrade): no word of it.
    assert standby(2, 20 * 60).status == Status.OK
    # Long but few failures (copies were not even tried): the stale copy only.
    res = standby(2, 2 * 3600)
    assert res.status == Status.WARN and "old-lead-gone" not in res.findings[0].message
    # Over an hour AND six failed copies in a row: the command, with its guard.
    res = standby(6, 61 * 60)
    msg = res.findings[0].message
    assert res.status == Status.WARN and "fleet lead promote --old-lead-gone" in msg
    assert "refused while the old lead answers" in msg and "timed out" in msg


def test_after_an_unplanned_promotion_the_lead_warns_until_the_old_lead_stepped_down():
    lead = {"role": "active", "epoch": 5, "superseded": None, "nodes_ahead": 0,
            "unplanned": {"at": "2027-01-15T09:00:00Z", "as_of": "2027-01-15T08:50:00Z",
                          "from_lead_id": "x", "unconfirmed": ["x-lead"]},
            "adopted": [{"node_id": "n1", "node_name": "Kitchen Pi"}]}
    res = live_checks.check_fleet_lead_role(_lead(lead))
    msg = res.findings[0].message
    assert res.status == Status.WARN and "x-lead" in msg and "Kitchen Pi" in msg
    assert "fleet lead remove" in msg
    lead["unplanned"]["unconfirmed"] = []
    res = live_checks.check_fleet_lead_role(_lead(lead))
    assert res.status == Status.OK and "Kitchen Pi" in res.summary


def test_a_lead_that_stepped_down_says_what_to_do_with_it():
    res = live_checks.check_fleet_lead_role(_lead({
        "role": "retired", "epoch": 5, "superseded": None,
        "stepped_down": {"at": "2027-01-15T10:00:00Z", "lead_id": "new-lead", "epoch": 5}}))
    msg = res.findings[0].message
    assert res.status == Status.WARN and "new-lead" in msg
    assert "fleet lead standby" in msg and "fleet lead remove" in msg


@pytest.mark.parametrize("rule", [None, {"own": 4, "theirs": 5}])
def test_a_lead_that_took_the_role_back_does_not_say_it_stepped_down(rule):
    """Seen on a real lead: it stepped down, the role was moved back to it,
    and the record of the step-down stayed in its state. Either kind of
    record: to a lead that took the role while it was away, or by the rule."""
    record = {"at": "2027-01-15T10:00:00Z", "lead_id": "new-lead", "epoch": 13,
              "notice": "confirmed", **({"rule": rule} if rule else {})}
    res = live_checks.check_fleet_lead_role(_lead({
        "role": "active", "epoch": 15, "superseded": None, "stepped_down": record}))
    assert res.status == Status.OK and not res.findings


def test_a_removed_lead_says_so_and_names_leave():
    res = live_checks.check_fleet_lead_role(_lead({
        "role": "standby", "epoch": 3, "superseded": None,
        "removed": {"at": "2027-01-15T10:00:00Z", "by_lead": "x"}}))
    assert res.status == Status.WARN and "fleet lead leave" in res.findings[0].message


def test_revocations_a_returning_old_lead_reports_warn_with_the_commands():
    lead = {"role": "active", "epoch": 6, "superseded": None, "nodes_ahead": 0,
            "unplanned": {"at": "t", "as_of": "u", "unconfirmed": []},
            "revocations_pending": [{"node_id": "4d5e6f7a-8b9c-4d0e-9f1a-2b3c4d5e6f7a",
                                     "node_name": "Cabin", "revoked_at": "v"}],
            "adoption": {"state": "open", "until": "w", "why": "1 active probe(s) not yet "
                         "renewed here"}}
    res = live_checks.check_fleet_lead_role(_lead(lead))
    msg = res.findings[0].message
    assert res.status == Status.WARN and "not applied by themselves" in msg
    assert "sudo smoking-pi fleet revoke 4d5e6f7a-8b9c-4d0e-9f1a-2b3c4d5e6f7a (Cabin" in msg
    lead["revocations_pending"] = []  # applied (or no longer active)
    res = live_checks.check_fleet_lead_role(_lead(lead))
    assert res.status == Status.OK and "adoption of the old lead's certificates open" in \
        res.summary


def test_no_lead_a_lead_not_serving_or_an_older_lead_skips():
    assert live_checks.check_fleet_lead_role(FakeDocker({PS_LEAD: (0, "")})).status == Status.SKIP
    assert live_checks.check_fleet_lead_role(
        FakeDocker({}, present=False)).status == Status.SKIP
    assert live_checks.check_fleet_lead_role(_lead(None, state="no_fleet")).status == Status.SKIP
    # A lead of v2.58 or older reports no role.
    assert live_checks.check_fleet_lead_role(_lead({"nodes": {}})).status == Status.SKIP


def test_an_unreadable_status_warns():
    assert live_checks.check_fleet_lead_role(_lead(None, rc=1)).status == Status.WARN


def _standby(copy, until="2031-01-01T00:00:00Z"):
    return _lead({"role": "standby", "epoch": 3, "superseded": None,
                  "intermediate_not_after": until, "copy": copy})


def test_a_standby_with_a_fresh_copy_is_ok():
    at = live_checks._epoch("2027-01-15T08:00:00Z")
    res = live_checks.check_fleet_lead_role(
        _standby({"state": "ok", "taken_at": "2027-01-15T08:00:00Z"}), now=lambda: at + 600)
    assert res.status == Status.OK and "standby lead" in res.summary


def test_a_standby_with_a_stale_or_no_copy_warns():
    at = live_checks._epoch("2027-01-15T08:00:00Z")
    res = live_checks.check_fleet_lead_role(
        _standby({"state": "failing", "taken_at": "2027-01-15T08:00:00Z",
                  "last_error": "https://lead.example: refused"}), now=lambda: at + 7200)
    assert res.status == Status.WARN and "last taken at" in res.findings[0].message
    res = live_checks.check_fleet_lead_role(_standby({"state": "starting"}),
                                            now=lambda: at)
    assert res.status == Status.WARN and "never taken" in res.findings[0].message


def test_a_removed_standby_warns_with_the_way_out():
    res = live_checks.check_fleet_lead_role(
        _standby({"state": "refused", "last_error": "not a standby"}))
    assert res.status == Status.WARN and "fleet lead leave" in res.findings[0].message


def test_a_signing_certificate_near_its_end_warns():
    at = live_checks._epoch("2027-01-15T08:00:00Z")
    res = live_checks.check_fleet_lead_role(
        _lead({"role": "active", "epoch": 2, "superseded": None,
               "intermediate_not_after": "2027-03-01T00:00:00Z"}), now=lambda: at)
    assert res.status == Status.WARN and "signing certificate expires" in \
        res.findings[0].message


# -- a probe that sends nothing (2026-11-30) ---------------------------------------

PS_AGENT = "ps --filter label=com.docker.compose.service=fleet-agent --format {{.Names}}"
EXEC_AGENT = "exec pro-fleet-agent-1 cat /var/lib/fleet/status.json"


def _agent(rep, state="enrolled", rc=0):
    report = {"role": "node", "state": state, "data": {"replication": rep}}
    return FakeDocker({PS_AGENT: (0, "pro-fleet-agent-1\n"),
                       EXEC_AGENT: (rc, json.dumps(report) if rc == 0 else "")})


def test_a_probe_whose_queue_does_not_move_warns():
    res = live_checks.check_fleet_probe_sending(_agent({
        "remaining_bytes": 712105, "latest_response_code": 0, "stalled_since":
        "2026-11-30T21:20:00Z", "latest_error": 'Post "http://fleet-agent:8186/...": EOF'}))
    assert res.status == Status.WARN
    msg = res.findings[0].message
    assert "2026-11-30T21:20:00Z" in msg and "712105" in msg and "EOF" in msg
    assert msg.startswith("the lead answers this node's reports, but the queue does not move")


def test_a_probe_whose_queue_moves_is_ok_and_others_skip():
    assert live_checks.check_fleet_probe_sending(_agent({
        "remaining_bytes": 0, "latest_response_code": 204,
        "stalled_since": None})).status == Status.OK
    # An older agent: it does not say; not a pass.
    assert live_checks.check_fleet_probe_sending(_agent({
        "remaining_bytes": 0, "latest_response_code": 204})).status == Status.SKIP
    assert live_checks.check_fleet_probe_sending(_agent(None)).status == Status.SKIP
    assert live_checks.check_fleet_probe_sending(
        _agent({}, state="not_enrolled")).status == Status.SKIP
    assert live_checks.check_fleet_probe_sending(FakeDocker({PS_AGENT: (0, "")})).status \
        == Status.SKIP
    assert live_checks.check_fleet_probe_sending(_agent({}, rc=1)).status == Status.WARN


def _spool_agent(spool, rep="from-spool", state="enrolled"):
    """The agent of a probe with no store: the spool's facts, and the queue
    it reports from them (fleet/agent.py data_report)."""
    data = {"spool": spool}
    if rep == "from-spool":
        rep = {"remaining_bytes": spool.get("pending_bytes", 0),
               "latest_response_code": spool.get("last_answer") or 0,
               "latest_error": spool.get("waiting_because"),
               "stalled_since": spool.get("stalled_since")}
    data["replication"] = rep
    report = {"role": "node", "state": state, "data": data}
    return FakeDocker({PS_AGENT: (0, "pro-fleet-agent-1\n"),
                       EXEC_AGENT: (0, json.dumps(report))})


def test_a_spool_that_does_not_move_warns_in_the_spools_words():
    res = live_checks.check_fleet_probe_sending(_spool_agent({
        "pending_bytes": 712105, "last_answer": 503, "stalled_since": "2026-12-09T21:20:00Z",
        "waiting_because": "503 from the lead"}))
    assert res.status == Status.WARN
    msg = res.findings[0].message
    assert msg.startswith("the lead answers this node's reports, but the spool does not move")
    assert "712105 bytes wait in the spool (the lead's last answer 503" in msg
    # It moves: the same reading, named for the spool.
    ok = live_checks.check_fleet_probe_sending(_spool_agent({
        "pending_bytes": 4096, "last_answer": 204, "stalled_since": None}))
    assert ok.status == Status.OK and ok.summary == "the spool moves (4096 bytes waiting)"


def test_an_unreadable_spool_warns_instead_of_skipping_as_not_replicating():
    """A spool that cannot be read reports no queue at all, which read as
    'this node does not replicate': the one node whose data path nobody can
    see would have been the one that said nothing."""
    res = live_checks.check_fleet_probe_sending(_spool_agent(
        {"error": "the spool cannot be read (error id 7f3a1c)"}, rep=None))
    assert res.status == Status.WARN
    assert "its spool cannot be read (the spool cannot be read (error id 7f3a1c))" in \
        res.findings[0].message


def test_the_lead_warns_about_probes_that_report_in_and_send_nothing():
    at = live_checks._epoch("2026-12-01T00:15:00Z")
    lead = {"role": "active", "epoch": 3, "superseded": None, "nodes_ahead": 0,
            "store": {"directory": {"no_new_data": [
                {"node_id": "971408b3", "node_name": "Staging",
                 "newest_point": int(at) - 3 * 3600}]}}}
    res = live_checks.check_fleet_lead_role(_lead(lead), now=lambda: at)
    assert res.status == Status.WARN
    assert "Staging (newest point 180 min old)" in res.findings[0].message
    assert "cannot tell why" in res.findings[0].message


# -- the lead's copy of a probe, verified (fleet/reconcile.py) ----------------------


def _agent_data(data, state="enrolled"):
    report = {"role": "node", "state": state, "data": data}
    return FakeDocker({PS_AGENT: (0, "pro-fleet-agent-1\n"),
                       EXEC_AGENT: (0, json.dumps(report))})


def test_a_hole_missing_on_the_lead_for_a_day_warns_on_the_probe():
    at = live_checks._epoch("2026-12-08T12:00:00Z")
    rec = {"verified_through": "2026-12-06T03:00:00Z", "missing": 2, "unrepairable": 0,
           "oldest_hole": "2026-12-06T03:00:00Z", "hole_found_at": "2026-12-07T10:00:00Z"}
    res = live_checks.check_fleet_probe_verified(_agent_data({"reconcile": rec}),
                                                 now=lambda: at)
    assert res.status == Status.WARN
    msg = res.findings[0].message
    assert "2 hour(s)" in msg and "since 2026-12-07T10:00:00Z" in msg
    # Found an hour ago: being repaired, not a warning.
    res = live_checks.check_fleet_probe_verified(
        _agent_data({"reconcile": dict(rec, hole_found_at="2026-12-08T11:00:00Z")}),
        now=lambda: at)
    assert res.status == Status.OK and "2 hour(s) being repaired" in res.summary
    # Unrepairable: at once.
    res = live_checks.check_fleet_probe_verified(
        _agent_data({"reconcile": dict(rec, missing=0, unrepairable=1)}), now=lambda: at)
    assert res.status == Status.WARN and "after three repairs" in res.findings[0].message


def test_a_probe_whose_copy_is_verified_or_not_verifiable_never_warns():
    ok = live_checks.check_fleet_probe_verified(_agent_data({"reconcile": {
        "verified_through": "2026-12-08T10:00:00Z", "missing": 0, "unrepairable": 0}}))
    assert ok.status == Status.OK and "2026-12-08T10:00:00Z" in ok.summary
    # An older agent (no field), or a lead that never asked (null): skipped.
    assert live_checks.check_fleet_probe_verified(_agent_data({})).status == Status.SKIP
    assert live_checks.check_fleet_probe_verified(
        _agent_data({"reconcile": None})).status == Status.SKIP
    assert live_checks.check_fleet_probe_verified(
        _agent_data({}, state="not_enrolled")).status == Status.SKIP


def test_a_spools_dead_letters_are_not_promised_another_repair(tmp_path):
    """On a probe with no store the hours the lead will not get are the
    spool's dead letters, which nothing retries: the replicating text would
    promise three repairs and a daily attempt that never happen."""
    rec = {"spool": True, "verified_through": "2026-12-09T10:00:00Z", "missing": 0,
           "unrepairable": 2, "oldest_hole": "2026-12-08T03:00:00Z", "counted_through": None}
    res = live_checks.check_fleet_probe_verified(_agent_data({"reconcile": rec}))
    assert res.status == Status.WARN
    msg = res.findings[0].message
    assert "2 hour(s) of this probe's data will not reach the lead" in msg
    assert "the spool's dead letters" in msg and "never deleted" in msg
    assert "after three repairs" not in msg and "once a day" not in msg
    # No dead letter: nothing is merely missing in a spool, so this is OK.
    ok = live_checks.check_fleet_probe_verified(
        _agent_data({"reconcile": dict(rec, unrepairable=0)}))
    assert ok.status == Status.OK and "2026-12-09T10:00:00Z" in ok.summary
    # An unreadable spool: fleet-probe-sending warns about it, so this says
    # it cannot answer rather than "verified complete up to None".
    unreadable = live_checks.check_fleet_probe_verified(_agent_data({"reconcile": dict(
        rec, verified_through=None, unrepairable=0, error="the spool cannot be read")}))
    assert unreadable.status == Status.SKIP
    assert "the spool cannot be read" in unreadable.summary


def test_a_probe_with_no_store_says_from_when_the_leads_copy_counts():
    """What it sent to a lead that led before is not on this one: said in
    the summary, never a warning (nothing on this host would end it)."""
    rec = {"spool": True, "since": "2026-12-09T08:00:00Z", "unrepairable": 0, "missing": 0,
           "verified_through": "2026-12-09T10:00:00Z", "starts_late": True}

    def check(**kw):
        return live_checks.check_fleet_probe_verified(
            _agent_data({"reconcile": dict(rec, **kw)}))
    res = check()
    assert res.status == Status.OK
    assert ("complete from 2026-12-09T08:00:00Z up to 2026-12-09T10:00:00Z; what this probe "
            "measured before that is on the lead of that time") in res.summary
    assert "lead of that time" not in check(starts_late=False).summary
    first = check(verified_through=None)
    assert first.status == Status.OK
    assert "its first hour has not settled" in first.summary and "None" not in first.summary


def test_the_lead_warns_about_probes_with_old_or_unrepairable_holes():
    at = live_checks._epoch("2026-12-08T12:00:00Z")
    lead = {"role": "active", "epoch": 3, "superseded": None, "nodes_ahead": 0,
            "store": {"directory": {"no_new_data": [], "holes": [
                {"node_id": "971408b3", "node_name": "Cocina", "holes": 4, "unrepairable": 0,
                 "oldest_hole": "2026-12-06T03:00:00Z",
                 "hole_found_at": "2026-12-07T10:00:00Z"},
                {"node_id": "1a2b3c4d", "node_name": "Recent", "holes": 1, "unrepairable": 0,
                 "oldest_hole": "2026-12-08T09:00:00Z",
                 "hole_found_at": "2026-12-08T11:30:00Z"}]}}}
    res = live_checks.check_fleet_lead_role(_lead(lead), now=lambda: at)
    assert res.status == Status.WARN
    msg = res.findings[0].message
    assert "Cocina (4 h, the oldest from 2026-12-06T03:00:00Z)" in msg and "Recent" not in msg


class _Ip:
    """A stand-in for subprocess.run answering ``ip -j -4 addr show dev X``."""

    def __init__(self, addresses, returncode=0):
        self.addresses, self.returncode, self.calls = addresses, returncode, []

    def __call__(self, argv, **kwargs):
        import subprocess
        self.calls.append(argv)
        out = json.dumps([{"ifname": argv[-1],
                           "addr_info": [{"local": a} for a in self.addresses]}])
        return subprocess.CompletedProcess(argv, self.returncode, out, "")


@pytest.mark.parametrize("address", ["192.168.1.10", "10.0.0.5", "172.20.1.2",
                                     "100.72.3.4", "169.254.9.9", "0.1.2.3",
                                     "192.0.0.8", "198.19.4.4", "224.0.0.251",
                                     "240.0.0.1"])
def test_a_private_or_cgnat_uplink_is_not_warned(tmp_path, address):
    ip = _Ip([address])
    res = live_checks.check_public_address(
        _route(tmp_path, [("eth0", "00000000", 100)]), run=ip)
    assert res.status is Status.OK
    assert ip.calls == [["ip", "-j", "-4", "addr", "show", "dev", "eth0"]]
    assert address in res.summary


def test_a_public_uplink_warns_naming_the_ports_and_the_remedy(tmp_path):
    """A wired server at a hosting provider, no NAT in front: no NAT in front."""
    res = live_checks.check_public_address(
        _route(tmp_path, [("enp1s0", "00000000", 100)]),
        run=_Ip(["192.168.5.2", "203.0.113.7"]))
    assert res.status is Status.WARN
    text = res.findings[0].message
    assert "enp1s0" in text and "203.0.113.7" in text
    assert "192.168.5.2" not in text
    for port in ("3000", "8080", "8086"):
        assert port in text
    assert "DOCKER-USER" in text and "ufw" in text


def test_only_the_default_route_interface_is_looked_at(tmp_path):
    ip = _Ip(["198.51.100.20"])
    live_checks.check_public_address(
        _route(tmp_path, [("wlan0", "00000000", 600), ("eth0", "00000000", 100)]),
        run=ip)
    assert ip.calls[0][-1] == "eth0"


def test_public_address_skips_without_a_route_or_an_ip_command(tmp_path):
    assert live_checks.check_public_address(
        tmp_path / "missing", run=_Ip([])).status is Status.SKIP
    assert live_checks.check_public_address(
        _route(tmp_path, [("eth0", "0002A8C0", 100)]), run=_Ip([])).status is Status.SKIP

    def missing(argv, **kwargs):
        raise FileNotFoundError("ip")
    res = live_checks.check_public_address(
        _route(tmp_path, [("eth0", "00000000", 100)]), run=missing)
    assert res.status is Status.SKIP and "no ip command" in res.summary
    assert live_checks.check_public_address(
        _route(tmp_path, [("eth0", "00000000", 100)]),
        run=_Ip([], returncode=1)).status is Status.SKIP


def test_a_public_uplink_names_the_listen_command(tmp_path):
    res = live_checks.check_public_address(
        _route(tmp_path, [("enp1s0", "00000000", 100)]), run=_Ip(["203.0.113.7"]))
    assert res.status is Status.WARN
    assert "smoking-pi fleet lead listen tailscale" in res.findings[0].message
    assert "8443" in res.findings[0].message


def test_a_public_uplink_with_the_ports_on_the_tailnet_is_ok(tmp_path):
    """An off-home lead bound to its tailnet address: nothing is published
    on the public one."""
    res = live_checks.check_public_address(
        _route(tmp_path, [("enp1s0", "00000000", 100)]),
        run=_Ip(["203.0.113.7", "100.64.0.7"]), listen="100.64.0.7")
    assert res.status is Status.OK
    assert "203.0.113.7" in res.summary and "listens on 100.64.0.7 only" in res.summary


def test_ports_bound_to_a_public_address_on_purpose_still_warn(tmp_path):
    ip = _Ip(["192.168.5.2"])
    res = live_checks.check_public_address(
        _route(tmp_path, [("enp1s0", "00000000", 100)]), run=ip, listen="198.51.100.20")
    assert res.status is Status.WARN
    text = res.findings[0].message
    assert "public address 198.51.100.20 (SMOKING_PI_LISTEN_ADDRESS)" in text
    assert "fleet lead listen tailscale" in text and "DOCKER-USER" in text
    # Said without looking at the route: the setting alone decides.
    assert ip.calls == []


def test_the_lead_alone_on_the_public_address_is_said_not_warned(tmp_path):
    """`fleet lead listen public`: 8443 on the public address, the rest on
    loopback."""
    res = live_checks.check_public_address(
        _route(tmp_path, [("enp1s0", "00000000", 100)]), run=_Ip(["203.0.113.7"]),
        listen="127.0.0.1", lead_listen="203.0.113.7", role="lead")
    assert res.status is Status.OK
    assert "fleet lead's port is open to the Internet on 203.0.113.7" in res.summary
    assert "every other published port listens on 127.0.0.1 only" in res.summary
    assert "port 80" not in res.summary
    # Chosen before this host leads a fleet: nothing is published there yet.
    res = live_checks.check_public_address(
        _route(tmp_path, [("enp1s0", "00000000", 100)]), run=_Ip(["203.0.113.7"]),
        listen="127.0.0.1", lead_listen="203.0.113.7", lead_on=False)
    assert res.status is Status.OK and "no lead runs here yet" in res.summary
    # The lead's own address closes nothing else: the rest on every address.
    res = live_checks.check_public_address(
        _route(tmp_path, [("enp1s0", "00000000", 100)]), run=_Ip(["203.0.113.7"]),
        lead_listen="203.0.113.7")
    assert res.status is Status.WARN and "8086" in res.findings[0].message


@pytest.mark.parametrize("lead_listen", ["203.0.113.7", ""])
def test_smokepings_own_page_is_named_where_it_runs(tmp_path, lead_listen):
    """SmokePing is on the host network: no listen address closes port 80."""
    listen = "127.0.0.1" if lead_listen else "100.64.0.7"
    texts = {}
    for role in ("all", "probe", "lead"):
        res = live_checks.check_public_address(
            _route(tmp_path, [("enp1s0", "00000000", 100)]), run=_Ip(["203.0.113.7"]),
            listen=listen, lead_listen=lead_listen, role=role)
        assert res.status is Status.OK
        texts[role] = res.summary
    for role in ("all", "probe"):
        assert "SmokePing's own page (port 80) stays on every address" in texts[role]
    assert "port 80" not in texts["lead"]


def test_a_private_uplink_says_where_the_ports_listen(tmp_path):
    res = live_checks.check_public_address(
        _route(tmp_path, [("eth0", "00000000", 100)]), run=_Ip(["192.168.1.10"]),
        listen="192.168.1.10")
    assert res.status is Status.OK
    assert res.summary.endswith("every published port listens on 192.168.1.10 only")


def test_listen_address_is_read_from_the_env_file(tmp_path):
    env = tmp_path / "env"
    env.write_text("COMPOSE_PROFILES=influxdb\nSMOKING_PI_LISTEN_ADDRESS='100.64.0.7'\n")
    assert live_checks.listen_address(environ={"SMOKING_PI_ENV_FILE": str(env)}) == "100.64.0.7"
    env.write_text("SMOKING_PI_LISTEN_ADDRESS=\nFLEET_LEAD_LISTEN_ADDRESS=203.0.113.7\n")
    assert live_checks.listen_address(environ={"SMOKING_PI_ENV_FILE": str(env)}) == ""
    assert live_checks.listen_address(
        environ={"SMOKING_PI_ENV_FILE": str(env)}, key="FLEET_LEAD_LISTEN_ADDRESS") == "203.0.113.7"
    assert live_checks.listen_address(
        environ={"SMOKING_PI_ENV_FILE": str(tmp_path / "missing")}) == ""
    assert not live_checks.lead_enabled(environ={"SMOKING_PI_ENV_FILE": str(env)})
    env.write_text("COMPOSE_PROFILES=influxdb,fleet-lead\n")
    assert live_checks.lead_enabled(environ={"SMOKING_PI_ENV_FILE": str(env)})


class _AllIp:
    """``ip -j -4 addr show`` (every interface) and ``... dev X``."""

    def __init__(self, held, uplink=None):
        self.held, self.uplink, self.calls = held, uplink, []

    def __call__(self, argv, **kwargs):
        import subprocess
        self.calls.append(argv)
        addrs = self.uplink if argv[-2:-1] == ["dev"] else self.held
        out = json.dumps([{"ifname": "x", "addr_info": [{"local": a} for a in addrs]}])
        return subprocess.CompletedProcess(argv, 0, out, "")


class _PortDocker:
    """Containers per service and what ``docker port`` lists for each."""

    def __init__(self, ports):
        self.ports = ports

    def available(self):
        return True

    def container_for_service(self, service):
        return f"pro-{service}-1" if service in self.ports else None

    def run(self, args):
        if args[0] == "port":
            out = self.ports[args[1][4:-2]]
            # None: `docker port` failed (the container restarting, gone).
            return (1, "") if out is None else (0, out)
        return 1, ""


BOUND = {
    "fleet-lead": "8443/tcp -> 100.64.0.7:8443\n",
    "grafana": "3000/tcp -> 100.64.0.7:3000\n",
    "influxdb": "8086/tcp -> 100.64.0.7:8086\n",
}


def test_listen_address_skips_when_unset():
    res = live_checks.check_listen_address("", docker=_PortDocker({}), run=_AllIp([]))
    assert res.status is Status.SKIP and "every address" in res.summary


def test_listen_address_ok_when_every_port_is_there_and_the_lead_answers_only_there(tmp_path):
    tried = []

    def connect(host, port):
        tried.append((host, port))
        return host == "100.64.0.7"
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=_PortDocker(BOUND),
        run=_AllIp(["127.0.0.1", "203.0.113.7", "100.64.0.7"], uplink=["203.0.113.7"]),
        connect=connect, proc_route=_route(tmp_path, [("enp1s0", "00000000", 100)]))
    assert res.status is Status.OK, res.findings
    assert "fleet-lead, grafana, influxdb listen on 100.64.0.7 only" in res.summary
    assert tried == [("100.64.0.7", 8443), ("203.0.113.7", 8443)]


def test_listen_address_fails_when_the_host_no_longer_holds_it():
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=_PortDocker(BOUND), run=_AllIp(["127.0.0.1", "203.0.113.7"]))
    assert res.status is Status.FAIL
    assert "not an address of this host now" in res.findings[0].message
    assert "tailscale ip -4" in res.findings[0].message


def test_listen_address_fails_for_a_container_published_everywhere(tmp_path):
    """Created before the setting: still on 0.0.0.0 and [::] until recreated."""
    ports = dict(BOUND, grafana="3000/tcp -> 0.0.0.0:3000\n3000/tcp -> [::]:3000\n",
                 influxdb="8086/tcp -> 100.64.0.7:8086\n8086/tcp -> 127.0.0.1:8086\n")
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=_PortDocker(ports), run=_AllIp(["100.64.0.7"], uplink=[]),
        connect=lambda h, p: True, proc_route=_route(tmp_path, [("enp1s0", "00000000", 100)]))
    assert res.status is Status.FAIL
    texts = [f.message for f in res.findings]
    assert len(texts) == 2
    assert all("grafana publishes 3000 on" in t and "smoking-pi up" in t for t in texts)
    assert any("on ::" in t for t in texts) and any("on 0.0.0.0" in t for t in texts)


def test_listen_address_fails_when_the_lead_does_not_answer_or_answers_elsewhere(tmp_path):
    route = _route(tmp_path, [("enp1s0", "00000000", 100)])
    run = _AllIp(["100.64.0.7", "203.0.113.7"], uplink=["203.0.113.7"])
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=_PortDocker(BOUND), run=run,
        connect=lambda h, p: False, proc_route=route)
    assert res.status is Status.FAIL
    assert "nothing answers on 100.64.0.7:8443" in res.findings[0].message
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=_PortDocker(BOUND), run=run,
        connect=lambda h, p: True, proc_route=route)
    assert res.status is Status.FAIL
    assert "answers on 203.0.113.7:8443 too" in res.findings[0].message


def test_listen_address_fails_for_containers_running_without_ports(tmp_path):
    """After a Docker restart with Tailscale late, then started again: running,
    healthy to Docker, no port at all, nothing answering. Seen on a real lead,
    where this check said ok."""
    tried = []

    def connect(host, port):
        tried.append((host, port))
        return False
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=_PortDocker({"fleet-lead": "", "grafana": "", "influxdb": ""}),
        run=_AllIp(["100.64.0.7", "203.0.113.7"], uplink=["203.0.113.7"]),
        connect=connect, proc_route=_route(tmp_path, [("enp1s0", "00000000", 100)]))
    assert res.status is Status.FAIL
    texts = [f.message for f in res.findings]
    for service in ("fleet-lead", "grafana", "influxdb"):
        assert any(t.startswith(f"{service} runs with none of its ports published")
                   and "sudo smoking-pi up" in t for t in texts), texts
    assert any("the fleet lead is not published on 100.64.0.7" in t for t in texts)
    assert len(texts) == 4
    # One service without its ports among bound ones is said alone.
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=_PortDocker(dict(BOUND, grafana="")),
        run=_AllIp(["100.64.0.7"], uplink=[]), connect=lambda h, p: True,
        proc_route=_route(tmp_path, [("enp1s0", "00000000", 100)]))
    assert res.status is Status.FAIL
    assert [f.message.split(" runs")[0] for f in res.findings] == ["grafana"]


LEAD_PUBLIC = {
    "fleet-lead": "8443/tcp -> 203.0.113.7:8443\n8443/tcp -> 127.0.0.1:8443\n",
    "grafana": "3000/tcp -> 127.0.0.1:3000\n",
    "influxdb": "8086/tcp -> 127.0.0.1:8086\n",
}


def test_listen_address_with_the_lead_on_its_own_address(tmp_path):
    route = _route(tmp_path, [("enp1s0", "00000000", 100)])
    run = _AllIp(["127.0.0.1", "203.0.113.7"], uplink=["203.0.113.7"])

    def check(ports, run=run, connect=lambda h, p: h == "203.0.113.7"):
        return live_checks.check_listen_address(
            "127.0.0.1", docker=_PortDocker(ports), run=run, connect=connect,
            proc_route=route, lead_listen="203.0.113.7")
    res = check(LEAD_PUBLIC)
    assert res.status is Status.OK, res.findings
    assert res.summary == ("grafana, influxdb listen on 127.0.0.1 only; "
                           "the fleet lead answers on 203.0.113.7:8443")
    # InfluxDB still on the public address, from before: said, and nothing else is.
    res = check(dict(LEAD_PUBLIC, influxdb="8086/tcp -> 203.0.113.7:8086\n"))
    assert res.status is Status.FAIL
    assert [f.message.split(",")[0] for f in res.findings] == ["influxdb publishes 8086 on 203.0.113.7"]
    # The lead left on loopback: no probe reaches it.
    res = check(dict(LEAD_PUBLIC, **{"fleet-lead": "8443/tcp -> 127.0.0.1:8443\n"}))
    assert res.status is Status.FAIL
    assert "the fleet lead is not published on 203.0.113.7" in res.findings[0].message
    # The public address gone from the host: named by its own setting.
    res = check(LEAD_PUBLIC, run=_AllIp(["127.0.0.1", "203.0.113.9"]))
    assert res.status is Status.FAIL
    assert "FLEET_LEAD_LISTEN_ADDRESS=203.0.113.7 is not an address of this host" in res.findings[0].message


def test_listen_address_does_not_fail_when_docker_port_itself_fails(tmp_path):
    """An error is not an empty answer: a container restarting or removed
    mid-check is not "running with none of its ports"."""
    route = _route(tmp_path, [("enp1s0", "00000000", 100)])
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=_PortDocker(dict(BOUND, grafana=None)),
        run=_AllIp(["100.64.0.7"], uplink=[]), connect=lambda h, p: h == "100.64.0.7",
        proc_route=route)
    assert res.status is Status.OK, res.findings
    assert "fleet-lead, influxdb listen on 100.64.0.7 only" in res.summary
    assert "docker port did not answer for grafana" in res.summary
    # The lead itself unread: nothing said about where it is published.
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=_PortDocker(dict(BOUND, **{"fleet-lead": None})),
        run=_AllIp(["100.64.0.7"], uplink=[]), connect=lambda h, p: False,
        proc_route=route)
    assert res.status is Status.OK, res.findings
    # Nothing readable at all: skipped, not ok.
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=_PortDocker({k: None for k in BOUND}),
        run=_AllIp(["100.64.0.7"], uplink=[]), proc_route=route)
    assert res.status is Status.SKIP and "did not answer" in res.summary


def test_listen_address_without_docker_or_ip_skips():
    class NoDocker(_PortDocker):
        def available(self):
            return False
    res = live_checks.check_listen_address(
        "100.64.0.7", docker=NoDocker({}), run=_AllIp(["100.64.0.7"]))
    assert res.status is Status.SKIP

    def missing(argv, **kwargs):
        raise FileNotFoundError("ip")
    res = live_checks.check_listen_address("100.64.0.7", docker=_PortDocker({}), run=missing)
    assert res.status is Status.SKIP and "no ip command" in res.summary


# -- certificate renewal ---------------------------------------------------------

DAY = 86400
#: A probe that joined 2030-01-01 00:00 UTC: renews from 2030-03-02 00:00,
#: expires 2030-04-01 00:00 (90 days, renewal at two thirds).
JOINED = "2030-01-01T00:00:00Z"
RENEW_AFTER = "2030-03-02T00:00:00Z"
NOT_AFTER = "2030-04-01T00:00:00Z"


def _probe(state="enrolled", renew_error=None, **extra):
    report = {"role": "agent", "state": state, "cert_not_after": NOT_AFTER,
              "renew_after": RENEW_AFTER, "renew_error": renew_error, **extra}
    return FakeDocker({PS_AGENT: (0, "pro-fleet-agent-1\n"),
                       EXEC_AGENT: (0, json.dumps(report))})


def _at(text, plus=0.0):
    t = live_checks._epoch(text) + plus
    return lambda: t


def test_a_probe_before_its_renewal_date_is_ok():
    res = live_checks.check_fleet_probe_renewal(_probe(), now=_at(JOINED, 30 * DAY))
    assert res.status is Status.OK
    assert NOT_AFTER in res.summary and RENEW_AFTER in res.summary


def test_a_renewal_late_by_less_than_a_day_is_not_overdue():
    err = {"at": "2030-03-02T10:00:00Z", "error_id": "ab12cd34ef56ab78", "why": "x"}
    res = live_checks.check_fleet_probe_renewal(
        _probe(renew_error=err), now=_at(RENEW_AFTER, 23 * 3600))
    assert res.status is Status.OK
    assert "retries every 15 minutes" in res.summary


def test_a_renewal_overdue_by_a_day_warns_with_the_error_id():
    err = {"at": "2030-03-03T01:45:00Z", "error_id": "ab12cd34ef56ab78",
           "why": "no lead renewed it (unreachable)"}
    res = live_checks.check_fleet_probe_renewal(
        _probe(renew_error=err), now=_at(RENEW_AFTER, 25 * 3600))
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert RENEW_AFTER in msg and NOT_AFTER in msg
    assert "ab12cd34ef56ab78" in msg and "no lead renewed it" in msg
    assert "smoking-pi logs fleet-agent" in msg and "fleet status" in msg


def test_an_overdue_renewal_without_an_error_still_warns():
    res = live_checks.check_fleet_probe_renewal(_probe(), now=_at(RENEW_AFTER, 2 * DAY))
    assert res.status is Status.WARN
    assert "error id" not in res.findings[0].message


def test_fewer_than_seven_days_left_fails_and_an_expired_one_says_join_again():
    res = live_checks.check_fleet_probe_renewal(_probe(), now=_at(NOT_AFTER, -6 * DAY))
    assert res.status is Status.FAIL
    assert "6.0 days" in res.findings[0].message
    res = live_checks.check_fleet_probe_renewal(_probe(), now=_at(NOT_AFTER, -8 * DAY))
    assert res.status is Status.WARN
    res = live_checks.check_fleet_probe_renewal(_probe(state="cert_expired"),
                                                now=_at(NOT_AFTER, DAY))
    assert res.status is Status.FAIL
    assert "expired" in res.findings[0].message and "join" in res.findings[0].message


def test_probe_renewal_skips_where_there_is_nothing_to_check():
    assert live_checks.check_fleet_probe_renewal(
        FakeDocker({}, present=False)).status is Status.SKIP
    assert live_checks.check_fleet_probe_renewal(
        FakeDocker({PS_AGENT: (0, "")})).status is Status.SKIP
    assert live_checks.check_fleet_probe_renewal(
        _probe(state="not_enrolled"), now=_at(JOINED)).status is Status.SKIP
    assert live_checks.check_fleet_probe_renewal(
        _probe(cert_not_after=None), now=_at(JOINED)).status is Status.SKIP
    assert live_checks.check_fleet_probe_renewal(FakeDocker({
        PS_AGENT: (0, "pro-fleet-agent-1\n"), EXEC_AGENT: (1, "")})).status is Status.WARN


NODES_JSON = "exec pro-fleet-lead-1 python -m fleet.admin nodes --json"


def _lead_nodes(nodes, role="active", rc=0):
    report = {"role": "lead", "state": "serving", "lead": {"role": role}}
    return FakeDocker({PS_LEAD: (0, "pro-fleet-lead-1\n"),
                       EXEC_LEAD: (0, json.dumps(report)),
                       NODES_JSON: (rc, json.dumps(nodes) if rc == 0 else "")})


def _node(name, until, state="active"):
    return {"node_id": name * 4, "node_name": name, "state": state, "cert_not_after": until}


def test_the_lead_warns_for_active_probes_with_fewer_than_14_days_left():
    now = _at("2030-03-20T00:00:00Z")
    docker = _lead_nodes([
        _node("lead", "2030-06-01T00:00:00Z"),
        _node("late", NOT_AFTER),                     # 12 days left
        _node("gone", "2030-03-10T00:00:00Z"),        # expired
        _node("revoked", "2030-03-21T00:00:00Z", state="revoked"),
        _node("fine", "2030-04-03T00:00:00Z"),        # exactly 14 days
    ])
    res = live_checks.check_fleet_node_certificates(docker, now=now)
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert msg.startswith("2 active probe(s)")
    assert "late (until 2030-04-01T00:00:00Z, 12.0 days left)" in msg
    assert "gone (until 2030-03-10T00:00:00Z, expired)" in msg
    assert "revoked" not in msg.split(":")[1].split(".")[0] and "fine" not in msg
    assert NODES_JSON in docker.calls


def test_the_lead_is_ok_when_every_certificate_has_time_and_skips_off_role():
    now = _at("2030-01-15T00:00:00Z")
    res = live_checks.check_fleet_node_certificates(
        _lead_nodes([_node("a", NOT_AFTER)]), now=now)
    assert res.status is Status.OK and "1 active node(s)" in res.summary
    assert live_checks.check_fleet_node_certificates(
        _lead_nodes([], role="standby"), now=now).status is Status.SKIP
    assert live_checks.check_fleet_node_certificates(
        FakeDocker({PS_LEAD: (0, "")}), now=now).status is Status.SKIP
    assert live_checks.check_fleet_node_certificates(
        _lead_nodes([], rc=1), now=now).status is Status.WARN


# -- uplink counters ---------------------------------------------------------------

PS_SMOKEPING = "ps --filter label=com.docker.compose.service=smokeping --format {{.Names}}"
EXEC_UPLINK = "exec pro-smokeping-1 cat /config/uplink_traffic.json"


def _uplink(state, rc=0):
    return FakeDocker({PS_SMOKEPING: (0, "pro-smokeping-1\n"),
                       EXEC_UPLINK: (rc, json.dumps(state) if rc == 0 else "")})


def test_32_bit_uplink_counters_warn_that_the_totals_are_a_lower_bound():
    state = {"last": {"interface": "eth0", "rx": 5, "tx": 5},
             "counters_32bit": {"interface": "eth0", "first": 1_780_000_000, "wraps": 12}}
    res = live_checks.check_uplink_counters(_uplink(state))
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert msg.startswith("eth0's byte counters are 32-bit") and "12 wrap(s)" in msg
    assert "lower bound" in msg and "netmeter" in msg


def test_whole_counters_or_another_interface_pass_and_no_state_skips():
    ok = {"last": {"interface": "eth0", "rx": 5, "tx": 5}}
    assert live_checks.check_uplink_counters(_uplink(ok)).status is Status.OK
    moved = dict(ok, last={"interface": "wlan0"},
                 counters_32bit={"interface": "eth0", "first": 1, "wraps": 1})
    assert live_checks.check_uplink_counters(_uplink(moved)).status is Status.OK
    assert live_checks.check_uplink_counters(_uplink({}, rc=1)).status is Status.SKIP
    assert live_checks.check_uplink_counters(
        FakeDocker({PS_SMOKEPING: (0, "")})).status is Status.SKIP


@pytest.mark.parametrize("store,status,said", [
    ({"state": "ready", "credential": "operator"}, Status.WARN,
     "sudo smoking-pi fleet lead credential"),
    ({"state": "ready", "credential": "own"}, Status.OK, "its own InfluxDB credential"),
    ({"state": "unreachable", "credential": None}, Status.SKIP, "has not said"),
    ({"state": "off"}, Status.SKIP, "ClickHouse"),
    (None, Status.SKIP, "does not report a store"),
])
def test_a_lead_on_the_operator_token_is_a_warning(store, status, said):
    res = live_checks.check_fleet_lead_credential(_lead({"role": "active", "store": store}))
    assert res.status is status
    assert said in (res.summary + " ".join(f.message for f in res.findings))


def test_a_dedicated_lead_on_the_operator_token_is_warned_too(repo, monkeypatch):
    docker = _lead({"role": "active", "store": {"state": "ready", "credential": "operator"}})
    results = {r.name: r for r in live_checks.run_all(repo, docker,
                                                       environ={"SMOKING_PI_ROLE": "lead"})}
    assert results["fleet-lead-credential"].status is Status.WARN


# ---------------------------------------------------------------------------
# influxdb-query-limits
# ---------------------------------------------------------------------------

_INFLUX_PS = "ps --filter label=com.docker.compose.service=influxdb"
_INFLUX_CONFIG = "exec pro-influxdb-1 sh -c curl"
_INFLUX_ENV = "inspect -f {{range .Config.Env}}"


def _influx_config(memory=134217728, total=268435456, concurrency=4, queue=1024):
    return json.dumps({"config": {
        "query-memory-bytes": memory, "query-max-memory-bytes": total,
        "query-initial-memory-bytes": 4194304, "query-concurrency": concurrency,
        "query-queue-size": queue, "storage-cache-max-memory-size": 1073741824}})


_LIMITS_ENV = ("INFLUX_TOKEN_SHOULD_NEVER_SHOW=secret\n"
               "INFLUXD_QUERY_MEMORY_BYTES=134217728\n"
               "GOMEMLIMIT=1073741824\n")


def _limits_docker(config, env=_LIMITS_ENV):
    return FakeDocker({
        _INFLUX_PS: (0, "pro-influxdb-1\n"),
        _INFLUX_CONFIG: (0, config),
        _INFLUX_ENV: (0, env),
        "inspect -f {{index .Config.Labels": (0, "influxdb\n"),
    })


def test_influxdb_query_limits_ok_names_the_values():
    res = live_checks.check_influxdb_query_limits(_limits_docker(_influx_config()))
    assert res.status is Status.OK
    assert res.summary == ("per query 128 MiB, all queries 256 MiB, 4 at once, "
                           "1024 queued, GOMEMLIMIT 1024 MiB")
    assert "secret" not in res.summary


def test_influxdb_without_limits_fails_and_says_recreate():
    res = live_checks.check_influxdb_query_limits(_limits_docker(
        _influx_config(memory=0, total=0, concurrency=1024), env="TZ=UTC\n"))
    assert res.status is Status.FAIL
    message = res.findings[0].message
    assert "created before them" in message and "smoking-pi up" in message
    assert "docker compose up -d --force-recreate --no-deps influxdb" in message


def test_influxdb_limit_set_to_zero_warns():
    res = live_checks.check_influxdb_query_limits(_limits_docker(_influx_config(memory=0)))
    assert res.status is Status.WARN
    assert "no query memory limit per query" in res.findings[0].message


def test_influxdb_without_gomemlimit_warns():
    res = live_checks.check_influxdb_query_limits(_limits_docker(
        _influx_config(), env="INFLUXD_QUERY_MEMORY_BYTES=134217728\n"))
    assert res.status is Status.WARN
    assert "GOMEMLIMIT" in res.findings[0].message


def test_influxdb_config_unreadable_warns():
    res = live_checks.check_influxdb_query_limits(_limits_docker("not json"))
    assert res.status is Status.WARN


def test_influxdb_query_limits_skip_without_influxdb():
    assert live_checks.check_influxdb_query_limits(FakeDocker({})).status is Status.SKIP
    assert live_checks.check_influxdb_query_limits(
        FakeDocker({}, present=False)).status is Status.SKIP


def test_influxdb_query_limits_keep_the_token_in_the_container():
    docker = _limits_docker(_influx_config())
    live_checks.check_influxdb_query_limits(docker)
    curl = next(c for c in docker.calls if c.startswith(_INFLUX_CONFIG))
    assert "$DOCKER_INFLUXDB_INIT_ADMIN_TOKEN" in curl


def test_influxdb_env_unreadable_warns_rather_than_blaming_the_container():
    docker = FakeDocker({
        _INFLUX_PS: (0, "pro-influxdb-1\n"),
        _INFLUX_CONFIG: (0, _influx_config(memory=0, total=0)),
    })
    res = live_checks.check_influxdb_query_limits(docker)
    assert res.status is Status.WARN
    assert "environment" in res.findings[0].message


def test_influxdb_with_influxds_own_concurrency_warns():
    res = live_checks.check_influxdb_query_limits(_limits_docker(_influx_config(concurrency=1024)))
    assert res.status is Status.WARN
    assert "1024 queries may run at once" in res.findings[0].message


# -- the measurement spool (a probe with no store) ---------------------------------


def _ps_filter(service):
    return f"ps --filter label=com.docker.compose.service={service} --format {{{{.Names}}}}"


def _spool_facts(**extra):
    """The agent's `data.spool` on a healthy no-store probe (shipper.facts())."""
    facts = {"path": "/spool/measurements.db", "pending_rows": 3, "pending_lines": 120,
             "pending_bytes": 9000, "held_bytes": 40960, "max_bytes": 1 << 30,
             "oldest_point": _iso(PROBE_NOW - 120), "dead_rows": 0, "dead_lines": 0,
             "dead_hours": 0, "oldest_dead_point": None, "refused_writes": 0,
             "last_refused": None, "stalled_since": None}
    facts.update(extra)
    return facts


def _health_agent(facts, state="enrolled"):
    data = {} if facts is None else {"spool": facts}
    return FakeDocker({PS_FLEET_AGENT: (0, "pro-fleet-agent-1\n"),
                       CAT_AGENT: (0, json.dumps({"state": state, "data": data}))})


def _health(tmp_path, facts, sink="spool"):
    return live_checks.check_spool_health(
        _no_store_repo(tmp_path, sink=sink), _health_agent(facts), environ={},
        now=lambda: PROBE_NOW)


def test_a_spool_the_lead_is_taking_passes_and_says_how_much_waits(tmp_path):
    res = _health(tmp_path, _spool_facts())
    assert res.status is Status.OK
    assert res.summary == ("9000 bytes (120 line(s) in 3 row(s)) waiting for the lead, the "
                           f"oldest point from {_iso(PROBE_NOW - 120)}")
    # An empty spool says the lead has everything, not "0 bytes".
    res = _health(tmp_path, _spool_facts(pending_rows=0, pending_lines=0, pending_bytes=0,
                                   oldest_point=None))
    assert res.status is Status.OK
    assert res.summary == "nothing waiting: the lead has every point in the spool"


def test_a_spool_older_than_the_leads_behind_rule_warns_that_nothing_alerts(tmp_path):
    old = _iso(PROBE_NOW - live_checks.SPOOL_BEHIND_WARN - 600)
    res = _health(tmp_path, _spool_facts(oldest_point=old))
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert f"the oldest measurement waiting for the lead is from {old} (40 min)" in msg
    assert "9000 bytes (120 line(s) in 3 row(s)) waiting" in msg
    assert "older than 15 minutes is not judged by the lead at all" in msg
    assert "nothing alerts for this host" in msg
    # Just inside the limit: the lead's rule plus the quarter-hour an
    # exporter's points can be late, so a late export alone never warns.
    assert _health(tmp_path, _spool_facts(
        oldest_point=_iso(PROBE_NOW - live_checks.SPOOL_BEHIND_WARN + 60))).status is Status.OK


def test_refused_writes_fail_while_they_are_recent(tmp_path):
    res = _health(tmp_path, _spool_facts(refused_writes=41, held_bytes=1 << 30,
                                   last_refused=_iso(PROBE_NOW - 600)))
    assert res.status is Status.FAIL
    msg = res.findings[0].message
    assert "the spool refused 41 write(s)" in msg
    assert "its size limit or its disk is short (1073741824 of 1073741824 bytes held)" in msg
    assert "rrd2influx exports its window again" in msg and "disk-free" in msg
    # The count is never reset: an old refusal is named, not warned about.
    old = _iso(PROBE_NOW - live_checks.SPOOL_REFUSED_RECENT - 3600)
    res = _health(tmp_path, _spool_facts(refused_writes=41, last_refused=old))
    assert res.status is Status.OK
    assert f"41 write(s) refused, the last at {old}" in res.summary


def test_dead_letters_warn_with_the_command_that_shows_them(tmp_path):
    res = _health(tmp_path, _spool_facts(dead_rows=2, dead_lines=7, dead_hours=3,
                                   oldest_dead_point=_iso(PROBE_NOW - 90000)))
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert "7 line(s) in 2 row(s) are dead letters" in msg
    assert f"the oldest point from {_iso(PROBE_NOW - 90000)}, 3 hour(s)" in msg
    assert "smoking-pi fleet dead-letters" in msg and "--requeue" in msg
    assert "never sent again" in msg


def test_an_unreadable_spool_fails_on_a_probe_that_has_nothing_else(tmp_path):
    error = "the spool cannot be read (error id 3f9c2a1b7d4e6f80)"
    res = _health(tmp_path, {"path": "/spool/measurements.db", "error": error})
    assert res.status is Status.FAIL
    msg = res.findings[0].message
    assert error in msg and "keeps no database" in msg
    assert "whether anything at all is being stored cannot be said" in msg


def test_an_unreadable_leftover_spool_only_warns(tmp_path):
    error = "the spool cannot be read (error id 3f9c2a1b7d4e6f80)"
    facts = {"path": "/spool/measurements.db", "error": error, "leftover": True}
    res = _health(tmp_path, facts, sink="influxdb")
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert msg.startswith(f"the spool left over from an earlier no-store period: {error}.")
    assert "that file holds the points it still carries" in msg
    # The flag is enough on a host whose sink still says spool.
    assert _health(tmp_path, facts).status is Status.WARN


def test_a_leftover_spool_is_named_and_given_a_day(tmp_path):
    facts = _spool_facts(leftover=True, oldest_point=_iso(PROBE_NOW - 7200))
    res = _health(tmp_path, facts, sink="influxdb")
    assert res.status is Status.OK
    assert res.summary.endswith("; left over from an earlier no-store period, still being sent")
    # Two hours is an ordinary transition; a day is not.
    stuck = _spool_facts(leftover=True,
                   oldest_point=_iso(PROBE_NOW - live_checks.SPOOL_LEFTOVER_WARN - 3600))
    res = _health(tmp_path, stuck, sink="influxdb")
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert "measured while this host kept no database have not reached the lead" in msg
    assert "that file is the only copy" in msg


def test_spool_health_skips_where_there_is_no_spool(tmp_path):
    # A host that stores its own measurements: the agent reports no spool.
    res = _health(tmp_path, None, sink="influxdb")
    assert res.status is Status.SKIP
    assert res.summary.startswith("no measurement spool here")
    # No agent, and no docker.
    for docker in (FakeDocker({}), FakeDocker({}, present=False)):
        res = live_checks.check_spool_health(_no_store_repo(tmp_path), docker, environ={},
                                             now=lambda: PROBE_NOW)
        assert res.status is Status.SKIP
    # An agent whose status cannot be read is not "nothing to say".
    docker = FakeDocker({PS_FLEET_AGENT: (0, "pro-fleet-agent-1\n"), CAT_AGENT: (1, "")})
    res = live_checks.check_spool_health(_no_store_repo(tmp_path), docker, environ={},
                                         now=lambda: PROBE_NOW)
    assert res.status is Status.WARN
    assert "could not read the fleet agent's status" in res.findings[0].message


# -- spool-shared ------------------------------------------------------------------


def _identity(path="/spool/measurements.db", folder="dir 42:17", file="file 42:23"):
    return f"{path}\n{folder}\n{file}\n"


def _shared_docker(answers: dict, rc: dict | None = None):
    """`answers` maps a spool service to its three-line identity answer."""
    rc = rc or {}
    responses = {}
    for service, answer in answers.items():
        responses[_ps_filter(service)] = (0, f"pro-{service}-1\n")
        responses[f"exec pro-{service}-1 sh -c p="] = (rc.get(service, 0), answer)
    return FakeDocker(responses)


def _shared(tmp_path, answers, rc=None, sink="spool"):
    return live_checks.check_spool_shared(_no_store_repo(tmp_path, sink=sink),
                                          _shared_docker(answers, rc), environ={})


def test_every_writer_and_the_agent_on_one_spool_passes(tmp_path):
    res = _shared(tmp_path, {s: _identity() for s in live_checks.SPOOL_SERVICES})
    assert res.status is Status.OK
    assert res.summary == ("smokeping, netmeter, pathmeter, fleet-agent all open "
                           "/spool/measurements.db (dir 42:17, file 42:23)")


def test_a_writer_on_a_spool_of_its_own_fails_and_is_named(tmp_path):
    answers = {s: _identity() for s in live_checks.SPOOL_SERVICES}
    answers["netmeter"] = _identity(folder="dir 42:99", file="file 42:101")
    res = _shared(tmp_path, answers)
    assert res.status is Status.FAIL
    msg = res.findings[0].message
    assert msg.startswith("netmeter opens a different spool from smokeping, pathmeter, "
                          "fleet-agent: /spool/measurements.db (dir 42:99, file 42:101) "
                          "against /spool/measurements.db (dir 42:17, file 42:23)")
    assert "nothing ships it" in msg
    # A SPOOL_PATH of its own is the same failure, caught by the path.
    answers["netmeter"] = _identity(path="/spool/other.db", file="file 42:31")
    res = _shared(tmp_path, answers)
    assert res.status is Status.FAIL
    assert "/spool/other.db (dir 42:17, file 42:31)" in res.findings[0].message


def test_a_service_without_the_volume_names_the_volume(tmp_path):
    answers = {s: _identity() for s in live_checks.SPOOL_SERVICES}
    answers["pathmeter"] = _identity(folder="dir none", file="file none")
    res = _shared(tmp_path, answers)
    assert res.status is Status.FAIL
    msg = res.findings[0].message
    assert msg.startswith("pathmeter cannot see the spool at all: "
                          "/spool/measurements.db's directory does not exist there")
    assert "`spool` volume is not mounted in it" in msg
    assert "the fleet agent never looks" in msg
    # The three that share it are not a second difference.
    assert len(res.findings) == 1


def test_a_file_one_service_has_not_seen_yet_is_not_a_difference(tmp_path):
    """The first writer creates the file; a service asked a second earlier
    sees only the directory, which is the same volume."""
    answers = {s: _identity() for s in live_checks.SPOOL_SERVICES}
    answers["fleet-agent"] = _identity(file="file none")
    res = _shared(tmp_path, answers)
    assert res.status is Status.OK
    assert res.summary.endswith("all open /spool/measurements.db (dir 42:17)")


def test_a_service_that_cannot_be_asked_warns_rather_than_failing(tmp_path):
    answers = {s: _identity() for s in live_checks.SPOOL_SERVICES}
    res = _shared(tmp_path, answers, rc={"smokeping": 1})
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert "could not read the spool's identity in smokeping" in msg
    assert "cannot be said" in msg
    # A truncated answer is just as unreadable as a failed one.
    answers["smokeping"] = "/spool/measurements.db\n"
    assert _shared(tmp_path, answers).status is Status.WARN


def test_spool_shared_skips_where_there_is_nothing_to_compare(tmp_path):
    # Not a probe with no store: these writers write this host's database.
    res = _shared(tmp_path, {s: _identity() for s in live_checks.SPOOL_SERVICES},
                  sink="influxdb")
    assert res.status is Status.SKIP
    assert res.summary.startswith("no spool here")
    # One service alone, none at all, and no docker.
    res = _shared(tmp_path, {"fleet-agent": _identity()})
    assert res.status is Status.SKIP
    assert res.summary == ("only fleet-agent of the spool's services runs here: nothing to "
                           "compare")
    assert _shared(tmp_path, {}).status is Status.SKIP
    assert live_checks.check_spool_shared(
        _no_store_repo(tmp_path), FakeDocker({}, present=False), environ={}).status is Status.SKIP


def test_the_identity_command_runs_in_every_image(tmp_path):
    """One `sh -c` per service, reading each one's own SPOOL_PATH. `stat -c`
    is in all four images (coreutils in the python:slim ones, busybox in
    smokeping's Alpine) and prints the same device and inode in each."""
    docker = _shared_docker({s: _identity() for s in live_checks.SPOOL_SERVICES})
    live_checks.check_spool_shared(_no_store_repo(tmp_path), docker, environ={})
    execs = [c for c in docker.calls if " sh -c " in c]
    assert len(execs) == 4
    for call in execs:
        assert call.endswith(live_checks.SPOOL_IDENTITY)
        assert '${SPOOL_PATH:-/spool/measurements.db}' in call
        assert 'stat -c "dir %d:%i"' in call and 'stat -c "file %d:%i"' in call


# -- pathmeter-targets -------------------------------------------------------------

EXEC_PATHMETER = "exec pro-pathmeter-1 cat /var/lib/pathmeter/status.json"


def _pathmeter(cycle, rc=0):
    return FakeDocker({_ps_filter("pathmeter"): (0, "pro-pathmeter-1\n"),
                       EXEC_PATHMETER: (rc, json.dumps(cycle) if rc == 0 else "")})


def _targets(tmp_path, cycle, rc=0, sink="spool"):
    return live_checks.check_pathmeter_targets(_no_store_repo(tmp_path, sink=sink),
                                               _pathmeter(cycle, rc), environ={})


def test_a_path_meter_with_no_destinations_warns_and_names_the_targets_file(tmp_path):
    res = _targets(tmp_path, {"at": int(PROBE_NOW), "destinations": 0, "targets": 0,
                              "no_targets": "/config/Targets"})
    assert res.status is Status.WARN
    msg = res.findings[0].message
    assert "no destination to trace" in msg
    assert "SmokePing's Targets (/config/Targets) and found no target in it" in msg
    assert "does not carry the generated target list" in msg
    assert "smoking-pi logs pathmeter" in msg


def test_a_path_meter_tracing_its_targets_passes(tmp_path):
    res = _targets(tmp_path, {"at": int(PROBE_NOW), "destinations": 14, "targets": 21})
    assert res.status is Status.OK
    assert res.summary == ("14 destination(s) for 21 target(s), from SmokePing's Targets")


def test_pathmeter_targets_skips_where_it_cannot_answer(tmp_path):
    # A host with its own database: the path meter asks it, and no_targets
    # is never written there.
    assert _targets(tmp_path, {"destinations": 0, "targets": 0, "no_targets": "/config/Targets"},
                    sink="influxdb").status is Status.SKIP
    # No path meter (its profile is off by default), no status yet, the
    # first cycle unfinished, an idle meter, and no docker.
    res = live_checks.check_pathmeter_targets(
        _no_store_repo(tmp_path), FakeDocker({_ps_filter("pathmeter"): (0, "")}), environ={})
    assert res.status is Status.SKIP
    assert res.summary.startswith("no path meter runs here")
    assert _targets(tmp_path, {}, rc=1).status is Status.SKIP
    res = _targets(tmp_path, {"starting": int(PROBE_NOW), "interval": 3600})
    assert res.status is Status.SKIP
    assert res.summary == "the path meter has not finished its first cycle"
    res = _targets(tmp_path, {"idle": "pathmeter needs InfluxDB (TSDB_TYPE=influxdb)"})
    assert res.status is Status.SKIP
    assert res.summary.startswith("the path meter is idle")
    assert live_checks.check_pathmeter_targets(
        _no_store_repo(tmp_path), FakeDocker({}, present=False),
        environ={}).status is Status.SKIP


def test_the_spools_own_field_names_are_read_too(tmp_path):
    """The agent reports the shipper's `facts()`; the same figures also
    travel under the spool's own names (common/spool.py Stats), with times
    in Unix seconds. Reading only one naming would report a depth of
    nothing for ever, which is the silence these checks exist to end."""
    stats = {"batches": 3, "lines": 120, "bytes": 40960, "pending_bytes": 9000,
             "oldest_point": int(PROBE_NOW - live_checks.SPOOL_BEHIND_WARN - 600),
             "refused_writes": 0, "last_refused": None, "dead_batches": 2, "dead_lines": 7,
             "oldest_dead_point": int(PROBE_NOW - 90000), "dead_hours": 3}
    res = _health(tmp_path, stats)
    assert res.status is Status.WARN
    text = " ".join(f.message for f in res.findings)
    assert "9000 bytes (120 line(s) in 3 row(s)) waiting" in text
    assert "is not judged by the lead at all" in text
    assert "7 line(s) in 2 row(s) are dead letters" in text
    assert "3 hour(s) of the lead's copy" in text
    # A time in Unix seconds is printed, not dropped.
    assert "2025-12-06" in text


def test_a_spool_on_a_host_with_its_own_database_is_read_as_leftover(tmp_path):
    """Nothing but an earlier no-store period leaves a spool on a host that
    stores its own measurements, whether or not the agent flags it."""
    stuck = _spool_facts(oldest_point=_iso(PROBE_NOW - live_checks.SPOOL_LEFTOVER_WARN - 60))
    res = _health(tmp_path, stuck, sink="influxdb")
    assert res.status is Status.WARN
    assert "that file is the only copy" in res.findings[0].message
    # Under a day, and the summary still says what that spool is.
    res = _health(tmp_path, _spool_facts(), sink="influxdb")
    assert res.status is Status.OK
    assert "left over from an earlier no-store period" in res.summary


def test_a_leftover_spool_on_a_storing_host_leaves_the_replication_the_subject():
    """`role probe --store --leave-unsent`: the host replicates again, and
    the agent also ships a leftover spool (`leftover: true`). This check
    speaks of the replication queue, in its own words; spool-health reads
    the leftover."""
    data = {"spool": {"pending_bytes": 4890, "leftover": True},
            "replication": {"remaining_bytes": 0, "latest_response_code": 204,
                            "stalled_since": None}}
    report = {"role": "node", "state": "enrolled", "data": data}
    docker = FakeDocker({PS_AGENT: (0, "pro-fleet-agent-1\n"),
                         EXEC_AGENT: (0, json.dumps(report))})
    res = live_checks.check_fleet_probe_sending(docker)
    assert res.status == Status.OK
    assert res.summary == "the replication queue moves (0 bytes waiting)"
    unreadable = dict(report, data=dict(data, spool={"error": "malformed", "leftover": True}))
    docker = FakeDocker({PS_AGENT: (0, "pro-fleet-agent-1\n"),
                         EXEC_AGENT: (0, json.dumps(unreadable))})
    assert live_checks.check_fleet_probe_sending(docker).status == Status.OK


# -- targets-labeled: the anycast census ------------------------------------------

ANYCAST_QUERY = (f"{EXEC_INFLUX} {live_checks._INFLUX_QUERY} sh "
                 f"{live_checks._ANYCAST_FLUX}")
ANYCAST_HEAD = ("#group,false,false,false,false,false\n"
                "#datatype,string,long,string,string,string\n"
                "#default,_result,,,,\n,result,table,_field,_value,target\n")
TODAY = datetime.datetime(2026, 12, 22, tzinfo=datetime.UTC).timestamp()


def _with_census(labels: dict[str, tuple[str, str]]) -> FakeDocker:
    """target -> (anycast, anycast_census), with every target identified."""
    docker = _unknown({"version": 1, "targets": []})
    body = ANYCAST_HEAD + "".join(
        f",,0,anycast,{a},{t}\n,,0,anycast_census,{d},{t}\n" for t, (a, d) in labels.items())
    docker.responses[ANYCAST_QUERY] = (0, body)   # before the generic query below
    return _with_kinds(docker, {t: "cdn" for t in labels})


def test_a_recent_census_says_nothing():
    docker = _with_census({"uba_ar": ("high", "2026-12-21"), "UBA": ("absent", "2026-12-21")})
    res = live_checks.check_targets_labeled(docker, now=lambda: TODAY)
    assert res.status == Status.OK
    assert any("anycast_census" in c for c in docker.calls)


def test_no_census_loaded_warns():
    docker = _with_census({"uba_ar": ("unknown", ""), "UBA": ("unknown", "")})
    res = live_checks.check_targets_labeled(docker, now=lambda: TODAY)
    assert res.status == Status.WARN and "missing or stale" in res.summary
    assert "no LACeS anycast census is loaded" in res.findings[0].message


def test_a_census_two_weeks_old_warns():
    docker = _with_census({"uba_ar": ("high", "2026-12-01"), "UBA": ("absent", "2026-12-01")})
    res = live_checks.check_targets_labeled(docker, now=lambda: TODAY)
    assert res.status == Status.WARN
    assert "from 2026-12-01, 21 days old" in res.findings[0].message


def test_census_turned_off_or_never_written_says_nothing():
    for labels in ({"uba_ar": ("off", ""), "UBA": ("off", "")}, {}):
        docker = _with_census(labels) if labels else _with_kinds(
            _unknown({"version": 1, "targets": []}), {"YouTube": "cdn"})
        assert live_checks.check_targets_labeled(docker, now=lambda: TODAY).status == Status.OK


# --- grafana-access-login -------------------------------------------------

ACCESS_TAG = "a1b2c3d4" * 8
_GRAFANA_PS = "ps --filter label=com.docker.compose.service=grafana"
_CONTAINER_ENV = "inspect -f {{range .Config.Env}}"


def _access_grafana(team=None, tag=ACCESS_TAG, **other):
    """A running Grafana; with a team, as docker-compose.access-login.yml makes it."""
    lines = ["GF_SECURITY_ADMIN_PASSWORD=secret"]
    if team:
        overlay = yaml.safe_load(
            (REAL_REPO.root / "editions/pro/docker-compose.access-login.yml").read_text())
        for key, value in overlay["services"]["grafana"]["environment"].items():
            value = value.replace("${CLOUDFLARE_ACCESS_TEAM:?}", team)
            lines.append(f"{key}={value.replace('${CLOUDFLARE_ACCESS_AUD:?}', tag)}")
    # (Docker keeps one line per variable; the reader keeps the last.)
    lines += [f"GF_AUTH_JWT_{key}={value}" for key, value in other.items()]
    return FakeDocker({_GRAFANA_PS: (0, "pro-grafana-1\n"),
                       _CONTAINER_ENV: (0, "\n".join(lines) + "\n")})


def _access_check(tmp_path, docker, profiles="influxdb,tunnel", tag=ACCESS_TAG,
                  team="example"):
    env = tmp_path / "env"
    env.write_text(f"COMPOSE_PROFILES={profiles}\nCLOUDFLARE_ACCESS_TEAM={team}\n"
                   f"CLOUDFLARE_ACCESS_AUD={tag}\n")
    return live_checks.check_grafana_access_login(
        REAL_REPO, docker, environ={"SMOKING_PI_ENV_FILE": str(env)})


def test_access_login_as_the_settings_say_is_ok(tmp_path):
    res = _access_check(tmp_path, _access_grafana("example"))
    assert res.status is Status.OK
    assert "example" in res.summary
    res = _access_check(tmp_path, _access_grafana(), profiles="influxdb")
    assert res.status is Status.OK
    assert "the tunnel is off" in res.summary


def test_access_login_off_skips(tmp_path):
    assert _access_check(tmp_path, _access_grafana(), tag="").status is Status.SKIP
    assert _access_check(tmp_path, FakeDocker({})).status is Status.SKIP


@pytest.mark.parametrize("grafana, settings, said", [
    (("example",), {"profiles": "influxdb"}, "the tunnel is off"),
    (("example",), {"tag": ""}, "no audience tag"),
    ((), {}, "does not take"),
    (("somebody-else",), {}, "GF_AUTH_JWT_JWK_SET_URL"),
    (("example", "f" * 64), {}, "in GF_AUTH_JWT_EXPECT_CLAIMS:"),
])
def test_access_login_that_differs_from_the_settings_fails(tmp_path, grafana, settings, said):
    res = _access_check(tmp_path, _access_grafana(*grafana), **settings)
    assert res.status is Status.FAIL
    assert said in res.findings[0].message
    assert "smoking-pi up" in res.findings[0].message


@pytest.mark.parametrize("settings, advice", [
    ({"tag": ACCESS_TAG.upper()}, "tunnel sso TAG"),
    ({"tag": ACCESS_TAG[:-1]}, "tunnel sso TAG"),
    ({"tag": "not-a-tag"}, "tunnel sso TAG"),
    # The CLI takes neither double quotes nor a space nor a carriage return off a value.
    ({"tag": f'"{ACCESS_TAG}"'}, "tunnel sso TAG"),
    ({"tag": f"{ACCESS_TAG} "}, "tunnel sso TAG"),
    ({"team": "example\r"}, "tunnel enable HOST --team TEAM"),
    ({"team": '"example"'}, "tunnel enable HOST --team TEAM"),
    ({"team": "-example"}, "tunnel enable HOST --team TEAM"),
    ({"team": "example.com"}, "tunnel enable HOST --team TEAM"),
    ({"team": ""}, "tunnel enable HOST --team TEAM"),
])
@pytest.mark.parametrize("grafana", [(), ("example",)])
def test_access_login_with_a_value_the_cli_does_not_take_says_how_to_set_it(
        tmp_path, settings, advice, grafana):
    res = _access_check(tmp_path, _access_grafana(*grafana), **settings)
    assert res.status is Status.FAIL
    assert res.findings[0].message.endswith(f"`sudo smoking-pi {advice}`")
    assert "smoking-pi up" not in res.findings[0].message


def test_access_login_takes_a_value_in_single_quotes_as_the_cli_does(tmp_path):
    res = _access_check(tmp_path, _access_grafana("example"), team="'example'")
    assert res.status is Status.OK


@pytest.mark.parametrize("name, value", [
    ("ROLE_ATTRIBUTE_PATH", "'Admin'"),
    ("USERNAME_ATTRIBUTE_PATH", "email"),
    ("AUTO_SIGN_UP", "false"),
    ("HEADER_NAME", "X-Other"),
    # Not in the file at all: a person would become the account of that email.
    ("EMAIL_CLAIM", "email"),
])
def test_access_login_compares_every_jwt_setting(tmp_path, name, value):
    res = _access_check(tmp_path, _access_grafana("example", **{name: value}))
    assert res.status is Status.FAIL
    assert f"in GF_AUTH_JWT_{name}:" in res.findings[0].message
