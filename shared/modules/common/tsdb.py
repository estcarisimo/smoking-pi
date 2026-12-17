"""InfluxDB 2.x query helpers, shared by every module that reads the TSDB.

Reads the measurements the exporters write:

- ``latency`` / ``dns_latency``: fields ``median`` (seconds) and ``loss``
  (ratio 0-1; legacy points may be packet counts 0..20 -- clamp!), tagged by
  ``target`` / ``category``. Written roughly every 60s per target.
- ``cpe_latency``: ``median``/``min``/``max``/``jitter`` in milliseconds and
  ``loss`` as a PERCENT 0-100, tagged by ``target`` / ``protocol``. One 10 s
  window every ~30 s per target+protocol; what counts as a microcut lives in
  ``common.microcuts``.
- ``wifi_link``: the host's own wireless uplink, tagged ``interface`` and,
  while associated, ``ssid`` / ``bssid``. Levels in dBm (``signal_dbm``,
  ``noise_dbm`` when the driver reports it), PHY rates in Mbit/s
  (``tx_bitrate_mbps``), cumulative counters (``tx_failed``, ``rx_bytes``,
  ``carrier_down_count`` -- take ``derivative``/``increase`` in Flux), and
  ``chan_busy_pct`` already a percentage. Every 10s. Not latency, not loss:
  nothing here goes through ``CLAMP_LOSS_RATIO``.

The two loss units are the reason this is shared rather than copied: a
module that clamps ``cpe_latency`` loss the way it clamps ``latency`` loss
turns 100% into 1%, and the mistake is invisible until someone reads a
graph. See ``CLAMP_LOSS_RATIO``, which applies to the ratio series ONLY.

``DEFAULT_INFLUX_URL`` is loopback because the alerter runs with
``network_mode: host``; bridged services reach InfluxDB by service name. In
practice every compose service sets ``INFLUX_URL`` explicitly, so this
default only applies to tests and ad-hoc runs.

The client is constructed lazily so importing this module never needs
environment variables or network access.
"""

from __future__ import annotations

import os

# The alerter runs with network_mode: host, so InfluxDB is on localhost.
DEFAULT_INFLUX_URL = "http://localhost:8086"
DEFAULT_INFLUX_ORG = "smokeping"
DEFAULT_INFLUX_BUCKET = "smokeping"

_influx_client = None
_spool_api = None  # write_points' spool, with MEASUREMENT_SINK=spool


def influx_bucket() -> str:
    return os.environ.get("INFLUX_BUCKET", DEFAULT_INFLUX_BUCKET)


def _get_query_api():
    """Lazily construct the InfluxDB query API (env is read on first use)."""
    global _influx_client
    if _influx_client is None:
        from influxdb_client import InfluxDBClient

        _influx_client = InfluxDBClient(
            url=os.environ.get("INFLUX_URL", DEFAULT_INFLUX_URL),
            token=os.environ.get("INFLUX_TOKEN", ""),
            org=os.environ.get("INFLUX_ORG", DEFAULT_INFLUX_ORG),
            timeout=60_000,
        )
    return _influx_client.query_api()


def write_points(points: list, bucket: str | None = None) -> None:
    """Write ``influxdb_client.Point`` objects to ``bucket`` (INFLUX_BUCKET
    when None), synchronously.
    Raises on failure: the caller decides whether that costs anything.

    Nearly everything here reads; the exporters write the measurements.
    The writers through this helper are the alerter's incident history
    (``loss_incident``, alerter/incident_history.py), a fleet lead's trace
    requests (alerter/trace_request.py) and pathmeter. With
    ``MEASUREMENT_SINK=spool`` the points go to the spool (common/spool.py)
    instead, as the exporters' do."""
    if not points:
        return
    from common import spool

    if spool.sink() == "spool":
        global _spool_api
        if _spool_api is None:
            _spool_api = spool.write_api(None)
        _spool_api.write(bucket=bucket or influx_bucket(), record=points)
        return
    from influxdb_client.client.write_api import SYNCHRONOUS

    _get_query_api()  # constructs the shared client
    with _influx_client.write_api(write_options=SYNCHRONOUS) as write_api:
        write_api.write(bucket=bucket or influx_bucket(), record=points)


def query_influx(flux: str) -> list[dict]:
    """Run a Flux query and return a flat list of record dicts."""
    tables = _get_query_api().query(flux)
    rows: list[dict] = []
    for table in tables:
        for record in table.records:
            rows.append(dict(record.values))
    return rows


# What InfluxDB's query limits say when they refuse a query (docs/upgrades.md,
# "InfluxDB query limits"). Both come back as HTTP 400 {"code": "invalid"},
# like a Flux syntax error, so only the message tells them apart. The doctor
# keeps the same strings (doctor/influx_limits.py REFUSALS): change both.
QUERY_LIMIT_MEMORY = "memory allocation limit reached"
QUERY_LIMIT_QUEUE = "queue length exceeded"

