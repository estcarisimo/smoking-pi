"""The history seed: annotated CSV to line protocol, streamed; windows in
time order with a persisted cursor; pacing; pause, resume, failure."""

import gzip

import pytest
from fakenodeinflux import ADMIN_TOKEN, FakeInflux, FakeStore

from fleet import layout, nodeinflux, protocol, seed, statefile
from fleet.forwarder import Forwarder, Nowhere, Route
from fleet.transport import Tls

WRITE_TOKEN = "SENTINEL-WRITE-TOKEN-7f3e"
ROUTE = Route(targets=("https://lead.example:8443/fleet/store",), tls=Tls(root=None),
              org_id="f1fa537058857594", bucket_id="9270c06460e70461")

RANGE = "2026-11-01T00:00:00Z,2026-11-01T01:00:00Z"


def table(kind: str, tags: dict, rows: list, header: bool = True) -> str:
    """Tables of one schema as InfluxDB 2.9.1 answers a bare ``range`` with the
    ``datatype`` and ``group`` annotations: one table per series and field.
    ``rows``: (table number, time, value, field, measurement, tag values)."""
    head = (f"#datatype,string,long,dateTime:RFC3339,dateTime:RFC3339,dateTime:RFC3339,{kind},"
            f"string,string{',string' * len(tags)}\r\n"
            f"#group,false,false,true,true,false,false,true,true{',true' * len(tags)}\r\n"
            f",result,table,_start,_stop,_time,_value,_field,_measurement"
            f"{''.join(',' + t for t in tags)}\r\n")
    return (head if header else "") + "".join(
        f",_result,{n},{RANGE},{ts},{value},{field},{measurement},{','.join(tags.values())}\r\n"
        for n, ts, value, field, measurement in rows) + "\r\n"


GOOGLE, WLAN = {"target": "Google DNS"}, {"interface": "wlan0"}
T5, T10 = "2026-11-01T00:05:00Z", "2026-11-01T00:10:00.123456789Z"
CSV = (
    table("double", GOOGLE, [(0, T5, "0.0123", "median", "latency"),
                             (0, T10, "0.0125", "median", "latency"),
                             (1, T5, "0", "loss", "latency")])
    + table("long", GOOGLE, [(2, T5, "10", "pings", "latency"),
                             (2, T10, "10", "pings", "latency")])
    + table("string", WLAN, [(3, T5, '"Casa ""Pi"""', "ssid", "wifi link"),
                             (4, T5, "", "error", "wifi link")])
    + table("boolean", WLAN, [(5, T5, "true", "up", "wifi link")])
    + table("unsignedLong", WLAN, [(6, T5, "42", "rx", "wifi link")])
)


def encoded(text: str) -> list[str]:
    return list(seed.to_line_protocol(seed.lines_of(iter([text.encode()]))))


def test_rfc3339_to_nanoseconds_is_exact():
    assert seed.rfc3339_ns("1970-01-01T00:00:01Z") == 1_000_000_000
    assert seed.rfc3339_ns("1970-01-01T00:00:01.5Z") == 1_500_000_000
    assert seed.rfc3339_ns("2026-11-01T00:10:00.123456789Z") % 10**9 == 123456789
    with pytest.raises(ValueError):
        seed.rfc3339_ns("yesterday")


def test_annotated_csv_becomes_one_line_per_point_types_kept():
    t0 = seed.rfc3339_ns(T5)
    assert encoded(CSV) == [
        f"latency,target=Google\\ DNS median=0.0123,loss=0,pings=10i {t0}\n",
        f"latency,target=Google\\ DNS median=0.0125,pings=10i {seed.rfc3339_ns(T10)}\n",
        f'wifi\\ link,interface=wlan0 ssid="Casa \\"Pi\\"",error="",up=true,rx=42u {t0}\n',
    ]


def test_a_backslash_in_a_tag_is_the_same_tag_in_the_copy():
    """InfluxDB 2.9.1 reads a backslash in a tag, a field key or a measurement
    as itself: doubled, it would be another series."""
    assert encoded(table("string", {"host": "a\\b"}, [(0, T5, "c\\d", "f\\g", "m\\n")])) == [
        f'm\\n,host=a\\b f\\g="c\\\\d" {seed.rfc3339_ns(T5)}\n']


def test_an_hour_larger_than_what_is_held_goes_out_whole(monkeypatch):
    monkeypatch.setattr(seed, "HELD_VALUES", 2)
    t0, t1 = seed.rfc3339_ns(T5), seed.rfc3339_ns(T10)
    assert encoded(CSV)[:3] == [f"latency,target=Google\\ DNS median=0.0123 {t0}\n",
                                f"latency,target=Google\\ DNS median=0.0125 {t1}\n",
                                f"latency,target=Google\\ DNS loss=0,pings=10i {t0}\n"]


def test_a_query_that_fails_after_it_began_is_never_a_shorter_hour():
    failed = "#datatype,string,string\r\n#group,true,true\r\n,error,reference\r\n,oom,897\r\n"
    with pytest.raises(seed.QueryFailed):
        encoded(CSV + failed)


