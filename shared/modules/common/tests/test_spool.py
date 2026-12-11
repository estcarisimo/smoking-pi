"""The measurement spool: what goes in comes out in order, and leaves only
when acknowledged. Stdlib only: points are stand-ins with the two members
the spool reads from influxdb_client's Point."""

import threading
from dataclasses import dataclass

import pytest

from common import spool
from common.spool import Spool, SpoolFull, SpoolWriteApi


@dataclass
class FakePoint:
    line: str
    write_precision: str = "s"

    def to_line_protocol(self) -> str:
        return self.line


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "measurements.db")


def lines_in(s: Spool) -> list[str]:
    return [line for b in s.peek(1 << 30) for line in b.body.decode().split("\n")]


def test_points_come_out_as_written_in_order(path):
    api = SpoolWriteApi(Spool(path))
    api.write(bucket="smokeping", record=FakePoint("latency,target=a median=0.01 100"))
    api.write(bucket="smokeping", record=[FakePoint("latency,target=b median=0.02 200"),
                                          FakePoint("latency,target=c loss=0 150")])

    batches = Spool(path).peek(1 << 30)
    assert [b.lines for b in batches] == [1, 2]
    assert [b.first_ts for b in batches] == [100, 150]
    assert lines_in(Spool(path)) == ["latency,target=a median=0.01 100",
                                     "latency,target=b median=0.02 200",
                                     "latency,target=c loss=0 150"]


def test_each_precision_is_its_own_row_with_first_ts_in_seconds(path):
    SpoolWriteApi(Spool(path)).write(bucket="b", record=[
        FakePoint("m x=1 1700000000", "s"),
        FakePoint("m x=2 1700000005000", "ms"),
    ])
    batches = Spool(path).peek(1 << 30)
    assert {(b.precision, b.first_ts) for b in batches} == {("s", 1700000000),
                                                           ("ms", 1700000005)}


def test_a_point_without_a_time_is_stamped_once_at_append(path, monkeypatch):
    monkeypatch.setattr(spool.time, "time_ns", lambda: 1_700_000_000_123_456_789)
    SpoolWriteApi(Spool(path)).write(bucket="b", record=FakePoint('m note="a b"'))

    (batch,) = Spool(path).peek(1 << 30)
    assert batch.precision == "ns"
    assert batch.body == b'm note="a b" 1700000000123456789'
    assert batch.first_ts == 1_700_000_000


def test_records_other_than_points_are_refused(path):
    with pytest.raises(TypeError):
        SpoolWriteApi(Spool(path)).write(bucket="b", record=["m x=1 1"])
    assert Spool(path).stats().batches == 0


def test_rows_survive_a_restart_until_acked(path):
    first = Spool(path)
    SpoolWriteApi(first).write(bucket="b", record=FakePoint("m x=1 10"))
    SpoolWriteApi(first).write(bucket="b", record=FakePoint("m x=2 20"))
    # The process dies without closing anything.
    del first

    again = Spool(path)
    batches = again.peek(1 << 30)
    assert len(batches) == 2
    assert again.ack([batches[0].id]) == 1
    assert again.ack([batches[0].id]) == 0  # acked twice: nothing more happens
    assert lines_in(Spool(path)) == ["m x=2 20"]


def test_peek_is_bounded_by_bytes_but_returns_at_least_one_row(path):
    s = Spool(path)
    for i in range(3):
        SpoolWriteApi(s).write(bucket="b", record=FakePoint(f"m x={i} {i + 1}"))
    assert len(s.peek(1)) == 1
    assert len(s.peek(len(b"m x=0 1") * 2)) == 2


def test_a_full_spool_refuses_writes_nothing_and_counts_it(path):
    s = Spool(path, max_bytes=0)
    with pytest.raises(SpoolFull):
        SpoolWriteApi(s).write(bucket="b", record=[FakePoint("m x=1 1"), FakePoint("m x=2 2")])
    stats = s.stats()
    assert (stats.batches, stats.refused_writes) == (0, 1)
    assert stats.last_refused is not None


def test_a_short_disk_refuses_before_filling_it(path):
    s = Spool(path, min_free=1 << 62)
    with pytest.raises(SpoolFull):
        SpoolWriteApi(s).write(bucket="b", record=FakePoint("m x=1 1"))
    assert s.stats().refused_writes == 1


def test_stats_report_depth_and_age(path, monkeypatch):
    monkeypatch.setattr(spool.time, "time", lambda: 5000.0)
    s = Spool(path)
    assert s.stats().oldest_point is None
    SpoolWriteApi(s).write(bucket="b", record=[FakePoint("m x=1 300"), FakePoint("m x=1 100")])
    stats = s.stats()
    assert (stats.batches, stats.lines, stats.oldest_point, stats.oldest_appended) == (
        1, 2, 100, 5000.0)
    assert stats.bytes > 0