#: The text a person (or a model) reads instead of a generic failure.
QUERY_TOO_LARGE = (
    "InfluxDB refused this query: the range is too large for this machine's "
    "query limits. Narrow it (fewer hours or days, or one target) and ask again."
)
QUERY_BUSY = (
    "InfluxDB is busy: too many queries are waiting on this machine. "
    "Ask again in a minute."
)


def query_limit_message(exc: BaseException | None) -> str | None:
    """A static explanation when ``exc`` is InfluxDB's query limits refusing.

    None for any other error. The answer is one of the two literals above,
    never the exception's text (which carries the query and the response
    headers): only the choice between them depends on ``exc``.
    """
    if exc is None:
        return None
    text = f"{exc} {getattr(exc, 'body', '') or ''}".lower()
    if QUERY_LIMIT_MEMORY in text:
        return QUERY_TOO_LARGE
    if QUERY_LIMIT_QUEUE in text:
        return QUERY_BUSY
    return None


def flux_str(value: str) -> str:
    """Return ``value`` as a quoted Flux string literal, or raise.

    To prevent Flux injection, values containing double quotes, backslashes,
    or control characters are rejected outright (never escaped).
    """
    if not isinstance(value, str):
        raise ValueError("expected a string")
    if '"' in value or "\\" in value or any(ord(c) < 32 for c in value):
        raise ValueError(
            f"invalid characters in value {value!r}: double quotes, "
            "backslashes, and control characters are not allowed"
        )
    return f'"{value}"'


# Old exporter versions wrote loss as a packet count (0..20); current versions
# write a 0..1 ratio. Clamp so legacy points read as (at most) 100% loss.
# NOTE: apply only to latency/dns_latency loss — cpe_latency loss is a
# percent 0-100 and must NOT be clamped this way.
CLAMP_LOSS_RATIO = (
    "|> map(fn: (r) => ({r with _value: "
    "if r._value > 1.0 then 1.0 "
    "else if r._value < 0.0 then 0.0 "
    "else r._value})) "
)


def clamp_loss_ratio(value: float) -> float:
    """Python-side twin of CLAMP_LOSS_RATIO for raw-point rules."""
    return min(1.0, max(0.0, float(value)))


# The DNS wizard's adopted targets (category dns_wizard) are exploratory:
# many CDNs drop ICMP, so they would read as "down" and page, and they would
# swamp the digest's and the assistant's per-target views. Everything built
# on base_flux leaves them out unless asked; the DNS Wizard dashboard shows
# them.
WIZARD_CATEGORY = "dns_wizard"


def base_flux(measurements: list[str], range_start: str,
              include_wizard: bool = False, range_stop: str | None = None) -> str:
    """Range + measurement filter prefix. ``range_start`` e.g. ``-300s``;
    ``range_stop`` (e.g. an RFC 3339 time) ends it before now."""
    predicate = " or ".join(
        f"r._measurement == {flux_str(m)}" for m in measurements
    )
    if not include_wizard:
        predicate = (f"({predicate}) and (not exists r.category or "
                     f"r.category != {flux_str(WIZARD_CATEGORY)})")
    return (
        f"from(bucket: {flux_str(influx_bucket())}) "
        f"|> range(start: {range_start}"
        + (f", stop: {range_stop}" if range_stop else "") + ") "
        f"|> filter(fn: (r) => {predicate}) "
    )


# How many targets reported in each probe step, per group. This was
# ``group(columns: ["_time", ...]) |> distinct(column: "target") |> count()``
# over every loss point: one Flux table per timestamp, built in memory. On a
# 4 GB Pi at 7 days (PR #550's staging run) that shape took 60 MiB of Flux
# memory and grew influxd by 600 MiB, which it kept. Here the storage engine
# counts each series per step first (the window-aggregate pushdown), then
# two more windowed counts fold series into targets and targets into the
# groups: no table per timestamp. The windows are aligned on the epoch and
# stamped with their start, so a row's ``_time`` floored to ``step_s`` is
# the step the old shape gave. ``base`` must reach the first aggregate with
# no map() in between, or the count is not pushed down.
# The windowed count every stage uses; also how tests recognize this query.
TARGETS_PER_STEP_COUNT = 'fn: count, timeSrc: "_start"'


def targets_per_step_flux(base: str, step_s: int, by: list[str]) -> str:
    """Rows of ``by`` + ``_time`` (a step's start) + ``_value`` (distinct
    targets with at least one point in that step)."""
    window = (f"|> aggregateWindow(every: {int(step_s)}s, "
              f"{TARGETS_PER_STEP_COUNT}, createEmpty: false) ")
    def columns(names: list[str]) -> str:
        return ", ".join(flux_str(c) for c in names)
    return (base + window
            + f"|> group(columns: [{columns([*by, 'target'])}]) " + window
            + f"|> group(columns: [{columns(by)}]) " + window)