def test_utf8_split_across_chunks_is_decoded_whole():
    data = "café\nnaïve\n".encode()
    chunks = [data[i:i + 1] for i in range(len(data))]
    assert list(seed.lines_of(iter(chunks))) == ["café\n", "naïve\n"]


def test_the_query_is_one_window_read_as_it_is_stored():
    assert seed.flux("smokeping", "2026-11-01T00:00:00Z", "2026-11-01T01:00:00Z") == (
        'from(bucket: "smokeping") |> range(start: 2026-11-01T00:00:00Z, '
        'stop: 2026-11-01T01:00:00Z)')


# -- the job --------------------------------------------------------------------------


@pytest.fixture
def paths(tmp_path):
    p = layout.node_paths(tmp_path / "state")
    statefile.write_bytes(p.store_token, WRITE_TOKEN.encode(), 0o600)
    return p


def make(paths, db, route=ROUTE, store=None, sleeps=None, max_rate=1 << 20):
    store = store or FakeStore()
    fw = Forwarder(lambda: route, store)
    ix = nodeinflux.Influx("http://influxdb:8086", protocol.Secret(ADMIN_TOKEN), "smokeping",
                       "smokeping", db)
    sleeps = sleeps if sleeps is not None else []
    s = seed.Seeder(paths, ix, fw, max_rate, sleep=lambda t: sleeps.append(t) and False)
    return s, store, sleeps


def start(s, since="2026-11-01T00:00:00Z", until="2026-11-01T03:00:00Z", rate=4096, id="s1"):
    return s.request(protocol.StartSeed(id=id, since=since, until=until,
                                        max_bytes_per_second=rate))


def test_windows_run_in_time_order_through_the_forwarder_and_finish(paths):
    db = FakeInflux(query_chunks=[[CSV.encode()], [], [CSV.encode()[:40], CSV.encode()[40:]]])
    s, store, sleeps = make(paths, db)
    start(s)
    assert s.progress().state == "pending"
    while s.step() == 0.0:
        pass
    assert [q.split("range(")[1].split(")")[0] for q in db.queries] == [
        "start: 2026-11-01T00:00:00Z, stop: 2026-11-01T01:00:00Z",
        "start: 2026-11-01T01:00:00Z, stop: 2026-11-01T02:00:00Z",
        "start: 2026-11-01T02:00:00Z, stop: 2026-11-01T03:00:00Z"]
    assert len(store.sent) == 2  # the empty window sends nothing
    sent = store.sent[0]
    assert sent.header("Authorization") == "Token " + WRITE_TOKEN
    assert sent.header("Content-Encoding") == "gzip"
    assert sent.request_line[1].endswith("&precision=ns")
    assert gzip.decompress(sent.body).decode().count("\n") == 3
    p = s.progress()
    assert p.state == "done" and p.cursor == "2026-11-01T03:00:00Z"
    assert p.bytes_sent == sum(len(x.body) for x in store.sent)
    assert statefile.read_object(paths.seed)["state"] == "done"
    protocol.decode(protocol.SeedProgress, protocol.encode(p))


def test_the_response_is_read_in_pieces_never_whole(paths, monkeypatch):
    monkeypatch.setattr(seed, "BATCH_RAW_BYTES", 100)
    many = CSV.encode()
    db = FakeInflux(query_chunks=[[many[i:i + 50] for i in range(0, len(many), 50)]])
    s, store, _ = make(paths, db)
    start(s, until="2026-11-01T01:00:00Z")
    s.step()
    assert len(store.sent) == 2  # 100-byte batches: two posts for three lines
    (resp,) = db.query_resps
    assert resp.reads and all(n == seed.READ_BYTES for n in resp.reads)
    assert resp.closed


def test_pacing_waits_as_long_as_the_bytes_take_at_the_rate(paths):
    db = FakeInflux(query_chunks=[[CSV.encode()]])
    sleeps = []
    s, store, _ = make(paths, db, sleeps=sleeps, max_rate=2048)
    start(s, until="2026-11-01T01:00:00Z", rate=1 << 20)  # the node's own limit wins
    s.step()
    assert sleeps == [len(store.sent[0].body) / 2048]


def test_a_restart_resumes_from_the_recorded_window(paths):
    db = FakeInflux(query_chunks=[[CSV.encode()]])
    s, _, _ = make(paths, db)
    start(s)
    s.step()
    assert statefile.read_object(paths.seed)["cursor"] == "2026-11-01T01:00:00Z"
    db2 = FakeInflux(query_chunks=[[], []])
    s2, _, _ = make(paths, db2)  # a new process
    assert s2.progress().cursor == "2026-11-01T01:00:00Z"
    while s2.step() == 0.0:
        pass
    assert "start: 2026-11-01T01:00:00Z" in db2.queries[0]
    assert s2.progress().state == "done"


def test_the_same_range_again_keeps_progress_a_new_one_starts_over(paths):
    s, _, _ = make(paths, FakeInflux(query_chunks=[[CSV.encode()]]))
    start(s)
    s.step()
    start(s, id="s2")
    assert s.progress().cursor == "2026-11-01T01:00:00Z"
    start(s, since="2026-10-01T00:00:00Z", id="s3")
    assert s.progress().cursor is None and s.progress().state == "pending"


