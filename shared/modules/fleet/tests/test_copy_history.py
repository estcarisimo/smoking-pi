"""The history one lead copies from another (fleet/copyhistory.py), with two
real leads, a probe with no store, one that keeps its own, and a revoked one
(tests/movekit.py). Every hour is compared with the lead it came from."""

import json
import math
import shutil
from dataclasses import replace
from types import SimpleNamespace

import pytest
from leadkit import LEAD_URL, NODE, NODE2
from movekit import HOUR, NODE3, THIRD_URL, FullHome
from test_standby import STANDBY_URL, Wsgi

from fleet import admin, copyhistory, directory
from fleet.admin import Refusal
from fleet.copyhistory import Term
from fleet.transport import TransportError

BUCKETS = [f"node-{NODE}", f"node-{NODE2}", f"node-{NODE3}", "fleet"]


def moved(tmp_path, **kw) -> FullHome:
    """30 hours on the first lead, the move, 3 hours on the new one."""
    home = FullHome(tmp_path, **kw)
    home.measure(hours=30)
    home.moved_at = home.clock()
    home.move(STANDBY_URL)
    home.measure(hours=3)
    home.report(STANDBY_URL)
    home.share()
    return home


@pytest.fixture
def home(tmp_path):
    return moved(tmp_path)


def assert_all_here(home):
    """Hour by hour, and point by point."""
    old, new = home.fakes[LEAD_URL], home.fakes[STANDBY_URL]
    for name in BUCKETS:
        there = home.counts(LEAD_URL, name)
        here = home.counts(STANDBY_URL, name)
        assert len(there) >= 20 and all(here[hour] >= n for hour, n in there.items())
        # The hour of the move is the only one both leads hold.
        both = int(home.moved_at) // HOUR * HOUR
        assert {h: n for h, n in here.items() if h < both} == \
            {h: n for h, n in there.items() if h < both}
        assert old.points[name].items() <= new.points[name].items()


def test_the_whole_history_comes_over_and_the_record_closes(home):
    before = home.view(STANDBY_URL)
    assert ", history here starts " in directory.data_text(before)
    held = {name: dict(points) for name, points in home.fakes[LEAD_URL].points.items()}
    copy, said = home.copier()
    assert copy.run() is True
    assert_all_here(home)
    # Nothing on the old lead changed: not a point, not a bucket.
    assert home.fakes[LEAD_URL].points == held
    view = home.view(STANDBY_URL)
    assert view["history"] is None and directory.data_text(view) == "replicating"
    assert "History not here" not in admin.nodes_text([view], home.clock())
    # The revoked probe's bucket is one this lead knows, and can delete.
    assert home.view(STANDBY_URL, NODE3)["data"]["state"] == "closed"
    assert said[-1].endswith("FLEET_LEAD_SHARE_HISTORY false")


def test_after_the_copy_the_probe_reports_as_before(home):
    copy, _ = home.copier()
    copy.run()
    assert home.agent.data_report()["reconcile"]["starts_late"] is True
    home.measure(hours=2)
    view = home.view(STANDBY_URL)
    assert view["history"] is None and view["data"]["state"] == "replicating"
    assert directory.verified_through(view) is not None
    assert home.agent.data_report()["reconcile"]["starts_late"] is False


def test_a_lead_that_is_a_standby_again_is_copied_from_as_well(home):
    home.leads[LEAD_URL].lead.role = "standby"
    copy, _ = home.copier()
    assert copy.run() is True
    assert_all_here(home)
    assert home.view(STANDBY_URL)["history"] is None


class Killed(BaseException):
    pass