def test_writers_in_parallel_lose_nothing(path):
    def writer(n):
        api = SpoolWriteApi(Spool(path))
        for i in range(50):
            api.write(bucket="b", record=FakePoint(f"m,w={n} x={i} {i + 1}"))

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert Spool(path).stats().lines == 200


def test_the_sink_is_influxdb_unless_told_otherwise(path):
    pytest.importorskip("influxdb_client")

    class Client:
        def write_api(self, write_options):
            return ("influx", write_options)

    assert spool.write_api(Client(), env={})[0] == "influx"
    assert spool.write_api(Client(), env={"MEASUREMENT_SINK": "influxdb"})[0] == "influx"


def test_the_spool_sink_writes_where_spool_path_says(path):
    api = spool.write_api(None, env={"MEASUREMENT_SINK": "spool", "SPOOL_PATH": path})
    api.write(bucket="b", record=FakePoint("m x=1 1"))
    assert Spool(path).stats().lines == 1


def test_the_spool_sink_makes_its_directory(tmp_path):
    path = tmp_path / "spool" / "measurements.db"
    spool.write_api(None, env={"MEASUREMENT_SINK": "spool", "SPOOL_PATH": str(path)})
    assert path.exists()


def test_a_spool_that_cannot_be_written_fails_at_start(tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    with pytest.raises(OSError):
        spool.write_api(None, env={"MEASUREMENT_SINK": "spool",
                                   "SPOOL_PATH": str(blocker / "measurements.db")})


def test_an_unknown_sink_is_an_error_not_a_default():
    with pytest.raises(ValueError):
        spool.write_api(None, env={"MEASUREMENT_SINK": "spol"})


def test_a_kept_value_survives_a_restart(path):
    api = spool.write_api(None, env={"MEASUREMENT_SINK": "spool", "SPOOL_PATH": path})
    spool.remember(api, "wifi_link", {"interface": "wlan0"})
    api.spool.close()
    again = spool.write_api(None, env={"MEASUREMENT_SINK": "spool", "SPOOL_PATH": path})
    assert spool.recall(again, "wifi_link", lambda: "never asked") == {"interface": "wlan0"}
    assert spool.recall(again, "public_ip", lambda: "never asked") is None
    assert again.spool.stats().refused_writes == 0  # state rows are not spool counters


def test_with_influxdb_the_value_is_read_as_before(path):
    class Api:
        pass
    spool.remember(Api(), "wifi_link", {"interface": "wlan0"})  # nothing to keep
    assert spool.recall(Api(), "wifi_link", lambda: {"interface": "eth0"}) == {"interface": "eth0"}


def test_an_unchanged_value_is_not_written_again(path):
    s = Spool(path)
    s.remember("k", {"a": 1})
    db = s._conn()
    before = db.total_changes
    s.remember("k", {"a": 1})
    assert db.total_changes == before
    s.remember("k", {"a": 2})
    assert db.total_changes == before + 1


def test_write_points_goes_to_the_spool_when_told(path, monkeypatch):
    from common import tsdb

    monkeypatch.setenv("MEASUREMENT_SINK", "spool")
    monkeypatch.setenv("SPOOL_PATH", path)
    monkeypatch.setattr(tsdb, "_spool_api", None)
    monkeypatch.setattr(tsdb, "_get_query_api",
                        lambda: pytest.fail("write_points reached InfluxDB"))
    tsdb.write_points([FakePoint("path_trace,target=G hops=9i 1765000000")])
    assert lines_in(Spool(path)) == ["path_trace,target=G hops=9i 1765000000"]


def test_a_damaged_kept_value_reads_as_none(path):
    s = Spool(path)
    with s._conn() as db:
        db.execute("INSERT INTO meta VALUES ('state:k', '{not json')")
    assert s.recall("k") is None


def test_a_dead_letter_leaves_the_order_and_stays_on_disk(path):
    s = Spool(path)
    api = SpoolWriteApi(s)
    for i in (1, 2, 3):
        api.write(bucket="b", record=FakePoint(f"m x={i} {1700000000 + i}"))
    first = s.peek(1)[0]
    assert s.dead_letter([first.id], 400) == 1
    assert [b.body for b in s.peek(1 << 20)] == [b"m x=2 1700000002", b"m x=3 1700000003"]
    st = s.stats()
    assert (st.batches, st.dead_batches, st.dead_lines, st.oldest_dead_point) == (2, 1, 1,
                                                                                  1700000001)
    assert st.pending_bytes == len(b"m x=2 1700000002") * 2
    row = s._conn().execute("SELECT body, status FROM dead").fetchone()
    assert row == (b"m x=1 1700000001", 400)


def test_settle_keeps_only_the_refused_lines_apart(path):
    s = Spool(path)
    api = SpoolWriteApi(s)
    api.write(bucket="b", record=FakePoint("m x=1 1700000001"))
    api.write(bucket="b", record=FakePoint("m x=2 1700003601"))
    ids = [b.id for b in s.peek(1 << 20)]
    s.settle(ids, "s", [(b"m x=2 1700003601", 400)])
    st = s.stats()
    assert (st.batches, st.dead_batches, st.dead_lines, st.dead_hours) == (0, 1, 1, 1)
    assert st.oldest_dead_point == 1700003601
    assert s._conn().execute("SELECT body, status FROM dead").fetchall() == [
        (b"m x=2 1700003601", 400)]


def test_the_writers_and_the_agent_share_the_spool(tmp_path):
    """The writers run as root, the agent that ships and deletes as nobody:
    the file and its folder are writable by both (SQLite gives -wal and
    -shm the file's mode)."""
    import os
    import stat

    from common import spool as spool_mod
    folder = tmp_path / "spool"
    path = folder / "measurements.db"
    s = spool_mod.Spool(str(path))
    s.append({"s": ["m v=1 1"]})
    assert stat.S_IMODE(os.stat(path).st_mode) == spool_mod.SHARED_FILE_MODE
    assert stat.S_IMODE(os.stat(folder).st_mode) == spool_mod.SHARED_DIR_MODE
    s.close()


#: The spool as the release before `fleet.deadletters` wrote it: no `tries`
#: column in either table.
BEFORE_TRIES = """
CREATE TABLE batch (
    id INTEGER PRIMARY KEY AUTOINCREMENT, precision TEXT NOT NULL, lines INTEGER NOT NULL,
    first_ts INTEGER NOT NULL, appended REAL NOT NULL, body BLOB NOT NULL);
CREATE TABLE meta (key TEXT PRIMARY KEY, value);
CREATE TABLE dead (
    id INTEGER PRIMARY KEY, precision TEXT NOT NULL, lines INTEGER NOT NULL,
    first_ts INTEGER NOT NULL, appended REAL NOT NULL, body BLOB NOT NULL,
    status INTEGER NOT NULL, dead_at REAL NOT NULL);
INSERT INTO batch VALUES (1, 's', 1, 1700000000, 1.0, cast('m x=1 1700000000' AS BLOB));
INSERT INTO dead VALUES (7, 's', 1, 1700003601, 1.0, cast('m x=bad 1700003601' AS BLOB), 400, 2.0);
"""


def hour(ts: int) -> int:
    """The start of the UTC hour a point's time falls in."""
    return ts - ts % 3600


def older_spool(path) -> Spool:
    import sqlite3
    db = sqlite3.connect(path)
    db.executescript(BEFORE_TRIES)
    db.commit()
    db.close()
    return Spool(path)


def test_an_older_spool_gains_tries_and_keeps_every_row(path):
    """The column is added in place: the measurements an older agent
    spooled, sent or not, are still there and still in order."""
    s = older_spool(path)
    assert lines_in(s) == ["m x=1 1700000000"]
    st = s.stats()
    assert (st.batches, st.dead_batches, st.dead_lines) == (1, 1, 1)
    # Counted as they would have been had the column always existed: a
    # pending row refused no times, a dead letter refused once.
    assert [g.tries for g in s.dead_groups()] == [1]
    assert s._conn().execute("SELECT tries FROM batch").fetchone() == (0,)
    Spool(path)._conn()  # opened again: the migration does not run twice


def test_a_dead_letter_requeued_goes_back_in_the_order_and_nothing_is_deleted(path):
    s = Spool(path)
    api = SpoolWriteApi(s)
    api.write(bucket="b", record=FakePoint("m x=1 1700000001"))
    api.write(bucket="b", record=FakePoint("m x=2 1700003601"))
    ids = [b.id for b in s.peek(1 << 20)]
    s.settle(ids, "s", [(b"m x=1 1700000001", 400), (b"m x=2 1700003601", 400)])
    assert s.stats().batches == 0
    (lines, size, hours) = s.requeue()
    assert (lines, size) == (2, len(b"m x=1 1700000001") * 2)
    assert hours == [hour(1700000001), hour(1700003601)]
    st = s.stats()
    assert (st.batches, st.lines, st.dead_batches, st.dead_lines) == (2, 2, 0, 0)
    # The same bodies, in the hour order they were refused in.
    assert lines_in(s) == ["m x=1 1700000001", "m x=2 1700003601"]
    assert s.requeue() == (0, 0, [])  # nothing left to move


def test_one_hour_can_be_requeued_and_the_others_stay_dead(path):
    s = Spool(path)
    api = SpoolWriteApi(s)
    for ts in (1700000001, 1700003601, 1700007201):
        api.write(bucket="b", record=FakePoint(f"m x=1 {ts}"))
    ids = [b.id for b in s.peek(1 << 20)]
    s.settle(ids, "s", [(f"m x=1 {ts}".encode(), 400) for ts in (1700000001, 1700003601,
                                                                 1700007201)])
    lines, _size, hours = s.requeue([1700003601 + 59])  # any second in the hour
    assert (lines, hours) == (1, [hour(1700003601)])
    assert lines_in(s) == ["m x=1 1700003601"]
    assert [(g.hour, g.lines) for g in s.dead_groups()] == [(hour(1700000001), 1),
                                                            (hour(1700007201), 1)]


def test_a_requeued_line_refused_again_is_dead_once_more_with_its_tries(path):
    s = Spool(path)
    SpoolWriteApi(s).write(bucket="b", record=FakePoint("m x=bad 1700003601"))
    s.settle([s.peek(1)[0].id], "s", [(b"m x=bad 1700003601", 400)])
    for expected in (2, 3):
        s.requeue()
        s.settle([s.peek(1)[0].id], "s", [(b"m x=bad 1700003601", 422)])
        (group,) = s.dead_groups()
        assert (group.tries, group.status, group.lines) == (expected, 422, 1)
    assert s.stats().dead_lines == 1  # the one line, never a copy of it


def test_dead_groups_are_the_hour_and_the_status_oldest_first(path, monkeypatch):
    monkeypatch.setattr(spool.time, "time", lambda: 9000.0)
    s = Spool(path)
    api = SpoolWriteApi(s)
    lines = ["m x=1 1700003601", "m x=2 1700003602", "m x=3 1700000001"]
    for line in lines:
        api.write(bucket="b", record=FakePoint(line))
    ids = [b.id for b in s.peek(1 << 20)]
    s.settle(ids, "s", [(lines[0].encode(), 400), (lines[1].encode(), 422),
                        (lines[2].encode(), 400)])
    groups = s.dead_groups()
    assert [(g.hour, g.status, g.lines, g.tries) for g in groups] == [
        (hour(1700000001), 400, 1, 1),
        (hour(1700003601), 400, 1, 1), (hour(1700003602), 422, 1, 1)]
    assert [g.held_since for g in groups] == [9000.0] * 3
    assert groups[0].bytes == len(b"m x=3 1700000001")


def test_a_spool_with_no_file_has_no_dead_letters_and_requeues_nothing(tmp_path):
    path = tmp_path / "spool" / "measurements.db"
    s = Spool(str(path))
    assert s.dead_groups() == [] and s.requeue() == (0, 0, [])
    assert not path.exists()


def test_a_spool_no_writer_has_created_yet_is_empty_not_unreadable(tmp_path):
    """The agent can start before the first writer: no file, and a folder
    it may not write to. Reading must not create (or fail to create) it."""
    path = tmp_path / "spool" / "measurements.db"
    s = Spool(str(path))
    assert s.peek(1000) == [] and s.stats().pending_bytes == 0
    assert not path.exists()


def test_dead_letter_never_drops_a_row_whose_id_a_dead_letter_already_has(tmp_path):
    """settle() gives each refused line an id of its own; a batch whose id
    equals one of those must still be kept when it is dead-lettered."""
    s = Spool(str(tmp_path / "m.db"))
    s.append({"ns": ["a v=1 1", "b v=1 2"]})
    first = s.peek(1)[0]
    s.settle([first.id], "ns", [(b"a v=1 1", 400), (b"b v=1 2", 400)])
    s.append({"ns": ["c v=1 3"]})
    s.append({"ns": ["d v=1 4"]})
    taken = {r[0] for r in s._conn().execute("SELECT id FROM dead")}
    rows = s.peek(1 << 20)
    clash = [r.id for r in rows if r.id in taken] or [rows[0].id]
    before = s._conn().execute("SELECT count(*) FROM dead").fetchone()[0]
    assert s.dead_letter(clash, 422) == len(clash)
    assert s._conn().execute("SELECT count(*) FROM dead").fetchone()[0] == before + len(clash)
    assert not {r.id for r in s.peek(1 << 20)} & set(clash)
