"""Live check: no Grafana data source can change what it reads.

Anyone who logs in to Grafana, a Viewer included, can send any query to a
data source. Up to v2.71.1 each one held the credential that writes: a Viewer
could drop the PostgreSQL database, run commands in its container and write
to InfluxDB. The Grafana entrypoint now makes a reader for each backend
(shared/modules/grafana/docker-entrypoint.sh, "The data sources'
credentials").

``grafana-data-sources-read-only`` asks through Grafana, so it tests the
credential Grafana holds, not the one the files describe. What it sends
changes nothing even when the credential could: PostgreSQL and ClickHouse
are asked what the user may do, and InfluxDB gets a write of no rows, which
it refuses before it looks at them when the token only reads.
"""

from __future__ import annotations

import json

from . import dashboard_queries as dq
from .report import CheckResult, Finding, Status, skipped

NAME = "grafana-data-sources-read-only"

_POSTGRES = """
SELECT CASE WHEN r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
         OR pg_has_role('pg_execute_server_program', 'MEMBER')
         OR pg_has_role('pg_write_server_files', 'MEMBER')
         OR has_database_privilege(current_database(), 'CREATE')
         OR has_schema_privilege('public', 'CREATE')
         OR EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
                      AND has_table_privilege(c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE'))
       THEN 'writes' ELSE 'reads' END AS access
FROM pg_roles r WHERE r.rolname = current_user
"""
_CLICKHOUSE = "SELECT if(getSetting('readonly') = 0, 'writes', 'reads') AS access"
_INFLUXDB = """import "array"
array.from(rows: [{_time: now(), _measurement: "doctor", _field: "none", _value: 0.0}])
  |> filter(fn: (r) => false)
  |> to(bucket: %s)
"""
#: InfluxDB's refusal of a token that may not write to the bucket.
_INFLUXDB_READS = "not authorized to write"

#: Data source type -> the Compose service it reads.
SERVICES = {
    "influxdb": "influxdb",
    "postgres": "postgres",
    "grafana-postgresql-datasource": "postgres",
    "grafana-clickhouse-datasource": "clickhouse",
}


def _query(ds: dict) -> dict:
    if ds["type"] == "influxdb":
        bucket = (ds.get("jsonData") or {}).get("defaultBucket") or "smokeping"
        return {"query": _INFLUXDB % json.dumps(bucket)}
    if SERVICES[ds["type"]] == "clickhouse":
        return {"rawSql": _CLICKHOUSE, "format": 1, "queryType": "sql"}
    return {"rawSql": _POSTGRES, "format": "table"}


def _access(ds: dict, status: int, answer) -> tuple[str | None, str]:
    """("reads" | "writes" | None when it cannot be told, the error)."""
    result = ((answer or {}).get("results") or {}).get("A") or {}
    error = str(result.get("error") or "")
    if ds["type"] == "influxdb":
        if _INFLUXDB_READS in error:
            return "reads", ""
        if status == 200 and not error:
            return "writes", ""
    elif status == 200 and not error:
        for frame in result.get("frames") or []:
            for column in (frame.get("data") or {}).get("values") or []:
                if column and column[0] in ("reads", "writes"):
                    return column[0], ""
    return None, " ".join(error.split())[:dq.ERROR_CHARS] or f"HTTP {status}"


def check_data_sources_read_only(repo=None, docker=None, grafana=None,
                                 env_file=None) -> CheckResult:
    """No provisioned data source of the installed Grafana can write."""
    if grafana is None:
        grafana, _, why = dq.connect(repo, docker, env_file)
        if grafana is None:
            return skipped(NAME, why)
    try:
        status, listing = grafana.request("GET", "/api/datasources")
    except (dq.Timeout, dq.Unreachable):
        return skipped(NAME, f"Grafana is not answering at {dq.GRAFANA_URL}")
    if status != 200 or not isinstance(listing, list):
        return skipped(NAME, f"Grafana's data source list answered HTTP {status}")

    findings: list[Finding] = []
    unknown: list[Finding] = []
    read_only: list[str] = []
    for ds in listing:
        # readOnly is Grafana's mark of a provisioned data source; one a
        # person added holds whatever credential they gave it.
        if not ds.get("readOnly") or ds.get("type") not in SERVICES:
            continue
        # A clone provisions both backends' files; the other one's data
        # source has nothing to reach.
        if not docker.container_for_service(SERVICES[ds["type"]]):
            continue
        query = {"refId": "A", "datasource": {"uid": ds["uid"]}, **_query(ds)}
        try:
            status, answer = grafana.request("POST", "/api/ds/query",
                                             {"from": "now-5m", "to": "now", "queries": [query]})
        except (dq.Timeout, dq.Unreachable):
            unknown.append(Finding("no answer through Grafana", where=ds["name"]))
            continue
        access, error = _access(ds, status, answer)
        if access == "reads":
            read_only.append(ds["name"])
        elif access == "writes":
            # PostgreSQL keeps a grant to the role; the other two readers are
            # as Grafana's last start made them.
            granted = (" A right that somebody granted to grafana_reader stays until it is "
                       "revoked." if SERVICES[ds["type"]] == "postgres" else "")
            findings.append(Finding(
                "its credential can write: any Grafana user, a Viewer included, can change "
                "or delete data through it. `smoking-pi upgrade` brings the Grafana image "
                "that makes a read-only one." + granted, where=ds["name"]))
        else:
            findings.append(Finding(
                f"its credential does not work ({error}), so its panels are empty. "
                "`smoking-pi restart grafana` sets it up again. If that is not enough, "
                "`smoking-pi logs grafana` says why. A log that never names read-only "
                "credentials is an older image's: `smoking-pi upgrade`", where=ds["name"]))
    if findings or unknown:
        noun = "problem" if len(findings + unknown) == 1 else "problems"
        return CheckResult(NAME, Status.FAIL if findings else Status.WARN,
                           f"{len(findings + unknown)} {noun}", findings + unknown)
    if not read_only:
        return skipped(NAME, "no provisioned data source with a database running here")
    return CheckResult(NAME, Status.OK, "read only: " + ", ".join(sorted(read_only)))