def test_no_store_pauses_and_an_unreachable_store_pauses_never_failing(paths):
    db = FakeInflux(query_chunks=[[CSV.encode()]] * 40)
    s, _, _ = make(paths, db, route=Nowhere("the lead has named no store"))
    start(s)
    assert s.step() == seed.RETRY_SECONDS and s.progress().state == "pending"
    s, store, _ = make(paths, db, store=FakeStore(down=set(ROUTE.targets)))
    for _ in range(seed.MAX_TRANSIENT + 5):
        s.step()
    assert s.progress().state == "paused" and s.progress().cursor is None


def test_a_store_asking_to_wait_is_honored(paths):
    db = FakeInflux(query_chunks=[[CSV.encode()]])
    s, _, _ = make(paths, db, store=FakeStore(status=429, headers={"Retry-After": "120"}))
    start(s)
    assert s.step() == 120.0 and s.progress().state == "paused"


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_token_or_bucket_refusal_fails_the_seed_with_an_error_id(paths, caplog, status):
    db = FakeInflux(query_chunks=[[CSV.encode()]])
    s, _, _ = make(paths, db, store=FakeStore(status=status))
    start(s)
    s.step()
    p = s.progress()
    assert p.state == "failed" and p.error_id and p.error_id in caplog.text
    assert s.step() == 3600.0  # a failed seed waits for a new start_seed


@pytest.mark.parametrize("status", [400, 422])
def test_rejected_points_are_skipped_counted_and_the_copy_goes_on(paths, caplog, status):
    db = FakeInflux(query_chunks=[[CSV.encode()], [CSV.encode()]])
    s, store, _ = make(paths, db, store=FakeStore(status=status))
    start(s, until="2026-11-01T02:00:00Z")
    while s.step() == 0.0:
        pass
    assert s.progress().state == "done" and s.facts()["rejected_batches"] == 2
    assert "error id" in caplog.text and len(store.sent) == 2


def test_repeated_store_errors_end_in_failed(paths):
    db = FakeInflux(query_chunks=[[CSV.encode()]] * (seed.MAX_TRANSIENT + 1))
    s, _, _ = make(paths, db, store=FakeStore(status=500))
    start(s)
    for _ in range(seed.MAX_TRANSIENT):
        s.step()
    assert s.progress().state == "failed"


def test_a_query_that_failed_midway_is_asked_again(paths):
    failed = ("\r\n#datatype,string,string\r\n#group,true,true\r\n,error,reference\r\n"
              ",oom,897\r\n")
    s, store, _ = make(paths, FakeInflux(query_chunks=[[CSV.encode(), failed.encode()],
                                                       [CSV.encode()]]))
    start(s, until="2026-11-01T01:00:00Z")
    s.step()
    assert s.progress().cursor is None and store.sent == []
    s.step()
    assert s.progress().cursor == "2026-11-01T01:00:00Z" and len(store.sent) == 1


def test_influxdb_refusing_the_query_fails_it_not_answering_pauses_it(paths):
    s, _, _ = make(paths, FakeInflux(down=True))
    start(s)
    s.step()
    assert s.progress().state == "paused"
    s, _, _ = make(paths, FakeInflux(fail={("POST", "/api/v2/query"): 400}))
    start(s, id="other", since="2026-10-01T00:00:00Z")
    s.step()
    assert s.progress().state == "failed"


def test_the_seed_file_and_the_progress_hold_no_token(paths):
    s, _, _ = make(paths, FakeInflux(query_chunks=[[CSV.encode()]]))
    start(s)
    s.step()
    text = paths.seed.read_text() + repr(s.facts()) + repr(s.progress())
    assert WRITE_TOKEN not in text and ADMIN_TOKEN not in text


def test_a_busy_store_without_retry_after_backs_off_and_never_fails(paths):
    db = FakeInflux(query_chunks=[[CSV.encode()]] * 20)
    s, _, _ = make(paths, db, store=FakeStore(status=503))
    start(s)
    delays = [s.step() for _ in range(8)]
    assert delays == [60.0, 120.0, 240.0, 480.0, 900.0, 900.0, 900.0, 900.0]
    assert s.progress().state == "paused"


def test_batches_stay_far_under_the_store_routes_cap(paths, monkeypatch):
    rows = "".join(table("double", {"target": f"t{i}"},
                         [(i, f"2026-11-01T00:{m:02d}:{sec:02d}Z", "0.0123", "median", "latency")
                          for m in range(60) for sec in (0, 30)]) for i in range(200))
    db = FakeInflux(query_chunks=[[rows.encode()]])
    s, store, _ = make(paths, db)
    start(s, until="2026-11-01T01:00:00Z")
    s.step()
    assert len(store.sent) >= 2
    for sent in store.sent:
        raw = gzip.decompress(sent.body)
        assert len(raw) < seed.BATCH_RAW_BYTES + 200
        assert len(sent.body) < protocol.MAX_STORE_BODY_BYTES // 16
