"""The chat's tools say "narrow the range" when InfluxDB's query limits
refuse a query, never the exception's text (common/tsdb.py)."""

from app.services import ai_tools


class _LimitRefusal(Exception):
    body = '{"code":"invalid","message":"memory allocation limit reached: limit 134217728 bytes"}'

    def __str__(self):
        return "(400) HTTPHeaderDict({'Authorization': 'Token hunter2'}) " + self.body


def test_a_refused_query_reads_as_too_large(monkeypatch):
    def refused(flux):
        raise _LimitRefusal()

    monkeypatch.setattr(ai_tools, "query_influx", refused)
    out = ai_tools.execute_tool("get_latency_stats", {"hours": 8760})
    assert out == {"error": ai_tools.tsdb.QUERY_TOO_LARGE, "reason": "query_limit"}


def test_any_other_failure_stays_generic(monkeypatch):
    def broken(flux):
        raise RuntimeError("token hunter2")

    monkeypatch.setattr(ai_tools, "query_influx", broken)
    out = ai_tools.execute_tool("get_latency_stats", {"hours": 24})
    assert out == {"error": "Tool 'get_latency_stats' failed; see web-admin log."}
