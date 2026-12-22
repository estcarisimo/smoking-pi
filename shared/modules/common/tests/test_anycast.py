"""The LACeS census lookup: parsing the CSV gzip export, /24 and IPv6
matching, the README's confidence classes, a target's label from several
addresses, and the download's cache and failures. No test downloads: every
fetch is a fake."""

import csv
import gzip
import io
import json

import pytest
from common import anycast

HEADER = ["prefix", "AB", "GCD", "CHAOS", "partial", "backing_prefix", "ASN", "locations"]
SITES = json.dumps([{"id": "1", "city": "Dallas"}, {"id": "2", "city": "Buenos Aires"}])
ROWS = [
    ["1.1.1.0/24", "32", "79", "77", "False", "1.1.1.0/24", "13335", SITES],
    ["45.60.0.0/24", "6", "1", "0", "False", "45.60.0.0/16", "19551", ""],
    ["52.94.236.0/24", "2", "1", "0", "True", "52.94.0.0/16", "16509", "[]"],
    ["8.8.8.0/24", "18", "61", "54", "False", "8.8.8.0/24", "15169", SITES],
]
DISPOSITION = {"Content-Disposition": 'attachment; filename="IPv4-2026-12-21.csv.gz"'}
DAY = 86400.0
NOW = 1_797_897_600.0  # 2026-12-22 00:00 UTC


def export(rows, header=HEADER) -> bytes:
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(header)
    writer.writerows(rows)
    return gzip.compress(text.getvalue().encode())


@pytest.fixture(autouse=True)
def _small_census(monkeypatch):
    monkeypatch.setattr(anycast, "MIN_ROWS", {4: 2, 6: 1})


class Fetch:
    """A fake download: the answers in order, an exception raised."""

    def __init__(self, *answers):
        self.answers, self.urls = list(answers), []

    def __call__(self, url):
        self.urls.append(url)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


def census(tmp_path, fetch, clock=None, **kwargs):
    return anycast.Census(tmp_path, fetch=fetch, clock=clock or Clock(), **kwargs)


@pytest.mark.parametrize("ab,gcd,chaos,expected", [
    (4, 1, 0, anycast.HIGH),            # AB > 3
    (1, 2, 0, anycast.HIGH),            # GCD > 1
    (0, 0, 2, anycast.HIGH),            # CHAOS > 1
    (3, 1, 1, anycast.COMPREHENSIVE),   # AB 2 or 3 alone: comprehensive only
    (2, 0, 0, anycast.COMPREHENSIVE),
    (1, 1, 1, anycast.ABSENT),          # below both filters
])
def test_confidence_follows_the_census_readme(ab, gcd, chaos, expected):
    assert anycast.confidence(ab, gcd, chaos) == expected


def test_parse_reads_every_column():
    rows = anycast.parse(export(ROWS), 4)
    assert rows["1.1.1.0/24"] == [32, 79, 77, False, 2, "13335"]
    assert rows["45.60.0.0/24"] == [6, 1, 0, False, 0, "19551"]   # no locations
    assert rows["52.94.236.0/24"] == [2, 1, 0, True, 0, "16509"]


def test_parse_refuses_what_is_not_the_census(monkeypatch):
    with pytest.raises(ValueError, match="no"):
        anycast.parse(export([["1.1.1.0/24", "1"]], header=["prefix", "AB"]), 4)
    with pytest.raises(ValueError, match="unreadable"):
        anycast.parse(b"not gzip", 4)
    with pytest.raises(ValueError, match="other family"):
        anycast.parse(export(ROWS), 6)
    monkeypatch.setattr(anycast, "MIN_ROWS", {4: 10, 6: 1})
    with pytest.raises(ValueError, match="too small"):
        anycast.parse(export(ROWS), 4)


def test_a_first_download_is_looked_up_by_slash_24(tmp_path):
    fetch = Fetch((export(ROWS), DISPOSITION))
    c = census(tmp_path, fetch, url="https://mirror.example/census/")
    assert c.refresh() and c.date == "2026-12-21"
    assert fetch.urls == ["https://mirror.example/census/IPv4-latest.csv.gz"]
    found = c.lookup("45.60.0.77")
    assert found.prefix == "45.60.0.0/24" and found.ab == 6 and found.confidence == anycast.HIGH
    assert c.lookup("45.60.1.77") is None        # the next /24 is not in the census
    assert c.lookup("2606:4700::1") is None      # the other family
    assert c.lookup("not an address") is None


def test_ipv6_matches_the_longest_census_prefix(tmp_path):
    rows = [["2001:db8::/40", "5", "1", "0", "", "2001:db8::/32", "64500", ""],
            ["2001:db8:1::/48", "2", "1", "0", "", "2001:db8::/32", "64501", ""]]
    header = [h for h in HEADER if h != "partial"]   # IPv6 has no partial column
    rows = [[r[0], r[1], r[2], r[3], r[5], r[6], r[7]] for r in rows]
    c = census(tmp_path, Fetch((export(rows, header), {})), version=6)
    assert c.refresh()
    assert c.lookup("2001:db8:1::5").asn == "64501"   # the /48 inside the /40
    assert c.lookup("2001:db8:2::5").asn == "64500"
    assert c.lookup("1.1.1.1") is None
    assert c.date == "2026-12-22"                    # no date given: the download's day


