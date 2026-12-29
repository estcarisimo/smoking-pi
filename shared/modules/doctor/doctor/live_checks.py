"""Live checks — the ones that need the running host.

The static checks compare one file against another and run in CI. These
three ask the machine itself: two compare what is *deployed* against what
the repository says, and the third asks the kernel which interface the
measurements leave by.

All three exist because the corresponding failure happened here, and they
share a shape that makes them worth automating: **the broken thing keeps
looking healthy.** A container running three-week-old code starts, logs
cleanly and answers requests. A container holding a dead resolver pings raw
IPs happily and only fails on hostnames. A Pi measuring through a Wi-Fi hop
nobody knew about draws exactly the same graphs. Nothing goes red, so nobody
looks.

- ``deployed-code-current`` — the running container's Python matches the
  repository. This is commit ``dde5e36`` ("the flap fix never reached the
  deployed container"), and it recurred: an image failed to rebuild, the
  failure was masked by a shell pipeline's exit code, ``docker compose up -d``
  recreated the container from the stale image, and everything reported
  success while the fix sat only on disk.

- ``uplink-interface`` — the interface the measurements actually leave by is
  named, and is a real one. Every latency figure this stack records crosses
  the host's uplink, and nothing said which it was: the reference Pi spent a
  year measuring *through Wi-Fi* with `eth0` dark before anyone noticed. It
  warns when the default route sits on a tunnel or a Docker bridge, because
  then the numbers describe that tunnel and the Wi-Fi verdict — which needs
  the wireless interface to *be* the uplink — goes quiet without saying so.

- ``container-dns-fresh`` — a container's resolver still matches the host's.
  Docker writes ``/etc/resolv.conf`` **once, at container creation**. A
  container created while a VPN was up freezes that VPN's resolver, which dies
  silently when the VPN goes away. This cost nine of eighteen targets for ten
  days: every hostname target read 100% loss, every raw-IP target was fine,
  and "100% loss" is indistinguishable from "the target is down".

Docker is invoked through an injected runner so these are testable without a
daemon, and the two Docker checks SKIP rather than fail when Docker is
unavailable — running the doctor on a laptop must not report a broken
deployment. ``uplink-interface`` is not part of that guarantee: it asks the
kernel, not Docker, so it answers on any Linux host and skips only where
``/proc/net`` is absent.
"""

from __future__ import annotations

import csv
import datetime
import hashlib
import importlib.util
import ipaddress
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import time

import yaml

from . import dashboard_queries, data_source_credentials, influx_limits, sources
from .report import CheckResult, Finding, Status, result, skipped

# module directory in the repo -> its docker-compose SERVICE name. Only
# modules whose image copies source in; a bind-mounted service cannot drift
# this way.
#
# Service, not container name, deliberately. Only `mcp-server` sets an
# explicit `container_name`; the alerter's is `<project>-alerter-1`, where
# the project defaults to the directory but is overridable by
# COMPOSE_PROJECT_NAME or `-p`. Hardcoding `pro-alerter-1` meant that any
# non-default project name made this check quietly report "nothing is
# running" while the alerter was up -- a drift check that silently stops
# checking, which is worse than not having it.
# module directory -> (compose service, path of the module's .py files in the
# container, whether the image also carries shared/modules/common at
# <path>/common). The exporters are baked into the smokeping image at
# /exporters (packaged mode runs that copy; from a clone the checkout is
# bind-mounted over it, so the comparison is trivially true there).
DEPLOYED_MODULES = {
    "alerter": ("alerter", "/app", True),
    "dns-observer": ("dns-observer", "/app", True),
    "inference": ("inference", "/app", True),
    "mdns": ("mdns", "/app", False),
    "netmeter": ("netmeter", "/app", False),
    "pathmeter": ("pathmeter", "/app", True),
    "mcp-server": ("mcp-server", "/app", True),
    "smokeping-exporters": ("smokeping", "/exporters", False),
}

# Modules laid out as a package (shared/modules/<module>/<package>/), whose
# one image several services run: module directory -> (package, the compose
# services, where the package and common sit in the container). Each
# running service is compared on its own.
DEPLOYED_PACKAGES = {
    "fleet": ("fleet", ("fleet-agent", "fleet-lead"), "/app/fleet", "/app/common"),
}

# Compose stamps these on every container it creates.
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"

# The Compose project of this installation, as `smoking-pi doctor` resolves
# it (cli/lib/core.sh run_doctor: Compose's own answer, so a
# COMPOSE_PROJECT_NAME in the env file is honored). Unset when the doctor is
# run by hand: then the service label alone, as before.
PROJECT_ENV = "SMOKING_PI_COMPOSE_PROJECT"

# Shared package copied into those images alongside the module's own source.
COMMON_DIR = "common"


def service_filters(service: str, project: str | None) -> list[str]:
    """`docker ps` filters for one service of this installation.

    The service label alone is not an identity: another Compose project on
    the same host with an ``influxdb`` service matched too, and whichever the
    daemon listed first won (staging, v2.56.0-rc.1: monitor-radio read the
    other project's InfluxDB and reported a false skip). With the project
    unknown, the service label alone, as before.
    """
    filters = ["--filter", f"label={COMPOSE_SERVICE_LABEL}={service}"]
    if project:
        filters += ["--filter", f"label={COMPOSE_PROJECT_LABEL}={project}"]
    return filters


