"""A refusal by InfluxDB's query limits reads as one (common/tsdb.py)."""

from common import tsdb


class _ApiException(Exception):
    def __init__(self, body):
        super().__init__("(400) Reason: Bad Request")
        self.body = body


def test_memory_refusal_says_the_range_is_too_large():
    exc = _ApiException('{"code":"invalid","message":"memory allocation limit '
                        'reached: limit 134217728 bytes"}')
    assert tsdb.query_limit_message(exc) == tsdb.QUERY_TOO_LARGE


def test_queue_refusal_says_busy():
    exc = Exception('HTTP response body: {"code":"invalid","message":"queue length exceeded"}')
    assert tsdb.query_limit_message(exc) == tsdb.QUERY_BUSY


def test_other_errors_are_not_refusals():
    assert tsdb.query_limit_message(None) is None
    assert tsdb.query_limit_message(_ApiException('{"message":"compilation failed"}')) is None
    assert tsdb.query_limit_message(TimeoutError("read timed out")) is None