def test_the_copy_on_disk_is_used_without_a_download(tmp_path):
    clock = Clock()
    census(tmp_path, Fetch((export(ROWS), DISPOSITION)), clock).refresh()
    clock.now += DAY
    again = census(tmp_path, Fetch(), clock)        # a fake that would fail if asked
    assert again.refresh() and again.lookup("1.1.1.1").gcd == 79


def test_a_week_old_copy_is_downloaded_again(tmp_path):
    clock = Clock()
    newer = [["9.9.9.0/24", "20", "40", "30", "False", "9.9.9.0/24", "19281", ""]] + ROWS
    fetch = Fetch((export(ROWS), DISPOSITION),
                  (export(newer), {"Content-Disposition": 'attachment; filename="IPv4-2026-12-28.csv.gz"'}))
    c = census(tmp_path, fetch, clock)
    c.refresh()
    clock.now += 6 * DAY
    assert c.refresh() and len(fetch.urls) == 1    # not due yet
    clock.now += DAY
    assert c.refresh() and c.date == "2026-12-28" and c.lookup("9.9.9.9") is not None


def test_a_failed_download_keeps_the_old_copy_and_waits_an_hour(tmp_path):
    clock = Clock()
    fetch = Fetch((export(ROWS), DISPOSITION), OSError("down"), (b"broken", {}),
                  (export(ROWS), {"Content-Disposition": 'attachment; filename="IPv4-2026-12-29.csv.gz"'}))
    c = census(tmp_path, fetch, clock)
    c.refresh()
    clock.now += 7 * DAY
    assert c.refresh() and c.date == "2026-12-21"   # network down: the old copy answers
    clock.now += 1800
    assert c.refresh() and len(fetch.urls) == 2     # not asked again within the hour
    clock.now += 1800
    assert c.refresh() and c.date == "2026-12-21"   # a broken file is no new copy
    assert c.lookup("1.1.1.1") is not None
    clock.now += 3600
    assert c.refresh() and c.date == "2026-12-29"


def test_no_copy_and_no_download_is_unknown(tmp_path):
    c = census(tmp_path, Fetch(OSError("no route to host")))
    assert not c.refresh()
    assert anycast.label(["1.1.1.1"], c).anycast == anycast.UNKNOWN


def test_turned_off_it_never_downloads(tmp_path):
    fetch = Fetch()
    c = census(tmp_path, fetch, on=False)
    assert not c.refresh() and fetch.urls == []
    assert anycast.label(["1.1.1.1"], c).anycast == anycast.OFF
    assert anycast.label(["1.1.1.1"], None).anycast == anycast.OFF


@pytest.mark.parametrize("value,on", [("", True), ("1", True), ("true", True),
                                      ("false", False), ("0", False), ("Off", False),
                                      ("no", False)])
def test_the_switch_reads_the_usual_spellings(value, on):
    assert anycast.enabled({"ANYCAST_CENSUS": value}) is on


@pytest.fixture
def loaded(tmp_path):
    c = census(tmp_path, Fetch((export(ROWS), DISPOSITION)))
    c.refresh()
    return c


def test_every_address_high_is_high(loaded):
    mark = anycast.label(["1.1.1.1", "8.8.8.8", "1.1.1.1"], loaded)
    assert mark == anycast.Label(anycast.HIGH, "2026-12-21", 2, 2, 32, 79, 77, 2, False)


def test_one_address_comprehensive_only_makes_the_target_comprehensive(loaded):
    mark = anycast.label(["1.1.1.1", "52.94.236.248"], loaded)
    assert mark.anycast == anycast.COMPREHENSIVE and mark.partial and mark.listed == 2


def test_some_addresses_listed_is_mixed(loaded):
    mark = anycast.label(["52.94.236.248", "54.239.28.85"], loaded)
    assert (mark.anycast, mark.addresses, mark.listed, mark.ab) == (anycast.MIXED, 2, 1, 2)


def test_no_address_listed_is_absent(loaded):
    mark = anycast.label(["157.240.1.35", "192.168.1.10"], loaded)
    assert mark == anycast.Label(anycast.ABSENT, "2026-12-21", 2, 0, 0, 0, 0, 0, False)


def test_no_address_is_unknown(loaded):
    assert anycast.label([], loaded).anycast == anycast.UNKNOWN


def test_a_mirror_dates_its_copy_by_last_modified():
    headers = {"Last-Modified": "Sun, 06 Dec 2026 10:00:00 GMT"}
    assert anycast.census_date(headers, NOW) == "2026-12-06"
    assert anycast.census_date({"Last-Modified": "garbage"}, NOW) == "2026-12-22"
    assert anycast.census_date(DISPOSITION | headers, NOW) == "2026-12-21"
