"""The Grafana entrypoint makes a read-only credential per data source.

The real entrypoint runs under bash with /etc/grafana and /run.sh moved into
a temporary directory, and with stand-ins for `curl`, `psql` and `sleep`
first on the PATH: no Docker, no database, no network. The statements
themselves were run against the real databases when they were written; what
is held here is who gets which credential, and what happens when a database
is late or refuses.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[4]
GRAFANA = ROOT / "shared/modules/grafana"
SECRETS = {"INFLUX_TOKEN": "OPERATOR", "POSTGRES_PASSWORD": "PG-ADMIN",
           "CLICKHOUSE_PASSWORD": "CH-ADMIN"}

# InfluxDB, ClickHouse and Grafana's reload, by URL. $STUB/state.json holds
# what each does; every request is a line of $STUB/log.
_CURL = r"""#!/usr/bin/env python3
import json, os, pathlib, re, sys
stub = pathlib.Path(os.environ["STUB"])
assert sys.argv[1:] == ["-K", "-"], sys.argv
cfg = {}
for line in sys.stdin.read().splitlines():
    key, sep, value = line.partition(" = ")
    value = re.sub(r"\\(.)", r"\1", value[1:-1]) if value.startswith('"') else value
    cfg.setdefault(key, []).append(value)
assert int(cfg["max-time"][0]) <= 10
state = json.loads((stub / "state.json").read_text())
url, auth = cfg["url"][0], (cfg.get("header") or cfg.get("user"))[0]
with open(stub / "log", "a") as log:
    log.write(json.dumps({"url": url, "auth": auth, "data": cfg.get("data", [None])[0]}) + "\n")
def answer(status, body=""):
    (stub / "state.json").write_text(json.dumps(state))
    sys.stdout.write(f"{body}\n{status:03d}")
    sys.exit(0 if status else 7)
if state["down"] > 0 and ":3000" not in url:
    state["down"] -= 1
    answer(0)
if ":8123" in url:
    answer(200 if auth == "smokeping:CH-ADMIN" else 403)
if url.endswith("/datasources/reload"):
    if state["reload"]:
        answer(state["reload"].pop(0))
    answer(200)
if cfg.get("request") == ["DELETE"]:
    assert auth == "Authorization: Token " + state["operator"]
    state["deleted"].append(url.rsplit("/", 1)[1])
    answer(state["delete_answer"])
token = auth.removeprefix("Authorization: Token ")
if "/buckets" in url:
    answer(200 if token in state["read"] else 401)
if token != state["operator"]:
    answer(401)
if url.endswith("/orgs"):
    assert cfg["url-query"] == ["org=smokeping"]
    answer(200, json.dumps({"links": {"self": "/api/v2/orgs"},
                            "orgs": [{"links": {}, "id": "00000000000000aa"}]}, indent=1))
if url.endswith("/authorizations"):
    made = f"READ-{len(state['read'])}=="
    state["read"].append(made)
    if state["volume_fails"]:
        state["volume_fails"] = False
        new = pathlib.Path(os.environ["GF_PATHS_DATA"], "influxdb-read-token.new")
        new.unlink()
        new.mkdir()
    answer(201, json.dumps({"id": f"00000000000000b{len(state['read'])}", "token": made},
                           indent=1))
answer(404)
"""
_PSQL = """#!/bin/sh
{ echo "args $*"; echo "options $PGOPTIONS"; echo "as $PGPASSWORD"; echo "reader $GRAFANA_POSTGRES_READER_PASSWORD"; cat; } >> "$STUB/psql"
if [ -e "$STUB/pg-waits" ]; then
    # Until InfluxDB's token is there: 10 s at most.
    for _ in $(seq 100); do
        if [ -s "$GF_PATHS_DATA/influxdb-read-token" ]; then echo "token came first" >> "$STUB/psql"; exit 0; fi
        /bin/sleep 0.1
    done
fi
if [ -s "$STUB/pg-down" ]; then
    sed -i 1d "$STUB/pg-down"
    echo "ERROR:  canceling statement due to lock timeout" >&2; echo "second line" >&2; exit 3