class Docker:
    """Thin wrapper so the checks can be tested without a daemon."""

    def __init__(self, binary: str = "docker", timeout: int = 30,
                 project: str | None = None):
        self.binary = binary
        self.timeout = timeout
        self.project = (project if project is not None
                        else os.environ.get(PROJECT_ENV, "")).strip() or None

    def service_filters(self, service: str) -> list[str]:
        return service_filters(service, self.project)

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def run(self, args: list[str]) -> tuple[int, str]:
        """Return (returncode, stdout). Never raises."""
        try:
            proc = subprocess.run(
                [self.binary, *args],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
            return proc.returncode, proc.stdout
        except (OSError, subprocess.SubprocessError):
            return 1, ""

    def service_for_container(self, container: str) -> str | None:
        """The compose service a container belongs to, or None if not compose.

        Needed to phrase a remediation an operator can paste: `docker compose
        up` takes SERVICE names, so suggesting the container name fails with
        "no such service" on every container whose name differs from its
        service -- which is most of them.
        """
        code, out = self.run(
            [
                "inspect",
                "-f",
                f'{{{{index .Config.Labels "{COMPOSE_SERVICE_LABEL}"}}}}',
                container,
            ]
        )
        if code != 0:
            return None
        name = out.strip()
        return name if name and name != "<no value>" else None

    def container_for_service(self, service: str) -> str | None:
        """The running container for a compose service, whatever it is named.

        Filtering on the compose label rather than guessing
        ``<project>-<service>-1`` keeps this working under any project name.
        """
        code, out = self.run(
            ["ps", *self.service_filters(service), "--format", "{{.Names}}"]
        )
        if code != 0:
            return None
        names = [n for n in out.split() if n]
        return names[0] if names else None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _repo_py_files(directory: pathlib.Path) -> dict[str, pathlib.Path]:
    """Top-level .py files, by name. Tests and caches are not deployed."""
    if not directory.is_dir():
        return {}
    return {
        p.name: p
        for p in sorted(directory.glob("*.py"))
        if not p.name.startswith("test_")
    }


def _container_hashes(docker: Docker, container: str, path: str) -> dict[str, str]:
    """sha256 of every .py directly under `path` inside the container.

    Uses sha256sum from the image (present in the python:slim base of the
    Python modules and in the Alpine base of the smokeping image). A missing
    tool yields {}, which the caller reports as "could not verify" rather than
    as drift -- claiming drift we did not measure would be its own version of
    the bug these checks exist to catch.
    """
    code, out = docker.run(
        [
            "exec",
            container,
            "sh",
            "-c",
            f"cd {path} 2>/dev/null && sha256sum *.py 2>/dev/null",
        ]
    )
    if code != 0 or not out.strip():
        return {}
    hashes: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            digest, name = parts[0], parts[1].lstrip("*")
            hashes[name] = digest
    return hashes


def check_deployed_code_current(
    repo, docker: Docker | None = None
) -> CheckResult:
    """Every deployed module's Python matches the repository.

    A stale image is invisible: the container starts, logs cleanly, serves
    requests, and runs code nobody has looked at in weeks.
    """
    docker = docker or Docker()
    if not docker.available():
        return skipped("deployed-code-current", "docker not on PATH")

    # Probe the daemon once, so "docker ps failed" cannot masquerade as
    # "nothing is running". `docker` being on PATH says nothing about the
    # daemon being reachable or the user being in the docker group, and
    # reporting a clean SKIP in that case hides an inability to verify --
    # which is the failure this check exists to catch, wearing a disguise.
    probe_code, _ = docker.run(["ps", "--format", "{{.Names}}"])
    if probe_code != 0:
        return skipped(
            "deployed-code-current",
            "docker ps failed (daemon down, or no permission) — cannot verify",
        )

    findings: list[Finding] = []
    compared = 0
    checked_containers = 0

    common_dir = repo.root / "shared/modules" / COMMON_DIR
    # (service, [(label, source directory, path in the container), ...])
    targets: list[tuple[str, list[tuple[str, pathlib.Path, str]]]] = []
    for module, (service, code_path, has_common) in sorted(DEPLOYED_MODULES.items()):
        module_dir = repo.root / "shared/modules" / module
        if not module_dir.is_dir():
            continue
        comparisons = [(module, module_dir, code_path)]
        if has_common:
            comparisons.append(
                (f"{module}:{COMMON_DIR}", common_dir, f"{code_path}/{COMMON_DIR}"))
        targets.append((service, comparisons))
    for module, (package, services, code_path, common_path) in sorted(
            DEPLOYED_PACKAGES.items()):
        package_dir = repo.root / "shared/modules" / module / package
        if not package_dir.is_dir():
            continue
        for service in services:
            targets.append((service, [(f"{module}/{package}", package_dir, code_path),
                                      (f"{module}:{COMMON_DIR}", common_dir, common_path)]))

    for service, comparisons in targets:
        container = docker.container_for_service(service)
        if not container:
            # Not running is not drift. A profile that is switched off is a
            # deployment choice, not a fault.
            continue
        checked_containers += 1

        for label, source_dir, container_path in comparisons:
            repo_files = _repo_py_files(source_dir)
            if not repo_files:
                continue
            deployed = _container_hashes(docker, container, container_path)
            if not deployed:
                findings.append(
                    Finding(
                        f"could not read {container_path} in {container} — "
                        f"cannot verify {label} is current",
                        where=container,
                    )
                )
                continue

            for name, path in repo_files.items():
                compared += 1
                want = _sha256(path.read_bytes())
                got = deployed.get(name)
                if got is None:
                    findings.append(
                        Finding(
                            f"{name} exists in the repo but not in "
                            f"{container_path} — the image predates it; "
                            f"rebuild: docker compose build {service}",
                            where=f"{container}:{container_path}/{name}",
                        )
                    )
                elif got != want:
                    findings.append(
                        Finding(
                            f"{name} differs from the repository — the "
                            f"container is running older code; rebuild: "
                            f"docker compose build {service}",
                            where=f"{container}:{container_path}/{name}",
                        )
                    )

    if checked_containers == 0:
        return skipped(
            "deployed-code-current",
            "no deployed module containers are running",
        )
    return result(
        "deployed-code-current",
        findings,
        f"{compared} deployed files match the repository",
    )


def _nameservers(text: str) -> list[str]:
    return [
        line.split()[1]
        for line in text.splitlines()
        if line.strip().startswith("nameserver") and len(line.split()) > 1
    ]


def _recreate_hint(docker: Docker, container: str) -> str:
    """A recreate command that will actually run for this container.

    `docker compose up` takes SERVICE names, so the container name is the
    wrong argument for every container whose name differs from its service --
    which, since only one service here sets `container_name`, is most of them.
    Non-compose containers get the plain docker form instead.
    """
    service = docker.service_for_container(container)
    if service:
        return f"docker compose up -d --force-recreate --no-deps {service}"
    return f"docker rm -f {container} && recreate it however you start it"


def _is_loopback(address: str) -> bool:
    """Docker's embedded resolver, and any other loopback nameserver.

    Every container on a user-defined bridge network gets ``127.0.0.11``,
    Docker's own DNS, which forwards to whatever the daemon currently
    resolves with -- so it is always fresh by construction and never the
    stale-snapshot failure this check hunts. Flagging it would fire on every
    healthy compose deployment, which is how a check gets ignored.
    """
    return address.startswith("127.") or address in ("::1", "0:0:0:0:0:0:0:1")


def check_container_dns_fresh(
    repo, docker: Docker | None = None, host_resolv: pathlib.Path | None = None
) -> CheckResult:
    """No running container is holding a resolver the host has abandoned.

    Docker writes a container's /etc/resolv.conf once, at creation. A
    container created while a VPN was up keeps that VPN's resolver forever,
    and it dies silently when the VPN goes away -- hostname targets read 100%
    loss while raw-IP targets stay perfectly healthy, which reads as an
    outage rather than a DNS fault.

    Only flags a resolver the host does NOT have, MINUS the ones Compose
    pins deliberately via `dns:`. That subtraction matters more than it
    looks: the smokeping service pins public resolvers on purpose, precisely
    so it cannot inherit a resolver that later evaporates. Without it this
    check warns about that pin on every single run, and a warning that is
    always present is one you stop reading — which would cost exactly the
    10-day silent outage it exists to catch.

    A resolver that is pinned but absent from the host is therefore fine. One
    that is neither pinned nor the host's is the real signal: nobody
    configured it and the host has moved on. Still a warning rather than a
    failure, because an unusual resolver may yet be correct.
    """
    docker = docker or Docker()
    if not docker.available():
        return skipped("container-dns-fresh", "docker not on PATH")

    host_path = host_resolv or pathlib.Path("/etc/resolv.conf")
    try:
        # Loopback stubs are dropped from the HOST side too, not just the
        # container side. On a systemd-resolved host /etc/resolv.conf is just
        # `nameserver 127.0.0.53`, and Docker never hands that to a container
        # -- it substitutes the real upstreams. Comparing against the stub
        # would therefore mark every container stale on the most common Linux
        # configuration there is, which is a check nobody would keep enabled.
        host_ns = {
            ns for ns in _nameservers(host_path.read_text())
            if not _is_loopback(ns)
        }
    except OSError:
        return skipped("container-dns-fresh", f"cannot read {host_path}")
    if not host_ns:
        # Only a stub, or nothing: there is no upstream to compare against,
        # so any answer here would be invented.
        return skipped(
            "container-dns-fresh",
            f"no non-loopback nameserver in {host_path} to compare against",
        )

    code, out = docker.run(["ps", "--format", "{{.Names}}"])
    if code != 0:
        return skipped("container-dns-fresh", "docker ps failed")
    containers = [c for c in out.split() if c]
    if not containers:
        return skipped("container-dns-fresh", "no running containers")

    pinned_by_service = sources.compose_declared_dns(repo.compose)

    findings: list[Finding] = []
    checked = 0
    for container in sorted(containers):
        rc, text = docker.run(["exec", container, "cat", "/etc/resolv.conf"])
        if rc != 0 or not text.strip():
            # Distroless or shell-less images cannot be inspected this way.
            # Silence beats a finding we cannot substantiate.
            continue
        checked += 1
        # Ask Compose which service this is rather than parsing the container
        # name: `container_name:` overrides break any naming convention, and
        # this project uses one (smokeping-mcp-server for service mcp-server).
        service = docker.service_for_container(container)
        pinned = pinned_by_service.get(service, set()) if service else set()
        stale = [
            ns
            for ns in _nameservers(text)
            if ns not in host_ns and ns not in pinned and not _is_loopback(ns)
        ]
        if stale:
            findings.append(
                Finding(
                    f"resolver {', '.join(stale)} is not one the host uses "
                    f"({', '.join(sorted(host_ns))}). If that resolver is "
                    f"gone, hostname targets fail while IP targets look "
                    f"fine. Recreate: {_recreate_hint(docker, container)}",
                    where=container,
                )
            )

    if checked == 0:
        return skipped(
            "container-dns-fresh", "no container exposed /etc/resolv.conf"
        )
    return result(
        "container-dns-fresh",
        findings,
        # Not "use the host's resolvers": loopback entries are accepted
        # without appearing in the host's file, so that phrasing would claim
        # a guarantee the check does not make.
        f"no stale resolvers in {checked} inspected containers",
        status=Status.WARN,
    )


# Run inside the config-manager container, with the app's own code and URL:
# can it reach its database? Prints "db", "no-url" (an edition without the
# database) or "yaml:<ErrorType>" (it cannot, so the API runs in YAML mode).
_DB_MODE_PROBE = (
    "import os\n"
    "u = os.environ.get('DATABASE_URL')\n"
    "if not u:\n print('no-url'); raise SystemExit\n"
    "import models\n"
    "u = getattr(models, 'normalize_database_url', lambda x: x)(u)\n"
    "from sqlalchemy import create_engine, text\n"
    "try:\n"
    " e = create_engine(u, connect_args={'connect_timeout': 5})\n"
    " with e.connect() as c: c.execute(text('select 1'))\n"
    " print('db')\n"
    "except Exception as exc:\n"
    " print('yaml:' + type(exc).__name__)\n"
)


def check_config_manager_database(docker: Docker | None = None) -> CheckResult:
    """config-manager uses the database it is configured with.

    From v2.13.0 to v2.13.6 it did not. SQLAlchemy 2.1 changed the driver a
    bare postgresql:// URL picks, to one the image lacks. Every connection
    failed, the API fell back to YAML mode, and the database's targets
    silently stopped being measured: five of the reference Pi's own, for a
    day and a half. The API answered, the Targets file was written, and
    SmokePing measured something, so nothing looked wrong.
    """
    name = "config-manager-database"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("config-manager")
    if not container:
        return skipped(name, "config-manager is not running")
    code, out = docker.run(["exec", container, "python", "-c", _DB_MODE_PROBE])
    mode = out.strip().splitlines()[-1] if out.strip() else ""
    if code != 0 or not (mode in ("db", "no-url") or mode.startswith("yaml:")):
        return result(name, [Finding("could not ask config-manager which mode it runs in; "
                                     "see smoking-pi logs config-manager")], "",
                      status=Status.WARN)
    if mode.startswith("yaml:"):
        return result(name, [Finding(
            f"DATABASE_URL is set but config-manager cannot reach its database "
            f"({mode[5:]}), so it runs in YAML mode: the database's targets are not "
            "what SmokePing measures (smoking-pi logs config-manager)",
        )], "")
    return result(name, [], "using the database" if mode == "db" else "no database configured")


# Per series over the last day: points measured, and whether every one of
# them lost every ping. Loss is a 0-1 ratio in these four measurements
# (cpe_latency is percent, and its gateway has a loss floor by design).
_SILENT_FLUX = """
silent = from(bucket: "BUCKET")
  |> range(start: -24h)
  |> filter(fn: (r) => r._field == "loss" and (r._measurement == "latency"
       or r._measurement == "dns_latency" or r._measurement == "http_latency"
       or r._measurement == "tcp_latency"))
  |> map(fn: (r) => ({r with _value: if r._value >= 0.999 then 1 else 0}))
  |> group(columns: ["_measurement", "target"])
  |> reduce(identity: {n: 0, dead: 0},
            fn: (r, accumulator) => ({n: accumulator.n + 1, dead: accumulator.dead + r._value}))
  |> filter(fn: (r) => r.n >= MIN_POINTS and r.dead == r.n)
  |> group()
  |> keep(columns: ["target"])
any = from(bucket: "BUCKET")
  |> range(start: -24h)
  |> filter(fn: (r) => r._measurement == "latency" and r._field == "loss")
  |> first()
  |> group()
  |> limit(n: 1)
  |> map(fn: (r) => ({r with target: "ANY_POINT"}))
  |> keep(columns: ["target"])
union(tables: [silent, any])
"""
# The marker row `any` adds when a single latency point was written in the
# day. Without it the answer above is empty for the wrong reason: nothing is
# silent because nothing was written, and "every series answered" was the
# doctor's verdict on an exporter that never wrote a point.
ANY_POINT = "__any_latency_point__"
# Most of a day of 300 s rounds (288): a target added this morning is not
# silent yet, it is new.
SILENT_MIN_POINTS = 200
SILENT_SHOWN = 12
# What SmokePing loads: on Standard and Pro a symlink to the Targets file
# config-manager generates (SMOKING_PI_OUTPUT_DIR on the host, wherever that
# is), on Basic the edition's own. Read inside the container, so a relocated
# output directory needs no guessing here.
SMOKEPING_TARGETS = "/config/Targets"
_TARGET_LINE = re.compile(r"^\++\s*(\S+)\s*$")
_INCLUDE_LINE = re.compile(r"^@include\s+(\S+)\s*$")


def _target_names(text: str) -> set[str]:
    return {m.group(1) for m in map(_TARGET_LINE.match, text.splitlines()) if m}


def _measured_targets(docker: Docker) -> set[str] | None:
    """Every section and target name SmokePing measures, or None if unknown.

    The InfluxDB ``target`` tag is the RRD's stem, which is the name on the
    target's ``+``/``++`` line. Section names come along; no series is
    tagged with one, so they change nothing. Files the Targets file
    ``@include``s count too: the CPE gateway (``CPE_IPv4``, ``CPE_IPv6``)
    lives in CPE_Targets, which cpe_discovery writes and which may not exist
    yet, so an unreadable include adds nothing rather than failing. An
    unreadable Targets file, or one naming nothing, is None, not "nothing is
    measured": a check that drops every finding because it could not read a
    file would be the silence it exists to end.
    """
    container = docker.container_for_service("smokeping")
    if not container:
        return None
    code, out = docker.run(["exec", container, "cat", SMOKEPING_TARGETS])
    if code != 0:
        return None
    names = _target_names(out)
    for path in (m.group(1) for m in map(_INCLUDE_LINE.match, out.splitlines()) if m):
        code, included = docker.run(["exec", container, "cat", path])
        if code == 0:
            names |= _target_names(included)
    return names or None


def check_silent_series(docker: Docker | None = None) -> CheckResult:
    """Series that answered nothing for a whole day.

    A host that does not serve a probe's layer -- bare amazon.com drops ICMP,
    many sites have no HTTP/3, a CDN fallback name has no web server -- charts
    a flat 100% loss forever. On a dashboard, and to the assistant, that is an
    outage that never ends. The Standard/Pro seed shipped one (Amazon), and
    the DNS wizard adopted 72 on the reference Pi, before anything said so.
    """
    name = "silent-series"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("influxdb")
    if not container:
        return skipped(name, "no InfluxDB here (ClickHouse, or not running)")
    flux = (_SILENT_FLUX.replace("MIN_POINTS", str(SILENT_MIN_POINTS))
            .replace("ANY_POINT", ANY_POINT))
    # The token and names stay in the container: $VARS expand there, never on
    # this host's command line.
    script = ('influx query --raw --org "$DOCKER_INFLUXDB_INIT_ORG" '
              '--token "$DOCKER_INFLUXDB_INIT_ADMIN_TOKEN" '
              '"$(printf %s "$1" | sed "s/BUCKET/$DOCKER_INFLUXDB_INIT_BUCKET/")"')
    code, out = docker.run(["exec", container, "sh", "-c", script, "sh", flux])
    if code != 0:
        return result(name, [Finding("could not query InfluxDB for silent series")], "",
                      status=Status.WARN)
    rows = {row.split(",")[-1].strip() for row in out.splitlines()
            if row.startswith(",,") and row.split(",")[-1].strip()}
    if ANY_POINT not in rows:
        return result(name, [Finding(
            "InfluxDB holds no latency point from the last day: the exporter is not "
            "writing, whatever the dashboards' age says. Its log: "
            "`sudo smoking-pi logs smokeping`")], "", status=Status.WARN)
    silent = sorted(rows - {ANY_POINT})
    if silent:
        # A target deactivated this morning (`dns adopt` does it to every
        # silent layer) keeps a day of dead points in the window, and the
        # finding would advise the very command that just removed it.
        measured = _measured_targets(docker)
        if measured is not None:
            silent = [t for t in silent if t in measured]
    if not silent:
        return result(name, [], "every series answered in the last day")
    adopted = [t for t in silent if t.startswith("W_")]
    others = [t for t in silent if not t.startswith("W_")]
    findings = []
    if others:
        findings.append(Finding(
            f"{len(others)} target(s) answered nothing for a day: "
            f"{', '.join(others[:SILENT_SHOWN])}{' ...' if len(others) > SILENT_SHOWN else ''}. "
            "Their charts show a permanent outage. Check that the host answers that probe "
            "(bare amazon.com does not answer ping; www.amazon.com does)"))
    if adopted:
        findings.append(Finding(
            f"{len(adopted)} layer(s) the DNS wizard adopted answered nothing for a day "
            f"({', '.join(adopted[:SILENT_SHOWN])}{' ...' if len(adopted) > SILENT_SHOWN else ''}): "
            "their hosts do not serve that layer. `sudo smoking-pi dns adopt` deactivates "
            "them (history kept)"))
    return result(name, findings, "", status=Status.WARN)


# Run inside the config-manager container: its own /measurements, the check
# behind the web admin's Measurements card. The token is read there, so it
# never reaches this host's command line.
_MEASUREMENTS_PROBE = (
    "import os, urllib.request\n"
    "r = urllib.request.Request('http://127.0.0.1:5000/measurements')\n"
    "t = os.environ.get('CONFIG_API_TOKEN')\n"
    "if t: r.add_header('Authorization', 'Bearer ' + t)\n"
    "print(urllib.request.urlopen(r, timeout=25).read().decode())\n"
)
MEASURED_SHOWN = 12


def _names(rows: list[dict], state: str) -> list[str]:
    return [str(r.get("name")) for r in rows if r.get("state") == state]


def _shown(names: list[str]) -> str:
    more = " ..." if len(names) > MEASURED_SHOWN else ""
    return ", ".join(names[:MEASURED_SHOWN]) + more


# Run inside the SmokePing container where there is no config-manager to ask
# (Basic): the files /measurements reads, one exec, split on a line no
# SmokePing config holds.
_SPLIT = "--smoking-pi-doctor--"
_SMOKEPING_FILES = (
    f"cat /config/Targets; echo {_SPLIT}; cat /config/Probes 2>/dev/null; "
    f"echo {_SPLIT}; cat /config/CPE_Targets 2>/dev/null; echo {_SPLIT}; "
    "find /data -name '*.rrd' -printf '%T@ %P\\n'"
)
FRESHNESS = pathlib.Path("shared/modules/config-manager/freshness.py")


def _freshness(repo):
    """config-manager's freshness module, by path: the one definition of
    fresh/pending/stale/missing, shipped in the package's tree as in a clone."""
    path = pathlib.Path(repo.root) / FRESHNESS
    spec = importlib.util.spec_from_file_location("_cm_freshness", path)
    if spec is None or spec.loader is None or not path.is_file():
        return None
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses look their module up in sys.modules while being built.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    # A damaged tree is this check's warning, not the doctor's crash.
    except (SyntaxError, ImportError, OSError, NameError, AttributeError, ValueError):
        sys.modules.pop(spec.name, None)
        return None
    return module


def _started_at(docker: Docker, container: str) -> float | None:
    """The container's start, as epoch seconds; Docker prints nanoseconds,
    which fromisoformat on older Pythons refuses, so seconds are enough."""
    code, out = docker.run(["inspect", "-f", "{{.State.StartedAt}}", container])
    try:
        stamp = datetime.datetime.strptime(out.strip()[:19] + "+0000", "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None
    return stamp.timestamp() if code == 0 else None


def _measured_by_smokeping(docker: Docker, repo) -> dict | None:
    """/measurements' body, computed from the SmokePing container itself;
    None when there is no SmokePing container."""
    container = docker.container_for_service("smokeping")
    if not container:
        return None
    module = _freshness(repo) if repo is not None else None
    if module is None:
        return {"available": False, "reason": f"{FRESHNESS} is missing or unreadable here"}
    code, out = docker.run(["exec", container, "sh", "-c", _SMOKEPING_FILES])
    parts = out.split(_SPLIT + "\n")
    if code != 0 or len(parts) != 4:
        return {"available": False,
                "reason": "could not read SmokePing's Targets and RRD files"}
    targets, probes, cpe, found = parts
    body = module.report(targets_text=targets, cpe_text=cpe, probes_text=probes,
                         find_output=found, now=time.time(),
                         started_at=_started_at(docker, container))
    return {"available": True, **body}


def check_targets_measured(docker: Docker | None = None, repo=None) -> CheckResult:
    """Every configured target has SmokePing data, and recent data.

    A clean install once came up with every container healthy and every
    other check green while SmokePing measured the image's sample Targets:
    22 of 22 configured targets had no RRD at all (#303, #304). The doctor
    read InfluxDB, which held points, and the dashboards' age, which was
    new. This asks the question directly, through config-manager's
    /measurements: the configured targets against the RRD files SmokePing
    writes. A target still inside its first two steps since it or SmokePing
    started is ``pending`` there, not missing, so a stack that just started
    is not a failure.

    Basic has no config-manager, and was the edition this check skipped
    (#320): there it reads the same files from the SmokePing container and
    classifies them with config-manager's own freshness module.
    """
    name = "targets-measured"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("config-manager")
    if container:
        code, out = docker.run(["exec", container, "python", "-c", _MEASUREMENTS_PROBE])
        try:
            body = json.loads(out) if code == 0 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return result(name, [Finding("could not ask config-manager what is measured; "
                                         "see sudo smoking-pi logs config-manager")], "",
                          status=Status.WARN)
    else:
        body = _measured_by_smokeping(docker, repo)
        if body is None:
            # Not running is not "nothing to check": a SmokePing that exited
            # (Basic's entrypoint exits on a bad targets.yaml) measures nothing.
            filters = service_filters("smokeping", getattr(docker, "project", None))
            code, out = docker.run(["ps", "-a", *filters,
                                    "--format", "{{.Names}} {{.Status}}"])
            if code == 0 and out.strip():
                return result(name, [Finding(
                    f"SmokePing's container is not running ({out.strip().splitlines()[0]}): "
                    "nothing is measured. Its log: `sudo smoking-pi logs smokeping`")], "")
            return skipped(name, "no SmokePing container here")
    if not body.get("available"):
        reason = body.get("reason", "no reason given")
        return result(name, [Finding(
            f"cannot tell what is measured: {reason}")],
            "", status=Status.WARN)
    rows = [r for r in body.get("targets", []) if isinstance(r, dict)]
    if not rows:
        # "All 0 targets are measured" would be the green-while-nothing-is-
        # measured this check exists to end (an empty generated Targets).
        return result(name, [Finding(
            "no configured target: SmokePing has nothing to measure. Check the "
            "targets (the web admin, or targets.yaml on Basic), or "
            f"`sudo smoking-pi logs {'config-manager' if container else 'smokeping'}`")],
            "", status=Status.WARN)
    missing, stale = _names(rows, "missing"), _names(rows, "stale")
    pending = _names(rows, "pending")
    findings = []
    if missing and len(missing) == len(rows):
        findings.append(Finding(
            f"none of the {len(rows)} configured targets has any SmokePing data: "
            "SmokePing is not measuring this configuration. "
            "`sudo smoking-pi restart smokeping`, then this again after two steps; "
            "its log: `sudo smoking-pi logs smokeping`"))
    elif missing:
        findings.append(Finding(
            f"{len(missing)} configured target(s) never got SmokePing data: "
            f"{_shown(missing)}"))
    if stale:
        findings.append(Finding(
            f"{len(stale)} target(s) stopped getting SmokePing data: {_shown(stale)}"))
    total = len(rows)
    if pending:
        ok = (f"all {total} configured targets measured or starting "
              f"({len(pending)} waiting for their first step)")
    else:
        ok = f"all {total} configured targets are measured"
    return result(name, findings, ok)


LABELS_SHOWN = 12


def check_targets_labeled(docker: Docker | None = None, now=time.time) -> CheckResult:
    """How many active targets no taxonomy rule (or override) labels, and
    (Pro, InfluxDB) how many have no delivery network, and whether their
    anycast label has a LACeS census behind it that is less than two weeks
    old.

    Unknown is allowed -- a target someone added by hand may name a
    service the vocabulary has no rule for -- so this only warns, and
    names them: each is a ``smoking-pi taxonomy set`` away from a label,
    or a rule to propose upstream. Asked of the running API from inside
    config-manager, like ``smoking-pi taxonomy unknown``.
    """
    name = "targets-labeled"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("config-manager")
    if not container:
        return skipped(name, "config-manager is not running")
    code, out = docker.run(["exec", container, "python", "taxonomy.py",
                            "unknown", "--json"])
    try:
        body = json.loads(out) if code == 0 else None
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("targets"), list):
        # An image older than the taxonomy has no taxonomy.py to run.
        return skipped(name, "config-manager did not answer GET /taxonomy/unknown")
    names = sorted(str(t.get("name")) for t in body["targets"] if isinstance(t, dict))
    findings = []
    if names:
        findings.append(Finding(
            f"{_labels_shown(names)}: smoking-pi taxonomy set TARGET SERVICE CATEGORY, or a rule "
            "in templates/taxonomy.yaml (docs/taxonomy.md)"))
    active = _active_targets(docker, container)
    delivery = _unidentified_delivery(docker, active)
    if delivery:
        unknown, total = delivery
        findings.append(Finding(
            f"{len(unknown)} of {total} labeled target(s) have no delivery network "
            f"(kind unknown): {_labels_shown(unknown)}. A host with no IPv4 address has none; "
            "for the rest the exporter's routing table has not loaded yet or has no "
            "route for them (docs/taxonomy.md)"))
    census = _anycast_census(docker, active, now)
    if census:
        findings.append(Finding(census))
    if not findings:
        return result(name, [], "every active target has a service label")
    summary = (f"{len(names)} active target(s) have no service label" if names
               else "every active target has a service label; some have no delivery network"
               if delivery else "every active target has a service label; the anycast census is "
               "missing or stale")
    return CheckResult(name, Status.WARN, summary, findings)


def _labels_shown(names: list[str]) -> str:
    shown = ", ".join(names[:LABELS_SHOWN])
    if len(names) > LABELS_SHOWN:
        shown += f" and {len(names) - LABELS_SHOWN} more"
    return shown


# Each target's newest delivery kind, as the exporter wrote it on its
# target_labels points (field `kind`; docs/taxonomy.md).
_KIND_FLUX = """
from(bucket: "BUCKET")
  |> range(start: 0)
  |> filter(fn: (r) => r._measurement == "target_labels" and r._field == "kind")
  |> last()
  |> group()
  |> keep(columns: ["_value", "target"])
"""


def _active_targets(docker: Docker, config_manager: str) -> set[str] | None:
    """The active targets with an IPv4 path, from config-manager; None when
    it cannot say.

    Only the targets active now count: a removed or renamed target keeps its
    last point in InfluxDB forever. A host that is an IPv6 address is left
    out: the lookups are IPv4 only, so it can never have a kind or a census
    row, and a warning that can never clear teaches people to ignore the
    check."""
    code, out = docker.run(["exec", config_manager, "python", "taxonomy.py",
                            "list", "--json"])
    try:
        body = json.loads(out) if code == 0 else None
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("targets"), list):
        return None
    return {str(t.get("name")) for t in body["targets"]
            if isinstance(t, dict) and t.get("is_active") is not False
            and not _is_ipv6(str(t.get("host") or ""))}


def _unidentified_delivery(docker: Docker, active: set[str] | None
                           ) -> tuple[list[str], int] | None:
    """(active targets whose kind is unknown, active targets with a kind)
    from InfluxDB, or None when there is nothing to say: no InfluxDB, a
    failed query or target list, no delivery axis written yet, or every
    target identified."""
    influx = docker.container_for_service("influxdb")
    if not influx or active is None:
        return None
    rows = [r for r in _influx_rows(docker, influx, _KIND_FLUX) or []
            if str(r.get("target")) in active]
    if not rows:
        return None
    unknown = sorted(str(r.get("target")) for r in rows if r.get("_value") == "unknown")
    return (unknown, len(rows)) if unknown else None


# Each target's newest anycast label and the census date behind it
# (target_labels fields `anycast`, `anycast_census`; docs/anycast.md).
_ANYCAST_FLUX = """
from(bucket: "BUCKET")
  |> range(start: 0)
  |> filter(fn: (r) => r._measurement == "target_labels"
      and (r._field == "anycast" or r._field == "anycast_census"))
  |> last()
  |> group()
  |> keep(columns: ["_value", "_field", "target"])
"""
#: Two weekly downloads missed: the census in use is that old.
CENSUS_STALE_DAYS = 14


