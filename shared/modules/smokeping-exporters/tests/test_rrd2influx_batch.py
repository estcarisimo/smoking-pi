"""rrd2influx writes a cycle in as few requests as BATCH_LINES allows.

The proof that nothing about the data changed: the per-RRD cycle this
replaced is kept below verbatim (``legacy_run_cycle``), both run on the
same RRDs through a real ``WriteApi`` whose HTTP call is captured, and the
line protocol that would have reached InfluxDB is compared line for line.
No rrdtool, no network: ``fetch_rows`` and the POST are both mocked.
"""

import os
import pathlib
import re
import subprocess
import sys

import pytest
from influxdb_client import InfluxDBClient
from influxdb_client.client.write_api import SYNCHRONOUS
from influxdb_client.rest import ApiException
from urllib3.exceptions import NewConnectionError

MODULE_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE_DIR))
sys.path.insert(0, str(MODULE_DIR.parent))

import rrd2influx  # noqa: E402

NOW = 1_700_000_100   # a multiple of 300
RRDS = {
    # path under RRD_DIR: (ds header, pings) -- every measurement and a
    # 5-ping DNS probe, so the per-RRD denominator is exercised too.
    "websites/Google.rrd": ("median loss ping1 ping2 ping3 ping4 ping5 "
                            "ping6 ping7 ping8 ping9 ping10"),
    "websites/Google6.rrd": "median loss ping1 ping2 ping3 ping4 ping5 ping6 ping7 "
                            "ping8 ping9 ping10",
    "DNS_Resolvers/Cloudflare.rrd": "median loss ping1 ping2 ping3 ping4 ping5",
    "HTTP/Google_h2.rrd": "median loss ping1 ping2 ping3",
    "TCP/Google_tcp.rrd": "median loss ping1 ping2 ping3",
    "DNS_Wizard/W_netflix_h3.rrd": "median loss ping1 ping2 ping3",
    "CPE/CPE_IPv4.rrd": ("median loss ping1 ping2 ping3 ping4 ping5 "
                         "ping6 ping7 ping8 ping9 ping10"),
}