@pytest.mark.parametrize("where", ["count", "points", "write", "record"])
def test_a_copy_killed_anywhere_goes_on_from_there(home, where):
    copy, _ = home.copier()
    target, name = {"count": (copy.remote, "count"), "points": (copy.remote, "points"),
                    "write": (copy.writer, "write_packed"),
                    "record": (copy.ledger, "record")}[where]
    step, calls = getattr(target, name), []

    def killed(*args, **kwargs):
        calls.append(args)
        if len(calls) == 25:
            raise Killed()
        return step(*args, **kwargs)

    setattr(target, name, killed)
    with pytest.raises(Killed):
        copy.run()
    assert home.view(STANDBY_URL)["history"] is not None  # closed only by a whole copy
    done = {(b, h) for b in copy.ledger.buckets() for h in copy.ledger.hours(b)}
    read = home.fakes[LEAD_URL].read
    assert len(done) == 24
    read.clear()
    again, _ = home.copier()
    assert again.run() is True
    assert not done & set(read)  # an hour that was done is not read again
    assert_all_here(home)
    assert home.view(STANDBY_URL)["history"] is None


def test_a_copy_before_the_move_leaves_only_what_changed_since(tmp_path):
    home = FullHome(tmp_path)
    home.measure(hours=30)
    home.share()
    copy, said = home.copier()
    assert copy.run() is True and "run this again after the move" in said[-1]
    old = home.fakes[LEAD_URL]
    # The hour under way is not copied: it is not over.
    assert max(home.counts(STANDBY_URL, f"node-{NODE}")) < home.clock() - HOUR
    # Then an old point arrives late, and the role moves.
    late = max(home.counts(LEAD_URL, f"node-{NODE2}")) - 5 * HOUR
    old.put(f"node-{NODE2}", f"latency,target=late loss=0 {late + 7}\n", "s")
    home.measure(hours=2)
    home.moved_at = home.clock()
    home.move(STANDBY_URL)
    home.measure(hours=3)
    home.report(STANDBY_URL)
    assert home.view(STANDBY_URL)["history"] is not None
    old.read.clear()
    copy, _ = home.copier()
    assert copy.run() is True
    assert (f"node-{NODE2}", late) in old.read and len(old.read) <= 6
    assert_all_here(home)
    assert home.view(STANDBY_URL)["history"] is None


def test_an_hour_that_does_not_arrive_keeps_the_record_open(home):
    copy, said = home.copier()
    new, put = home.fakes[STANDBY_URL], home.fakes[STANDBY_URL].put
    lost = sorted(home.counts(LEAD_URL, f"node-{NODE}"))[4]

    def put_but_one(name, text, precision="ns"):
        at = int(text.splitlines()[0].rsplit(" ", 1)[1]) // 10**9
        return at // HOUR * HOUR == lost or put(name, text, precision)

    new.put = put_but_one
    assert copy.run() is False
    assert "NOT COPIED: 1 hours, the first Kitchen Pi" in said[-1]
    assert home.view(STANDBY_URL)["history"] is not None
    new.put = put
    copy, _ = home.copier()
    home.fakes[LEAD_URL].read.clear()
    assert copy.run() is True
    assert home.fakes[LEAD_URL].read == [(f"node-{NODE}", lost)]
    assert home.view(STANDBY_URL)["history"] is None
    assert_all_here(home)


def test_a_probe_that_did_not_report_yet_is_said_and_closed_by_another_run(tmp_path):
    home = FullHome(tmp_path)
    home.measure(hours=30)
    home.move(STANDBY_URL)
    home.share()
    copy, said = home.copier()
    assert copy.run() is True
    assert any("Kitchen Pi" in text and "no report to this lead" in text for text in said)
    home.measure(hours=1)
    assert home.view(STANDBY_URL)["history"] is not None
    copy, said = home.copier()
    home.fakes[LEAD_URL].read.clear()
    assert copy.run() is True and home.fakes[LEAD_URL].read == []
    assert home.view(STANDBY_URL)["history"] is None


def test_hours_copied_to_a_bucket_that_was_deleted_are_copied_again(home):
    copy, _ = home.copier()
    copy.run()
    service = home.leads[STANDBY_URL]
    assert service.store.delete_data(NODE3) == "deleted"
    home.fakes[STANDBY_URL].points.pop(f"node-{NODE3}")
    copy, _ = home.copier()
    copy.run()
    assert_all_here(home)