def _anycast_census(docker: Docker, active: set[str] | None, now) -> str | None:
    """What is wrong with the census behind the anycast label, or None:
    no InfluxDB or target list, an exporter older than the label, the
    census turned off (ANYCAST_CENSUS=false), or a census under two weeks
    old."""
    influx = docker.container_for_service("influxdb")
    if not influx or active is None:
        return None
    rows = [r for r in _influx_rows(docker, influx, _ANYCAST_FLUX) or []
            if str(r.get("target")) in active]
    labels = {r.get("_value") for r in rows if r.get("_field") == "anycast"}
    if not labels or labels == {"off"}:
        return None
    if labels <= {"unknown", "off"}:
        return ("no LACeS anycast census is loaded, so every target's anycast label is "
                "unknown: the first weekly download has not run yet, or manycast.net is not "
                "reachable from the SmokePing container (ANYCAST_CENSUS_URL for a mirror, "
                "ANYCAST_CENSUS=false to stop asking; docs/anycast.md)")
    dates = []
    for r in rows:
        if r.get("_field") == "anycast_census":
            try:
                dates.append(datetime.date.fromisoformat(str(r.get("_value"))))
            except ValueError:
                continue
    if not dates:
        return None
    newest = max(dates)
    age = (datetime.datetime.fromtimestamp(now(), datetime.UTC).date() - newest).days
    if age <= CENSUS_STALE_DAYS:
        return None
    return (f"the LACeS anycast census behind the anycast labels is from {newest}, {age} days "
            "old: either the weekly download fails and the exporter keeps the last copy (the "
            "SmokePing container's log says why), or the source it downloads from serves an old "
            "file (docs/anycast.md)")


def _is_ipv6(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.strip("[]")).version == 6
    except ValueError:
        return False


#: On a dedicated lead (SMOKING_PI_ROLE=lead, docs/fleet.md "A dedicated
#: lead"), the checks of what it does not run by design, and why: skipped
#: with that reason, never failed. Every Fleet check still runs.
LEAD_ABSENT = {
    "config-manager-database": "no config-manager or PostgreSQL here",
    "targets-measured": "no SmokePing here: this host measures nothing",
    "targets-labeled": "no config-manager here: no targets of its own",
    "silent-series": "this host measures nothing, so it has no series of its own",
    "targets-in-tsdb": "no SmokePing here: no measurements of its own to store",
    "monitor-radio": "this host measures nothing, so no uplink radio is sampled",
    "uplink-counters": "no traffic meter here",
}


def host_role(repo=None, environ=os.environ) -> str:
    """This host's role (cli/lib/role.sh): what `smoking-pi doctor` passes,
    else the env file's, else ``all``."""
    if environ.get(dashboard_queries.ROLE_ENV, "").strip():
        return dashboard_queries.host_role(environ=environ)
    try:
        env = dashboard_queries.read_env_file(dashboard_queries._env_path(repo, environ))
    except (OSError, ValueError):
        return "all"
    return dashboard_queries.host_role(env, environ={})


def lead_excused(name: str) -> CheckResult:
    return skipped(name, f"absent by design on a dedicated lead ({LEAD_ABSENT[name]})")


#: On a light probe (SMOKING_PI_ROLE=probe, docs/fleet.md "A light probe"),
#: the checks of what it does not run by design: no Grafana, so no
#: dashboard to query here. `light-probe` says where they are instead.
PROBE_ABSENT = {
    "dashboard-queries-run": "no Grafana here: this node's dashboards are its lead's "
                             "Fleet views",
    "grafana-data-sources-read-only": "no Grafana here",
}


def probe_excused(name: str) -> CheckResult:
    return skipped(name, f"absent by design on a light probe ({PROBE_ABSENT[name]})")


#: Where this host's measurements go (common/spool.py). ``smoking-pi
#: doctor`` passes it in the environment; run by hand, the env file says it.
SINK_ENV = "MEASUREMENT_SINK"


def measurement_sink(repo=None, environ=os.environ) -> str:
    """Where this host's measurements go, as the command decides it
    (cli/lib/core.sh ``probe_sink``): ``spool`` on a light probe that asked
    for no store, ``influxdb`` everywhere else.

    The role too, not the setting alone, because only a light probe's
    compose overlay leaves InfluxDB out: anywhere else the container runs
    whatever the file says, and the checks that read it hold. Anything but
    ``spool`` is ``influxdb``, so every host that never set this is
    unchanged.
    """
    if host_role(repo, environ) != "probe":
        return "influxdb"
    value = environ.get(SINK_ENV, "").strip()
    if not value:
        try:
            env = dashboard_queries.read_env_file(
                dashboard_queries._env_path(repo, environ))
        except (OSError, ValueError):
            env = {}
        value = env.get(SINK_ENV, "").strip()
    return "spool" if value == "spool" else "influxdb"


#: On a probe that keeps no database (``MEASUREMENT_SINK=spool``: no
#: InfluxDB container and no alerter, docs/fleet.md), the checks that ask the
#: local InfluxDB, and why each is absent: skipped with that reason, never
#: failed or warned. The measurements they would read are in this host's
#: spool and on its lead, where `fleet-probe-sending` and `light-probe` say
#: whether they arrive and where to look at them.
NO_STORE_ABSENT = {
    "silent-series": "no InfluxDB here: the series are in this host's spool and on its lead",
    "targets-in-tsdb": "no InfluxDB here: the measurements go to the spool, and "
                       "fleet-probe-sending says whether the lead gets them",
    "monitor-radio": "no InfluxDB here: the Wi-Fi samples are in the spool and on the lead",
    "influxdb-query-limits": "no InfluxDB here to limit",
}


def no_store_excused(name: str) -> CheckResult:
    return skipped(name, f"absent by design on a probe with no store ({NO_STORE_ABSENT[name]})")


#: A light probe that has not reached its lead for this long warns: its data
#: is safe here (its InfluxDB and replication queue, or its spool), but no
#: dashboard shows any of it, since it has none of its own. Six hours: longer
#: than an ordinary outage or a night's ISP maintenance, short enough to act
#: the same day.
LIGHT_PROBE_SILENT = 6 * 3600
LIGHT_PROBE = "light-probe"
_NODE_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def _probe_env(repo, environ) -> dict[str, str]:
    try:
        return dashboard_queries.read_env_file(dashboard_queries._env_path(repo, environ))
    except (OSError, ValueError):
        return {}


def lead_view_url(env: dict[str, str]) -> str | None:
    """This node's Fleet – Node overview on the lead's Grafana, as the
    command prints it (cli/lib/role.sh role_lead_view_url); None unless both
    the lead's Grafana address and a valid node id are known."""
    base = (env.get("FLEET_LEAD_GRAFANA_URL") or "").strip().rstrip("/")
    node_id = (env.get("FLEET_NODE_ID") or "").strip().lower()
    if not base or not _NODE_ID_RE.fullmatch(node_id):
        return None
    return f"{base}/d/fleet-node-overview-v1?var-node=node-{node_id}"


def check_light_probe(repo, docker: Docker | None = None, environ=os.environ,
                      now=time.time) -> CheckResult:
    """A light probe has no dashboards of its own: say so, and where they
    are; warn when it has not reached its lead for a long time.

    Its measurements are kept here and queued for the lead whatever happens,
    so nothing is lost; but with no Grafana here, a probe cut off from its
    lead shows nothing to anybody, which nothing else would say.
    """
    if host_role(repo, environ) != "probe":
        return skipped(LIGHT_PROBE, "not a light probe: this host's own Grafana shows it")
    kept = ("in its spool, which the agent ships to the lead"
            if measurement_sink(repo, environ) == "spool" else "here and queued for the lead")
    env = _probe_env(repo, environ)
    view = lead_view_url(env)
    where = (f"on its lead: {view}" if view else
             "on its lead's Grafana, Fleet – Node overview, this node (its address is not "
             "set here: smoking-pi links --lead-grafana URL; until then alerts carry no "
             "Grafana link)")
    docker = docker or Docker()
    if not docker.available():
        return skipped(LIGHT_PROBE, "docker is not available here")
    findings: list[Finding] = []
    if docker.container_for_service("grafana"):
        findings.append(Finding("a Grafana container runs on this light probe (started by "
                                "hand?): smoking-pi up removes it"))
    container, report = _fleet_status(docker, "fleet-agent")
    if not container:
        findings.append(Finding(
            "the fleet agent is not running: nothing reaches the lead, and this host has "
            "no dashboard of its own (smoking-pi up; smoking-pi fleet status)"))
    elif report is None:
        findings.append(Finding("could not read the fleet agent's status; see "
                                "smoking-pi logs fleet-agent"))
    else:
        last_text = report.get("last_heartbeat")
        last = _epoch(last_text) if isinstance(last_text, str) else None
        if last is None or now() - last > LIGHT_PROBE_SILENT:
            since = (f"since {last_text} ({(now() - last) / 3600:.0f} h)" if last is not None
                     else "since the agent started")
            findings.append(Finding(
                f"this light probe has not reached its lead {since}: its measurements are "
                f"kept {kept}, nothing is lost, but nothing shows "
                "them -- this host has no dashboard, and the lead's are behind "
                "(smoking-pi fleet status says why)"))
    if findings:
        problems = len(findings)
        findings.append(Finding(f"no dashboards here by design; they are {where}"))
        return CheckResult(LIGHT_PROBE, Status.WARN,
                           f"{problems} problem{'s' if problems > 1 else ''}", findings)
    return CheckResult(LIGHT_PROBE, Status.OK,
                       f"no dashboards here by design (a light probe); they are {where}. "
                       f"It last reached its lead at {report.get('last_heartbeat')}")


def run_all(repo, docker: Docker | None = None, environ=os.environ) -> list[CheckResult]:
    docker = docker or Docker()
    role = host_role(repo, environ)
    no_store = measurement_sink(repo, environ) == "spool"
    listen = listen_address(repo, environ)
    lead_listen = listen_address(repo, environ, LEAD_LISTEN_ENV)

    def unless_absent(name, check, *args):
        """The check, unless this host does not run what it asks about."""
        if role == "lead" and name in LEAD_ABSENT:
            return lead_excused(name)
        if role == "probe" and name in PROBE_ABSENT:
            return probe_excused(name)
        if no_store and name in NO_STORE_ABSENT:
            return no_store_excused(name)
        return check(*args)

    return [
        check_deployed_code_current(repo, docker),
        check_container_dns_fresh(repo, docker),
        unless_absent("config-manager-database", check_config_manager_database, docker),
        unless_absent("targets-measured", check_targets_measured, docker, repo),
        unless_absent("targets-labeled", check_targets_labeled, docker),
        unless_absent("silent-series", check_silent_series, docker),
        unless_absent("targets-in-tsdb", check_targets_in_tsdb, docker, repo),
        unless_absent("monitor-radio", check_monitor_radio, docker, repo),
        check_uplink_interface(),
        check_public_address(listen=listen, lead_listen=lead_listen, role=role,
                             lead_on=lead_enabled(repo, environ)),
        check_listen_address(listen, docker, lead_listen=lead_listen),
        unless_absent("uplink-counters", check_uplink_counters, docker),
        check_avahi_host_name(),
        check_disk_free(docker),
        check_grafana_access_login(repo, docker, environ),
        unless_absent("influxdb-query-limits", check_influxdb_query_limits, docker),
        check_fleet_lead_role(docker),
        check_fleet_lead_credential(docker),
        check_fleet_probe_sending(docker),
        check_fleet_probe_verified(docker),
        check_fleet_probe_renewal(docker),
        check_fleet_node_certificates(docker),
        check_spool_health(repo, docker, environ),
        check_spool_shared(repo, docker, environ),
        check_pathmeter_targets(repo, docker, environ),
        check_light_probe(repo, docker, environ),
        unless_absent("grafana-data-sources-read-only",
                      data_source_credentials.check_data_sources_read_only, repo, docker),
        unless_absent("dashboard-queries-run",
                      dashboard_queries.check_dashboard_queries_run, repo, docker),
    ]


#: The fleet lead's status file, in its own volume (fleet/status.py); no
#: secret is ever written to it (fleet/tests/test_secrets.py).
FLEET_LEAD_STATUS = "/var/lib/fleet/status.json"


#: A refused catch-up warns this long after it happened (then the lead's
#: own log keeps it).
FLEET_REFUSAL_RECENT = 24 * 3600
#: A standby's copy of the active lead's registry is taken every 10 minutes;
#: older than this, the doctor warns (docs/fleet.md, "A second lead").
FLEET_COPY_STALE = 3600
#: The active lead looks gone to a standby when its copy is older than this
#: AND this many copies in a row failed (one every 10 minutes): only then
#: does the doctor name `fleet lead promote --old-lead-gone`. A restart, an
#: upgrade or a short outage stays well under both (docs/fleet.md, "When the
#: lead is lost").
FLEET_LEAD_GONE_AFTER = 3600
FLEET_LEAD_GONE_FAILURES = 6
#: A lead's signing certificate (its intermediate, five years) warns this
#: long before it expires: renewing it needs the root key.
FLEET_INTERMEDIATE_WARN = 90 * 86400


#: A probe's agent's status file, in its own volume (fleet/status.py).
FLEET_AGENT_STATUS = "/var/lib/fleet/status.json"


def check_fleet_probe_sending(docker: Docker | None = None) -> CheckResult:
    """A fleet probe's data reaches its lead.

    From 2026-11-30 21:15 UTC (found 2026-12-01 about 00:10 UTC) a probe
    sent nothing while its heartbeats, its own measurements and every status
    looked fine: the replication queue on
    the probe grew, and only InfluxDB's log said why. The agent now marks
    queued data that has not moved for ten minutes as stalled
    (``stalled_since``); this check reads it.
    """
    name = "fleet-probe-sending"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("fleet-agent")
    if not container:
        return skipped(name, "no fleet agent runs here")
    code, out = docker.run(["exec", container, "cat", FLEET_AGENT_STATUS])
    try:
        report = json.loads(out) if code == 0 else None
    except ValueError:
        report = None
    if not isinstance(report, dict):
        return result(name, [Finding("could not read the fleet agent's status; see "
                                     "smoking-pi logs fleet-agent")], "", status=Status.WARN)
    if report.get("state") != "enrolled":
        return skipped(name, f"this node is not sending to a fleet ({report.get('state')})")
    data = report.get("data") or {}
    # A probe with no store: its queue IS the spool, and the agent reports it
    # where a replicating node reports its replication (fleet/agent.py
    # data_report), so the same reading answers for both. One it cannot read
    # is not "nothing to say": then nobody knows whether anything reaches the
    # lead, which is the silence this check exists to end.
    spool = data.get("spool") if isinstance(data.get("spool"), dict) else None
    # A leftover spool on a host that stores again (`role probe --store
    # --leave-unsent`) is shipped beside the replication, which stays this
    # check's subject; spool-health reads the leftover.
    if spool is not None and spool.get("leftover"):
        spool = None
    if spool is not None and spool.get("error"):
        return result(name, [Finding(
            f"this probe keeps no database and its spool cannot be read "
            f"({spool['error']}): whether its measurements reach the lead is unknown, and "
            "the exporters write that same spool (smoking-pi fleet status; smoking-pi logs "
            "fleet-agent)")], "", status=Status.WARN)
    rep = data.get("replication")
    if not isinstance(rep, dict):
        return skipped(name, "this node does not replicate (no store yet, or not InfluxDB)")
    # The same reading under other words: what moves, where the bytes wait,
    # and who last answered. The thresholds do not change with the sink.
    queue, waiting, answerer = (("spool", "spool", "the lead") if spool is not None
                                else ("queue", "replication queue", "InfluxDB"))
    if rep.get("stalled_since"):
        why = ("the lead does not answer this node" if report.get("lead_link") == "failing"
               else f"the lead answers this node's reports, but the {queue} does not move")
        return result(name, [Finding(
            f"{why}: nothing has reached the lead since {rep.get('stalled_since')} while "
            f"{rep.get('remaining_bytes')} bytes wait in the {waiting} ({answerer}'s "
            f"last answer {rep.get('latest_response_code')}: "
            f"{(rep.get('latest_error') or 'none')[:160]}). This node's own data is complete; "
            "the lead's copy is behind (docs/fleet.md, \"A probe sends nothing\")")], "",
            status=Status.WARN)
    if "stalled_since" not in rep:
        return skipped(name, "this agent does not report whether its queue moves (an older "
                             "release)")
    return result(name, [], f"the {waiting} moves ({rep.get('remaining_bytes')} "
                            "bytes waiting)")


#: An hour the lead lacks that is still not repaired this long after it was
#: found is a warning (a repair takes minutes once the queue drains).
FLEET_HOLE_WARN = 24 * 3600