def fetch_text(rel: str, start: int, end: int) -> str:
    """rrdtool-fetch-shaped output: a row every 300 s from ``start``, with
    an all-nan in-progress row at the end and values that differ per RRD."""
    header = RRDS[rel]
    names = header.split()
    seed = sum(map(ord, rel))
    lines = [" " * 20 + header, ""]
    ts = (start // 300 + 1) * 300
    while ts <= end:
        if ts == end:
            values = ["nan"] * len(names)
        else:
            values = []
            for i, name in enumerate(names):
                if name == "loss":
                    values.append(f"{(seed + ts // 300) % 3:.10e}")
                elif (seed + i + ts // 300) % 7 == 0:
                    values.append("nan")
                else:
                    values.append(f"{((seed * 31 + i * 7 + ts) % 997) / 1e5:.10e}")
        lines.append(f"{ts}: " + " ".join(values))
        ts += 300
    return "\n".join(lines) + "\n"


@pytest.fixture
def tree(tmp_path, monkeypatch):
    rrd_dir = tmp_path / "rrd"
    for rel in RRDS:
        path = rrd_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        os.utime(path, (NOW, NOW))

    def fake_fetch(path, start, end):
        rel = str(pathlib.Path(path).relative_to(rrd_dir))
        return rrd2influx.parse_fetch_output(fetch_text(rel, start, end))

    monkeypatch.setattr(rrd2influx, "fetch_rows", fake_fetch)
    monkeypatch.setattr(rrd2influx.time, "time", lambda: NOW)
    monkeypatch.setattr(rrd2influx.time, "sleep", lambda s: None)
    # A stable order, so "line for line" means the same thing on every run.
    real_glob = rrd2influx.glob.glob
    monkeypatch.setattr(rrd2influx.glob, "glob",
                        lambda *a, **k: sorted(real_glob(*a, **k)))
    return str(rrd_dir)


class Capture:
    """A real SYNCHRONOUS WriteApi; only the HTTP POST is replaced."""

    def __init__(self, fail=None):
        self.client = InfluxDBClient(url="http://influx.invalid:8086", token="t", org="o")
        self.api = self.client.write_api(write_options=SYNCHRONOUS)
        self.posts = []        # (precision, [lines]) per HTTP request that succeeded
        self.attempts = 0
        self.fail = fail
        self.api._post_write = self._post

    def _post(self, _async_req, bucket, org, body, precision, **kwargs):
        self.attempts += 1
        lines = body.decode().split("\n")
        if self.fail is not None:
            exc = self.fail(lines)
            if exc is not None:
                raise exc
        self.posts.append((precision, lines))

    def lines(self):
        return [line for _, lines in self.posts for line in lines]


# The per-RRD cycle as it was before batching (origin/main 3e51278),
# unchanged but for the name and the write helper it calls.
def legacy_write_with_retry(write_api, bucket, points, retries=3):
    for attempt in range(1, retries + 1):
        try:
            write_api.write(bucket=bucket, record=points)
            return True
        except Exception:
            pass
    return False


def legacy_run_cycle(write_api, bucket, rrd_dir, state, pings):
    now = int(rrd2influx.time.time())
    rrd_files = rrd2influx.glob.glob(os.path.join(rrd_dir, "**", "*.rrd"), recursive=True)
    current = set(rrd_files)
    for stale in [k for k in state if k not in current]:
        del state[stale]
    exported = 0
    for rrd in rrd_files:
        try:
            start = state.get(rrd, now - rrd2influx.FIRST_RUN_LOOKBACK)
            start = max(start, now - rrd2influx.MAX_BACKFILL)
            if rrd in state and not rrd2influx._rrd_changed_since(rrd, state[rrd]):
                continue
            ds_names, rows = rrd2influx.fetch_rows(rrd, start, now)
            step = rrd2influx.step_from_rows(rows)
            rows = [(ts, data) for ts, data in rows if start < ts <= now]
            points, last_ts = rrd2influx.build_points(
                rrd, rows, rrd_dir, rrd2influx.pings_from_ds_names(ds_names, pings), step)
            if not points:
                continue
            if legacy_write_with_retry(write_api, bucket, points):
                state[rrd] = last_ts
                exported += len(points)
        except subprocess.CalledProcessError:
            pass
        except Exception:
            pass
    return exported


class TestSameData:
    @pytest.mark.parametrize("history", [None, "backfill"])
    def test_line_protocol_is_what_the_per_rrd_cycle_sent(self, tree, history):
        """Same lines, same order, same precision, same state -- only the
        number of requests differs. ``backfill`` starts from a state 24 h+
        old, the most a cycle ever re-reads."""
        def initial():
            if history is None:
                return {}
            return {os.path.join(tree, rel): NOW - 30 * 3600 for rel in RRDS}

        before, after = Capture(), Capture()
        state_before, state_after = initial(), initial()
        n_before = legacy_run_cycle(before.api, "b", tree, state_before, 20)
        n_after = rrd2influx.run_cycle(after.api, "b", tree, state_after, 20)

        assert before.lines() and after.lines() == before.lines()
        assert {p for p, _ in after.posts} == {p for p, _ in before.posts} == {"s"}
        assert state_after == state_before
        assert n_after == n_before == len(before.lines())
        assert len(before.posts) == len(RRDS)       # one request per RRD, before
        assert len(after.posts) == 1                # one per cycle, now

    def test_second_cycle_writes_nothing_new(self, tree):
        """The mtime skip still applies: an untouched RRD is not re-read."""
        cap = Capture()
        state = {}
        rrd2influx.run_cycle(cap.api, "b", tree, state, 20)
        cap.posts.clear()
        assert rrd2influx.run_cycle(cap.api, "b", tree, state, 20) == 0
        assert cap.posts == []


class TestChunks:
    def test_chunks_never_split_an_rrd(self, tree, monkeypatch):
        cap = Capture()
        state = {os.path.join(tree, rel): NOW - 3 * 3600 for rel in RRDS}
        rrd2influx.run_cycle(cap.api, "b", tree, state, 20, batch_lines=50)

        per_rrd = {}
        for i, (_, lines) in enumerate(cap.posts):
            for line in lines:
                key = line.split(" ", 1)[0]
                per_rrd.setdefault(key, set()).add(i)
        assert len(cap.posts) > 1
        assert all(len(chunks) == 1 for chunks in per_rrd.values())
        # A chunk passes the limit only when one RRD alone does.
        for _, lines in cap.posts:
            series = {line.split(" ", 1)[0] for line in lines}
            assert len(lines) <= 50 or len(series) == 1

    def test_default_cycle_fits_one_request(self):
        assert rrd2influx.BATCH_LINES == 5000


class TestFailures:
    def test_influx_down_costs_one_retry_run_and_keeps_every_state(self, tree):
        """Before: three attempts per RRD (7 RRDs x 3 s of backoff). Now:
        one request's three attempts, and every RRD is fetched again."""
        def down(lines):
            return NewConnectionError(None, "refused")

        cap = Capture(fail=down)
        state = {os.path.join(tree, rel): NOW - 900 for rel in RRDS}
        before = dict(state)
        assert rrd2influx.run_cycle(cap.api, "b", tree, state, 20) == 0
        assert state == before
        assert cap.attempts == rrd2influx.WRITE_RETRIES

    def test_down_mid_cycle_stops_and_keeps_the_rest(self, tree):
        calls = []

        def second_fails(lines):
            calls.append(len(lines))
            return NewConnectionError(None, "refused") if len(calls) > 1 else None

        cap = Capture(fail=second_fails)
        state = {os.path.join(tree, rel): NOW - 3 * 3600 for rel in RRDS}
        before = dict(state)
        rrd2influx.run_cycle(cap.api, "b", tree, state, 20, batch_lines=50)
        advanced = {k for k in state if state[k] != before[k]}
        written = {re.search(r",target=([^, ]+)", line).group(1) for line in cap.lines()}
        assert advanced and len(advanced) < len(RRDS)
        assert {pathlib.Path(k).stem for k in advanced} == written
        # It stopped: no request after the failing one's retries.
        assert cap.attempts == 1 + rrd2influx.WRITE_RETRIES

    def test_a_rejected_batch_is_isolated_per_rrd(self, tree):
        """One RRD InfluxDB refuses must not hold back the others' state."""
        def bad_cloudflare(lines):
            if any("target=Cloudflare" in line for line in lines):
                return ApiException(status=400, reason="Bad Request")
            return None

        cap = Capture(fail=bad_cloudflare)
        state = {os.path.join(tree, rel): NOW - 900 for rel in RRDS}
        rrd2influx.run_cycle(cap.api, "b", tree, state, 20)
        bad = os.path.join(tree, "DNS_Resolvers/Cloudflare.rrd")
        assert state[bad] == NOW - 900
        assert all(ts > NOW - 900 for k, ts in state.items() if k != bad)
        assert not any("target=Cloudflare" in line for line in cap.lines())

    def test_a_rejection_is_not_retried_with_backoff(self, tree, monkeypatch):
        """One refused request, then one request per RRD: no 1 s + 2 s
        backoff on an answer that cannot change."""
        sleeps = []
        monkeypatch.setattr(rrd2influx.time, "sleep", sleeps.append)

        def bad_cloudflare(lines):
            if any("target=Cloudflare" in line for line in lines):
                return ApiException(status=400, reason="Bad Request")
            return None

        cap = Capture(fail=bad_cloudflare)
        state = {os.path.join(tree, rel): NOW - 900 for rel in RRDS}
        rrd2influx.run_cycle(cap.api, "b", tree, state, 20)
        assert sleeps == []
        assert cap.attempts == 1 + len(RRDS)

    def test_down_during_the_per_rrd_split_stops_it(self, tree):
        """InfluxDB going away mid-split must not cost one timeout per
        remaining RRD; those keep their state and the cycle ends."""
        singles = []

        def split_then_down(lines):
            series = {re.search(r",target=([^, ]+)", line).group(1) for line in lines}
            if len(series) > 1:
                return ApiException(status=400, reason="Bad Request")
            singles.append(series.pop())
            return NewConnectionError(None, "refused") if len(singles) > 2 else None

        cap = Capture(fail=split_then_down)
        state = {os.path.join(tree, rel): NOW - 900 for rel in RRDS}
        rrd2influx.run_cycle(cap.api, "b", tree, state, 20)
        advanced = {pathlib.Path(k).stem for k, ts in state.items() if ts != NOW - 900}
        assert advanced == set(singles[:2])
        assert len(singles) == 3            # stopped at the first network error
        assert cap.attempts == 1 + 3

    @pytest.mark.parametrize("status", [401, 404, 429, 500, 503])
    def test_other_statuses_are_not_retried_per_rrd(self, tree, status):
        cap = Capture(fail=lambda lines: ApiException(status=status, reason="x"))
        state = {os.path.join(tree, rel): NOW - 900 for rel in RRDS}
        before = dict(state)
        rrd2influx.run_cycle(cap.api, "b", tree, state, 20)
        assert state == before
        assert cap.attempts == rrd2influx.WRITE_RETRIES

    def test_rejected_only_for_content_statuses(self):
        assert rrd2influx.rejected(ApiException(status=400))
        assert rrd2influx.rejected(ApiException(status=413))
        assert not rrd2influx.rejected(ApiException(status=401))
        assert not rrd2influx.rejected(OSError("down"))