def test_this_pis_own_measurements_are_not_copied(home):
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    assert f"node-{NODE2}" not in home.fakes[STANDBY_URL].points
    assert any("this Pi's own measurements" in text for text in said)


# -- refusals -------------------------------------------------------------------------


def refused(home, **kw) -> str:
    copy, _ = home.copier(**kw)
    writes = {name: len(points) for name, points in home.fakes[STANDBY_URL].points.items()}
    with pytest.raises(Refusal) as err:
        copy.run()
    assert writes == {name: len(p) for name, p in home.fakes[STANDBY_URL].points.items()}
    return str(err.value)


def test_a_lead_that_does_not_share_says_what_to_run_there(home):
    home.leads[LEAD_URL].shares_history = False
    assert "sudo smoking-pi config set FLEET_LEAD_SHARE_HISTORY true" in refused(home)


def test_a_lead_of_an_older_release_is_asked_to_upgrade(home):
    for route in [r for r in home.leads[LEAD_URL].routes if "/history" in r[1]]:
        del home.leads[LEAD_URL].routes[route]
    assert "older release" in refused(home)


def test_a_retention_that_would_delete_the_copy_is_refused(home):
    assert "FLEET_STORE_RETENTION_DAYS=1 on this Pi would delete" in refused(
        home, env={"FLEET_STORE_RETENTION_DAYS": "1"})


def test_a_retention_left_on_the_bucket_goes_by_the_setting(home):
    new = home.fakes[STANDBY_URL]
    new.send("POST", "/api/v2/buckets", {
        "orgID": home.leads[STANDBY_URL].store.org_id(), "name": f"node-{NODE3}",
        "retentionRules": [{"type": "expire", "everySeconds": 86400}]})
    copy, _ = home.copier()
    assert copy.run() is True
    assert_all_here(home)


def test_a_disk_too_small_is_refused_and_one_that_fills_stops_the_copy(home, monkeypatch):
    free = [copyhistory.RESERVE_BYTES]
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=free[0]))
    assert "Nothing was copied" in refused(home)
    free[0] = 10 * copyhistory.RESERVE_BYTES
    copy, _ = home.copier()
    hour = copy._hour

    def fills(*args):
        hour(*args)
        free[0] = copyhistory.RESERVE_BYTES - 1

    copy._hour = fills
    with pytest.raises(Refusal, match="Stopped: less than"):
        copy.run()
    assert sum(len(copy.ledger.hours(b)) for b in copy.ledger.buckets()) == 1


def test_clickhouse_here_is_refused(home):
    assert "ClickHouse" in refused(home, env={"TSDB_TYPE": "clickhouse"})


def test_a_lead_that_never_led_has_nothing_to_copy_from(tmp_path):
    home = FullHome(tmp_path)
    with pytest.raises(Refusal, match="--from LEAD"):
        home.copier(to=LEAD_URL)