def check_fleet_probe_verified(docker: Docker | None = None, now=time.time) -> CheckResult:
    """The lead's copy of this probe is complete, or being made so.

    InfluxDB's replication can leave a hole in the lead's copy that only
    the probe still holds (a full queue, a batch the lead answered 400, a
    replication re-created). The agent counts each hour on both sides and
    sends the missing ones again (fleet/reconcile.py); this warns when an
    hour has stayed missing for a day, or could not be repaired at all.

    A probe with no store answers from its spool instead (fleet/shipper.py
    SpoolVerifier): no row leaves the spool before the lead acknowledges it,
    so nothing is merely missing there, and the hours the lead will not get
    are the dead letters.
    """
    name = "fleet-probe-verified"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container, report = _fleet_status(docker, "fleet-agent")
    if not container:
        return skipped(name, "no fleet agent runs here")
    if report is None:
        return result(name, [Finding("could not read the fleet agent's status; see "
                                     "smoking-pi logs fleet-agent")], "", status=Status.WARN)
    if report.get("state") != "enrolled":
        return skipped(name, f"this node is not sending to a fleet ({report.get('state')})")
    data = report.get("data") or {}
    if "reconcile" not in data:
        return skipped(name, "this agent does not verify the lead's copy (an older release)")
    rec = data.get("reconcile")
    if not isinstance(rec, dict):
        return skipped(name, "the lead has not asked to verify its copy (a lead of an older "
                             "release never does)")
    look = (" smoking-pi fleet status says where it stands; smoking-pi logs fleet-agent "
            "names each hour (docs/fleet.md, \"The doctor's Fleet warnings\")")
    # No repair retries a dead letter, so the replicating text below would
    # promise three repairs and a daily attempt that never happen.
    if rec.get("spool"):
        if rec.get("error"):
            return skipped(name, f"{rec['error']}, so how much of this probe's data the "
                                 "lead has cannot be said (fleet-probe-sending says so too)")
        if rec.get("unrepairable"):
            return result(name, [Finding(
                f"{rec['unrepairable']} hour(s) of this probe's data will not reach the lead: "
                f"the lead's InfluxDB refused those lines for good (the oldest from "
                f"{rec.get('oldest_hole')}), so they are the spool's dead letters. They are "
                "kept on this node and never deleted, and the agent does not send them "
                "again." + look)], "", status=Status.WARN)
        # What went to a lead that led before is not on this one, and this
        # probe cannot send it again: said here, never a warning (nothing on
        # this host ends it).
        earlier = ("; what this probe measured before that is on the lead of that time, not on "
                   "this one" if rec.get("starts_late") else "")
        if not rec.get("verified_through"):
            return result(name, [], f"the lead's copy counts from {rec.get('since')}, and its "
                                    f"first hour has not settled{earlier}")
        return result(name, [], f"the lead's copy is complete from {rec.get('since')} up to "
                                f"{rec.get('verified_through')}{earlier}")
    if rec.get("unrepairable"):
        return result(name, [Finding(
            f"{rec['unrepairable']} hour(s) of this probe's data are still missing on the lead "
            f"after three repairs (the oldest from {rec.get('oldest_hole')}): the lead's "
            "InfluxDB refuses those points, or the copy fails on the way. They stay complete "
            "here, and the agent tries again once a day." + look)], "", status=Status.WARN)
    found = _epoch(rec.get("hole_found_at") or "")
    if rec.get("missing") and found is not None and now() - found > FLEET_HOLE_WARN:
        return result(name, [Finding(
            f"{rec['missing']} hour(s) of this probe's data have been missing on the lead since "
            f"{rec.get('hole_found_at')} (the oldest from {rec.get('oldest_hole')}) and are "
            "not repaired yet: repairs wait for the replication queue to drain and for the "
            "lead to answer." + look)], "", status=Status.WARN)
    pending = (f"; {rec['missing']} hour(s) being repaired" if rec.get("missing") else "")
    return result(name, [], f"the lead's copy is verified complete up to "
                            f"{rec.get('verified_through')}{pending}")


#: A probe renews its certificate from two thirds of its 90-day life on
#: (``renew_after``, 30 days before it expires), retrying every 15 minutes:
#: still the same certificate this long after that, its renewal is overdue.
FLEET_RENEW_OVERDUE = 24 * 3600
#: Fewer days than this left on a probe's certificate fails on the probe:
#: an expired one stops it sending until it joins again.
FLEET_CERT_FAIL = 7 * 86400
#: Fewer days than this left on an active probe's certificate warns on the
#: lead (its registry knows every expiry: `fleet nodes`, CERTIFICATE UNTIL).
FLEET_CERT_WARN_LEAD = 14 * 86400


def _fleet_status(docker: Docker, service: str) -> tuple[str | None, dict | None]:
    """The container running ``service`` and its status.json, if readable."""
    container = docker.container_for_service(service)
    if not container:
        return None, None
    code, out = docker.run(["exec", container, "cat", FLEET_AGENT_STATUS])
    try:
        report = json.loads(out) if code == 0 else None
    except ValueError:
        report = None
    return container, report if isinstance(report, dict) else None


def check_fleet_probe_renewal(docker: Docker | None = None, now=time.time) -> CheckResult:
    """A fleet probe's certificate is renewed before it runs out.

    The agent renews by itself from ``renew_after`` (two thirds of the
    90-day life), retrying every 15 minutes. A probe whose renewal
    keeps failing still measures and sends, until its certificate expires
    and it stops sending; this says so a month before that.
    """
    name = "fleet-probe-renewal"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container, report = _fleet_status(docker, "fleet-agent")
    if not container:
        return skipped(name, "no fleet agent runs here")
    if report is None:
        return result(name, [Finding("could not read the fleet agent's status; see "
                                     "smoking-pi logs fleet-agent")], "", status=Status.WARN)
    if report.get("state") not in ("enrolled", "cert_expired"):
        return skipped(name, f"this node is not in a fleet ({report.get('state')})")
    until = _epoch(report.get("cert_not_after") or "")
    renew = _epoch(report.get("renew_after") or "")
    if until is None:
        return skipped(name, "the agent does not report its certificate's expiry")
    err = report.get("renew_error")
    last = (f" The last attempt failed at {err.get('at')} ({err.get('why')}; error id "
            f"{err.get('error_id')}: smoking-pi logs fleet-agent | grep "
            f"{err.get('error_id')} shows the line)." if isinstance(err, dict) else "")
    look = (" Look at: smoking-pi fleet status (whether a lead answers this node), the "
            "agent's log (smoking-pi logs fleet-agent, lines with 'renew'), and the lead's "
            "(smoking-pi logs fleet-lead there) (docs/fleet.md, \"The doctor's Fleet "
            "warnings\")")
    left = until - now()
    if left < FLEET_CERT_FAIL:
        gone = left <= 0
        return result(name, [Finding(
            f"this probe's certificate {'expired' if gone else 'expires'} at "
            f"{report.get('cert_not_after')}"
            + (": it sends nothing to the lead until it joins again (smoking-pi fleet leave "
               "--force, a new join string from the lead, smoking-pi fleet join)" if gone else
               f", in {left / 86400:.1f} days, and it has not been renewed: once it expires, "
               "this probe sends nothing until it joins again")
            + "." + last + look)], "", status=Status.FAIL)
    if renew is not None and now() - renew > FLEET_RENEW_OVERDUE:
        return result(name, [Finding(
            f"this probe's certificate should have been renewed from {report.get('renew_after')} "
            f"and is still the one that expires at {report.get('cert_not_after')} "
            f"({left / 86400:.0f} days left). The probe measures and sends as usual until "
            "then." + last + look)], "", status=Status.WARN)
    return result(name, [], f"certificate valid until {report.get('cert_not_after')}, renews "
                            f"by itself from {report.get('renew_after')}"
                  + (f" (an attempt failed at {err.get('at')}; it retries every 15 minutes)"
                     if isinstance(err, dict) else ""))


def check_fleet_node_certificates(docker: Docker | None = None,
                                  now=time.time) -> CheckResult:
    """On the lead: no active probe's certificate is about to run out.

    The lead's registry holds each probe's newest certificate (``smoking-pi
    fleet nodes``, CERTIFICATE UNTIL). A probe renews 30 days before its
    certificate expires; one left with fewer than 14 days has failed to for
    over two weeks, and the probe itself (``fleet-probe-renewal`` there)
    says why.
    """
    name = "fleet-node-certificates"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container, report = _fleet_status(docker, "fleet-lead")
    if not container:
        return skipped(name, "no fleet lead runs here")
    if report is None or report.get("state") != "serving":
        return skipped(name, "the fleet lead is not serving")
    if ((report.get("lead") or {}).get("role")) not in (None, "active"):
        return skipped(name, "this lead is not the fleet's active lead")
    code, out = docker.run(["exec", container, "python", "-m", "fleet.admin", "nodes",
                            "--json"])
    try:
        views = json.loads(out) if code == 0 else None
    except ValueError:
        views = None
    if not isinstance(views, list):
        return result(name, [Finding(
            "could not list the fleet's nodes (smoking-pi fleet nodes says why)")], "",
            status=Status.WARN)
    active = [v for v in views if isinstance(v, dict) and v.get("state") == "active"]
    soon = []
    for v in active:
        until = _epoch(v.get("cert_not_after") or "")
        if until is not None and until - now() < FLEET_CERT_WARN_LEAD:
            left = until - now()
            soon.append(f"{v.get('node_name') or v.get('node_id')} (until "
                        f"{v.get('cert_not_after')}, "
                        + ("expired)" if left <= 0 else f"{left / 86400:.1f} days left)"))
    if soon:
        return result(name, [Finding(
            f"{len(soon)} active probe(s) have fewer than "
            f"{FLEET_CERT_WARN_LEAD // 86400} days left on their certificate: "
            f"{', '.join(soon[:8])}. A probe renews from 30 days before, by itself; these "
            "have not. On each, smoking-pi doctor --live (fleet-probe-renewal) names the "
            "failed attempt and its error id; a probe whose certificate expired sends "
            "nothing until it joins again (docs/fleet.md, \"The doctor's Fleet "
            "warnings\")")], "", status=Status.WARN)
    return result(name, [], f"{len(active)} active node(s), every certificate valid for "
                            f"{FLEET_CERT_WARN_LEAD // 86400} days or more")


#: A lead that should step down to this one asks every minute: one that has
#: not after this long likely cannot reach this lead (the doctor fails).
FLEET_TWO_LEADS_KEEP = 10 * 60
#: Why two leads that each list the other retired do not resolve by
#: themselves (fleet/stepdown.py UNRESOLVED_TEXT).
FLEET_TWO_LEADS_WHY = {
    "no_term_here": "this lead's term began before this release, so it does not know when",
    "no_term_there": "the other lead does not say when its term began (an older release, or "
                     "a term begun before it)",
    "term_above_list": "the other lead claims a term above its own lead list",
    "list_far_above": "the other lead's list is more than 8 versions above this lead's",
    "awaited": "the other lead is the one this lead took the role from, and it has not said "
               "it stepped down",
    "refused": "its answer did not pass this lead's checks (smoking-pi logs fleet-lead says "
               "which)",
}


def check_fleet_lead_credential(docker: Docker | None = None) -> CheckResult:
    """The fleet lead runs on its own InfluxDB credential, not the operator
    token (docs/fleet-reference.md, "Who holds which credential").

    The lead is the one service the probes reach; on the operator token,
    whoever takes it over administers InfluxDB. ``smoking-pi`` gives it its
    own at ``enable fleet-lead``, ``role lead`` and every ``upgrade``, and
    falls back to the operator token, so that the store never stops, when
    that fails: this says so. A warning, on every role: a dedicated lead
    runs this service too.
    """
    name = "fleet-lead-credential"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("fleet-lead")
    if not container:
        return skipped(name, "no fleet lead runs here")
    code, out = docker.run(["exec", container, "cat", FLEET_LEAD_STATUS])
    try:
        report = json.loads(out) if code == 0 else None
    except ValueError:
        report = None
    if not isinstance(report, dict):
        return result(name, [Finding("could not read the fleet lead's status; see "
                                     "smoking-pi logs fleet-lead")], "", status=Status.WARN)
    store = (report.get("lead") or {}).get("store")
    if not isinstance(store, dict):
        return skipped(name, "the fleet lead does not report a store")
    if store.get("state") == "off":
        return skipped(name, "this lead has no InfluxDB store (ClickHouse)")
    credential = store.get("credential")
    if credential == "operator":
        return result(name, [Finding(
            "the fleet lead runs on InfluxDB's operator token, not a credential of its own: "
            "whoever takes that container over administers InfluxDB. sudo smoking-pi fleet "
            "lead credential gives it its own, and says why when it cannot "
            "(docs/fleet-reference.md, \"Who holds which credential\")")], "",
            status=Status.WARN)
    if credential != "own":
        return skipped(name, "the fleet lead has not said whose InfluxDB token it runs on "
                             "yet (its store is not ready, or an older release)")
    return result(name, [], "the fleet lead runs on its own InfluxDB credential")


