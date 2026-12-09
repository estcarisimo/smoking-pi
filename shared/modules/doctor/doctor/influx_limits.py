"""InfluxDB's query limits, as the stack sets them (docs/upgrades.md).

Shared by the static check (the compose file and the template agree, and
no value the schema accepts can stop influxd from starting) and the live
one (the running influxd has them). The rules below are influxd 2.9's own
(query/control/controller.go, ``Config.validate``): a configuration that
breaks them is refused at start, and InfluxDB stays down.
"""

from __future__ import annotations

# The variable influxd reads -> the setting in the env file that feeds it.
SETTINGS = {
    "INFLUXD_QUERY_MEMORY_BYTES": "INFLUXD_QUERY_MEMORY_BYTES",
    "INFLUXD_QUERY_MAX_MEMORY_BYTES": "INFLUXD_QUERY_MAX_MEMORY_BYTES",
    "INFLUXD_QUERY_CONCURRENCY": "INFLUXD_QUERY_CONCURRENCY",
    "INFLUXD_QUERY_QUEUE_SIZE": "INFLUXD_QUERY_QUEUE_SIZE",
    "GOMEMLIMIT": "INFLUXD_GOMEMLIMIT",
}
# Fixed in the compose file, not a setting: small, so that concurrency x
# initial stays under the total for every value the schema accepts.
INITIAL = "INFLUXD_QUERY_INITIAL_MEMORY_BYTES"

# influxd's variable -> its key in GET /api/v2/config.
CONFIG_KEYS = {
    "INFLUXD_QUERY_MEMORY_BYTES": "query-memory-bytes",
    "INFLUXD_QUERY_MAX_MEMORY_BYTES": "query-max-memory-bytes",
    INITIAL: "query-initial-memory-bytes",
    "INFLUXD_QUERY_CONCURRENCY": "query-concurrency",
    "INFLUXD_QUERY_QUEUE_SIZE": "query-queue-size",
}

# The schema's ceiling on INFLUXD_QUERY_CONCURRENCY (editions/pro/.env.template).
MAX_CONCURRENCY = 16

# What a refused query says (flux's memory allocator; the query
# controller's queue). Both come back as HTTP 400 {"code": "invalid"}.
# The same strings are in common/tsdb.py (QUERY_LIMIT_*), which the doctor
# cannot import: change both together.
REFUSALS = ("memory allocation limit reached", "queue length exceeded")


def is_refusal(message: str) -> bool:
    """Whether an InfluxDB error is one of the query limits refusing."""
    text = (message or "").lower()
    return any(r in text for r in REFUSALS)


def controller_problem(memory: int, max_memory: int, initial: int,
                       concurrency: int, queue: int) -> str | None:
    """Why influxd would refuse this query configuration at start, or None.

    ``memory`` 0 is no per-query limit, ``initial`` 0 is "the per-query
    limit" (influxd's own completion of the two, before it validates).
    influxd does not compare the per-query limit with the total: one above
    the total starts, and the total caps it (the pool cannot give more).
    """
    if memory == 0:
        memory = 2**63 - 1
    if initial == 0:
        initial = memory
    if concurrency < 0:
        return "the concurrency is negative"
    if concurrency == 0:
        if queue:
            return "an unlimited concurrency needs an unlimited queue (0)"
        if max_memory:
            return "a total memory limit needs a limited concurrency"
    elif queue <= 0:
        return "a limited concurrency needs a queue of at least 1"
    if min(memory, initial, max_memory) < 0:
        return "a memory limit is negative"
    if max_memory and concurrency * initial > max_memory:
        return (f"the total memory ({max_memory}) is under concurrency x initial "
                f"reservation ({concurrency} x {initial})")
    return None


def mib(n: int) -> str:
    return "no limit" if n == 0 else f"{n / 2**20:g} MiB"