def test_a_failed_hour_that_the_other_lead_deleted_is_gone_and_blocks_nothing(home):
    copy, _ = home.copier()
    new, put = home.fakes[STANDBY_URL], home.fakes[STANDBY_URL].put
    old = home.fakes[LEAD_URL].points[f"node-{NODE}"]
    lost = sorted(home.counts(LEAD_URL, f"node-{NODE}"))[4]
    new.put = lambda name, text, precision="ns": (
        int(text.splitlines()[0].rsplit(" ", 1)[1]) // 10**9 // HOUR * HOUR == lost
        or put(name, text, precision))
    assert copy.run() is False
    new.put = put
    for key in [k for k in old if k[3] // 10**9 < lost + HOUR]:
        del old[key]
    for _run in range(2):
        copy, said = home.copier()
        assert copy.run() is True
        assert any("NOT HERE" in text and "1 hours, the first Kitchen Pi" in text for text in said)
    assert gaps(home, STANDBY_URL) == [[lost, lost + HOUR]]
    line = next(line for line in copyhistory.status_text(home.paths[STANDBY_URL]).splitlines()
                if line.startswith("Kitchen Pi"))
    assert line.split()[-2:] == ["0", "1"]


def test_hours_deleted_there_before_a_stopped_copy_came_to_them_are_gone(home):
    copy, _ = home.copier()
    hour, done = copy._hour, []

    def stops(name, *args):
        if name == f"node-{NODE}":
            done.append(args)
            if len(done) > 3:
                raise Refusal("stopped")
        hour(name, *args)

    copy._hour = stops
    with pytest.raises(Refusal, match="stopped"):
        copy.run()
    old = home.fakes[LEAD_URL].points[f"node-{NODE}"]
    kept = sorted(home.counts(LEAD_URL, f"node-{NODE}"))[6]
    for key in [k for k in old if k[3] // 10**9 < kept]:
        del old[key]
    copy, said = home.copier()
    assert copy.run() is True and any("NOT HERE" in text and "3 hours" in text for text in said)
    assert gaps(home, STANDBY_URL) == [[kept - 3 * HOUR, kept]]


def test_data_deleted_there_during_the_copy_is_not_called_an_older_release(home):
    copy, _ = home.copier()
    count, old = copy.remote.count, home.leads[LEAD_URL].store

    def deletes(name, hour):
        if name == f"node-{NODE3}" and copy.ledger.hours(name):
            old.delete_data(NODE3, frozen=True)
        return count(name, hour)

    copy.remote.count = deletes
    with pytest.raises(Refusal, match="data was deleted on.*Run this again") as err:
        copy.run()
    assert "release" not in str(err.value)
    copy, _ = home.copier()
    assert copy.run() is True
    line = next(line for line in copyhistory.status_text(home.paths[STANDBY_URL]).splitlines()
                if line.startswith("Shed"))
    assert line.split()[-1] == "19"


# -- waiting --------------------------------------------------------------------------


class Flaky(Wsgi):
    """The other lead, away for ``away`` requests from the ``at``-th on."""

    def __init__(self, at, away, **leads):
        super().__init__(**leads)
        self.at, self.away, self.asked = at, away, 0

    def request(self, *args):
        self.asked += 1
        if self.at <= self.asked < self.at + self.away:
            raise TransportError("refused")
        return super().request(*args)


def test_a_lead_that_restarts_is_waited_for_and_one_that_is_gone_is_not(home):
    slept = []
    copy, _ = home.copier(sleep=slept.append,
                          transport=Flaky(40, 3, **{LEAD_URL: home.leads[LEAD_URL]}))
    assert copy.run() is True and sum(slept) == 90
    assert_all_here(home)
    home.paths[STANDBY_URL].history_copy.unlink()
    slept.clear()
    copy, _ = home.copier(sleep=slept.append,
                          transport=Flaky(40, 10**6, **{LEAD_URL: home.leads[LEAD_URL]}))
    with pytest.raises(Refusal, match="does not answer .refused., for 15 minutes"):
        copy.run()


# -- what is left ---------------------------------------------------------------------

D = 86400
SINCE_SETUP, STILL = -math.inf, math.inf


@pytest.mark.parametrize("gaps, lacks, lost, terms, left", [
    # Nothing is missing there.
    ([[0, 9 * D]], [], [], [], []),
    # That lead handed over at day 9; the probe's reports are minutes apart.
    ([[0, 9 * D + 300]], [(9 * D - 60, STILL)], [],
     [Term("there", SINCE_SETUP, 9 * D, None), Term("here", 9 * D, STILL, "there")], []),
    # The probe was away for three days around that move.
    ([[0, 11 * D]], [(8 * D, STILL)], [],
     [Term("there", SINCE_SETUP, 9 * D, None), Term("here", 9 * D, STILL, "there")], []),
    # A third lead led for the 40 minutes in between...
    ([[0, 9 * D + 2700]], [(9 * D - 60, STILL)], [],
     [Term("there", SINCE_SETUP, 9 * D, None), Term("here", 9 * D + 2400, STILL, "third")],
     [[9 * D - 60, 9 * D + 2700]]),
    # ...and its history is here too.
    ([[9 * D - 60, 9 * D + 2700]], [(9 * D - 60, STILL)], [],
     [Term("there", SINCE_SETUP, 9 * D, None), Term("third", 9 * D, 9 * D + 2400, "there"),
      Term("here", 9 * D + 2400, STILL, "third")], []),
    # That lead took the role itself at day 4, from a third one.
    ([[0, 9 * D + 300]], [(0, 4 * D + 300), (9 * D - 60, STILL)], [],
     [Term("there", 4 * D, 9 * D, "third"), Term("here", 9 * D, STILL, "there")],
     [[0, 4 * D + 300]]),
    # It took the role from this lead and gave it back.
    ([[2 * D - 7200, 5 * D + 300]], [(0, 2 * D + 7200), (5 * D - 60, STILL)], [],
     [Term("here", SINCE_SETUP, 2 * D, None), Term("there", 2 * D, 5 * D, "here"),
      Term("here", 5 * D, STILL, "there")], []),
    # The same, from before this lead kept a record of its terms.
    ([[2 * D - 7200, 5 * D + 300]], [(0, 2 * D + 7200), (5 * D - 60, STILL)], [],
     [Term("there", 2 * D, 5 * D, "here"), Term("here", 5 * D, STILL, "there")],
     [[2 * D - 7200, 2 * D + 7200]]),
    ([[2 * D - 600, 5 * D + 300]], [(0, 2 * D + 600), (5 * D - 60, STILL)], [],
     [Term("there", 2 * D, 5 * D, "here"), Term("here", 5 * D, STILL, "there")], []),
    # What was deleted there before it was copied is missing, whoever led.
    ([[0, 9 * D + 300]], [(9 * D - 60, STILL), (0, 3 * D), (3 * D, 3 * D + HOUR)],
     [(0, 3 * D), (3 * D, 3 * D + HOUR)],
     [Term("there", SINCE_SETUP, 9 * D, None), Term("here", 9 * D, STILL, "there")],
     [[0, 3 * D + HOUR]]),
    # The same, seen from the lead that took the role from it: it lacks that
    # too...
    ([[0, 3 * D]], [(0, 9 * D + 300)], [(0, 3 * D)],
     [Term("third", SINCE_SETUP, 9 * D, None), Term("there", 9 * D, 12 * D, "third"),
      Term("here", 12 * D, STILL, "there")], [[0, 3 * D]]),
    # ...or it had copied it before.
    ([[0, 3 * D]], [(12 * D - 60, STILL)], [(0, 3 * D)],
     [Term("third", SINCE_SETUP, 9 * D, None), Term("there", 9 * D, 12 * D, "third"),
      Term("here", 12 * D, STILL, "there")], []),
])
def test_what_neither_lead_holds_stays_on_record(gaps, lacks, lost, terms, left):
    assert copyhistory.still_elsewhere(gaps, lacks, lost, terms) == left


def gaps(home, url) -> list:
    return json.loads(home.leads[url].registry.node_store(NODE)["gaps"] or "[]")


@pytest.fixture
def three(tmp_path):
    """30 hours on the first lead, 10 on the second, 3 on the third."""
    home = FullHome(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    home.measure(hours=30)
    home.moved_at = home.clock()
    home.move(STANDBY_URL)
    home.measure(hours=10)
    home.report(STANDBY_URL)
    home.move(THIRD_URL)
    home.measure(hours=3)
    home.report(THIRD_URL)
    home.share()
    home.share(STANDBY_URL)
    return home


@pytest.mark.parametrize("order", [(LEAD_URL, STANDBY_URL), (STANDBY_URL, LEAD_URL)])
def test_the_record_closes_when_the_history_of_both_earlier_leads_is_here(three, order):
    first, second = order
    copy, said = three.copier(to=THIRD_URL, ref=three.lead_id(first))
    assert copy.run() is True
    # What the other one measured is said to be missing, all of it.
    left = gaps(three, THIRD_URL)
    assert left and three.view(THIRD_URL)["history"] is not None
    assert any("is not on" in text and "--from LEAD" in text for text in said)
    here = three.fakes[THIRD_URL].points[f"node-{NODE}"].keys()
    for *_, ns in three.fakes[second].points[f"node-{NODE}"].keys() - here:
        assert any(since <= ns // 10**9 <= until for since, until in left)
    copy, _ = three.copier(to=THIRD_URL, ref=three.lead_id(second))
    assert copy.run() is True
    assert gaps(three, THIRD_URL) == [] and three.view(THIRD_URL)["history"] is None
    for url in order:
        for name, points in three.fakes[url].points.items():
            assert points.items() <= three.fakes[THIRD_URL].points[name].items()


def test_a_source_that_does_not_say_what_it_lacks_closes_no_more_than_it_covers(three):
    history = three.leads[LEAD_URL].history
    listed = history.buckets
    history.buckets = lambda: {name: replace(b, lacks=()) for name, b in listed().items()}
    copy, _ = three.copier(to=THIRD_URL, ref=three.lead_id(LEAD_URL))
    assert copy.run() is True
    [(since, until)] = gaps(three, THIRD_URL)
    assert since <= three.moved_at + HOUR and until >= three.moved_at + 10 * HOUR


@pytest.mark.parametrize("silent", [0, 3])
def test_moving_back_leaves_no_period_that_nobody_led(tmp_path, silent):
    """The probe is silent around the first move; then the role moves back."""
    home = FullHome(tmp_path)
    home.measure(hours=30)
    home.clock.advance(silent * HOUR)
    home.move(STANDBY_URL)
    home.clock.advance(silent * HOUR)
    home.measure(hours=30)
    home.move(LEAD_URL)
    home.measure(hours=3)
    home.report(LEAD_URL)
    home.share(STANDBY_URL)
    assert len(gaps(home, LEAD_URL)) == 1
    copy, said = home.copier(to=LEAD_URL)
    assert copy.run() is True
    assert gaps(home, LEAD_URL) == [] and not any("either" in text for text in said)
    assert home.fakes[STANDBY_URL].points[f"node-{NODE}"].items() <= \
        home.fakes[LEAD_URL].points[f"node-{NODE}"].items()


def test_what_the_other_lead_deleted_before_the_copy_stays_on_record(home):
    """Its retention keeps 10 of the 30 hours."""
    old = home.fakes[LEAD_URL].points[f"node-{NODE}"]
    kept = int(home.moved_at - 10 * HOUR) // HOUR * HOUR
    for key in [k for k in old if k[3] // 10**9 < kept]:
        del old[key]
    copy, _ = home.copier()
    assert copy.run() is True
    [(since, until)] = gaps(home, STANDBY_URL)
    assert since == home.joined_at and until == kept - HOUR


def test_a_standby_copies_from_a_lead_that_retired_before(tmp_path):
    home = FullHome(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    home.measure(hours=30)
    home.move(STANDBY_URL)
    home.measure(hours=3)
    home.report(STANDBY_URL)
    home.share()
    copy, said = home.copier(to=THIRD_URL, ref=home.lead_id(LEAD_URL))
    assert copy.run() is True
    assert not any("still leads" in text for text in said)
    assert "does not lead any more" in said[-1] and "run this once more" in said[-1]
    assert "once more" not in copyhistory.status_text(home.paths[THIRD_URL])
    home.move(THIRD_URL)
    home.measure(hours=3)
    home.fakes[LEAD_URL].read.clear()
    home.leads[LEAD_URL].history.count = None  # nothing is counted there again
    copy, _ = home.copier(to=THIRD_URL, ref=home.lead_id(LEAD_URL))
    assert copy.run() is True and home.fakes[LEAD_URL].read == []
    [(since, until)] = gaps(home, THIRD_URL)  # the second lead's three hours
    assert 3 * HOUR <= until - since < 5 * HOUR
    home.share(STANDBY_URL)
    copy, _ = home.copier(to=THIRD_URL)
    assert copy.run() is True and gaps(home, THIRD_URL) == []


def test_only_the_active_lead_changes_what_it_has_on_record(tmp_path):
    """The first lead led twice. It copies from the second one, which led in
    between, while a third one leads, and again when it leads."""
    home = FullHome(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    for url in (STANDBY_URL, LEAD_URL, THIRD_URL):
        home.measure(hours=5)
        home.move(url)
    home.measure(hours=5)
    home.share(STANDBY_URL)
    lacked = gaps(home, LEAD_URL)
    copy, _ = home.copier(to=LEAD_URL, ref=home.lead_id(STANDBY_URL))
    assert copy.run() is True and gaps(home, LEAD_URL) == lacked != []
    home.move(LEAD_URL)
    home.measure(hours=1)
    copy, _ = home.copier(to=LEAD_URL, ref=home.lead_id(STANDBY_URL))
    assert copy.run() is True
    [(since, _until)] = gaps(home, LEAD_URL)  # the third lead's hours
    assert since > lacked[0][1]


def test_what_one_lead_deleted_stays_on_record_when_the_next_one_is_copied(three):
    old = three.fakes[LEAD_URL].points[f"node-{NODE}"]
    kept = int(three.moved_at - 10 * HOUR) // HOUR * HOUR
    for key in [k for k in old if k[3] // 10**9 < kept]:
        del old[key]
    for url in (LEAD_URL, STANDBY_URL):
        copy, _ = three.copier(to=THIRD_URL, ref=three.lead_id(url))
        assert copy.run() is True
    assert gaps(three, THIRD_URL) == [[three.joined_at, kept - HOUR]]


def test_a_host_that_joined_after_the_move_copies_from_the_old_lead(tmp_path):
    home = FullHome(tmp_path)
    home.move(STANDBY_URL)
    home.join_lead(THIRD_URL, "Third", to=STANDBY_URL)
    home.share()
    copy, _ = home.copier(to=THIRD_URL, ref=home.lead_id(LEAD_URL))
    assert copy.run() is True
    for name in (f"node-{NODE2}", f"node-{NODE3}", "fleet"):
        assert home.fakes[THIRD_URL].points[name] == home.fakes[LEAD_URL].points[name]


def test_an_old_lead_that_cannot_ask_the_active_one_says_what_to_run(home):
    del home.leads[STANDBY_URL]
    copy, said = home.copier()
    with pytest.raises(Refusal, match="for 15 minutes"):
        copy.run()
    assert "fleet lead standby " + home.lead_id(LEAD_URL)[:8] in said[0]


# -- the command's outputs ------------------------------------------------------------


def test_the_status_says_what_is_done_pending_and_failed(home):
    paths = home.paths[STANDBY_URL]
    copy, _ = home.copier()
    assert "No history was copied" in copyhistory.status_text(paths)
    hour, done = copy._hour, []

    def stops(*args):
        if len(done) == 30:
            raise Refusal("stopped")
        done.append(args)
        hour(*args)

    copy._hour = stops
    with pytest.raises(Refusal):
        copy.run()
    copy.ledger.record("fleet", copy.ledger.buckets()["fleet"][0], "failed", 5, None, "why")
    text = copyhistory.status_text(paths)
    lines = {line.split("  ")[0]: line.split() for line in text.splitlines()}
    assert text.startswith("No copy is running now.")
    hours, finished, pending, failed, gone = map(int, lines["fleet"][-5:])
    assert hours == finished + pending + failed and (failed, gone) == (1, 0)
    total = [sum(int(line[i]) for name, line in lines.items()
                 if name in ("Kitchen Pi", "Attic", "Shed", "fleet")) for i in (-5, -4, -3, -2)]
    assert total[0] == total[1] + total[2] + total[3] and total[2] > 0
    with copyhistory._alone(paths) as alone:
        assert alone and copyhistory.status_text(paths).startswith("A copy is running now.")


def test_a_second_run_at_once_is_refused(home, monkeypatch, capsys):
    paths = home.paths[STANDBY_URL]
    monkeypatch.setenv("FLEET_STATE_DIR", str(paths.root))
    with copyhistory._alone(paths):
        assert copyhistory.main([]) == 1
    assert "already running" in capsys.readouterr().err
    assert copyhistory.main(["--status"]) == 0