def check_fleet_lead_role(docker: Docker | None = None, now=time.time) -> CheckResult:
    """A fleet lead that still runs is the fleet's current one.

    Since the lead roster (docs/fleet-reference.md, "The lead roster and the
    epoch"), a lead that a probe proves was replaced (another lead of its
    roster published a newer lead list) stops serving and says so in its
    status. It still runs, answering probes with where the lead is; left
    running unnoticed, it is a second lead nobody looks at. A lead whose
    probes hold a newer list than its own (from an agent that does not say
    whose) is warned about: it may have been restored from an older backup.
    """
    name = "fleet-lead-role"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("fleet-lead")
    if not container:
        return skipped(name, "no fleet lead runs here")
    code, out = docker.run(["exec", container, "cat", FLEET_LEAD_STATUS])
    try:
        report = json.loads(out) if code == 0 else None
    except ValueError:
        report = None
    if not isinstance(report, dict):
        return result(name, [Finding("could not read the fleet lead's status; see "
                                     "smoking-pi logs fleet-lead")], "", status=Status.WARN)
    if report.get("state") != "serving":
        return skipped(name, f"the fleet lead is not serving ({report.get('state')})")
    lead = report.get("lead") or {}
    role, epoch = lead.get("role"), lead.get("epoch")
    if role is None:
        return skipped(name, "the fleet lead has not reported its role yet")
    sup = lead.get("superseded")
    if isinstance(sup, dict):
        return result(name, [Finding(
            f"this lead was replaced: a probe reported lead list epoch {sup.get('epoch')} "
            f"from lead {sup.get('lead_id')}, above this lead's {epoch} (at {sup.get('at')}). "
            "It refuses every probe and serves no data; stop it: smoking-pi disable "
            "fleet-lead (docs/fleet.md, \"The doctor's Fleet warnings\")"
            + ("" if sup.get("saved", True) else
               ". It could not record this on its disk: a restart would serve again until "
               "a probe tells it again"))], "")
    if isinstance(lead.get("removed"), dict):
        return result(name, [Finding(
            f"the active lead said this lead was removed from the fleet (at "
            f"{lead['removed'].get('at')}): it takes no role and copies nothing. sudo "
            "smoking-pi fleet lead leave turns it off and deletes its lead state (docs/fleet.md, "
            "\"Security in plain words\")")], "", status=Status.WARN)
    if role == "unlisted":
        return result(name, [Finding(
            "this lead is missing from its own fleet's lead roster (fleet.json), so it "
            "serves no probe: its fleet.json was edited or comes from another lead. Nothing "
            "deletes such a lead's state by itself; restore this lead's own backup "
            "(docs/fleet.md, \"The doctor's Fleet warnings\")")], "")
    until = _epoch(lead.get("intermediate_not_after") or "")
    if until is not None and until - now() < FLEET_INTERMEDIATE_WARN:
        return result(name, [Finding(
            f"this lead's signing certificate expires at {lead.get('intermediate_not_after')}: "
            "after that it cannot sign probes' certificates, and pinning probes refuse it. "
            "There is no command to renew it yet (docs/fleet.md, \"Planned, not built\")")],
            "", status=Status.WARN)
    if role == "standby":
        copy = lead.get("copy") or {}
        taken = _epoch(copy.get("taken_at") or "")
        if copy.get("state") == "refused":
            return result(name, [Finding(
                f"this standby's copy of the registry is refused by the active lead "
                f"({copy.get('last_error')}): it was removed from the fleet's leads. "
                "sudo smoking-pi fleet lead leave turns it off (docs/fleet.md, \"A second "
                "lead\")")], "", status=Status.WARN)
        gone = (copy.get("state") == "failing"
                and (copy.get("failures") or 0) >= FLEET_LEAD_GONE_FAILURES
                and taken is not None and now() - taken > FLEET_LEAD_GONE_AFTER)
        if gone:
            return result(name, [Finding(
                f"the active lead has not answered this standby for over "
                f"{FLEET_LEAD_GONE_AFTER // 60} minutes ({copy.get('failures')} copies in a "
                f"row failed: {copy.get('last_error')}); its last copy was taken at "
                f"{copy.get('taken_at')}. If the active lead is gone for good (not restarting, "
                "not cut off for a while), this standby can take the role from that copy: "
                "sudo smoking-pi fleet lead promote --old-lead-gone. It is refused while the "
                "old lead answers (docs/fleet.md, \"When the lead is lost\")")], "",
                status=Status.WARN)
        if taken is None or now() - taken > FLEET_COPY_STALE:
            age = "never taken" if taken is None else f"last taken at {copy.get('taken_at')}"
            return result(name, [Finding(
                f"this standby's copy of the active lead's registry is {age} "
                f"({copy.get('last_error') or 'no error reported'}): if the active lead were "
                "lost now, its copy would be that old (docs/fleet.md, \"A second lead\")")],
                "", status=Status.WARN)
        return result(name, [], f"standby lead, lead list epoch {epoch}, registry copied "
                                f"{copy.get('taken_at')}")
    # Only a lead that does not lead: one that stepped down and took the role
    # back with v2.64.0 or older still carries the record (fleet/promote.py
    # drops it since), and it serves every probe.
    stepped = lead.get("stepped_down") if role != "active" else None
    if isinstance(stepped, dict) and isinstance(stepped.get("rule"), dict):
        rule, term = stepped["rule"], stepped.get("term") or {}
        did = []
        if isinstance(term, dict):
            enrolled = len(term.get("enrolled") or []) + int(term.get("enrolled_not_listed") or 0)
            revoked = len(term.get("revoked") or []) + int(term.get("revoked_not_listed") or 0)
            did = [f"{enrolled} probe(s) enrolled", f"{revoked} revoked"]
        return result(name, [Finding(
            f"this lead stepped down by itself at {stepped.get('at')}: it and lead "
            f"{stepped.get('lead_id')} both served as the fleet's lead, each listing the other "
            f"retired, and that lead's term began later (lead list epoch {rule.get('theirs')}, "
            f"this lead's {rule.get('own')}). It serves no probe and keeps its registry and "
            "stores"
            + (f"; during its term here: {', '.join(did)} (smoking-pi fleet status lists them)"
               if did else "")
            + (". It has not yet been able to tell that lead (it keeps trying, at most an "
               "hour apart); until then that lead keeps warning" if stepped.get("notice")
               == "pending" else
               ". smoking-pi fleet status on the other lead says what it lacks of them"
               if stepped.get("digest") == "kept" else
               ". That lead did not compare this lead's records: compare smoking-pi fleet "
               "nodes on both")
            + ". On the active lead: sudo smoking-pi fleet lead standby NAME makes this one a "
            "standby "
            "again, or sudo smoking-pi fleet lead remove NAME takes it out (docs/fleet.md, "
            "\"Two leads serve\")")], "", status=Status.WARN)
    if isinstance(stepped, dict):
        return result(name, [Finding(
            f"this lead stepped down at {stepped.get('at')}: lead {stepped.get('lead_id')} "
            "took the role while it was away (fleet lead promote --old-lead-gone). It serves "
            "no probe and keeps what it received meanwhile. On the active lead: sudo "
            "smoking-pi fleet lead standby NAME makes it a standby again, or sudo smoking-pi "
            "fleet lead remove NAME takes it out (docs/fleet.md, \"When the lead is lost\")")],
            "", status=Status.WARN)
    two = [t for t in lead.get("two_leads") or [] if isinstance(t, dict)]
    stuck = [t for t in two if t.get("why") != "keep"
             or (_epoch(t.get("since") or "") is not None
                 and now() - _epoch(t.get("since")) > FLEET_TWO_LEADS_KEEP)]
    if role == "active" and stuck:
        t = stuck[0]
        why = FLEET_TWO_LEADS_WHY.get(t.get("why"), str(t.get("why")))
        return result(name, [Finding(
            f"lead {t.get('lead_id')} also serves as this fleet's lead (seen since "
            f"{t.get('since')}), and each lead lists the other retired: two leads serve this "
            "fleet"
            + (f", and it does not resolve by itself: {why}" if t.get("why") != "keep" else
               f"; its term began earlier, but it has not stepped down in "
               f"{FLEET_TWO_LEADS_KEEP // 60} minutes (it may not reach this lead)")
            + ". Keep one lead: on the other, sudo smoking-pi disable fleet-lead; then on the "
            "one you keep, sudo smoking-pi fleet lead remove OTHER (docs/fleet.md, \"Two "
            "leads serve\")")], "", status=Status.FAIL)
    both = lead.get("replaced_publishing")
    both_at = _epoch(both.get("at")) if isinstance(both, dict) and both.get("at") else None
    if (role == "active" and both_at is not None
            and now() - both_at < FLEET_REFUSAL_RECENT):
        # Before the unplanned warning: in that state the old lead has not
        # stepped down either, and the warning would hide this.
        nodes = [str(n) for n in both.get("nodes") or [both.get("node_id")] if n]
        return result(name, [Finding(
            f"the lead this one replaced ({both.get('lead_id')}) is still publishing lead "
            f"lists, by the report of {len(nodes)} probe(s) ({', '.join(nodes[:8])}; the last "
            f"at {both.get('at')}, its list at epoch {both.get('epoch')}), after this lead had "
            f"already published above that lead's lists {both.get('moves')} time(s). Two leads "
            "serve this fleet. If that lead's Pi is verifiably off and one probe alone reports "
            "it, that probe is the problem: sudo smoking-pi fleet revoke PROBE. Otherwise keep "
            "one lead: on the other, sudo smoking-pi disable fleet-lead; then on the one you "
            "keep, sudo smoking-pi fleet lead remove OTHER (docs/fleet.md, \"Two leads "
            "serve\")")], "", status=Status.FAIL)
    unplanned = lead.get("unplanned")
    adopted = [a.get("node_name") or a.get("node_id")
               for a in lead.get("adopted") or [] if isinstance(a, dict)]
    if role == "active" and isinstance(unplanned, dict) and unplanned.get("unconfirmed"):
        return result(name, [Finding(
            f"this lead took the role without the old lead at {unplanned.get('at')} (from "
            f"records as of {unplanned.get('as_of')}); lead(s) "
            f"{', '.join(unplanned['unconfirmed'])} have not said they stepped down. A probe "
            f"revoked on the old lead after {unplanned.get('as_of')} is active here: revoke "
            "it again. Started again, such a lead normally steps down by itself (and its "
            "later revocations are applied here); if it is running and still serves, see "
            "docs/fleet.md, \"Two leads serve\"; one gone for good: sudo smoking-pi fleet "
            "lead remove NAME"
            + (f". Probes adopted (renewed by the old lead after the copy): "
               f"{', '.join(adopted[:8])}" if adopted else "")
            + " (docs/fleet.md, \"When the lead is lost\")")], "", status=Status.WARN)
    pending = [a for a in lead.get("revocations_pending") or [] if isinstance(a, dict)]
    if role == "active" and pending:
        lines = "; ".join(f"sudo smoking-pi fleet revoke {a.get('node_id')} "
                          f"({a.get('node_name')}, revoked there at {a.get('revoked_at')})"
                          for a in pending[:8])
        return result(name, [Finding(
            f"the old lead reports {len(pending)} probe(s) revoked on it after the records "
            "this lead took the role from, still active here. They are not applied by "
            "themselves (only you can tell whether the old lead's word is good). To apply "
            f"them: {lines} (docs/fleet.md, \"When the lead is lost\")")], "",
            status=Status.WARN)
    differs = [d for d in lead.get("differences") or [] if isinstance(d, dict)]
    if role == "active" and differs:
        parts = []
        for d in differs[:4]:
            n = {k: len(d.get(k) or []) + int(d.get(k + "_not_listed") or 0)
                 for k in ("unknown_here", "state_there", "named_there")}
            lines = [f"sudo smoking-pi fleet revoke {e.get('node_id')}"
                     for e in (d.get("state_there") or [])[:4] if isinstance(e, dict)]
            parts.append(
                f"lead {d.get('lead_id')} (stepped down at {d.get('at')}): "
                f"{n['unknown_here']} probe(s) enrolled there and unknown here (each must join "
                f"again: smoking-pi fleet token, then fleet join on it), {n['state_there']} "
                f"revoked or left there but active here"
                + (f" ({'; '.join(lines)})" if lines else "")
                + f", {n['named_there']} named differently there (smoking-pi fleet label)"
                + (f", {d['malformed']} entr{'y' if d['malformed'] == 1 else 'ies'} not "
                   "shown: malformed" if d.get("malformed") else "")
                + ("; its registry was not looked at (too many entries): compare smoking-pi "
                   "fleet nodes on both" if d.get("refused") else ""))
        return result(name, [Finding(
            "a lead that stepped down to this one had, by its own report (not verified here), "
            "what this lead does not; nothing of it was applied (only you can tell whether "
            "that lead's word is good; check each before running its command): "
            + "; ".join(parts) + ". smoking-pi fleet status lists each with its command; each "
            "goes by itself once this lead agrees, the rest with sudo smoking-pi fleet lead "
            "dismiss-differences (docs/fleet.md, \"Two leads serve\")")], "",
            status=Status.WARN)
    ahead = lead.get("nodes_ahead") or 0
    last = lead.get("catch_up_refused_last")
    at = _epoch(last.get("at")) if isinstance(last, dict) and last.get("at") else None
    if (role == "active" and at is not None and now() - at < FLEET_REFUSAL_RECENT
            and last.get("lead_id")):
        # The list of the lead this one took the role from (no backup involved).
        return result(name, [Finding(
            f"at {last.get('at')}, probe {last.get('node_id')} reported the list of lead "
            f"{last.get('lead_id')}, which this lead took the role from, at epoch "
            f"{last.get('epoch')}, too far above this lead's ({last.get('own')}) for a lead "
            "that is gone, or too near the end of the range; this lead did not move "
            f"({lead.get('catch_up_refused') or 0} refusal(s) since it started). Look at that "
            "probe (smoking-pi fleet status there); if you trust it and that lead is gone, "
            "sudo smoking-pi fleet lead catch-up publishes above it (docs/fleet.md, \"The "
            "doctor's Fleet warnings\")")], "",
            status=Status.WARN)
    if role == "active" and at is not None and now() - at < FLEET_REFUSAL_RECENT:
        return result(name, [Finding(
            f"at {last.get('at')}, probe {last.get('node_id')} claimed this lead's own lead "
            f"list at epoch {last.get('epoch')}, far above this lead's {epoch}: more than a "
            "restored backup explains, so the lead did not act on it "
            f"({lead.get('catch_up_refused') or 0} such report(s) since it started). Look at "
            "that probe; if this lead was restored from an old backup: sudo smoking-pi fleet "
            "lead catch-up (docs/fleet.md, \"The doctor's Fleet warnings\")")], "",
            status=Status.WARN)
    silent = ((lead.get("store") or {}).get("directory") or {}).get("no_new_data") or []
    if role == "active" and silent:
        names = []
        for gone in silent[:8]:
            newest = gone.get("newest_point")
            age = (f"newest point {int((now() - newest) // 60)} min old"
                   if isinstance(newest, (int, float)) else "no point at all")
            names.append(f"{gone.get('node_name') or gone.get('node_id')} ({age})")
        return result(name, [Finding(
            f"{len(silent)} probe(s) report in, but no new data arrives from them: "
            f"{', '.join(names)}. This lead cannot tell why (their data does not move, or "
            "they measure nothing); on each, smoking-pi fleet status says which "
            "(docs/fleet.md, \"A probe sends nothing\")")], "", status=Status.WARN)
    holes = ((lead.get("store") or {}).get("directory") or {}).get("holes") or []
    late = [h for h in holes if h.get("unrepairable") or (
        _epoch(h.get("hole_found_at") or "") is not None
        and now() - _epoch(h.get("hole_found_at") or "") > FLEET_HOLE_WARN)]
    if role == "active" and late:
        names = [f"{h.get('node_name') or h.get('node_id')} ({h.get('holes')} h, the oldest "
                 f"from {h.get('oldest_hole')})" for h in late[:8]]
        return result(name, [Finding(
            f"{len(late)} probe(s) report hours of their data missing on this lead for over a "
            f"day, or that could not be repaired: {', '.join(names)}. Each probe still holds "
            "them; on each, smoking-pi fleet status says where the repair stands "
            "(docs/fleet.md, \"The doctor's Fleet warnings\")")], "", status=Status.WARN)
    if role == "active" and ahead:
        return result(name, [Finding(
            f"{ahead} probe(s) hold a lead list newer than this lead's (epoch {epoch}): this "
            "lead may have been restored from an older backup, or replaced; smoking-pi fleet "
            "nodes --json shows each probe's lead_epoch, and sudo smoking-pi fleet lead "
            "catch-up brings a restored lead above them (docs/fleet.md, \"The doctor's Fleet "
            "warnings\")")], "", status=Status.WARN)
    other = lead.get("nodes_other_list") or 0
    if role == "active" and other:
        return result(name, [Finding(
            f"{other} probe(s) hold another lead's lead list at this lead's own epoch "
            f"({epoch}). One from the lead this one took the role from without it is "
            "replaced at the probe's next heartbeat (this lead moves to the next epoch, at "
            "most once every 10 minutes). One that stays is from another lead: two leads may "
            "each believe they lead; smoking-pi fleet lead list on each says which "
            "(docs/fleet.md, \"The doctor's Fleet warnings\")")], "",
            status=Status.WARN)
    adoption = lead.get("adoption")
    return result(name, [], f"{role} lead, lead list epoch {epoch}"
                  + (f"; probes adopted after the unplanned promotion: {', '.join(adopted[:8])}"
                     if adopted else "")
                  + (f"; adoption of the old lead's certificates {adoption.get('state')} "
                     f"({adoption.get('why')}; until {adoption.get('until')} at the latest)"
                     if isinstance(adoption, dict) and lead.get("unplanned") else ""))


#: The lead does not judge a node whose newest point is older than this
#: (alerter/fleet_nodes.py BEHIND_S, three 300 s steps). Rows leave the
#: spool in order, so with the oldest unsent point older than this nothing
#: newer has reached the lead either: the lead alerts for nothing on this
#: node while that lasts.
SPOOL_BEHIND_S = 900
#: The doctor waits a quarter-hour longer than the lead's rule before it
#: warns: an exporter writes a cycle's points up to that late
#: (fleet/reconcile.py SETTLE_SECONDS), so a point can already be that old
#: the moment it is appended, with everything working.
SPOOL_BEHIND_WARN = SPOOL_BEHIND_S + 900
#: A spool left over from an earlier no-store period is given a day: it is
#: not in the measurement path any more (this host stores its own points
#: again), but nothing except that file holds what it still carries.
SPOOL_LEFTOVER_WARN = 24 * 3600
#: Writes the spool refused this recently fail the check: it is at its size
#: limit or its disk is short, and measurements are not being stored.
#: Older refusals are named in the summary instead -- the count is never
#: reset, so a spool that filled up once must not warn for ever.
SPOOL_REFUSED_RECENT = 24 * 3600


def _spool_number(spool: dict, *names) -> int:
    """A count in the agent's spool report, under any of the names it has
    carried. The shipper's report (fleet/shipper.py ``facts()``) and the
    spool's own figures (common/spool.py ``Stats``) name the counters
    differently (``pending_rows`` / ``batches``), and reading the one that
    is not there would report a depth of nothing for ever."""
    for key in names:
        value = spool.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
    return 0


