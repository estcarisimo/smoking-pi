"""Reading the targets and their pings and loss from InfluxDB."""

from datetime import datetime, timezone

import pytest

import series


def _t(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def test_pings_in_milliseconds_and_loss_in_percent():
    rows = [
        {"_time": _t(600), "_field": "ping1", "_value": 0.0071},
        {"_time": _t(600), "_field": "ping2", "_value": 0.0075},
        {"_time": _t(600), "_field": "loss", "_value": 0.2},
        {"_time": _t(300), "_field": "loss", "_value": 7.0},   # legacy count: clamped
        {"_time": _t(300), "_field": "median", "_value": 0.007},  # not asked for, ignored
        {"_time": _t(300), "_field": "ping3", "_value": None},
    ]
    seen = []
    pings, loss = series.fetch("Google", 0, query=lambda q: seen.append(q) or rows)
    assert list(pings["epoch"]) == [600, 600]
    assert list(pings["values"].round(6)) == [7.1, 7.5]
    assert loss.to_dict("records") == [{"epoch": 300, "loss_pct": 100.0},
                                       {"epoch": 600, "loss_pct": 20.0}]
    assert 'r.target == "Google"' in seen[0]


def test_inside_a_cycle_the_pings_keep_the_databases_field_order():
    """InfluxDB returns one table per field, in lexicographic order (ping1,
    ping10, ping2 .. ping9), and fetch() keeps that order inside a cycle.
    Jitterbug's jitter (rtt[i+1] - rtt[i]) depends on it, and the dashboards'
    jitter chart rebuilds it with sort(columns: ["_time", "_field"]): if this
    order changes, the chart no longer draws what the detector tests."""
    fields = sorted(f"ping{k}" for k in range(1, 11))  # the database's order
    assert fields[:3] == ["ping1", "ping10", "ping2"]
    rows = [{"_time": _t(epoch), "_field": f, "_value": (epoch + int(f[4:])) / 1000.0}
            for f in fields for epoch in (300, 600)]
    pings, _ = series.fetch("UBA", 0, query=lambda q: rows)
    flux_order = sorted(rows, key=lambda r: (r["_time"], r["_field"]))
    assert list(pings["values"].round(6)) == [r["_value"] * 1000.0 for r in flux_order]
    assert list(pings["values"].round(6)[:3]) == [301.0, 310.0, 302.0]


def test_a_quote_in_a_target_name_never_reaches_flux():
    with pytest.raises(ValueError):
        series.fetch('x" or true', 0, query=lambda q: [])


def test_targets_by_category_by_default():
    rows = [{"target": "Google", "category": "topsites"},
            {"target": "W_x_icmp", "category": "dns_wizard"},
            {"target": "CPE_IPv4", "category": "cpe"},
            {"target": "OCA_1", "category": "netflix"}]
    assert series.targets(0, query=lambda q: rows) == [("CPE_IPv4", "cpe"),
                                                        ("Google", "topsites")]


def test_an_explicit_target_list_wins(monkeypatch):
    monkeypatch.setenv("INFERENCE_TARGETS", "OCA_1, Google")
    rows = [{"target": "Google", "category": "topsites"},
            {"target": "NYT", "category": "topsites"},
            {"target": "OCA_1", "category": "netflix"}]
    assert series.targets(0, query=lambda q: rows) == [("Google", "topsites"),
                                                        ("OCA_1", "netflix")]


def test_deaf_bins_are_cached_and_each_read_starts_an_hour_early(tmp_path):
    import bins as cache
    start, now = 1_790_000_100 - 1_790_000_100 % 900, 1_790_000_100 + 7 * 86400
    deaf_bin = start + 900 * 10
    seen = []

    def query(flux):
        seen.append(int(flux.split("range(start: ")[1].split(")")[0]))
        return [{"_time": float(t)} for t in range(deaf_bin, deaf_bin + 900, 10)]

    assert series.deaf_bins(start, now, query, tmp_path) == {deaf_bin}
    assert seen == [start - series.DEAF_LOOKBACK_S]
    assert series.deaf_bins(start, now + 3600, query, tmp_path) == {deaf_bin}
    tail = (now - cache.TAIL_S) // 900 * 900
    assert seen[1] == tail - series.DEAF_LOOKBACK_S


def test_an_unreadable_database_labels_nothing_deaf_and_caches_nothing(tmp_path):
    def query(flux):
        raise RuntimeError("influx away")

    assert series.deaf_bins(0, 86400, query, tmp_path) == set()
    assert not list(tmp_path.iterdir())
