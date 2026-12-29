"""Tests for grafana-data-sources-read-only: Grafana is a fake, nothing
reaches the network."""

from __future__ import annotations

import pytest

from doctor import dashboard_queries as dq
from doctor import data_source_credentials as dsc
from doctor.report import Status

INFLUXDB = {"uid": "influxdb", "name": "InfluxDB", "type": "influxdb", "readOnly": True,
            "jsonData": {"defaultBucket": "smokeping"}}
POSTGRES = {"uid": "postgresql-targets", "name": "PostgreSQL",
            "type": "grafana-postgresql-datasource", "readOnly": True}
CLICKHOUSE = {"uid": "clickhouse", "name": "ClickHouse",
              "type": "grafana-clickhouse-datasource", "readOnly": True}
NO_WRITE = "forbidden: failed to initialize execute state: user not authorized to write"


class FakeDocker:
    def __init__(self, *services):
        self.services = services

    def available(self):
        return True

    def container_for_service(self, service):
        return service if service in self.services else None


class FakeGrafana:
    """``answers``: data source uid -> a value, or an error as Exception."""

    def __init__(self, listing, answers):
        self.listing, self.answers, self.sent = listing, answers, {}

    def request(self, method, path, body=None, timeout=10.0):
        if path == "/api/datasources":
            return 200, self.listing
        query = body["queries"][0]
        uid = query["datasource"]["uid"]
        self.sent[uid] = query
        answer = self.answers[uid]
        if isinstance(answer, dq.Timeout):
            raise answer
        if isinstance(answer, Exception):
            return 400, {"results": {"A": {"error": str(answer)}}}
        values = [[answer]] if answer else []
        return 200, {"results": {"A": {"frames": [{"data": {"values": values}}]}}}


def check(listing, answers, *services):
    grafana = FakeGrafana(listing, answers)
    return dsc.check_data_sources_read_only(
        docker=FakeDocker(*services), grafana=grafana), grafana


def test_readers_are_ok_and_the_backend_that_is_not_here_is_not_asked():
    res, grafana = check([INFLUXDB, POSTGRES, CLICKHOUSE],
                         {"influxdb": Exception(NO_WRITE), "postgresql-targets": "reads"},
                         "influxdb", "postgres")
    assert res.status is Status.OK
    assert res.summary == "read only: InfluxDB, PostgreSQL"
    assert "clickhouse" not in grafana.sent


@pytest.mark.parametrize("ds, answer, service", [
    (INFLUXDB, "", "influxdb"),
    (POSTGRES, "writes", "postgres"),
    (CLICKHOUSE, "writes", "clickhouse"),
])
def test_a_credential_that_writes_fails(ds, answer, service):
    res, _ = check([ds], {ds["uid"]: answer}, service)
    assert res.status is Status.FAIL
    assert res.findings[0].where == ds["name"]
    assert "can write" in res.findings[0].message


def test_a_credential_that_does_not_work_fails_and_says_why():
    res, _ = check([INFLUXDB], {"influxdb": Exception("unauthorized: unauthorized access")},
                   "influxdb")
    assert res.status is Status.FAIL
    assert "does not work (unauthorized: unauthorized access)" in res.findings[0].message
    assert "logs grafana" in res.findings[0].message


@pytest.mark.parametrize("ds, answer, service, says, never", [
    # An old image: only `upgrade` replaces it in every kind of install.
    (INFLUXDB, "", "influxdb", ["`smoking-pi upgrade`"], ["revoked", "smoking-pi up`"]),
    (CLICKHOUSE, "writes", "clickhouse", ["`smoking-pi upgrade`"], ["revoked", "smoking-pi up`"]),
    # PostgreSQL keeps a grant that somebody gave the role.
    (POSTGRES, "writes", "postgres", ["`smoking-pi upgrade`", "stays until it is revoked"],
     ["smoking-pi up`"]),
    (POSTGRES, Exception("password authentication failed"), "postgres",
     ["`smoking-pi restart grafana` sets it up again", "`smoking-pi logs grafana` says why",
      "older image's: `smoking-pi upgrade`"], ["revoked"]),
])
def test_each_failure_names_the_command_that_repairs_it(ds, answer, service, says, never):
    res, _ = check([ds], {ds["uid"]: answer}, service)
    message = res.findings[0].message
    assert all(text in message for text in says)
    assert not any(text in message for text in never)


def test_no_answer_is_a_warning():
    res, _ = check([POSTGRES], {"postgresql-targets": dq.Timeout()}, "postgres")
    assert res.status is Status.WARN


def test_a_data_source_a_person_added_is_theirs():
    res, grafana = check([{**INFLUXDB, "readOnly": False}], {}, "influxdb")
    assert res.status is Status.SKIP
    assert grafana.sent == {}


def test_the_write_influxdb_is_asked_for_has_no_rows():
    _, grafana = check([INFLUXDB], {"influxdb": Exception(NO_WRITE)}, "influxdb")
    flux = grafana.sent["influxdb"]["query"]
    assert flux.index("filter(fn: (r) => false)") < flux.index('to(bucket: "smokeping")')


def test_without_grafana_it_is_skipped():
    res = dsc.check_data_sources_read_only(docker=FakeDocker("influxdb"))
    assert res.status is Status.SKIP
    assert "no Grafana here" in res.summary
