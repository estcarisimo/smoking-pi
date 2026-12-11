import targets
from fakes import query_for


def test_one_destination_per_base_name_the_icmp_host_wins():
    q = query_for({"Google_h2": "https://www.google.com/x", "Google": "google.com",
                   "W_a_com_icmp": "a.com", "W_a_com_h1": "a.com"})
    found = targets.wanted(q)
    assert found == {"Google": ("custom", "google.com"), "W_a_com": ("custom", "a.com")}


def test_only_targets_measured_now():
    def query(flux):
        if "schema.tagValues" in flux:
            return [{"_value": "Live"}]
        return [{"target": "Live", "category": "c", "_value": "a.com"},
                {"target": "Gone", "category": "c", "_value": "b.com"}]
    assert targets.wanted(query) == {"Live": ("c", "a.com")}


def test_host_of():
    assert targets.host_of("https://www.x.com:443/a") == "www.x.com"
    assert targets.host_of("8.8.8.8") == "8.8.8.8"
    assert targets.host_of("2001:db8::1") == "2001:db8::1"


def test_queries_name_the_measurements():
    assert '"target_host"' in targets.hosts_flux()
    assert all(f'"{m}"' in targets.active_flux() for m in targets.MEASUREMENTS)


TARGETS = """*** Targets ***
probe = FPing
+ websites
++ Google
host = google.com
++ Google_h2
probe = Curl
host = https://www.google.com/x
+ HTTP
++ W_a_com_h1
host = https://a.com/
@include {cpe}
"""


def write_targets(tmp_path):
    cpe = tmp_path / "CPE_Targets"
    cpe.write_text("+ CPE\n++ CPE_gateway\nhost = 192.0.2.1\n")
    path = tmp_path / "Targets"
    path.write_text(TARGETS.format(cpe=cpe))
    return path


def test_with_no_store_the_targets_file_says_what_to_trace(tmp_path):
    path = write_targets(tmp_path)
    env = {"MEASUREMENT_SINK": "spool", "PATHMETER_TARGETS": str(path)}

    def no_influx(flux):
        raise AssertionError("a probe with no store asked InfluxDB")

    assert targets.wanted(no_influx, env) == {
        "Google": ("topsites", "google.com"), "W_a_com": ("http", "a.com"),
        "CPE_gateway": ("cpe", "192.0.2.1")}


def test_the_targets_file_and_influxdb_agree(tmp_path):
    """What rrd2influx writes as target_host from the same file, read back
    from InfluxDB, gives the same destinations as the file itself."""
    from common.smokeping_targets import parse_targets

    path = write_targets(tmp_path)
    rows = [{"target": n, "category": t["category"], "_value": t["host"]}
            for n, t in parse_targets(str(path)).items()]

    def influx(flux):
        if "schema.tagValues" in flux:
            return [{"_value": r["target"]} for r in rows]
        return rows

    from_file = targets.wanted(None, {"MEASUREMENT_SINK": "spool",
                                      "PATHMETER_TARGETS": str(path)})
    assert targets.wanted(influx, {}) == from_file


def test_a_targets_file_that_is_not_there_is_said(tmp_path, caplog):
    env = {"MEASUREMENT_SINK": "spool", "PATHMETER_TARGETS": str(tmp_path / "nope")}
    assert targets.wanted(None, env) == {}
    assert "nothing to trace" in caplog.text
