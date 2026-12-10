"""Targets reporting per probe step, counted without a table per timestamp
(common/tsdb.py targets_per_step_flux)."""

from common import tsdb

BASE = ('from(bucket: "b") |> range(start: -168h) '
        '|> filter(fn: (r) => r._field == "loss") ')


def test_no_group_by_time_and_no_map_before_the_storage_count():
    # The old shape grouped every loss point by _time: on a 4 GB Pi at
    # 7 days it took 60 MiB of Flux and 600 MiB of influxd (PR #550).
    flux = tsdb.targets_per_step_flux(BASE, 300, ["_measurement", "category"])
    assert '"_time"' not in flux
    assert "distinct(" not in flux
    # The first aggregate follows the filter directly, so the storage
    # engine runs it (a map() in between would keep it in Flux).
    assert flux.startswith(BASE + "|> aggregateWindow(every: 300s, fn: count")
    assert "map(" not in flux


def test_series_fold_into_targets_then_targets_into_the_groups():
    flux = tsdb.targets_per_step_flux(BASE, 600, ["_measurement", "category"])
    assert flux.count('aggregateWindow(every: 600s, fn: count, '
                      'timeSrc: "_start", createEmpty: false)') == 3
    first, second = (flux.index('group(columns: ["_measurement", "category", '
                                '"target"])'),
                     flux.index('group(columns: ["_measurement", "category"]) '))
    assert first < second


def test_without_groups_it_counts_targets_across_everything():
    flux = tsdb.targets_per_step_flux(BASE, 300, [])
    assert 'group(columns: ["target"])' in flux
    assert "group(columns: []) " in flux