def _spool_time(value) -> tuple[float | None, str]:
    """A time in that report, as epoch seconds and as the text to print:
    the shipper prints RFC 3339, the spool's own figures keep Unix
    seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value), _utc(float(value))
    return _epoch(value or ""), str(value or "an unknown time")


def check_spool_health(repo, docker: Docker | None = None, environ=os.environ,
                       now=time.time) -> CheckResult:
    """The spool holds what the lead has not taken yet, and no more.

    On a probe with no store the spool *is* the measurement: a point exists
    in that one file and nowhere else until the lead answers 204. So its
    depth and the age of its oldest unsent point are how far behind the
    lead's copy is, and three things no other check can see say that
    measurements are being lost: writes the spool refused for want of room,
    rows the lead refused as content (the dead letters), and a spool that
    cannot be read at all.

    It reads the fleet agent's status (``data.spool``, fleet/shipper.py
    ``facts()``), so it answers wherever that is reported: on a probe with
    no store, and on a host whose own database is back while rows from an
    earlier no-store period are still being sent (``leftover``).
    """
    name = "spool-health"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container, report = _fleet_status(docker, "fleet-agent")
    if not container:
        return skipped(name, "no fleet agent runs here")
    if report is None:
        return result(name, [Finding("could not read the fleet agent's status; see "
                                     "smoking-pi logs fleet-agent")], "", status=Status.WARN)
    spool = (report.get("data") or {}).get("spool")
    if not isinstance(spool, dict):
        return skipped(name, "no measurement spool here: this host stores its own "
                             "measurements, and the fleet agent reports no spool")
    # ``leftover`` says the spool is no longer in the measurement path; the
    # sink answers for a probe that has nothing else.
    leftover = bool(spool.get("leftover")) or measurement_sink(repo, environ) != "spool"
    if spool.get("error"):
        if leftover:
            return result(name, [Finding(
                f"the spool left over from an earlier no-store period: {spool['error']}. "
                "Nothing but that file holds the points it still carries, so what is left "
                "to send cannot be said (smoking-pi logs fleet-agent; the file is on the "
                "`spool` volume)")], "", status=Status.WARN)
        return result(name, [Finding(
            f"this host keeps no database and {spool['error']}: every measurement taken "
            "here is written to that one file and nowhere else, so whether anything at all "
            "is being stored cannot be said, and the writers go on writing to it "
            "(smoking-pi logs fleet-agent; smoking-pi fleet status)")], "")
    pending = _spool_number(spool, "pending_bytes")
    size = (f"{pending} bytes ({_spool_number(spool, 'pending_lines', 'lines')} line(s) in "
            f"{_spool_number(spool, 'pending_rows', 'batches')} row(s))")
    oldest, oldest_at = _spool_time(spool.get("oldest_point"))
    findings: list[Finding] = []
    failed = False
    age = None if oldest is None else now() - oldest
    if age is not None and age > (SPOOL_LEFTOVER_WARN if leftover else SPOOL_BEHIND_WARN):
        if leftover:
            findings.append(Finding(
                f"{size} measured while this host kept no database have not reached the lead "
                f"since {oldest_at} ({age / 3600:.0f} h): they were never in this host's own "
                "database either, so that file is the only copy. The fleet agent is still "
                "sending it (smoking-pi fleet status; fleet-probe-sending says whether it "
                "moves)"))
        else:
            findings.append(Finding(
                f"the oldest measurement waiting for the lead is from {oldest_at} "
                f"({age / 60:.0f} min), with {size} waiting: this host keeps no database, so "
                "the lead's copy of it is that far behind too. A node whose newest point is "
                f"older than {SPOOL_BEHIND_S // 60} minutes is not judged by the lead at "
                "all, so nothing alerts for this host while that lasts (fleet-probe-sending "
                "says whether the spool moves)"))
    refused = _spool_number(spool, "refused_writes")
    refused_last, refused_at = _spool_time(spool.get("last_refused"))
    recent = bool(refused and refused_last is not None
                  and now() - refused_last <= SPOOL_REFUSED_RECENT)
    if recent:
        failed = True
        findings.append(Finding(
            f"the spool refused {refused} write(s), the last at {refused_at}: it is at its "
            f"size limit or its disk is short ({_spool_number(spool, 'held_bytes', 'bytes')} "
            f"of {_spool_number(spool, 'max_bytes')} bytes held), so a writer could not "
            "store its points. rrd2influx exports its window again once there is room; "
            "every other writer's cycle is gone. Make room: the disk-free check above, and "
            "smoking-pi fleet status (whether the lead is taking the spool)"))
    dead_rows = _spool_number(spool, "dead_rows", "dead_batches")
    if dead_rows:
        _, dead_at = _spool_time(spool.get("oldest_dead_point"))
        findings.append(Finding(
            f"{_spool_number(spool, 'dead_lines')} line(s) in {dead_rows} row(s) are dead "
            "letters: the lead's InfluxDB refused those measurements as invalid, so they are "
            "kept here, out of the sending order, and never sent again (the oldest point "
            f"from {dead_at}, {_spool_number(spool, 'dead_hours')} hour(s) of the lead's "
            "copy). smoking-pi fleet dead-letters shows them, and --requeue sends them again "
            "once what made the lead refuse them is fixed (fleet-probe-verified counts the "
            "hours they leave missing)"))
    waiting = (f"{size} waiting for the lead, the oldest point from {oldest_at}" if pending
               else "nothing waiting: the lead has every point in the spool")
    return result(name, findings, waiting
                  + ("; left over from an earlier no-store period, still being sent"
                     if leftover and pending else
                     "; left over from an earlier no-store period" if leftover else "")
                  + (f"; {refused} write(s) refused, the last at {refused_at}"
                     if refused and not recent else ""),
                  status=Status.FAIL if failed else Status.WARN)


#: Every service that opens the spool on a probe with no store: the three
#: writers and the agent that ships it
#: (editions/pro/docker-compose.role-probe-no-store.yml).
SPOOL_SERVICES = ("smokeping", "netmeter", "pathmeter", "fleet-agent")

#: What each container answers with: the spool path it would use (every
#: writer and the agent read ``SPOOL_PATH``, common/spool.py), then the
#: device and inode of that file's directory and of the file itself.
#: ``stat -c`` is in all four images and prints the same numbers in each --
#: GNU coreutils in the python:slim ones, busybox in smokeping's Alpine
#: (measured). A file that does not exist yet is not a difference: the
#: directory is the volume, and whichever writer comes first creates the
#: file in it.
SPOOL_IDENTITY = (
    'p="${SPOOL_PATH:-/spool/measurements.db}"; echo "$p"; '
    'stat -c "dir %d:%i" "${p%/*}" 2>/dev/null || echo "dir none"; '
    'stat -c "file %d:%i" "$p" 2>/dev/null || echo "file none"'
)
NO_DIR = "dir none"
NO_FILE = "file none"


def _spool_identity(docker: Docker, container: str) -> tuple[str, str, str] | None:
    """(the spool path, its directory, the file) as one container sees them,
    or None when the answer could not be read."""
    code, out = docker.run(["exec", container, "sh", "-c", SPOOL_IDENTITY])
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if code != 0 or len(lines) != 3:
        return None
    path, folder, file = lines
    return path, folder, file


def _spool_where(key: tuple[str, ...]) -> str:
    return f"{key[0]} ({', '.join(key[1:])})"


def check_spool_shared(repo, docker: Docker | None = None,
                       environ=os.environ) -> CheckResult:
    """Every writer and the fleet agent open the same spool.

    A writer whose ``/spool`` is not the shared volume keeps writing: the
    directory is created inside its own container, SQLite takes every point,
    and nothing fails. The agent ships a spool those points are not in, the
    lead never sees them, and no acknowledgment is ever missing, because
    nothing asked for one. Comparing the file's device and inode across the
    four services is the only thing that notices.
    """
    name = "spool-shared"
    if measurement_sink(repo, environ) != "spool":
        return skipped(name, "no spool here: the writers on this host write its own database")
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    answers = {}
    for service in SPOOL_SERVICES:
        container = docker.container_for_service(service)
        if container:
            answers[service] = _spool_identity(docker, container)
    seen = {s: a for s, a in answers.items() if a is not None}
    if len(answers) < 2:
        return skipped(name, f"only {', '.join(answers) or 'none'} of the spool's services "
                             "runs here: nothing to compare")
    findings: list[Finding] = []
    status = Status.WARN
    blind = [s for s, a in seen.items() if a[1] == NO_DIR]
    if blind:
        status = Status.FAIL
        findings.append(Finding(
            f"{', '.join(blind)} cannot see the spool at all: {seen[blind[0]][0]}'s "
            "directory does not exist there, so the `spool` volume is not mounted in it. A "
            "writer makes that directory inside its own container and spools every point "
            "into it, where the fleet agent never looks and the lead never gets them (the "
            "volume belongs at /spool in all of "
            "editions/pro/docker-compose.role-probe-no-store.yml's services)"))
    rest = {s: a for s, a in seen.items() if s not in blind}
    # The file joins the comparison only when every one of them reports it:
    # the first writer creates it, and a service asked a second earlier must
    # not read as a spool of its own.
    whole = bool(rest) and all(a[2] != NO_FILE for a in rest.values())
    keys = {s: (a[0], a[1]) + ((a[2],) if whole else ()) for s, a in rest.items()}
    groups: dict[tuple[str, ...], list[str]] = {}
    for service, key in keys.items():
        groups.setdefault(key, []).append(service)
    if len(groups) > 1:
        status = Status.FAIL
        main = max(groups.items(), key=lambda kv: len(kv[1]))
        for key, services in groups.items():
            if key == main[0]:
                continue
            findings.append(Finding(
                f"{', '.join(services)} open{'s' if len(services) == 1 else ''} a different "
                f"spool from {', '.join(main[1])}: {_spool_where(key)} against "
                f"{_spool_where(main[0])}. Whatever the odd one measures is written where "
                "nothing ships it, and nothing else says so: its writes succeed and the "
                "lead is simply never offered those points"))
    unreadable = [s for s, a in answers.items() if a is None]
    if unreadable:
        findings.append(Finding(
            f"could not read the spool's identity in {', '.join(unreadable)} (the service is "
            "restarting, or that image has no stat): whether it opens the same spool as the "
            "others cannot be said"))
    shared = _spool_where(next(iter(groups))) if len(groups) == 1 else "no shared spool"
    return result(name, findings, f"{', '.join(rest)} all open {shared}", status=status)


#: The path meter's last cycle, in its own volume (pathmeter/status.py).
PATHMETER_STATUS = "/var/lib/pathmeter/status.json"


def check_pathmeter_targets(repo, docker: Docker | None = None,
                            environ=os.environ) -> CheckResult:
    """The path meter has destinations to trace.

    With no database here it cannot ask which targets are measured, so it
    reads SmokePing's own ``Targets`` instead (pathmeter/targets.py, the
    smokeping-config volume at ``/config``). A file that is not mounted, or
    mounted without the generated target list it points at, reads as no
    targets at all: the meter starts, logs, writes its status every hour and
    traces nothing, which looks exactly like a host with no paths to show.
    """
    name = "pathmeter-targets"
    if measurement_sink(repo, environ) != "spool":
        return skipped(name, "this host has its own database: the path meter takes its "
                             "destinations from there, and says nothing about Targets")
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("pathmeter")
    if not container:
        return skipped(name, "no path meter runs here (its profile is off by default)")
    code, out = docker.run(["exec", container, "cat", PATHMETER_STATUS])
    try:
        cycle = json.loads(out) if code == 0 else None
    except ValueError:
        cycle = None
    if not isinstance(cycle, dict):
        return skipped(name, "no path meter status yet (it writes one every hour)")
    if cycle.get("idle"):
        return skipped(name, f"the path meter is idle: {cycle['idle']}")
    if cycle.get("no_targets"):
        return result(name, [Finding(
            "the path meter has no destination to trace: with no database here it reads "
            f"SmokePing's Targets ({cycle['no_targets']}) and found no target in it. The "
            "file is not mounted, or does not carry the generated target list it includes, "
            "so no path is traced and this node's Path row on the lead stays empty "
            "(smoking-pi logs pathmeter; the smokeping-config volume and the output "
            "directory belong at /config in "
            "editions/pro/docker-compose.role-probe-no-store.yml)")], "", status=Status.WARN)
    if "destinations" not in cycle:
        return skipped(name, "the path meter has not finished its first cycle")
    return result(name, [], f"{cycle.get('destinations')} destination(s) for "
                            f"{cycle.get('targets')} target(s), from SmokePing's Targets")


PROC_ROUTE = pathlib.Path("/proc/net/route")
PROC_IPV6_ROUTE = pathlib.Path("/proc/net/ipv6_route")
SYS_NET = pathlib.Path("/sys/class/net")


def check_uplink_interface(
    proc_route: pathlib.Path = PROC_ROUTE,
    proc_route6: pathlib.Path = PROC_IPV6_ROUTE,
    sys_net: pathlib.Path = SYS_NET,
) -> CheckResult:
    """Name the interface every measurement crosses, and say what kind it is.

    Three states are worth a word rather than silence:

    * **wireless** — the Wi-Fi collector applies, its dashboards have data,
      and the verdict can say "it's your Wi-Fi, not the ISP".
    * **wired** — no Wi-Fi statistics, on purpose. Without this line an empty
      Wi-Fi dashboard is indistinguishable from a broken collector.
    * **virtual** — the default route is on a Docker bridge, a VPN tunnel or
      Tailscale. The latency figures then describe that path, and the Wi-Fi
      verdict is off (it requires the wireless interface to carry the default
      route) with nothing anywhere saying why. That is the failure this check
      exists for; the others are context.
    """
    if not proc_route.is_file() and not proc_route6.is_file():
        return skipped("uplink-interface", "no /proc/net routing table (not Linux?)")

    iface = sources.default_route_iface(proc_route)
    family = "IPv4"
    if iface is None:
        iface, family = sources.default_route_iface6(proc_route6), "IPv6"
    if iface is None:
        return result(
            "uplink-interface",
            [Finding("no default route on this host — nothing can be measured")],
            "",
            status=Status.WARN,
        )

    if sources.is_virtual(iface):
        return result(
            "uplink-interface",
            [
                Finding(
                    f"the {family} default route is on {iface}, a tunnel or "
                    f"virtual bridge — every latency figure describes that "
                    f"path, and the Wi-Fi verdict is disabled because no "
                    f"wireless interface carries the default route"
                )
            ],
            "",
            status=Status.WARN,
        )

    kind = "wireless" if sources.is_wireless(iface, sys_net) else "wired"
    detail = f"measuring over {iface} ({kind}, {family})"
    if family == "IPv4":
        standby = [
            other
            for other in sources.default_route_ifaces(proc_route)[1:]
            if not sources.is_virtual(other)
        ]
        if standby:
            # Both links up is normal, not a warning. It is worth a word
            # because the day the first one drops, every series moves to
            # the standby, and the dashboards mark it ("Uplink changed").
            detail += (
                f"; {', '.join(standby)} also has a default route, at a higher "
                f"metric, and takes over if {iface} goes down"
            )
    return result("uplink-interface", [], detail)


#: Addresses that are not reachable from the Internet as such: private
#: (RFC 1918), shared address space behind carrier-grade NAT (RFC 6598),
#: link-local, loopback, "this network", IETF protocol assignments,
#: benchmarking, and multicast with the reserved block above it. Listed, not
#: ``ipaddress.is_private``: that one also calls the documentation ranges
#: private, which a test uses as public. cli/lib/install.sh has the same
#: list for its warning.
NOT_PUBLIC_V4 = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
    "169.254.0.0/16", "127.0.0.0/8", "0.0.0.0/8", "192.0.0.0/24",
    "198.18.0.0/15", "224.0.0.0/3"))
#: What each edition publishes on every address of the host
#: (editions/*/docker-compose.yml), each behind its own login at most.
PUBLISHED_PORTS = ("3000 (Grafana), 8080 (the web admin), 8086 (InfluxDB) and, on a "
                   "fleet lead, 8443 on Pro, the web pages on Basic and Standard (8080, 8081)")
PUBLIC_ADDRESS_REMEDY = (
    "Docker publishes them past ufw and firewalld, so restrict them in the "
    "host's DOCKER-USER chain or in the provider's firewall or security group, "
    "allowing only your own addresses (docs/doctor.md, \"public-address\")")
#: The one address every port Pro publishes listens on (editions/pro/
#: .env.template); empty: every address.
LISTEN_ENV = "SMOKING_PI_LISTEN_ADDRESS"
#: The fleet lead's port on an address of its own (``fleet lead listen
#: public``); empty: LISTEN_ENV's, like every other port.
LEAD_LISTEN_ENV = "FLEET_LEAD_LISTEN_ADDRESS"
LISTEN_COMMAND = "sudo smoking-pi fleet lead listen tailscale"


def _ipv4_addresses(iface: str, run=subprocess.run) -> list[str] | str:
    """The interface's IPv4 addresses (``ip -j -4 addr``), or why not.

    The doctor runs on the host (``smoking-pi doctor``), so this is the
    host's ``ip`` (iproute2, in every supported distribution's base
    install) and the host's interfaces."""
    try:
        done = run(["ip", "-j", "-4", "addr", "show", "dev", iface],
                   capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return "no ip command on this host (apt install iproute2)"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"ip did not answer ({type(exc).__name__})"
    if done.returncode != 0:
        return f"ip could not list {iface}'s addresses (exit {done.returncode})"
    try:
        links = json.loads(done.stdout or "[]")
    except ValueError:
        return "ip printed no JSON (an iproute2 older than 4.13?)"
    return [a["local"] for link in links if isinstance(link, dict)
            for a in link.get("addr_info") or []
            if isinstance(a, dict) and a.get("local")]


def is_public_v4(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.version == 4 and not any(ip in net for net in NOT_PUBLIC_V4)


def _env_setting(repo, environ, key: str) -> str:
    try:
        env = dashboard_queries.read_env_file(dashboard_queries._env_path(repo, environ))
    except (OSError, ValueError):
        return ""
    return env.get(key, "").strip()


def listen_address(repo=None, environ=os.environ, key: str = LISTEN_ENV) -> str:
    """A listen setting from the env file; empty: every address."""
    return _env_setting(repo, environ, key)


def lead_enabled(repo=None, environ=os.environ) -> bool:
    """Whether this host runs the fleet lead (its Compose profile is on)."""
    return "fleet-lead" in _env_setting(repo, environ, "COMPOSE_PROFILES").split(",")


def check_public_address(proc_route: pathlib.Path = PROC_ROUTE,
                         run=subprocess.run, listen: str = "",
                         lead_listen: str = "", role: str = "all",
                         lead_on: bool = True) -> CheckResult:
    """Warn when the published ports listen on a public IPv4 address.

    At home the Pi sits behind the router's NAT and the published ports are
    reachable from the house only. A host whose default-route interface has
    a public address (a server at a hosting provider, a network without
    NAT) publishes them to the Internet -- unless they listen on one other
    address only (``listen``, SMOKING_PI_LISTEN_ADDRESS: the tailnet's, set
    by ``smoking-pi fleet lead listen``), which is fine. Bound to a public
    address on purpose, they are still open, and said so. The fleet lead's
    port alone on one (``lead_listen``, FLEET_LEAD_LISTEN_ADDRESS) is what
    that port is for: it takes nothing without a join string or a fleet
    certificate, so it is said and not warned. SmokePing's own page is on
    the host network, where no listen address closes it: said too, except on
    a dedicated lead (``role``), which does not run it. Nothing is
    changed here: the firewall stays the operator's. IPv6 is not looked at:
    a global IPv6 address is the norm behind a home router, whose firewall
    drops unsolicited inbound traffic, and the listen address is IPv4.
    """
    name = "public-address"
    if listen and is_public_v4(listen):
        return result(name, [Finding(
            f"every published port listens on the public address {listen} "
            f"({LISTEN_ENV}): {PUBLISHED_PORTS} are open to the Internet. To publish "
            f"them on this host's tailnet address only: {LISTEN_COMMAND}. Or "
            f"{PUBLIC_ADDRESS_REMEDY}")], "", status=Status.WARN)
    page = "" if role == "lead" else (
        ". SmokePing's own page (port 80) stays on every address: allow it only from "
        "your own addresses in the provider's firewall")
    if listen and is_public_v4(lead_listen):
        port = ("the fleet lead's port is open to the Internet" if lead_on else
                "no lead runs here yet; its port will be open to the Internet")
        return result(name, [], f"{port} on {lead_listen}, "
                                f"as chosen ({LEAD_LISTEN_ENV}); every other published port "
                                f"listens on {listen} only ({LISTEN_ENV}){page}")
    if not proc_route.is_file():
        return skipped(name, "no /proc/net/route (not Linux?)")
    iface = sources.default_route_iface(proc_route)
    if iface is None:
        return skipped(name, "no IPv4 default route")
    addresses = _ipv4_addresses(iface, run)
    if isinstance(addresses, str):
        return skipped(name, addresses)
    public = [a for a in addresses if is_public_v4(a)]
    if public and listen:
        return result(name, [], f"{iface} holds the public address {', '.join(public)}, "
                                f"but every published port listens on {listen} only "
                                f"({LISTEN_ENV}): nothing is published on it{page}")
    if public:
        return result(name, [Finding(
            f"{iface} carries the default route and holds the public address "
            f"{', '.join(public)}: the published ports, {PUBLISHED_PORTS}, are open to the Internet, "
            f"not only to your network. To publish them on this host's tailnet address "
            f"only: {LISTEN_COMMAND}. Or {PUBLIC_ADDRESS_REMEDY}")], "",
            status=Status.WARN)
    shown = ", ".join(addresses) or "no IPv4 address"
    bound = f"; every published port listens on {listen} only" if listen else ""
    return result(name, [], f"{iface} holds {shown}, not a public address: the "
                            "published ports reach the Internet only if the router forwards "
                            f"them{bound}")


#: The services that publish ports on SMOKING_PI_LISTEN_ADDRESS
#: (editions/pro/docker-compose.yml); the others publish on loopback or
#: run on the host network.
LISTEN_SERVICES = ("fleet-lead", "grafana", "influxdb", "web-admin", "clickhouse")
#: The fleet lead's port inside its container.
FLEET_LEAD_CONTAINER_PORT = "8443/tcp"


def _all_ipv4_addresses(run=subprocess.run) -> list[str] | str:
    """Every IPv4 address of the host (``ip -j -4 addr show``), or why not."""
    try:
        done = run(["ip", "-j", "-4", "addr", "show"],
                   capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return "no ip command on this host (apt install iproute2)"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"ip did not answer ({type(exc).__name__})"
    if done.returncode != 0:
        return f"ip could not list the addresses (exit {done.returncode})"
    try:
        links = json.loads(done.stdout or "[]")
    except ValueError:
        return "ip printed no JSON (an iproute2 older than 4.13?)"
    return [a["local"] for link in links if isinstance(link, dict)
            for a in link.get("addr_info") or []
            if isinstance(a, dict) and a.get("local")]


def _port_bindings(docker: Docker, container: str) -> list[tuple[str, str, str]] | None:
    """``docker port``: (container port, host address, host port) per binding.

    None when it could not say (the container restarting or gone
    mid-check, a timeout): not the same as an empty answer, which is a
    running container with no port published.
    """
    code, out = docker.run(["port", container])
    if code != 0:
        return None
    found = []
    for line in out.splitlines():
        inner, sep, outer = line.partition(" -> ")
        if not sep:
            continue
        host, _, port = outer.strip().rpartition(":")
        found.append((inner.strip(), host.strip("[]"), port))
    return found


def _tcp_answers(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def check_listen_address(listen: str, docker: Docker | None = None,
                         run=subprocess.run, connect=_tcp_answers,
                         proc_route: pathlib.Path = PROC_ROUTE,
                         lead_listen: str = "") -> CheckResult:
    """The published ports listen on SMOKING_PI_LISTEN_ADDRESS, and only there;
    the fleet lead's on ``lead_listen`` (FLEET_LEAD_LISTEN_ADDRESS) when set.

    Three things a lead outside the home relies on (docs/fleet.md, "A lead
    outside your home"): the address is still the host's (a tailnet address
    disappears when Tailscale is logged out); every publishing container was
    created with it (one created before ``fleet lead listen`` still listens
    everywhere until recreated); and the fleet lead's port answers there,
    and not on the uplink's own address.
    """
    name = "listen-address"
    if not listen:
        return skipped(name, f"{LISTEN_ENV} is unset: the published ports listen on every "
                             "address (public-address says whether one is public)")
    held = _all_ipv4_addresses(run)
    if isinstance(held, str):
        return skipped(name, held)
    settings = {LISTEN_ENV: listen}
    if lead_listen:
        settings[LEAD_LISTEN_ENV] = lead_listen
    lost = [f"{key}={address}" for key, address in settings.items() if address not in held]
    if lost:
        return result(name, [Finding(
            f"{', '.join(lost)} is not an address of this host now: nothing published "
            "on it can start. If it is the tailnet address, is Tailscale up (tailscale "
            "ip -4)? To listen elsewhere: sudo smoking-pi fleet lead listen tailscale | "
            "public | ADDRESS | all")], "")
    lead_at = lead_listen or listen
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, f"{listen} is this host's; docker is not available here to "
                             "say what listens on it")
    findings: list[Finding] = []
    lead_port = None
    seen = []
    unread = []
    for service in LISTEN_SERVICES:
        container = docker.container_for_service(service)
        if not container:
            continue
        bindings = _port_bindings(docker, container)
        if bindings is None:
            unread.append(service)
            continue
        seen.append(service)
        expected = lead_at if service == "fleet-lead" else listen
        if not bindings:
            # Every one of these services publishes a port. Running with none
            # is what Docker leaves when it restored the container before the
            # address existed and it was then started again: healthy to
            # Docker, reachable by nobody, until it is recreated.
            findings.append(Finding(
                f"{service} runs with none of its ports published: Docker started it "
                f"before {expected} was on this host, and only a new container publishes "
                "again: sudo smoking-pi up"))
        for inner, host, port in bindings:
            if service == "fleet-lead" and inner == FLEET_LEAD_CONTAINER_PORT and host == expected:
                lead_port = port
            if host not in (expected, "127.0.0.1"):
                findings.append(Finding(
                    f"{service} publishes {port} on {host or 'every address'}, not only on "
                    f"{expected}: it was created before the address was set; recreate it: "
                    f"sudo smoking-pi up"))
    if "fleet-lead" in seen and not lead_port:
        findings.append(Finding(
            f"the fleet lead is not published on {lead_at}: no probe can reach it there "
            "(sudo smoking-pi up recreates it)"))
    if "fleet-lead" in seen and lead_port and lead_port.isdigit():
        if not connect(lead_at, int(lead_port)):
            findings.append(Finding(
                f"nothing answers on {lead_at}:{lead_port}, where the fleet lead is published: "
                "see smoking-pi logs fleet-lead"))
        iface = sources.default_route_iface(proc_route) if proc_route.is_file() else None
        others = _ipv4_addresses(iface, run) if iface else []
        for other in others if isinstance(others, list) else []:
            if other != lead_at and connect(other, int(lead_port)):
                findings.append(Finding(
                    f"the fleet lead answers on {other}:{lead_port} too, the uplink's "
                    f"address, although it is published on {lead_at} only: something else forwards "
                    "that port (a firewall rule, a proxy)"))
    if findings:
        return result(name, findings, "")
    if not seen and unread:
        return skipped(name, f"docker port did not answer for {', '.join(unread)} (restarting?); "
                             "run it again")
    if not seen:
        return result(name, [], f"{listen} is this host's; no publishing container runs")
    there = [s for s in seen if lead_at == listen or s != "fleet-lead"]
    said = [f"{', '.join(there)} listen on {listen} only"] if there else []
    if lead_port:
        said.append(f"the fleet lead answers on {lead_at}:{lead_port}")
    if unread:
        said.append(f"docker port did not answer for {', '.join(unread)}")
    return result(name, [], "; ".join(said))


#: The uplink meter's state, in the smokeping container
#: (smokeping-exporters/uplink_traffic.py).
UPLINK_TRAFFIC_STATE = "/config/uplink_traffic.json"


def check_uplink_counters(docker: Docker | None = None) -> CheckResult:
    """The uplink meter's interface counters are whole.

    A NIC driver that exposes 32-bit counters wraps them at 2^32 bytes
    (4.29 GB); /proc/net/dev shows them in the same 64-bit field, so
    nothing says so. The meter corrects one wrap per five-minute interval
    and, once it has seen one, marks that interface's figures as a lower
    bound (``counters_32bit`` in its state): a heavy transfer passes more
    than 4.29 GB in five minutes, and the wraps beyond the first are lost.
    The interface total then reads below the netmeter's Internet part.
    """
    name = "uplink-counters"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("smokeping")
    if not container:
        return skipped(name, "smokeping is not running")
    code, out = docker.run(["exec", container, "cat", UPLINK_TRAFFIC_STATE])
    try:
        state = json.loads(out) if code == 0 else None
    except ValueError:
        state = None
    if not isinstance(state, dict):
        return skipped(name, "no uplink meter state yet (Pro only; it writes after five "
                             "minutes)")
    last = state.get("last") if isinstance(state.get("last"), dict) else {}
    flag = state.get("counters_32bit")
    if isinstance(flag, dict) and flag.get("interface") == last.get("interface"):
        return result(name, [Finding(
            f"{flag.get('interface')}'s byte counters are 32-bit (its driver wraps them "
            f"every 4.29 GB; {flag.get('wraps')} wrap(s) corrected since "
            f"{_utc(float(flag.get('first') or 0))}). More than one wrap in five minutes "
            "cannot be seen, so the uplink meter's totals (smoking-pi traffic, the "
            "Overview's traffic panels) are a lower bound, marked \">=\", and can read "
            "below the Internet figure. The netmeter's counters are 64-bit: its Internet "
            "figure is whole (docs/measurement-budget.md, \"32-bit counters\")")], "",
            status=Status.WARN)
    iface = last.get("interface")
    if not iface:
        return skipped(name, "the uplink meter has no reading yet")
    return result(name, [], f"{iface}: no counter wrap seen")


PROC = pathlib.Path("/proc")
# The state word changes (running, registering, collision...); the name in
# brackets is what the check needs. Matching only "running" skipped the check
# on the reference Pi as "Avahi is not running" while its title stayed at
# "registering [smokingpi.local]" and D-Bus said RUNNING (2026-10-11 UTC).
AVAHI_TITLE = re.compile(r"^avahi-daemon: [a-z-]+ \[([^\]]+)\]")


def avahi_host_name(proc: pathlib.Path = PROC) -> tuple[str | None, bool]:
    """The name the host's Avahi answers for, from its process title
    (``avahi-daemon: running [smokingpi.local]``, or another state word such
    as ``registering``; a title with no name in brackets, like the chroot
    helper's, is not it), and whether any other
    process's title could be read at all (``hidepid`` on /proc, or a PID
    namespace without the host's processes, hides them)."""
    try:
        entries = list(proc.iterdir())
    except OSError:
        return None, False
    readable = False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        readable = True
        title = raw.replace(b"\0", b" ").decode(errors="replace").strip()
        match = AVAHI_TITLE.match(title)
        if match:
            return match.group(1), True
    return None, readable


def check_avahi_host_name(proc: pathlib.Path = PROC,
                          hostname: str | None = None) -> CheckResult:
    """Whether the host's Avahi still answers for ``<hostname>.local``.

    On a host conflict Avahi renames itself to ``<hostname>-2.local`` and
    stays there until it restarts; the plain name then resolves nowhere.
    The reference Pi did this eight seconds after boot, twice, with no
    other host holding the name. ``smoking-pi.local`` (the mdns service)
    is not affected; this is about the host's own name, which people and
    old bookmarks still use (docs/mdns.md). Only that renaming pattern is a
    warning: a name set on purpose (``host-name=`` or ``domain-name=`` in
    avahi-daemon.conf) is reported, not judged.
    """
    name, readable = avahi_host_name(proc)
    if name is None:
        why = ("Avahi is not running on this host" if readable else
               "no other process is visible here (hidepid on /proc, or a container)")
        return skipped("avahi-host-name", why)
    host = (hostname or socket.gethostname()).split(".")[0].lower()
    expected = f"{host}.local"
    if name.lower() == expected:
        return result("avahi-host-name", [], f"Avahi answers for {name}")
    if not re.fullmatch(rf"{re.escape(host)}-\d+\.local", name.lower()):
        return result("avahi-host-name", [],
                      f"Avahi answers for {name} (a name set in its configuration)")
    return result(
        "avahi-host-name",
        [Finding(
            f"Avahi answers for {name}, not {expected}: it renamed itself after a "
            f"name conflict, so {expected} resolves nowhere. `sudo systemctl "
            f"restart avahi-daemon` takes it back until the next conflict; "
            f"smoking-pi.local (the mdns service) still works (docs/mdns.md)")],
        "",
        status=Status.WARN,
    )


# The filesystem under Docker's data root. On 2026-10-16 the reference
# Pi's upgrade to v2.38.2 pulled thirteen more images onto a card that
# already held every release's since 2.13.8 (513 images, 92 GB of 117):
# PostgreSQL crash-looped on postmaster.pid, Grafana's SQLite reported the
# disk full, and InfluxDB refused every WAL write until its container was
# restarted, even after space was freed. Sixteen minutes of measurements
# lost, and nothing had said the card was filling.
DISK_WARN_FRACTION = 0.10
DISK_WARN_BYTES = 5 * 10**9
DISK_FAIL_FRACTION = 0.02
DISK_FAIL_BYTES = 10**9
DEFAULT_REGISTRY = "ghcr.io/estcarisimo/smoking-pi"


def _gigabytes(n: int) -> str:
    gb = n / 1e9
    return f"{gb:.1f} GB" if gb < 10 else f"{gb:.0f} GB"


def _mount_point(path: str, ismount) -> str:
    """The mount the path sits on: the first ancestor that is a mount point."""
    current = os.path.abspath(path)
    while not ismount(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def _old_image_tags(docker: Docker, registry: str) -> list[str] | None:
    """The registry's image tags on disk that no container uses, or None when
    nothing of the project runs (then every tag would look old)."""
    code, used = docker.run(["ps", "-a", "--format", "{{.Image}}"])
    if code != 0:
        return None
    prefix = registry + "/"
    in_use = {ref.rpartition(":")[2] for ref in used.split() if ref.startswith(prefix)}
    if not in_use:
        return None
    code, listing = docker.run([
        "image", "ls", "--filter", f"reference={registry}/*",
        "--format", "{{.Repository}}:{{.Tag}}",
    ])
    if code != 0:
        return None
    old = {ref.rpartition(":")[2] for ref in listing.split()} - in_use
    # A <none> tag is what a pull left behind: counted, named last.
    return sorted(old - {"<none>"}) + (["<none>"] if "<none>" in old else [])


def check_disk_free(
    docker: Docker | None = None,
    statvfs=os.statvfs,
    ismount=os.path.ismount,
    registry: str | None = None,
) -> CheckResult:
    """Whether the filesystem holding Docker's data root is about to fill.

    Warns under 10 % or 5 GB free, fails under 2 % or 1 GB. When the registry's
    images carry tags no container runs, the message says that
    ``smoking-pi upgrade`` removes them: since that command removes the
    images of other releases, old tags on disk mean an upgrade that was
    interrupted or predates it.
    """
    name = "disk-free"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not on PATH")
    code, out = docker.run(["info", "-f", "{{.DockerRootDir}}"])
    root = out.strip()
    if code != 0 or not root:
        return skipped(name, "could not ask Docker for its data root (is the daemon running?)")
    # The mount, not the data root itself: /var/lib/docker is root's, mode
    # 0710, so a docker-group user without sudo cannot statvfs it, and the
    # person who can reach the daemon would be the one with no warning.
    mount = _mount_point(root, ismount)
    try:
        st = statvfs(mount)
    except OSError:
        return skipped(name, f"cannot read the filesystem at {mount} holding {root}")
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    if total <= 0:
        return skipped(name, f"the filesystem at {mount} reports no size")
    fraction = free / total
    registry = registry or os.environ.get("SMOKING_PI_REGISTRY", DEFAULT_REGISTRY)
    old = _old_image_tags(docker, registry) or []
    state = (f"{mount} (Docker's data root) has {_gigabytes(free)} free of "
             f"{_gigabytes(total)} ({fraction:.0%})")
    old_note = ""
    if old:
        shown = ", ".join(old[:5]) + (", …" if len(old) > 5 else "")
        old_note = (f"; images of {len(old)} other release(s) are on disk "
                    f"(tags {shown}): `smoking-pi upgrade` removes them")
    if fraction >= DISK_WARN_FRACTION and free >= DISK_WARN_BYTES:
        return result(name, [], state + old_note)
    critical = fraction < DISK_FAIL_FRACTION or free < DISK_FAIL_BYTES
    status = Status.FAIL if critical else Status.WARN
    cost = ("a full card stops PostgreSQL, Grafana and InfluxDB, and InfluxDB "
            "keeps refusing writes until its container is restarted")
    return result(
        name,
        [Finding(f"{state}: {cost}{old_note}")],
        "",
        status=status,
    )


# The running influxd's configuration, asked from inside its container: the
# token stays there ($VAR expands in the container), never on this host's
# command line or in the doctor's output.
_INFLUX_CONFIG = ('curl -fsS --max-time 10 -H "Authorization: Token '
                  '$DOCKER_INFLUXDB_INIT_ADMIN_TOKEN" http://127.0.0.1:8086/api/v2/config')


def _container_env(docker: Docker, container: str, names=(),
                   prefix: str | None = None) -> dict[str, str] | None:
    """The variables of these names, or this prefix, in a container's environment.

    The environment also holds the InfluxDB token and password: every other
    line is dropped here, unread.
    """
    code, out = docker.run(
        ["inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", container])
    if code != 0:
        return None
    env = {}
    for line in out.splitlines():
        key, _, value = line.partition("=")
        if key in names or (prefix and key.startswith(prefix)):
            env[key] = value
    return env


#: What gives Grafana its JWT settings, and the only list of them.
_ACCESS_LOGIN_FILE = "editions/pro/docker-compose.access-login.yml"

#: What the CLI takes for a team and for an audience tag (tunnel_team_valid and
#: tunnel_aud_valid in cli/lib/tunnel.sh). With any other value it leaves the file out.
_ACCESS_TEAM_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_ACCESS_TAG_RE = re.compile(r"[0-9a-f]{64}")


def _cli_env_get(text: str, key: str) -> str:
    """The value as `env_get` in cli/lib/env.sh reads it: the last line that sets the
    key, without a pair of single quotes. Double quotes and spaces stay."""
    value = ""
    for line in text.split("\n"):
        if line.startswith(f"{key}="):
            value = line.partition("=")[2]
    if len(value) >= 2 and value[0] == value[-1] == "'":
        value = value[1:-1]
    return value


def _access_login_env(repo, team: str, tag: str) -> dict[str, str]:
    """The JWT settings of a Grafana that takes the tokens of this application."""
    text = (pathlib.Path(repo.root) / _ACCESS_LOGIN_FILE).read_text()
    text = (text.replace("${CLOUDFLARE_ACCESS_TEAM:?}", team)
            .replace("${CLOUDFLARE_ACCESS_AUD:?}", tag))
    return yaml.safe_load(text)["services"]["grafana"]["environment"]


def check_grafana_access_login(repo, docker: Docker | None = None,
                               environ=os.environ) -> CheckResult:
    """The running Grafana takes Cloudflare Access's tokens only as the settings say.

    `smoking-pi tunnel sso` has Grafana sign in whoever one Access application
    let through, while the tunnel is on. Every GF_AUTH_JWT_ variable of the
    container is compared with docker-compose.access-login.yml: a Grafana
    recreated by hand may give another role, or name people as local accounts.
    """
    name = "grafana-access-login"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("grafana")
    if not container:
        return skipped(name, "no Grafana here")
    path = dashboard_queries._env_path(repo, environ)
    try:
        settings = dashboard_queries.read_env_file(path)
        text = path.read_bytes().decode()  # (read_text drops a \r, which the CLI keeps.)
    except (OSError, ValueError):
        return skipped(name, f"cannot read {path} (run with sudo)")
    running = _container_env(docker, container, prefix="GF_AUTH_JWT_")
    if running is None:
        return result(name, [Finding("could not read the Grafana container's environment "
                                     "(docker inspect)")], "", status=Status.WARN)
    team = _cli_env_get(text, "CLOUDFLARE_ACCESS_TEAM")
    tag = _cli_env_get(text, "CLOUDFLARE_ACCESS_AUD")
    profiles = {p.strip() for p in settings.get("COMPOSE_PROFILES", "").split(",")}
    takes_tokens = bool(running)
    if not tag or "tunnel" not in profiles:
        why = "the tunnel is off" if tag else "no audience tag is set"
        if takes_tokens:
            return result(name, [Finding(
                f"Grafana takes Cloudflare Access's tokens, but {why}: "
                "`sudo smoking-pi up` recreates it")], "")
        if not tag:
            return skipped(name, "Grafana has only its own login (`smoking-pi tunnel sso`)")
        return result(name, [], f"Grafana has only its own login: {why}")
    if not _ACCESS_TEAM_RE.fullmatch(team):
        return result(name, [Finding(
            f"Grafana is to have its own login only, because the team in {path} is not one. "
            "Set the team again: `sudo smoking-pi tunnel enable HOST --team TEAM`")], "")
    if not _ACCESS_TAG_RE.fullmatch(tag):
        return result(name, [Finding(
            f"Grafana is to have its own login only, because the audience tag in {path} is "
            "not one. Set the tag again: `sudo smoking-pi tunnel sso TAG`")], "")
    try:
        expected = _access_login_env(repo, team, tag)
    except (OSError, yaml.YAMLError, KeyError, TypeError):
        return result(name, [Finding(f"could not read {_ACCESS_LOGIN_FILE}")], "",
                      status=Status.WARN)
    differ = sorted(key for key in expected.keys() | running.keys()
                    if expected.get(key) != running.get(key))
    if not differ:
        return result(name, [], f"whoever the team {team} lets through is a Viewer")
    problem = (f"differs from {_ACCESS_LOGIN_FILE} in {', '.join(differ)}" if takes_tokens
               else "does not take Cloudflare Access's tokens, although an audience tag is "
                    "set and the tunnel is on")
    return result(name, [Finding(
        f"Grafana {problem}: `sudo smoking-pi up` recreates it. If this stays, set the tag "
        "again: `sudo smoking-pi tunnel sso TAG`")], "")


def check_influxdb_query_limits(docker: Docker | None = None) -> CheckResult:
    """The running influxd refuses a heavy query rather than taking the host down.

    The settings are in the compose file (the static check says so), but a
    container created before them runs without: influxd's defaults are no
    memory limit per query or in total and 1024 queries at once. On
    2026-12-08 one such query on a 4 GB Pi left the host unanswering until
    the watchdog reset it. Asked from influxd's own configuration endpoint,
    so the values are the ones it runs with, not the ones the files say.
    """
    name = "influxdb-query-limits"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    container = docker.container_for_service("influxdb")
    if not container:
        return skipped(name, "no InfluxDB here (ClickHouse, or not running)")
    code, out = docker.run(["exec", container, "sh", "-c", _INFLUX_CONFIG])
    try:
        config = json.loads(out).get("config") if code == 0 else None
    except (ValueError, AttributeError):
        config = None
    if not isinstance(config, dict):
        return result(name, [Finding("could not read influxd's configuration "
                                     "(GET /api/v2/config from its container)")], "",
                      status=Status.WARN)
    values = {}
    for variable, key in influx_limits.CONFIG_KEYS.items():
        try:
            values[variable] = int(config.get(key))
        except (TypeError, ValueError):
            return result(name, [Finding(f"influxd's configuration has no {key}")], "",
                          status=Status.WARN)
    memory = values["INFLUXD_QUERY_MEMORY_BYTES"]
    total = values["INFLUXD_QUERY_MAX_MEMORY_BYTES"]
    concurrency = values["INFLUXD_QUERY_CONCURRENCY"]
    queue = values["INFLUXD_QUERY_QUEUE_SIZE"]
    env = _container_env(docker, container, influx_limits.SETTINGS)
    if env is None:
        return result(name, [Finding("could not read the InfluxDB container's environment "
                                     "(docker inspect)")], "", status=Status.WARN)
    recreate = _recreate_hint(docker, container)
    if "INFLUXD_QUERY_MEMORY_BYTES" not in env and memory == 0 and total == 0:
        return result(name, [Finding(
            f"influxd runs with no query limits (no memory limit, {concurrency} queries at "
            "once): its container was created before them, and one heavy query can take "
            f"all the host's memory. Recreate it: `smoking-pi up` (or {recreate})")], "")
    state = (f"per query {influx_limits.mib(memory)}, all queries "
             f"{influx_limits.mib(total)}, {concurrency} at once, {queue} queued")
    findings = []
    unlimited = [what for what, n in (("per query", memory), ("in total", total)) if n == 0]
    if unlimited:
        findings.append(Finding(
            f"no query memory limit {' or '.join(unlimited)} (set to 0): a heavy query "
            f"can take the host's memory ({state})"))
    if concurrency == 0 or concurrency > influx_limits.MAX_CONCURRENCY:
        findings.append(Finding(
            f"{concurrency or 'unlimited'} queries may run at once (the setting's maximum is "
            f"{influx_limits.MAX_CONCURRENCY}): the 2026-12-08 reset was one such query among "
            f"no limits; recreate InfluxDB: `smoking-pi up` (or {recreate})"))
    if "GOMEMLIMIT" not in env:
        findings.append(Finding(
            f"influxd has no GOMEMLIMIT: its container predates it; recreate it: "
            f"`smoking-pi up` (or {recreate})"))
    gomem = env.get("GOMEMLIMIT", "")
    gomem_text = f", GOMEMLIMIT {influx_limits.mib(int(gomem))}" if gomem.isdigit() else ""
    return result(name, findings, state + gomem_text, status=Status.WARN)


# As silent-series runs Flux: the token, org and bucket stay in the
# InfluxDB container ($VARS expand there), never on this host's command
# line; the query (no secret in it) is $1, BUCKET replaced there.
_INFLUX_QUERY = ('influx query --raw --org "$DOCKER_INFLUXDB_INIT_ORG" '
                 '--token "$DOCKER_INFLUXDB_INIT_ADMIN_TOKEN" '
                 '"$(printf %s "$1" | sed "s/BUCKET/$DOCKER_INFLUXDB_INIT_BUCKET/g")"')


def _influx_rows(docker: Docker, container: str, flux: str) -> list[dict] | None:
    """A Flux query's rows as dicts (annotated CSV parsed), or None on error."""
    code, out = docker.run(["exec", container, "sh", "-c", _INFLUX_QUERY, "sh", flux])
    if code != 0:
        return None
    rows: list[dict] = []
    header: list[str] | None = None
    for record in csv.reader(out.splitlines()):
        if not record or record[0].startswith("#"):
            header = None if not record else header
            continue
        if len(record) > 1 and record[1] == "result":
            header = record
            continue
        if header:
            rows.append(dict(zip(header, record)))
    return rows


def _epoch(text: str) -> float | None:
    """An RFC 3339 time as epoch seconds. The fraction is dropped: InfluxDB
    prints nanoseconds, which Python 3.10's fromisoformat refuses."""
    try:
        whole = re.sub(r"\.\d+", "", text.replace("Z", "+00:00"))
        return datetime.datetime.fromisoformat(whole).timestamp()
    except (AttributeError, TypeError, ValueError):
        return None


# Newest point per target tag, over every measurement that has a loss field
# (latency, dns_latency, http_latency, tcp_latency, cpe_latency).
_LAST_POINT_FLUX = """
from(bucket: "BUCKET")
  |> range(start: -RANGEs)
  |> filter(fn: (r) => r._field == "loss" and exists r.target)
  |> keep(columns: ["_time", "_value", "target"])
  |> group(columns: ["target"])
  |> last()
  |> group()
  |> keep(columns: ["_time", "target"])
"""
# A target is late in the TSDB when its newest point is older than this many
# of its own steps, plus the exporter's slack.
TSDB_LATE_STEPS = 3
TSDB_SLACK_S = 600


def _measurement_rows(docker: Docker, repo) -> list[dict] | None:
    """/measurements' rows (config-manager, else SmokePing's own files)."""
    container = docker.container_for_service("config-manager")
    if container:
        code, out = docker.run(["exec", container, "python", "-c", _MEASUREMENTS_PROBE])
        try:
            body = json.loads(out) if code == 0 else None
        except ValueError:
            body = None
    else:
        body = _measured_by_smokeping(docker, repo)
    if not isinstance(body, dict) or not body.get("available", True):
        return None
    return [r for r in body.get("targets") or [] if isinstance(r, dict)]


def check_targets_in_tsdb(docker: Docker | None = None, repo=None,
                          now=time.time) -> CheckResult:
    """Every target SmokePing measures has recent points in InfluxDB.

    ``targets-measured`` reads SmokePing's RRD files and ``silent-series``
    reads InfluxDB: a target with fresh RRDs whose points never reach the
    TSDB (the exporter skipping a file, a name it cannot parse, a write
    refused) passes both, while every dashboard, alert and assistant answer
    sees nothing for it. This compares the two: each target ``fresh`` in
    the RRDs must have a point in InfluxDB within three of its steps plus
    ten minutes for the exporter's cycle. Within that time of SmokePing or
    InfluxDB starting (``smoking-pi upgrade`` runs the doctor right after
    recreating them) a finding is a warning: the exporter may not have
    caught up yet.
    """
    name = "targets-in-tsdb"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    influx = docker.container_for_service("influxdb")
    if not influx:
        return skipped(name, "no InfluxDB here (ClickHouse backend, or not running): "
                             "only InfluxDB is compared")
    rows = _measurement_rows(docker, repo)
    if rows is None:
        return skipped(name, "could not read what SmokePing measures (see targets-measured)")
    fresh = {}
    for row in rows:
        if row.get("state") == "fresh" and row.get("name"):
            step = row.get("step") if isinstance(row.get("step"), int) else 300
            fresh[str(row["name"])] = max(fresh.get(str(row["name"]), 0), step)
    if not fresh:
        return skipped(name, "no target has fresh SmokePing data to compare "
                             "(see targets-measured)")
    window = max(TSDB_LATE_STEPS * max(fresh.values()) + TSDB_SLACK_S, 1800)
    answer = _influx_rows(docker, influx, _LAST_POINT_FLUX.replace("RANGE", str(window)))
    if answer is None:
        return result(name, [Finding("could not query InfluxDB for each target's newest "
                                     "point")], "", status=Status.WARN)
    newest = {r.get("target"): _epoch(r.get("_time", "")) for r in answer}
    moment = now()
    lateness = TSDB_LATE_STEPS * max(fresh.values()) + TSDB_SLACK_S
    started = [t for t in (_started_at(docker, c) for c in
                           (influx, docker.container_for_service("smokeping")) if c)
               if t is not None]
    settling = any(moment - t < lateness for t in started)
    absent, late = [], []
    for target, step in sorted(fresh.items()):
        seen = newest.get(target)
        if seen is None:
            absent.append(target)
        elif moment - seen > TSDB_LATE_STEPS * step + TSDB_SLACK_S:
            late.append(target)
    findings = []
    if absent and len(absent) == len(fresh):
        findings.append(Finding(
            f"none of the {len(fresh)} targets SmokePing measures has a point in InfluxDB "
            f"in the last {window // 60} min: the exporter is not writing. Its log: "
            "`sudo smoking-pi logs smokeping`"))
    elif absent:
        findings.append(Finding(
            f"{len(absent)} target(s) SmokePing measures have no point in InfluxDB in the "
            f"last {window // 60} min, so no dashboard, alert or answer sees them: "
            f"{_shown(absent)}"))
    if late:
        findings.append(Finding(
            f"{len(late)} target(s) reach InfluxDB late (newest point older than "
            f"{TSDB_LATE_STEPS} of their steps plus {TSDB_SLACK_S // 60} min): {_shown(late)}"))
    if findings and settling:
        findings.append(Finding(
            f"SmokePing or InfluxDB started less than {lateness // 60} min ago, so the "
            "exporter may not have caught up: run `sudo smoking-pi doctor --live` again "
            "after that"))
    return result(name, findings,
                  f"all {len(fresh)} freshly measured targets have recent points in InfluxDB",
                  status=Status.WARN if settling else Status.FAIL)


# Deaf-radio spans: runs of consecutive deaf samples (common/microcuts.
# uplink_flux, the one definition the alerter and the assistant use).
# Consecutive means closer than DEAF_GAP_FACTOR sampling intervals, the
# interval measured from the day's samples (WIFI_SAMPLE_INTERVAL is 10 s by
# default, 30 s on the staging Pi). A lone sample whose counter did not
# move is not a hang; a run shorter than one SmokePing step is not
# reported: the hangs this exists for lasted hours.
DEAF_GAP_FACTOR = 1.5
DEAF_MIN_S = 300
DEAF_RANGE = "-24h"
WATCHDOG_TIMER = pathlib.Path("/etc/systemd/system/smoking-pi-watchdog.timer")
COMMON_PARENT = pathlib.Path("shared/modules")

# Per interface: the last time it carried the default route, its newest
# sample (a radio that lost its association writes uplink 0: the route left
# with it), and the median spacing of its rx_packets samples, the counter
# the deaf definition differences (the collector's interval, measured).
_UPLINK_FLUX = """
samples = from(bucket: "BUCKET")
  |> range(start: -24h)
  |> filter(fn: (r) => r._measurement == "wifi_link" and r._field == "uplink")
  |> keep(columns: ["_time", "_value", "interface"])
  |> group(columns: ["interface"])
  // group() concatenates the series (a disconnected sample writes without
  // ssid/bssid, so it is a series of its own) and last() takes the last ROW,
  // not the newest: unsorted, the newest sample read as the end of whichever
  // series came last.
  |> sort(columns: ["_time"])
up = samples |> filter(fn: (r) => r._value == 1) |> last()
  |> map(fn: (r) => ({interface: r.interface, kind: "uplink", at: string(v: r._time), value: 1.0}))
newest = samples |> last()
  |> map(fn: (r) => ({interface: r.interface, kind: "newest", at: string(v: r._time),
                      value: float(v: r._value)}))
spacing = from(bucket: "BUCKET")
  |> range(start: -24h)
  |> filter(fn: (r) => r._measurement == "wifi_link" and r._field == "rx_packets")
  |> keep(columns: ["_time", "_value", "interface"])
  |> group(columns: ["interface"])
  |> sort(columns: ["_time"])
  |> elapsed(unit: 1s)
  |> median(column: "elapsed")
  |> map(fn: (r) => ({interface: r.interface, kind: "interval", at: "",
                      value: float(v: r.elapsed)}))
union(tables: [up, newest, spacing]) |> group()
  |> keep(columns: ["interface", "kind", "at", "value"])
"""


def _deaf_flux(repo) -> str | None:
    """microcuts.uplink_flux over the last day, from the repository's common/.

    Loaded by path under a private package name, without bytecode (under
    sudo it would be root's __pycache__ in the package's /opt tree), and
    unloaded afterwards, so no other ``common`` is shadowed or reused.
    """
    directory = pathlib.Path(getattr(repo, "root", ".")) / COMMON_PARENT / "common"
    if not (directory / "microcuts.py").is_file():
        return None
    package = "_doctor_common"
    saved_bucket = os.environ.get("INFLUX_BUCKET")
    saved_bytecode = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        os.environ["INFLUX_BUCKET"] = "BUCKET"
        spec = importlib.util.spec_from_file_location(
            package, directory / "__init__.py", submodule_search_locations=[str(directory)])
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[package] = module
        spec.loader.exec_module(module)
        microcuts = importlib.import_module(f"{package}.microcuts")
        return microcuts.uplink_flux(DEAF_RANGE)
    # A damaged tree is this check's warning, never the doctor's crash.
    except Exception:  # noqa: BLE001
        return None
    finally:
        sys.dont_write_bytecode = saved_bytecode
        for loaded in [m for m in sys.modules if m == package or m.startswith(package + ".")]:
            sys.modules.pop(loaded, None)
        if saved_bucket is None:
            os.environ.pop("INFLUX_BUCKET", None)
        else:
            os.environ["INFLUX_BUCKET"] = saved_bucket


def _deaf_spans(times: list[float], interval: float) -> list[tuple[float, float]]:
    """(start, seconds) of each run of consecutive deaf samples, oldest first."""
    spans: list[list[float]] = []
    for t in sorted(times):
        if spans and t - spans[-1][1] <= DEAF_GAP_FACTOR * interval:
            spans[-1][1] = t
        else:
            spans.append([t, t])
    return [(lo, hi - lo + interval) for lo, hi in spans]


def _utc(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC")


def check_monitor_radio(docker: Docker | None = None, repo=None, now=time.time,
                        watchdog_timer: pathlib.Path = WATCHDOG_TIMER,
                        proc_route: pathlib.Path = PROC_ROUTE) -> CheckResult:
    """The uplink radio heard throughout the last day.

    A Wi-Fi radio can hang with the link "up" and associated: it hears
    nothing, every probe times out, and the charts draw an outage of the
    network that is this host's own (21 h and 3 h 20 min on the staging Pi
    in September 2026, docs/detection-reliability.md; 1 h 44 min and
    5 h 31 min on the reference Pi in October). Alerts and the digest set
    those minutes apart as ``monitor_deaf``; this says, in the doctor,
    whether it happened in the last day and whether it is happening now.
    Deaf is ``common/microcuts.uplink_flux``: the received-packet counter
    did not move between two samples, or the radio lost its association,
    while its interface carried the default route.
    """
    name = "monitor-radio"
    docker = docker or Docker()
    if not docker.available():
        return skipped(name, "docker is not available here")
    influx = docker.container_for_service("influxdb")
    if not influx:
        return skipped(name, "no InfluxDB here (ClickHouse backend, or not running): "
                             "the Wi-Fi samples are read from InfluxDB")
    facts = _influx_rows(docker, influx, _UPLINK_FLUX)
    if facts is None:
        return result(name, [Finding("could not query InfluxDB for the Wi-Fi samples")], "",
                      status=Status.WARN)
    by_interface: dict[str, dict] = {}
    for r in facts:
        entry = by_interface.setdefault(r.get("interface", "?"), {})
        if r.get("kind") in ("uplink", "newest"):
            entry[r["kind"]] = _epoch(r.get("at", ""))
        elif r.get("kind") == "interval":
            try:
                entry["interval"] = float(r.get("value", ""))
            except ValueError:
                pass
    carried = [(i, e) for i, e in by_interface.items() if e.get("uplink") is not None]
    if not carried:
        return skipped(name, "no Wi-Fi interface carried the default route in the last day "
                             "(a wired uplink, or the Wi-Fi collector is off)")
    # The interface that carried the route most recently, even if its newest
    # sample does not: a radio that lost its association writes uplink 0.
    interface, entry = max(carried, key=lambda item: item[1]["uplink"])
    newest = entry.get("newest") or entry["uplink"]
    interval = entry.get("interval") or 10.0
    interval = min(max(interval, 1.0), 120.0)
    flux = _deaf_flux(repo)
    if flux is None:
        return result(name, [Finding(f"cannot load {COMMON_PARENT}/common/microcuts.py, "
                                     "the deaf-radio definition")], "", status=Status.WARN)
    deaf_rows = _influx_rows(docker, influx, flux)
    if deaf_rows is None:
        return result(name, [Finding("could not query InfluxDB for deaf Wi-Fi samples")], "",
                      status=Status.WARN)
    times = []
    for r in deaf_rows:
        when = _epoch(r.get("_time", ""))
        if when is not None and r.get("interface", interface) == interface:
            times.append(when)
    spans = [s for s in _deaf_spans(times, interval) if s[1] >= DEAF_MIN_S]
    moment = now()
    findings = []
    if moment - newest > 5 * 60:
        findings.append(Finding(
            f"the newest Wi-Fi sample of {interface} is {int((moment - newest) // 60)} min "
            "old: the collector stopped, so a deaf radio would go unseen. Its log: "
            "`sudo smoking-pi logs smokeping`"))
    # Deaf now: the newest sample is inside the last run, and the route has
    # not moved to another interface since (Ethernet taking over is fine).
    route = sources.default_route_iface(proc_route)
    ongoing = (bool(spans) and spans[-1][0] + spans[-1][1] >= newest - DEAF_GAP_FACTOR * interval
               and route in (None, interface))
    if spans:
        total = sum(s[1] for s in spans)
        start, longest = max(spans, key=lambda s: s[1])
        watchdog = ("" if watchdog_timer.exists() else
                    "; `sudo smoking-pi watchdog enable` reloads a hung radio and "
                    "reboots if that fails")
        findings.append(Finding(
            f"{interface} heard nothing for {int(total // 60)} min in the last day "
            f"({len(spans)} span(s), longest {int(longest // 60)} min from {_utc(start)}): "
            "the measurements in those minutes describe this host, not the network"
            + watchdog))
    if ongoing:
        findings.insert(0, Finding(
            f"{interface} is deaf now (since {_utc(spans[-1][0])}): every measurement "
            "this host takes describes its own radio"))
        return CheckResult(name, Status.FAIL, "the uplink radio is deaf now", findings)
    return result(name, findings,
                  f"{interface} heard throughout the last day", status=Status.WARN)