fi
"""
# The volume takes files again after $STUB/volume-fails-for waits.
_SLEEP = """#!/bin/sh
[ -s "$STUB/volume-fails-for" ] || exec rm -rf "$GF_PATHS_DATA/influxdb-read-token.new"
sed -i 1d "$STUB/volume-fails-for"
"""


class Run:
    def __init__(self, tmp_path):
        self.stub = tmp_path / "stub"
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.stub.mkdir()
        self.state = {"operator": "OPERATOR", "read": [], "down": 0, "reload": [],
                      "deleted": [], "volume_fails": False, "delete_answer": 204}
        self.token_file = self.data / "influxdb-read-token"
        bindir = tmp_path / "bin"
        bindir.mkdir()
        for name, text in (("curl", _CURL), ("psql", _PSQL), ("sleep", _SLEEP)):
            (bindir / name).write_text(text)
            (bindir / name).chmod(0o755)
        etc = tmp_path / "etc"
        (etc / "provisioning/datasources").mkdir(parents=True)
        (etc / "datasources-available").mkdir()
        for path in (GRAFANA / "provisioning/datasources").iterdir():
            (etc / "datasources-available" / path.name).write_text(path.read_text())
        run_sh = tmp_path / "run.sh"
        run_sh.write_text('#!/bin/sh\nenv > "$STUB/env"\numask > "$STUB/umask"\n')
        run_sh.chmod(0o755)
        self.script = tmp_path / "entrypoint.sh"
        self.script.write_text((GRAFANA / "docker-entrypoint.sh").read_text().replace(
            "/etc/grafana", str(etc)).replace("exec /run.sh", f"exec {run_sh}"))
        self.path = f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}"

    def start(self, **env):
        """Start "Grafana" and wait for the background step as well."""
        (self.stub / "state.json").write_text(json.dumps(self.state))
        (self.stub / "log").write_text("")
        (self.stub / "psql").write_text("")
        full = {"PATH": self.path, "STUB": str(self.stub), "GF_PATHS_DATA": str(self.data),
                "GF_SECURITY_ADMIN_PASSWORD": "admin", **SECRETS, **env}
        proc = subprocess.run(["bash", str(self.script)], env=full, capture_output=True, check=False,
                              text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        self.state = json.loads((self.stub / "state.json").read_text())
        self.log = [json.loads(x) for x in (self.stub / "log").read_text().splitlines()]
        self.psql = (self.stub / "psql").read_text()
        self.env = dict(x.split("=", 1) for x in (self.stub / "env").read_text().splitlines()
                        if "=" in x)
        return proc.stdout + proc.stderr

    def called(self, part):
        return [x for x in self.log if part in x["url"]]


@pytest.fixture
def run(tmp_path):
    return Run(tmp_path)


def test_the_provisioned_data_sources_name_no_credential_that_writes():
    for path in (GRAFANA / "provisioning/datasources").glob("*.yaml"):
        for ds in yaml.safe_load(path.read_text())["datasources"]:
            secrets = list(ds["secureJsonData"].values())
            user = ds.get("user") or ds["jsonData"].get("username")
            if ds["type"] == "influxdb":
                assert secrets == ["${GRAFANA_INFLUXDB_READ_TOKEN}"]
            else:
                assert user == "grafana_reader", ds["name"]
                assert re.fullmatch(r"\$\{GRAFANA_(POSTGRES|CLICKHOUSE)_READER_PASSWORD\}",
                                    secrets[0]), ds["name"]


def test_grafana_starts_without_the_credentials_that_write(run):
    out = run.start()
    assert not SECRETS.keys() & run.env.keys()
    assert not any(secret in value for value in run.env.values() for secret in SECRETS.values())
    assert not any(secret in out for secret in SECRETS.values())
    assert (run.stub / "umask").read_text() != "0077\n"


def test_influxdb_makes_a_read_token_and_grafana_loads_it(run):
    run.state["reload"] = [0, 503]  # still starting
    run.start()
    assert run.token_file.read_text() == "READ-0==\n"
    assert run.env["GRAFANA_INFLUXDB_READ_TOKEN"] == f"$__file{{{run.token_file}}}"
    assert run.token_file.stat().st_mode & 0o077 == 0
    asked = json.loads(run.called("/authorizations")[0]["data"])
    assert asked["permissions"] == [
        {"action": "read", "resource": {"type": "buckets", "orgID": "00000000000000aa"}}]
    assert len(run.called("/datasources/reload")) == 3


def test_a_token_influxdb_takes_is_kept(run):
    run.start()
    run.start()
    assert run.state["read"] == ["READ-0=="]
    assert not run.called("/datasources/reload")


def test_a_token_influxdb_refuses_is_replaced(run):
    # A backup restored on one side only, or a token deleted by hand.
    run.token_file.write_text("GONE\n")
    run.start()
    assert run.token_file.read_text() == "READ-0==\n"


def test_an_influxdb_that_is_starting_is_no_reason_for_a_new_token(run):
    run.start()
    run.state["down"] = 4
    run.start()
    assert run.state["read"] == ["READ-0=="]


def test_late_databases_get_their_reader_when_they_answer(run):
    run.state["down"] = 20
    (run.stub / "pg-down").write_text("x\n" * 3)
    out = run.start()
    assert out.count("WARNING — influxdb: Grafana's read-only credential is not in place yet") == 1
    assert "WARNING — postgres" not in out
    assert run.token_file.read_text() == "READ-0==\n"
    for backend in ("influxdb", "postgres"):
        assert f"{backend}: Grafana's read-only credential is in place" in out


def test_a_database_that_hangs_does_not_hold_up_the_other_ones_credential(run):
    (run.stub / "pg-waits").touch()
    run.start()
    assert "token came first" in run.psql


def test_postgresql_says_why_the_reader_is_not_made(run):
    (run.stub / "pg-down").write_text("x\n" * 15)
    out = run.start()
    assert out.count("ERROR:  canceling statement due to lock timeout. Still trying.") == 1
    assert "second line" not in out


def test_a_grafana_that_does_not_load_the_token_is_said_once(run):
    run.state["reload"] = [500] * 16
    out = run.start()
    assert out.count("Grafana has not loaded the new read token (HTTP 500)") == 1
    assert run.state["read"] == ["READ-0=="]
    assert len(run.called("/datasources/reload")) == 17


def test_a_grafana_that_is_still_starting_is_no_warning(run):
    run.state["reload"] = [0] * 16
    out = run.start(SECONDS="200")  # bash counts on from here
    assert "WARNING" not in out
    assert "influxdb: Grafana's read-only credential is in place" in out


def test_a_grafana_that_never_answers_is_named_once_after_five_minutes(run):
    run.state["reload"] = [0] * 16
    out = run.start(SECONDS="300")
    assert out.count("Grafana does not answer, so it has not loaded the new read token") == 1


def test_psql_has_a_time_limit_on_the_server_and_on_the_connection(run):
    # The curl stand-in refuses a request without one.
    run.start()
    assert "options -c lock_timeout=5s -c statement_timeout=10s " in run.psql
    assert " connect_timeout=10 tcp_user_timeout=10000 keepalives_idle=10 " in run.psql


def test_no_busybox_timeout_runs_beside_grafana():
    """It leaves a process that Grafana, PID 1 by then, never reaps."""
    code = [line for line in (GRAFANA / "docker-entrypoint.sh").read_text().splitlines()
            if not line.lstrip().startswith("#")]
    assert not [line for line in code if re.search(r"(^|[\s(|])timeout ", line)]


def test_postgresql_logs_no_statement_that_has_the_password(run):
    run.start()
    assert "-c log_statement=none -c log_min_error_statement=panic" in run.psql


def test_a_volume_that_takes_no_file_makes_influxdb_no_token(run):
    # A directory in the file's place: a write fails, as root too.
    (run.data / "influxdb-read-token.new").mkdir()
    (run.stub / "volume-fails-for").write_text("x\n" * 14)
    out = run.start()
    assert "takes no file: it is full or read-only" in out
    assert run.state["read"] == ["READ-0=="]
    assert run.state["deleted"] == []
    assert run.token_file.read_text() == "READ-0==\n"


def test_a_token_that_cannot_be_kept_is_deleted(run):
    run.state["volume_fails"] = True
    run.start()
    assert run.state["deleted"] == ["00000000000000b1"]
    assert run.state["read"] == ["READ-0==", "READ-1=="]
    assert run.token_file.read_text() == "READ-1==\n"


def test_a_token_that_influxdb_does_not_delete_is_named(run):
    run.state.update(volume_fails=True, delete_answer=500)
    assert "an unused one stays (authorization 00000000000000b1)" in run.start()


def test_a_grafana_that_refuses_its_admin_password_is_named(run):
    run.state["reload"] = [401]
    out = run.start()
    assert "influxdb: Grafana's read-only credential is made, but Grafana refused" in out
    assert "restart Grafana" in out
    assert "influxdb: Grafana's read-only credential is in place" not in out
    assert len(run.called("/datasources/reload")) == 1
    assert run.token_file.read_text() == "READ-0==\n"


def test_the_postgresql_role_reads_the_dashboards_table_and_is_no_superuser(run):
    run.start()
    assert "as PG-ADMIN" in run.psql
    password = run.env["GRAFANA_POSTGRES_READER_PASSWORD"]
    assert f"reader {password}" in run.psql
    # In the environment, never an argument `ps` shows.
    assert password not in re.search(r"^args .*$", run.psql, re.MULTILINE).group(0)
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE" in run.psql
    assert re.findall(r"GRANT SELECT ON (.*) TO", run.psql) == ["targets"]


def test_grafana_opens_fewer_connections_than_its_role_may_hold(run):
    run.start()
    limit = int(re.search(r"CONNECTION LIMIT (\d+) PASSWORD", run.psql).group(1))
    assert limit == 10
    for path in (GRAFANA / "provisioning/datasources").glob("*.yaml"):
        pools = [ds["jsonData"]["maxOpenConns"]
                 for ds in yaml.safe_load(path.read_text())["datasources"]
                 if ds["type"] == "postgres"]
        assert len(pools) == 1 and pools[0] < limit


def test_the_postgresql_statements_that_undo_the_roles_own_changes_are_sent(run):
    """Only that psql gets them. What they undo was tried on a real server."""
    run.start()
    assert run.psql.index("pg_terminate_backend(pid) FROM") < run.psql.index("BEGIN;")
    assert "PASSWORD :'password';" in run.psql
    assert "ALTER ROLE grafana_reader RESET ALL;" in run.psql
    assert 'ALTER ROLE grafana_reader IN DATABASE :"DBNAME" RESET ALL;' in run.psql


def test_every_table_the_dashboards_read_from_postgresql_is_granted():
    read = set()
    for path in (GRAFANA / "provisioning").rglob("*.json"):
        def walk(node):
            if isinstance(node, dict):
                ds = node.get("datasource")
                if isinstance(ds, dict) and ds.get("uid") == "postgresql-targets":
                    read.update(re.findall(r"(?i)\b(?:from|join)\s+(\w+)", json.dumps(node)))
                node = list(node.values())
            if isinstance(node, list):
                for child in node:
                    walk(child)
        walk(json.loads(path.read_text()))
    assert read == {"targets"}


def test_clickhouse_mode_makes_its_user_and_leaves_influxdb_alone(run):
    run.start(TSDB_TYPE="clickhouse")
    sql = [x["data"] for x in run.called(":8123")]
    password = run.env["GRAFANA_CLICKHOUSE_READER_PASSWORD"]
    assert sql == [
        ("CREATE USER OR REPLACE grafana_reader IDENTIFIED WITH sha256_password BY "
         f"'{password}' SETTINGS readonly = 2"),
        "GRANT SELECT ON `smokeping`.* TO grafana_reader"]
    assert not run.called(":8086")
    assert "CREATE ROLE" in run.psql


def test_a_dedicated_lead_has_no_postgresql_to_ask(run):
    run.start(SMOKING_PI_ROLE="lead")
    assert run.psql == ""
    assert run.token_file.read_text() == "READ-0==\n"


def test_each_backend_has_its_own_password_and_it_follows_the_admins(run):
    run.start()
    first = dict(run.env)
    run.start(POSTGRES_PASSWORD="CHANGED")
    names = ("GRAFANA_POSTGRES_READER_PASSWORD", "GRAFANA_CLICKHOUSE_READER_PASSWORD")
    assert len({first[n] for n in names}) == 2
    assert run.env[names[0]] != first[names[0]]
    assert run.env[names[1]] == first[names[1]]


def test_influxdb_refuses_flux_requests_to_private_addresses():
    # A read token does not stop http.post(): docs/upgrades.md.
    compose = yaml.safe_load((ROOT / "editions/pro/docker-compose.yml").read_text())
    env = compose["services"]["influxdb"]["environment"]
    assert env["INFLUXD_HARDENING_ENABLED"] == "true"
