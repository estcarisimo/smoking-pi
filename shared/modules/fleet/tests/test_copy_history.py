"""The history one lead copies from another (fleet/copyhistory.py), with two
real leads, a probe with no store, one that keeps its own, and a revoked one
(tests/movekit.py). Every hour is compared with the lead it came from."""

import ast
import gzip
import json
import math
import re
import shlex
import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from leadkit import LEAD_URL, NODE, NODE2, call, enroll, enroll_body, heartbeat_body
from movekit import HOUR, NODE3, THIRD_URL, FullHome, iso, reader_of
from test_agent_lead import join_string
from test_standby import STANDBY_URL, Wsgi, standby_cfg

from fleet import admin, copyhistory, directory, pki, protocol, settings, stepdown
from fleet.admin import Refusal
from fleet.copyhistory import Row, Source, Term
from fleet.history import TooLarge
from fleet.influx import InfluxRefused
from fleet.transport import TransportError

BUCKETS = [f"node-{NODE}", f"node-{NODE2}", f"node-{NODE3}", "fleet"]


def moved(tmp_path, **kw) -> FullHome:
    """30 hours on the first lead, the move, 3 hours on the new one. No point
    came to both."""
    home = FullHome(tmp_path, **kw)
    home.measure(hours=30)
    home.moved_at = home.clock()
    home.move(STANDBY_URL)
    home.clock.advance(60)
    home.measure(hours=3)
    home.report(STANDBY_URL)
    home.share(STANDBY_URL)
    return home


@pytest.fixture
def home(tmp_path):
    return moved(tmp_path)


def whole(copy) -> bool:
    """A run, and whether it left nothing to copy of the lead it read. Another
    old lead can still be open."""
    copy.run()
    return [o.left for o in copy._others(None)
            if o.entry and o.entry["lead_id"] == copy.ledger.source] == [None]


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
    assert said[-2].endswith("\n  sudo smoking-pi fleet lead share-history --stop")
    assert said[-1] == "Done: nothing is left to copy from a lead that led before."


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
    home.start_standby()
    home.measure(hours=30)
    home.share(STANDBY_URL)
    copy, said = home.copier()
    assert copy.run() is True and "Run this again when it does" in said[-1]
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


@pytest.mark.parametrize("nth", [4, -1])
def test_an_hour_that_does_not_arrive_keeps_the_record_open(home, nth):
    """The last hour is the one of the move: this lead has points of its own in it."""
    copy, said = home.copier()
    new, put = home.fakes[STANDBY_URL], home.fakes[STANDBY_URL].put
    lost = sorted(home.counts(LEAD_URL, f"node-{NODE}"))[nth]

    def put_but_one(name, text, precision="ns"):
        at = int(text.splitlines()[0].rsplit(" ", 1)[1]) // 10**9
        return at // HOUR * HOUR == lost or put(name, text, precision)

    new.put = put_but_one
    assert copy.run() is False
    assert "1 hour did not arrive, the first Kitchen Pi" in open_(said)[0]
    assert_missing_on_record(home, STANDBY_URL, times(home, LEAD_URL))
    [(since, until)] = gaps(home, STANDBY_URL)
    assert until - since <= 2 * HOUR
    new.put = put
    copy, _ = home.copier()
    home.fakes[LEAD_URL].read.clear()
    assert copy.run() is True
    assert home.fakes[LEAD_URL].read == [(f"node-{NODE}", lost)]
    assert home.view(STANDBY_URL)["history"] is None
    assert_all_here(home)


@pytest.mark.parametrize("what", ["refused", "refused after it took them", "lost", "one not sent"])
def test_this_leads_own_points_do_not_stand_for_those_that_did_not_arrive(tmp_path, what):
    """In the hour of the move the old lead has two points, this one more."""
    home = FullHome(tmp_path)
    home.measure(hours=30)
    home.clock.advance(HOUR - home.clock() % HOUR + 60)
    home.measure(hours=0.05, every=180)
    hour = int(home.clock()) // HOUR * HOUR
    home.move(STANDBY_URL)
    home.clock.advance(120)
    home.measure(hours=0.7, every=300)
    home.report(STANDBY_URL)
    home.share(STANDBY_URL)
    name = f"node-{NODE}"
    assert home.counts(LEAD_URL, name)[hour] == 2 < home.counts(STANDBY_URL, name)[hour]

    copy, said = home.copier()
    write, points = copy.writer.write_packed, copy.remote.points

    def write_but_one(org, bucket, body):
        [first, *_] = gzip.decompress(body).splitlines()
        if bucket != name or int(first.rsplit(b" ", 1)[1]) // 10**9 // HOUR * HOUR != hour:
            write(org, bucket, body)
            return
        if what == "refused after it took them":
            write(org, bucket, body)
        if what != "lost":
            raise InfluxRefused(500)

    if what == "one not sent":  # deleted there since it was counted
        copy.remote.points = lambda bucket, at: (
            points(bucket, at) if (bucket, at) != (name, hour) else
            gzip.compress(gzip.decompress(points(bucket, at)).splitlines(True)[0]))
    else:
        copy.writer.write_packed = write_but_one
    assert copy.run() is False
    assert "1 hour did not arrive, the first Kitchen Pi" in open_(said)[0]
    assert copy.ledger.hours(name)[hour].state == "failed"
    assert home.view(STANDBY_URL)["history"] is not None
    if what != "refused after it took them":
        assert_missing_on_record(home, STANDBY_URL, times(home, LEAD_URL))
    copy, _ = home.copier()
    assert copy.run() is True
    assert home.view(STANDBY_URL)["history"] is None


def test_an_hour_too_dense_to_read_back_is_not_done(home):
    def too_large(*_args):
        raise TooLarge()

    copy, said = home.copier()
    copy.here.points = too_large
    assert copy.run() is False
    assert "this lead holds over 32 MiB of it" in open_(said)[0]
    assert home.view(STANDBY_URL)["history"] is not None


@pytest.mark.parametrize("old", ["shares", "stopped sharing", "is off"])
def test_a_probe_that_did_not_report_yet_is_said_and_closed_by_another_run(tmp_path, old):
    """That run needs nothing of the old lead: every hour was counted there
    after the move."""
    home = FullHome(tmp_path)
    home.measure(hours=30)
    home.move(STANDBY_URL)
    home.share(STANDBY_URL)
    copy, said = home.copier()
    assert copy.run() is True
    assert any("Kitchen Pi" in text and "no report to this lead" in text for text in said)
    assert not any("--stop" in text for text in said)
    home.measure(hours=1)
    home.report(STANDBY_URL)
    assert home.view(STANDBY_URL)["history"] is not None
    if old == "stopped sharing":
        home.leads[LEAD_URL].history_reader = None
    elif old == "is off":
        del home.leads[LEAD_URL]
    waits = []
    copy, said = home.copier(sleep=waits.append)
    home.fakes[LEAD_URL].read.clear()
    assert copy.run() is True and home.fakes[LEAD_URL].read == waits == []
    assert home.view(STANDBY_URL)["history"] is None
    assert any("--stop" in text for text in said) == (old == "shares")


@pytest.mark.parametrize("shares", [False, True])
@pytest.mark.parametrize("since, until, minute", [
    (0, math.inf, 18),  # everything. This lead then gets more of that hour than was copied
    (0, math.inf, 48),
    (12, 13, 18),
])
def test_a_copy_that_is_not_here_any_more_does_not_close_the_record(
        tmp_path, since, until, minute, shares):
    """This Pi's InfluxDB deleted it after it was copied, and the bucket is
    still the same. The role moves at that ``minute`` of an hour."""
    home = FullHome(tmp_path)
    home.clock.advance((minute * 60 - home.clock()) % HOUR)
    home.measure(hours=30)
    home.move(STANDBY_URL)
    home.share(STANDBY_URL)
    assert home.copier()[0].run() is True
    measured, start = times(home, LEAD_URL), home.joined_at // HOUR * HOUR
    drop(home, STANDBY_URL, start + since * HOUR, start + until * HOUR)
    home.measure(hours=1)
    home.report(STANDBY_URL)
    share = home.leads[LEAD_URL].history_reader
    if not shares:
        home.leads[LEAD_URL].history_reader = None
    copy, said = home.copier()
    assert copy.run() is False
    assert "not here any more" in open_(said)[0]
    assert_missing_on_record(home, STANDBY_URL, measured)
    home.leads[LEAD_URL].history_reader = share
    assert home.copier()[0].run() is True
    assert measured <= times(home, STANDBY_URL)
    assert home.view(STANDBY_URL)["history"] is None


@pytest.mark.parametrize("shares", [False, True])
def test_a_point_that_only_this_lead_has_between_the_copied_ones_is_not_a_loss(tmp_path, shares):
    """An exporter wrote it late, after the move."""
    home = FullHome(tmp_path)
    home.measure(hours=5)
    home.move(STANDBY_URL)
    home.share(STANDBY_URL)
    assert home.copier()[0].run() is True
    beside(home, "latency")
    home.measure(hours=1)
    home.report(STANDBY_URL)
    if not shares:
        home.leads[LEAD_URL].history_reader = None
    copy, _ = home.copier()
    assert copy.run() is True
    assert copy.ledger.summary(f"node-{NODE}")["failed"] == 0
    assert home.view(STANDBY_URL)["history"] is None


@pytest.mark.parametrize("everything", [True, False])
def test_a_loss_is_noticed_when_the_other_lead_led_again_since(tmp_path, everything):
    """Its hours are then counted again on both leads, by measurement: more
    values of another one do not hide the loss."""
    home = FullHome(tmp_path)
    home.clock.advance((18 * 60 - home.clock()) % HOUR)
    home.measure(hours=5)
    home.move(STANDBY_URL)
    home.share(STANDBY_URL)
    assert home.copier()[0].run() is True
    if everything:
        drop(home, STANDBY_URL, 0, math.inf)
    else:
        at = beside(home, "cpe_latency")
        drop(home, STANDBY_URL, at, at + 1)
    home.measure(hours=1)
    for url in (LEAD_URL, STANDBY_URL):
        home.move(url)
        home.measure(hours=1)
    home.share(STANDBY_URL)
    assert home.copier()[0].run() is True
    assert times(home, LEAD_URL) <= times(home, STANDBY_URL)


def test_what_is_lost_of_one_lead_s_copy_stays_on_record_after_the_copy_of_another(tmp_path):
    home = FullHome(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    home.measure(hours=10)
    home.move(STANDBY_URL)
    home.measure(hours=5)
    home.move(THIRD_URL)

    def copied_from(url) -> bool:
        home.share(THIRD_URL, url)
        return whole(home.copier(to=THIRD_URL, ref=home.lead_id(url))[0])

    assert copied_from(LEAD_URL) is True
    drop(home, THIRD_URL, 0, home.joined_at + 5 * HOUR)
    home.measure(hours=1)
    assert copied_from(STANDBY_URL) is True
    assert_missing_on_record(home, THIRD_URL, times(home, LEAD_URL))
    assert copied_from(LEAD_URL) is True
    assert home.view(THIRD_URL)["history"] is None


def test_a_retention_that_will_delete_the_copy_is_refused_without_the_other_lead_too(tmp_path):
    home = FullHome(tmp_path)
    home.measure(hours=30)
    home.move(STANDBY_URL)
    home.share(STANDBY_URL)
    assert home.copier()[0].run() is True
    home.measure(hours=1)
    home.leads[LEAD_URL].history_reader = None
    assert "FLEET_STORE_RETENTION_DAYS=1 on this Pi would delete" in refused(
        home, env={"FLEET_STORE_RETENTION_DAYS": "1"})
    assert home.view(STANDBY_URL)["history"] is not None


def test_a_run_without_the_other_lead_keeps_on_record_what_that_lead_got_since(tmp_path):
    home = FullHome(tmp_path)
    home.measure(hours=3)
    home.move(STANDBY_URL)
    home.measure(hours=3)
    home.share(STANDBY_URL)
    assert home.copier()[0].run() is True
    assert home.view(STANDBY_URL)["history"] is None
    home.move(LEAD_URL)
    home.measure(hours=3)
    home.move(STANDBY_URL)
    home.measure(hours=1)
    home.report(STANDBY_URL)
    home.leads[LEAD_URL].history_reader = None
    copy, said = home.copier()
    assert copy.run() is False
    assert home.view(STANDBY_URL)["history"]["missing"]
    [block] = open_(said)
    assert "share-history --with" in block and "copy-history --from" in block


def test_a_run_that_lacks_something_does_not_do_without_the_other_lead(home):
    share = home.leads[LEAD_URL].history_reader
    copy, _ = home.copier()
    cut(copy, min(times(home, LEAD_URL)) // HOUR * HOUR)
    assert copy.run() is False
    home.leads[LEAD_URL].history_reader = None
    assert "fleet lead share-history --with" in refused(home)
    home.leads[LEAD_URL].history_reader = share
    assert home.copier()[0].run() is True
    home.leads[LEAD_URL].history_reader = None
    assert home.copier()[0].run() is True
    assert home.leads[STANDBY_URL].store.delete_data(NODE3) == "deleted"
    assert "fleet lead share-history --with" in refused(home)


def test_hours_copied_to_a_bucket_that_was_deleted_are_copied_again(home):
    copy, _ = home.copier()
    copy.run()
    service = home.leads[STANDBY_URL]
    assert service.store.delete_data(NODE3) == "deleted"
    home.fakes[STANDBY_URL].points.pop(f"node-{NODE3}")
    copy, _ = home.copier()
    copy.run()
    assert_all_here(home)


# -- this Pi's own measurements ---------------------------------------------------------

OWN, LOCAL = f"node-{NODE2}", "smokeping"
NOT_COPIED = "Not copied: this Pi's own measurements, which are in its own InfluxDB."


def measured_here(home, lacks=lambda hour: False, url=STANDBY_URL) -> dict:
    """The lead at ``url`` is Attic: its own InfluxDB has what Attic measured,
    but for the hours that it ``lacks``. Returns what the old lead has of it."""
    there = home.fakes[LEAD_URL].points[OWN]
    home.fakes[url].points[LOCAL] = {k: v for k, v in there.items() if not lacks(hour_of(k))}
    return there


def hour_of(slot) -> int:
    return slot[3] // 10**9 // HOUR * HOUR


def no_store(home) -> list[int]:
    """20 hours in the middle, in which this Pi kept no store."""
    return sorted(home.counts(LEAD_URL, OWN))[10:30]


def test_a_lead_that_always_kept_its_store_gets_nothing_of_its_own(home):
    measured_here(home)
    held = dict(home.fakes[STANDBY_URL].points[LOCAL])
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    assert said[2] == NOT_COPIED and not any("Attic" in text for text in said)
    assert home.fakes[STANDBY_URL].points[LOCAL] == held
    assert OWN not in home.fakes[STANDBY_URL].points
    # A count does not say which points are here: each hour was read.
    assert {h for name, h in home.fakes[LEAD_URL].read if name == OWN} == \
        set(home.counts(LEAD_URL, OWN))
    assert said[-2].endswith("fleet lead share-history --stop")


def test_the_hours_a_lead_kept_no_store_come_to_its_own_bucket(home):
    """The first and the last of them are here in part: the store went and
    came back within an hour."""
    empty = no_store(home)
    there = measured_here(home, lambda hour: hour in empty)
    here = home.fakes[STANDBY_URL].points[LOCAL]
    for edge in (empty[0], empty[-1]):
        slot = min(k for k in there if hour_of(k) == edge and k[0] == "latency")
        here[slot] = there[slot]
    measuring_since = ("latency", (("target", "a"),), "loss", int(home.clock()) * 10**9)
    here[measuring_since] = ("double", "0")
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    assert home.fakes[STANDBY_URL].points[LOCAL] == {**there, measuring_since: ("double", "0")}
    assert any("20 hours that its own InfluxDB did not have whole were copied from" in text
               and text.endswith("read back here.") for text in said)
    assert NOT_COPIED not in said
    assert OWN not in home.fakes[STANDBY_URL].points


@pytest.mark.parametrize("more", [False, True])
def test_this_pis_own_points_count_for_none_that_it_lacks(home, more):
    """In one hour it has as many values as the old lead, or more, and none of
    them is one of its."""
    hour = no_store(home)[0]
    there = measured_here(home, lambda h: h == hour)
    here = home.fakes[STANDBY_URL].points[LOCAL]
    late = {(m, t, f, at + 10**9): v for (m, t, f, at), v in there.items()
            if hour_of((m, t, f, at)) == hour}
    here.update(late)
    if more:
        here.update({(m, t, f, at + 1): v for (m, t, f, at), v in late.items()})
    copy, _ = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    assert there.items() <= home.fakes[STANDBY_URL].points[LOCAL].items()
    assert late.items() <= home.fakes[STANDBY_URL].points[LOCAL].items()


def test_a_value_this_pi_has_is_never_written_over(home):
    hour = no_store(home)[0]
    there = measured_here(home)
    here = home.fakes[STANDBY_URL].points[LOCAL]
    first, second, *_ = sorted(k for k in there if hour_of(k) == hour and k[0] == "latency")
    here[first] = ("double", "0.5")
    del here[second]
    copy, _ = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    assert home.fakes[STANDBY_URL].points[LOCAL] == {**there, first: ("double", "0.5")}


def test_a_detection_this_pi_withdrew_does_not_come_back(home):
    """InfluxDB replicates no deletion: the old lead still holds it."""
    old, empty = home.fakes[LEAD_URL], no_store(home)
    kept = sorted(home.counts(LEAD_URL, OWN))[3]
    for hour in (kept, empty[5]):
        old.put(OWN, f"persistent_congestion,target=a end=5 {hour + 60}\n", "s")
    there = measured_here(home, lambda hour: hour in empty)
    withdrawn = next(k for k in there if k[0] == "persistent_congestion" and hour_of(k) == kept)
    here = home.fakes[STANDBY_URL].points[LOCAL]
    del here[withdrawn]
    copy, _ = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    assert home.fakes[STANDBY_URL].points[LOCAL] == {k: v for k, v in there.items()
                                                     if k != withdrawn}


def test_what_the_inference_service_deletes_is_what_does_not_come_back():
    source = (Path(copyhistory.__file__).parents[2] / "inference" / "store.py").read_text()
    names = {t.id: ast.literal_eval(node.value) for node in ast.parse(source).body
             if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
             for t in node.targets}
    guard = next(node.value for node in ast.parse(source).body
                 if isinstance(node, ast.Assign) and node.targets[0].id == "GUARD")
    assert copyhistory.CORRECTED == {names[key.id] for key in guard.keys}


def test_a_second_run_reads_none_of_this_pis_own_hours_again(home):
    empty = no_store(home)
    there = measured_here(home, lambda hour: hour in empty)
    home.copier(own_node_id=NODE2)[0].run()
    home.fakes[LEAD_URL].read.clear()
    asked = len(home.fakes[LEAD_URL].queries)
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    assert home.fakes[LEAD_URL].read == []
    assert len(home.fakes[LEAD_URL].queries) - asked < 20  # each bucket's first and last point
    assert home.fakes[STANDBY_URL].points[LOCAL] == there
    # It says what the first one brought, also when the old lead is off.
    without, told = home.copier(own_node_id=NODE2, transport=Wsgi())
    assert without.run() is True
    for texts in (said, told):
        assert NOT_COPIED not in texts and any(
            "20 hours" in text and text.endswith("read back here by earlier runs.")
            for text in texts)


@pytest.mark.parametrize("where", ["count", "points", "write", "record"])
def test_a_copy_of_its_own_hours_killed_anywhere_goes_on_from_there(home, where):
    empty = no_store(home)
    there = measured_here(home, lambda hour: hour in empty)
    copy, _ = home.copier(own_node_id=NODE2)
    target, name = {"count": (copy.remote, "count"), "points": (copy.remote, "points"),
                    "write": (copy.writer, "write_packed"),
                    "record": (copy.ledger, "record")}[where]
    step, calls = getattr(target, name), []

    def killed(*args, **kwargs):
        calls.append(args)
        if len(calls) == 15:
            raise Killed()
        return step(*args, **kwargs)

    setattr(target, name, killed)
    with pytest.raises(Killed):
        copy.run()
    done = {(OWN, h) for h, row in copy.ledger.hours(OWN).items() if row.state == "done"}
    assert done
    home.fakes[LEAD_URL].read.clear()
    again, _ = home.copier(own_node_id=NODE2)
    assert again.run() is True
    assert not done & set(home.fakes[LEAD_URL].read)
    assert home.fakes[STANDBY_URL].points[LOCAL] == there


def test_a_detection_that_a_cut_write_left_out_still_comes(home):
    """The hour was empty here. The write put one point of it, and the run
    stopped before it recorded anything."""
    empty = no_store(home)
    home.fakes[LEAD_URL].put(OWN, f"persistent_congestion,target=a end=5 {empty[4] + 60}\n", "s")
    there = measured_here(home, lambda hour: hour in empty)
    copy, _ = home.copier(own_node_id=NODE2)
    write = copy.writer.write_packed

    def cut_short(org, bucket, body):
        lines = [line for line in gzip.decompress(body).splitlines(True)
                 if not line.startswith(b"persistent_congestion")]
        if bucket == LOCAL and int(lines[0].rsplit(b" ", 1)[1]) // 10**9 // HOUR * HOUR == empty[4]:
            write(org, bucket, gzip.compress(lines[0]))
            raise Killed()
        write(org, bucket, body)

    copy.writer.write_packed = cut_short
    with pytest.raises(Killed):
        copy.run()
    assert home.copier(own_node_id=NODE2)[0].run() is True
    assert home.fakes[STANDBY_URL].points[LOCAL] == there


def test_own_hours_older_than_the_buckets_retention_are_not_promised(home):
    empty = no_store(home)
    there = measured_here(home, lambda hour: hour in empty)
    kept = (int(home.clock()) - empty[8]) // HOUR * HOUR + HOUR  # from the ninth hour on
    home.fakes[STANDBY_URL].bucket_named(LOCAL)[1]["retention"] = kept
    for _ in range(2):
        copy, said = home.copier(own_node_id=NODE2)
        assert copy.run() is True
        [line] = [text for text in said if text.startswith("NOT KEPT: 8 hours of this Pi's own")]
        assert f"smokeping here keeps {kept // HOUR} hours" in line and "disk" in line
        assert said[-1].startswith("Done, except what this bucket's retention refuses: 8 hours")
        assert open_(said) == []
    here = home.fakes[STANDBY_URL].points[LOCAL]
    assert {hour_of(k) for k in there.keys() - here.keys()} == set(empty[:8])
    assert home.fakes[STANDBY_URL].bucket_named(LOCAL)[1]["retention"] == kept
    # The same without that lead, and none of them is asked for again.
    copy, said = home.copier(own_node_id=NODE2, transport=Wsgi())
    assert copy.run() is True and any(text.startswith("NOT KEPT: 8 hours") for text in said)
    home.fakes[LEAD_URL].read.clear()
    assert home.copier(own_node_id=NODE2)[0].run() is True and home.fakes[LEAD_URL].read == []
    # Whoever sets the bucket to keep more gets them with another run.
    home.fakes[STANDBY_URL].bucket_named(LOCAL)[1]["retention"] = 0
    copy, said = home.copier(own_node_id=NODE2, transport=Wsgi())
    assert copy.run() is False and "does not answer" in open_(said)[0]
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True and said[-1].startswith("Done: ")
    assert home.fakes[STANDBY_URL].points[LOCAL] == there


def test_own_hours_that_were_here_and_expired_leave_no_lead_open(home):
    """This Pi measured them itself. Its bucket kept them for a day."""
    there = measured_here(home, lambda hour: hour < home.clock() - 86400)
    lost = {hour_of(k) for k in there} - {
        hour_of(k) for k in home.fakes[STANDBY_URL].points[LOCAL]}
    home.fakes[STANDBY_URL].bucket_named(LOCAL)[1]["retention"] = 86400
    copy, said = home.copier(own_node_id=NODE2)
    assert lost and copy.run() is True
    assert said[-1].startswith(f"Done, except what this bucket's retention refuses: {len(lost)} ")


def test_an_own_hour_that_does_not_arrive_is_not_done(home):
    empty = no_store(home)
    measured_here(home, lambda hour: hour in empty)
    copy, said = home.copier(own_node_id=NODE2)
    cut(copy, empty[4], LOCAL)
    assert copy.run() is False
    [block] = open_(said)
    assert "1 hour did not arrive, the first Attic" in block and "Keep its data" in block
    assert not any(text.startswith(("Done", "Not copied")) for text in said)
    again, said = home.copier(own_node_id=NODE2)
    assert again.run() is True
    assert home.fakes[STANDBY_URL].points[LOCAL] == home.fakes[LEAD_URL].points[OWN]


def test_a_run_without_the_old_lead_does_not_say_done_for_own_hours_it_never_compared(home):
    """What the runs of an earlier release left: everything but its own."""
    home.copier()[0].run()
    with sqlite3.connect(home.paths[STANDBY_URL].history_copy) as db:
        for table in ("hours", "buckets"):
            db.execute(f"DELETE FROM {table} WHERE name = ?", (OWN,))
    measured_here(home, lambda hour: hour in no_store(home))
    copy, said = home.copier(own_node_id=NODE2, transport=Wsgi())
    assert copy.run() is False
    [block] = open_(said)
    assert "does not answer" in block and "lead copy-history --from" in block
    assert f"fleet lead remove {home.lead_id(LEAD_URL)[:8]}" in block
    home.leads[LEAD_URL].history_reader = None  # its 7 days ended
    copy, refusal = home.copier(own_node_id=NODE2)
    assert copy.run() is False and "does not answer" not in open_(refusal)[0]
    assert "sudo smoking-pi fleet lead share-history --with" in open_(refusal)[0]
    home.share(STANDBY_URL)
    assert not any(text.startswith("Done") for text in said)
    assert home.copier(own_node_id=NODE2)[0].run() is True
    copy, said = home.copier(own_node_id=NODE2, transport=Wsgi())
    assert copy.run() is True and any("was not read now" in text for text in said)


#: This Pi when no lead before it was sent anything of it: a new dedicated lead.
NEW = "0f1e2d3c-4b5a-4978-8a6b-5c4d3e2f1a0b"


def test_a_lead_that_the_old_one_knows_nothing_of_is_done_without_it_too(home):
    copy, said = home.copier(own_node_id=NEW)
    assert copy.run() is True and any(text.startswith("Done: ") for text in said)
    copy, said = home.copier(own_node_id=NEW, transport=Wsgi())
    assert copy.run() is True and any("was not read now" in text for text in said)
    assert not any("own measurements" in text for text in said)


def test_a_lead_that_led_again_since_is_compared_again(home):
    measured_here(home)
    assert home.copier(own_node_id=NODE2)[0].run() is True
    home.clock.advance(HOUR)
    home.move(LEAD_URL)
    home.clock.advance(HOUR)
    home.move(STANDBY_URL)
    copy, said = home.copier(own_node_id=NODE2, transport=Wsgi())
    assert copy.run() is False and "does not answer" in open_(said)[0]
    home.share(STANDBY_URL)
    assert home.copier(own_node_id=NODE2)[0].run() is True
    assert home.copier(own_node_id=NODE2, transport=Wsgi())[0].run() is True


def test_a_clock_that_was_ahead_at_the_move_does_not_keep_the_old_lead_open(home):
    """This lead took the role tomorrow, by the clock it had then."""
    measured_here(home)
    path = home.paths[STANDBY_URL].fleet
    fleet = json.loads(path.read_text())
    assert fleet["promoted_at"]
    path.write_text(json.dumps({**fleet, "promoted_at": iso(home.clock() + 86400)}))
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True and said[-1].startswith("Done: ")
    # That lead leads again and hands over, all before that time.
    home.clock.advance(HOUR)
    home.move(LEAD_URL)
    home.clock.advance(HOUR)
    home.measure(hours=3)
    home.move(STANDBY_URL)
    assert home.clock() < protocol.parse_time(fleet["promoted_at"]).timestamp() + 86400
    for transport in (Wsgi(), None):  # away, and there but not sharing any more
        copy, said = home.copier(own_node_id=NODE2, transport=transport)
        home.leads[LEAD_URL].history_reader = None
        assert copy.run() is False and "it led again since" in open_(said)[0]
        assert said[-1].startswith("NOT DONE: 1 lead ")
    home.share(STANDBY_URL)
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True and said[-1].startswith("Done: ")
    assert_all_of_the_old_lead_is_here(home)


def assert_all_of_the_old_lead_is_here(home):
    old, new = home.fakes[LEAD_URL], home.fakes[STANDBY_URL]
    for name in (f"node-{NODE}", "fleet"):
        assert old.points[name].items() <= new.points[name].items()


def test_an_old_lead_that_led_again_is_named_by_a_run_that_reads_another(three):
    """The clock of this lead was a day ahead when it took the role. No run
    asks the first lead: the lead list and the second lead's record say it."""
    three.fakes[THIRD_URL].points[LOCAL] = {}
    path, first = three.paths[THIRD_URL].fleet, three.lead_id(LEAD_URL)
    fleet = json.loads(path.read_text())
    path.write_text(json.dumps({**fleet, "promoted_at": iso(three.clock() + 86400)}))

    def run(ref, transport=None):
        copy, said = three.copier(THIRD_URL, ref, own_node_id=NODE2, transport=transport)
        return copy.run(), [t.split(".")[0] for t in open_(said)]

    old = f"NOT FINISHED: lead {first[:8]}"
    assert run("Staging") == (False, [old]) and run(first) == (True, [])
    assert run("Staging") == (True, [])  # what the first one said of it was known
    three.clock.advance(HOUR)
    three.move(STANDBY_URL)
    three.move(LEAD_URL)
    three.measure(hours=2)
    three.move(STANDBY_URL)
    three.move(THIRD_URL)
    three.share(THIRD_URL, STANDBY_URL)
    three.share(THIRD_URL, LEAD_URL)
    # Only the second lead knows that the first one led in between.
    assert run(first, Wsgi()) == (False, ["NOT FINISHED: Staging"])
    assert run("Staging") == (False, [old])
    assert run(first) == (True, [])


def test_an_old_lead_that_was_lost_and_came_back_opens_no_other(tmp_path):
    """The second lead took the role while the first one was away, and changed
    its lead list before that one stepped down."""
    home = FullHome(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    home.measure(hours=3)
    home.start_standby()
    lost = home.leads.pop(LEAD_URL)
    home.take(STANDBY_URL)
    admin.lead_name(home.paths[STANDBY_URL], None, "Second", True)
    home.start_lead(STANDBY_URL)
    home.leads[LEAD_URL] = lost
    assert stepdown.check_once(lost.paths, lost.lead, lost.ca, lost.registry,
                               Wsgi(**home.leads))
    home.copy_registry(THIRD_URL)
    home.move(THIRD_URL)
    for url in (LEAD_URL, STANDBY_URL):
        home.share(THIRD_URL, url)
    assert home.copier(THIRD_URL)[0].run() is False  # the second lead, then the first
    copy, said = home.copier(THIRD_URL, home.lead_id(LEAD_URL))
    assert copy.run() is True, said


def test_a_standby_leaves_its_own_hours_for_when_it_leads(tmp_path):
    """What it writes to its own bucket goes to the active lead's through its
    replication queue."""
    home = FullHome(tmp_path)
    home.measure(hours=5)
    home.start_standby()
    home.share(STANDBY_URL)
    empty = no_store(home)
    there = measured_here(home, lambda hour: hour in empty)
    held = dict(home.fakes[STANDBY_URL].points[LOCAL])
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    assert said[-1].startswith("Done for now: ")
    assert any(text.startswith("This Pi's own measurements wait until") for text in said)
    assert home.fakes[STANDBY_URL].points[LOCAL] == held
    assert OWN not in copy.ledger.buckets()
    home.move(STANDBY_URL)
    home.measure(hours=1)
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True and not any("wait until" in text for text in said)
    assert home.fakes[STANDBY_URL].points[LOCAL] == there


def test_a_standby_is_not_done_with_a_retired_lead_that_has_own_hours(three):
    three.move(STANDBY_URL)
    three.share(THIRD_URL)
    three.fakes[THIRD_URL].points[LOCAL] = {}
    copy, said = three.copier(THIRD_URL, three.lead_id(LEAD_URL), own_node_id=NODE2)
    assert whole(copy) and three.fakes[THIRD_URL].points[LOCAL] == {}
    assert any(text.startswith("Every hour") and "of the other probes" in text for text in said)
    assert any("Keep that lead's data" in text for text in said)
    assert not any(text.startswith("Done:") for text in said)


def test_a_lead_that_is_a_standby_again_keeps_what_it_compared(home):
    measured_here(home, lambda hour: hour in no_store(home))
    copy, _ = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    compared = copy.ledger.hours(OWN)
    home.clock.advance(HOUR)
    home.move(LEAD_URL)
    home.share(STANDBY_URL)
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True and any("wait until this Pi leads" in t for t in said)
    assert not any(text.startswith("Done:") for text in said)
    assert copy.ledger.hours(OWN) == compared
    assert not any(text.startswith("DELETED") for text in said)


def test_its_own_bucket_keeps_its_retention_and_is_not_counted_in_the_size(home):
    measured_here(home)
    env = {"FLEET_STORE_RETENTION_DAYS": "100"}
    size = [next(text for text in said if text.startswith("Copying from"))
            for copy, said in (home.copier(env=env), home.copier(env=env, own_node_id=NODE2))
            if copy.run()]
    assert len(size) == 2 and size[0] != size[1]
    new = home.fakes[STANDBY_URL]
    assert new.bucket_named(LOCAL)[1]["retention"] == 0 < new.bucket_named(OWN)[1]["retention"]


def test_another_old_lead_that_can_have_own_hours_is_named(three):
    fakes = three.fakes
    fakes[THIRD_URL].points[LOCAL] = {}
    # Not finished, by its text and its answer, with that lead on and off.
    for transport in (None, Wsgi()):
        copy, said = three.copier(THIRD_URL, three.lead_id(STANDBY_URL), own_node_id=NODE2,
                                  transport=transport)
        assert copy.run() is False and said[-1].startswith("NOT DONE: 1 lead ")
    # The command it prints takes the lead by what it is called there.
    ref = re.search(r"copy-history --from (\S+)$", open_(said)[0], re.MULTILINE)[1]
    copy, said = three.copier(THIRD_URL, ref, own_node_id=NODE2)
    assert copy.run() is True and said[-1].startswith("Done: ") and open_(said) == []
    assert fakes[LEAD_URL].points[OWN].items() <= fakes[THIRD_URL].points[LOCAL].items()


def open_(said) -> list[str]:
    """What a run says of each lead that is not finished."""
    return [text for text in said if text.startswith("NOT FINISHED: ")]


def test_a_retention_that_refuses_hours_does_not_hide_another_old_lead(three):
    """Every run ended with NOT COPIED, and none named the other lead."""
    here = three.fakes[THIRD_URL]
    here.points[LOCAL] = {}
    here.bucket_named(LOCAL)[1]["retention"] = 30 * HOUR
    first, second = three.lead_id(LEAD_URL), "Staging"
    for _run in range(2):
        copy, said = three.copier(THIRD_URL, first, own_node_id=NODE2)
        assert copy.run() is False
        assert any(text.startswith("NOT KEPT: ") for text in said)
        [block] = open_(said)
        assert ["fleet", "lead", "copy-history", "--from", second] in commands([block])
        assert ["fleet", "lead", "share-history", "--stop"] in commands(said)
    copy, said = three.copier(THIRD_URL, second, own_node_id=NODE2)
    assert copy.run() is True and any(text.startswith("NOT KEPT: ") for text in said)
    assert said[-1].startswith("Done, except what this bucket's retention refuses: ")


def test_an_hour_that_two_old_leads_hold_is_refused_once(three):
    """This Pi's own hours went to the first lead, and the second has them too."""
    here = three.fakes[THIRD_URL]
    here.points[LOCAL] = {}
    here.bucket_named(LOCAL)[1]["retention"] = 30 * HOUR
    first = three.lead_id(LEAD_URL)
    copy, _ = three.copier(THIRD_URL, first, own_node_id=NODE2)
    copy.run()
    lost = sorted(h for h, row in copy.ledger.hours(OWN).items() if row.state == "failed")
    second = copy.ledger._of(three.lead_id(STANDBY_URL))
    assert three.copier(THIRD_URL, "Staging", own_node_id=NODE2)[0].run() is True
    for hour in lost[:2]:
        second.record(OWN, hour, Row("failed", 5, why=copyhistory.TOO_OLD))
    copy, said = three.copier(THIRD_URL, first, own_node_id=NODE2)
    assert copy.run() is True
    assert [t.split(" of ")[0] for t in said if t.startswith("NOT KEPT")] == [
        f"NOT KEPT: {len(lost)} hours", "NOT KEPT: 2 hours"]
    assert f"refuses: {len(lost)} hours" in said[-1]


def test_a_removed_lead_that_was_compared_still_has_what_the_retention_refused(home):
    empty = no_store(home)
    measured_here(home, lambda hour: hour in empty)
    home.fakes[STANDBY_URL].bucket_named(LOCAL)[1]["retention"] = (
        int(home.clock()) - empty[8]) // HOUR * HOUR + HOUR
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    [line] = [t for t in said if t.startswith("NOT KEPT: 8 hours")]
    assert "share the history again on" in line and "share-history --stop" in "\n".join(said)
    old = home.lead_id(LEAD_URL)
    admin.lead_remove(home.paths[STANDBY_URL], old, old)
    copy, said = home.copier(own_node_id=NODE2)
    assert copy.run() is True
    [line] = [t for t in said if t.startswith("NOT KEPT: 8 hours")]
    assert "no run can bring them" in line and "share the history" not in line
    assert not any(t.startswith("REMOVED") for t in said)
    assert said[-1].startswith("Done, except what this bucket's retention refuses: 8 hours")


def test_an_old_lead_that_was_removed_is_not_asked_for(home):
    """Its disk is gone, and no run compared it."""
    measured_here(home, lambda hour: hour in no_store(home))
    copy, said = home.copier(own_node_id=NODE2, transport=Wsgi())
    assert copy.run() is False
    old = home.lead_id(LEAD_URL)
    assert ["fleet", "lead", "remove", old[:8]] in commands(said)
    admin.lead_remove(home.paths[STANDBY_URL], old[:8], old)
    copy, said = home.copier(own_node_id=NODE2, transport=Wsgi())
    assert copy.run() is True and said[-1] == "Done: there is no lead left to copy from."
    assert said[-2].startswith(f"REMOVED: lead {old[:8]} led this fleet")
    assert commands(said) == []


def test_the_next_old_lead_is_asked_when_the_last_one_was_removed(three):
    three.fakes[THIRD_URL].points[LOCAL] = {}
    gone = three.lead_id(STANDBY_URL)
    admin.lead_remove(three.paths[THIRD_URL], gone, gone)
    copy, said = three.copier(THIRD_URL, own_node_id=NODE2)
    assert copy.run() is True and copy.ledger.source == three.lead_id(LEAD_URL)
    assert said[-1].startswith("Done: nothing") and any(t.startswith("REMOVED: ") for t in said)


# -- the end of a run, for every state -------------------------------------------------


def commands(said) -> list[list[str]]:
    """Each command that a run prints, as a shell and then its parser take it."""
    out = []
    for line in "\n".join(said).splitlines():
        if "smoking-pi" in line and line.startswith("  "):
            sudo, name, *words = shlex.split(line)
            assert (sudo, name) == ("sudo", "smoking-pi")
            if words[:3] == ["fleet", "lead", "copy-history"]:
                copyhistory._parser().parse_args(words[3:])
            elif words[:2] == ["fleet", "lead"]:
                rest = [w for w in words[3:] if w != "--stop"]
                admin._parser().parse_args([{"remove": "lead-remove"}.get(words[2], words[2]),
                                            *rest])
            else:
                assert words == ["config", "set", "FLEET_STORE_RETENTION_DAYS", "0"]
            out.append(words)
        else:
            assert not re.search(r"smoking-pi fleet lead \S+ \S*(--|[0-9a-f]{8})", line), line
    return out


#: What the ledger can say of an old lead that a run does not ask.
AT_REST = ["finished", "never asked", "too old", "failed", "removed"]
#: What can come of the one it asks.
ASKED = ["finished", "refused", "unreachable", "too old", "failed", "removed"]
OPEN = {"never asked", "failed", "refused", "unreachable"}
#: What the two leads that are not asked are called: a name with a space and
#: one that looks like an option, one name twice (a Pi that was installed
#: again), the name of this lead, and none, with ids that differ at the end.
NAMES = [("Old Pi", "-n"), ("Attic", "Attic"), ("Staging", None), (None, None)]


def old_lead(home, n: int, state: str, names=NAMES[0]) -> str:
    """One more old lead in the list and in the ledger, with one hour of this
    Pi's own and one of a probe. Returns its id."""
    path, id_ = home.paths[STANDBY_URL].fleet, f"00000000-4b5a-4978-8a6b-5c4d3e2f1a0{n}"
    fleet = json.loads(path.read_text())
    entry = {**next(e for e in fleet["leads"] if e["lead_id"] == home.lead_id(LEAD_URL)),
             "lead_id": id_, "role": "retired"}
    entry.pop("name", None)
    if names[n]:
        entry["name"] = names[n]
    if state != "removed":
        fleet["leads"].append(entry)
        path.write_text(json.dumps(fleet))
    if state == "never asked":
        return id_
    ledger = copyhistory.Ledger(home.paths[STANDBY_URL].history_copy, id_)
    hour = int(home.clock()) // HOUR * HOUR - 60 * HOUR
    new = home.fakes[STANDBY_URL]
    span = (hour, hour)
    ledger.listed("then", [], {OWN: (new.bucket_named(LOCAL)[0], span, [], None),
                               "fleet": (new.bucket_named("fleet")[0], span, [], None)})
    done = Row("done", 5, "then", hour, hour)
    lost = Row("failed", 5, why=copyhistory.TOO_OLD if state == "too old" else "why")
    ledger.record(OWN, hour, lost if state == "too old" else done)
    ledger.record("fleet", hour, lost if state == "failed" else done)
    ledger.asks("", set())
    ledger.asks(OWN, set())
    return id_


@pytest.mark.parametrize("leads", ["active", "standby"])
@pytest.mark.parametrize("states, names", [
    *(((a,), NAMES[0]) for a in ASKED),
    *(((a, b), NAMES[0]) for a in ASKED for b in AT_REST),
    *((states, NAMES[0]) for states in (
        ("finished", "finished", "finished"), ("finished", "never asked", "failed"),
        ("too old", "too old", "finished"), ("too old", "never asked", "removed"),
        ("refused", "never asked", "failed"), ("removed", "removed", "removed"))),
    *((("finished", "never asked", "failed"), names) for names in NAMES[1:]),
], ids=lambda value: " + ".join(map(str, value)))
def test_the_end_of_a_run_is_what_every_old_lead_is_in(tmp_path, states, names, leads):
    asked, *others = states
    home = FullHome(tmp_path)
    home.measure(hours=3)
    if leads == "active":
        home.move(STANDBY_URL)
    else:
        if asked in ("too old", "removed"):
            pytest.skip("a standby copies no hours of its own, and the active lead is not removed")
        home.start_standby()
    home.clock.advance(2 * HOUR)
    home.share(STANDBY_URL)
    new, transport = home.fakes[STANDBY_URL], None
    measured_here(home, lambda hour: True)
    for name in ("fleet", LOCAL):
        new.points.setdefault(name, {})
        home.leads[STANDBY_URL].store.influx.ensure_bucket(
            home.leads[STANDBY_URL].store.org_id(), name, 0)
    if "too old" in states:
        new.bucket_named(LOCAL)[1]["retention"] = 50 * HOUR
    if asked == "too old":
        new.bucket_named(LOCAL)[1]["retention"] = 2 * HOUR
    elif asked == "refused":
        home.leads[LEAD_URL].history_reader = None
    elif asked == "unreachable":
        transport = Wsgi()
    ids = [home.lead_id(LEAD_URL), *(old_lead(home, n, s, names) for n, s in enumerate(others))]
    if asked == "removed":
        admin.lead_remove(home.paths[STANDBY_URL], ids[0], ids[0])
        transport = Wsgi()  # a plain run asks another one
    copy, said = home.copier(own_node_id=NODE2, transport=transport)
    if asked == "failed":
        cut(copy, sorted(home.counts(LEAD_URL, f"node-{NODE}"))[1])
    ended, printed = copy.run(), commands(said)

    left = [id_ for id_, state in zip(ids, states) if state in OPEN]
    # Each reference is one lead's alone, in all that a command can match.
    assert [[admin._roster_match(copy.leads, w[-1])["lead_id"] for w in commands([block])
             if w[2] in ("copy-history", "remove")] for block in open_(said)] == [
        [id_] * (1 if id_ == ids[0] and leads == "standby" else 2) for id_ in left]
    assert [w[4] for w in printed if w[2] == "copy-history"] == [
        copyhistory._ref(e, copy.leads) for id_ in left for e in copy.leads
        if e["lead_id"] == id_]
    labels = [block.split(". ")[0] for block in open_(said)]
    assert len(set(labels)) == len(labels)
    assert len([t for t in said if t.startswith("NOT KEPT: ")]) == states.count("too old")
    assert len([t for t in said if t.startswith("REMOVED: ")]) == (asked == "removed")
    if left:
        verdict = f"NOT DONE: {len(left)} lead"
    elif leads == "standby":
        verdict = "Done for now: this Pi does not lead."
    elif "too old" in states:
        verdict = "Done, except what this bucket's retention refuses: "
    elif set(states) == {"removed"}:
        verdict = "Done: there is no lead left to copy from."
    else:
        verdict = "Done: nothing is left to copy"
    assert said[-1].startswith(verdict), said
    assert ended is not bool(left)
    assert not any(text.startswith(("Done", "NOT DONE")) for text in said[:-1])


def test_an_old_lead_that_never_had_own_hours_is_named_until_it_was_asked(three):
    first, second = (three.lead_id(url) for url in (STANDBY_URL, LEAD_URL))
    for ref, others in ((first, 1), (second, 0), (first, 0)):
        copy, said = three.copier(THIRD_URL, ref, own_node_id=NEW)
        assert copy.run() is not bool(others) and len(open_(said)) == others


def test_an_old_lead_whose_own_hours_were_compared_in_part_is_still_named(three):
    three.fakes[THIRD_URL].points[LOCAL] = {}
    first, second = (three.lead_id(url) for url in (STANDBY_URL, LEAD_URL))
    copy, _ = three.copier(THIRD_URL, second, own_node_id=NODE2)
    record, calls = copy.ledger.record, []

    def stops(*args):
        calls.append(args)
        if len(calls) == 5:
            raise Killed()
        record(*args)

    copy.ledger.record = stops
    with pytest.raises(Killed):
        copy.run()
    for ref, others in ((first, 1), (second, 0), (first, 0)):
        copy, said = three.copier(THIRD_URL, ref, own_node_id=NODE2)
        assert copy.run() is not bool(others) and len(open_(said)) == others


def test_an_old_lead_that_is_a_standby_again_is_named(three):
    """The second lead says that it took the role from it."""
    three.fakes[THIRD_URL].points[LOCAL] = {}
    path, old = three.paths[THIRD_URL].fleet, three.lead_id(LEAD_URL)
    fleet = json.loads(path.read_text())
    for entry in fleet["leads"]:
        if entry["lead_id"] == old:
            entry["role"] = "standby"
    path.write_text(json.dumps(fleet))
    copy, said = three.copier(THIRD_URL, three.lead_id(STANDBY_URL), own_node_id=NODE2)
    assert copy.run() is False and old[:8] in open_(said)[0]
    copy, said = three.copier(THIRD_URL, old, own_node_id=NODE2)
    assert copy.run() is True and open_(said) == []


# -- refusals -------------------------------------------------------------------------


def refused(home, **kw) -> str:
    copy, said = home.copier(**kw)
    writes = {name: len(points) for name, points in home.fakes[STANDBY_URL].points.items()}
    try:
        assert copy.run() is False
    except Refusal as err:
        said.append(str(err))
    assert writes == {name: len(p) for name, p in home.fakes[STANDBY_URL].points.items()}
    return "\n".join(said)


def test_a_lead_that_was_not_named_there_says_what_to_run(home, monkeypatch):
    old, paths = home.leads[LEAD_URL], home.paths[STANDBY_URL]
    old.history_reader = None

    def command(text) -> str:
        return re.search(r"^  sudo smoking-pi fleet lead share-history --with (.*)$", text,
                         re.MULTILINE)[1]

    ref = command(refused(home))
    assert ref == reader_of(paths)
    # A key that would change within the days that the name is good for makes
    # way for a new one first.
    paths.lead_client.unlink()
    with monkeypatch.context() as patched:
        patched.setattr(pki, "LEAD_CLIENT_LIFETIME_DAYS",
                        pki.LEAD_CLIENT_RENEW_DAYS + settings.HISTORY_READER_DAYS)
        pki.ensure_lead_client(paths, home.leads[STANDBY_URL].ca, home.lead_id(STANDBY_URL))
    short = reader_of(paths)
    ref = command(refused(home))
    assert ref == reader_of(paths) != short and command(refused(home)) == ref
    # What it says is what the other lead takes.
    value = admin.share_history(home.paths[LEAD_URL], ref, home.clock())["new"]["value"]
    old.history_reader = settings.history_reader({"FLEET_LEAD_SHARE_HISTORY": value})
    copy, said = home.copier()
    assert copy.run() is True and ref.replace(":", ", key SHA-256 ") in said[0]


def test_a_copy_that_loses_its_leave_half_way_goes_on_once_it_is_named_again(home):
    copy, said = home.copier()
    count = copy.remote.count

    def ends(name, hour):
        if len(copy.ledger.hours(f"node-{NODE}")) == 5:
            home.clock.advance(settings.HISTORY_READER_DAYS * 86400)
        return count(name, hour)

    copy.remote.count = ends
    assert copy.run() is False and "fleet lead share-history --with" in open_(said)[0]
    home.share(STANDBY_URL)
    copy, _ = home.copier()
    assert copy.run() is True
    assert_all_here(home)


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
    copy, said = home.copier()
    hour = copy._hour

    def fills(*args):
        hour(*args)
        free[0] = copyhistory.RESERVE_BYTES - 1

    copy._hour = fills
    assert copy.run() is False and "Stopped: less than" in open_(said)[0]
    assert sum(len(copy.ledger.hours(b)) for b in copy.ledger.buckets()) == 1


def test_clickhouse_here_is_refused(home):
    assert "ClickHouse" in refused(home, env={"TSDB_TYPE": "clickhouse"})


def test_a_lead_that_never_led_has_nothing_to_copy_from(tmp_path):
    home = FullHome(tmp_path)
    copy, said = home.copier(to=LEAD_URL)
    assert copy.run() is True and said == ["Done: there is no lead left to copy from."]
    home.start_standby()
    copy, _ = home.copier(to=LEAD_URL, ref=home.lead_id(STANDBY_URL))
    with pytest.raises(Refusal, match="never led|does not let"):
        copy.run()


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
        assert any("DELETED on" in text and "1 hours, the first Kitchen Pi" in text
                   for text in said)
    assert gaps(home, STANDBY_URL) == around(home, lost)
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
    assert copy.run() is False
    old = home.fakes[LEAD_URL].points[f"node-{NODE}"]
    kept = sorted(home.counts(LEAD_URL, f"node-{NODE}"))[6]
    for key in [k for k in old if k[3] // 10**9 < kept]:
        del old[key]
    copy, said = home.copier()
    assert copy.run() is True and any("DELETED on" in text and "3 hours" in text for text in said)
    [(since, until)] = gaps(home, STANDBY_URL)
    assert since <= kept - 3 * HOUR and until == min(times(home, LEAD_URL))


def test_data_deleted_there_during_the_copy_is_not_called_an_older_release(home):
    copy, said = home.copier()
    count, old = copy.remote.count, home.leads[LEAD_URL].store

    def deletes(name, hour):
        if name == f"node-{NODE3}" and copy.ledger.hours(name):
            old.delete_data(NODE3, frozen=True)
        return count(name, hour)

    copy.remote.count = deletes
    assert copy.run() is False and "data was deleted on" in open_(said)[0]
    assert "release" not in open_(said)[0]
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
    copy, said = home.copier(sleep=slept.append,
                             transport=Flaky(40, 10**6, **{LEAD_URL: home.leads[LEAD_URL]}))
    assert copy.run() is False
    assert re.search("after 15 minutes: .* does not answer .refused.", open_(said)[0])


# -- what stays on record -------------------------------------------------------------

D = 86400
SINCE_SETUP, STILL = -math.inf, math.inf


def lead(name, *terms, lacks=(), joined=None, held=(), undone=()) -> Source:
    return Source(name, [Term(*t) for t in terms], list(lacks), joined, list(held), list(undone))


FIRST = SINCE_SETUP, 9 * D, None, "here"
LAST = 9 * D, STILL, "there", None


@pytest.mark.parametrize("gaps, leads, left", [
    # That lead handed over at day 9; the probe's reports are minutes apart.
    ([[0, 9 * D + 300]], [lead("here", LAST),
                          lead("there", FIRST, lacks=[(9 * D - 60, STILL)],
                               held=[(60, 9 * D)])], []),
    # The same, and it handed over on a release that did not record to whom.
    ([[0, 9 * D + 300]], [lead("here", LAST),
                          lead("there", (*FIRST[:3], None), lacks=[(9 * D - 60, STILL)],
                               held=[(60, 9 * D)])], []),
    # The probe joined that lead at day 2, and it was sent nothing older...
    ([[0, 9 * D + 300]], [lead("here", LAST),
                          lead("there", FIRST, lacks=[(9 * D - 60, STILL)], joined=2 * D,
                               held=[(2 * D + 60, 9 * D)])], []),
    # ...or it does not say so.
    ([[0, 9 * D + 300]], [lead("here", LAST),
                          lead("there", FIRST, lacks=[(9 * D - 60, STILL)],
                               held=[(2 * D + 60, 9 * D)])], [(0, 2 * D + 60, "silent")]),
    # Nobody was copied from.
    ([[0, 9 * D]], [lead("here", LAST)], [(0, 9 * D, "led")]),
    # The probe was silent for three days around that move.
    ([[0, 11 * D]], [lead("here", LAST),
                     lead("there", FIRST, lacks=[(8 * D, STILL)], held=[(60, 8 * D)])],
     [(8 * D, 11 * D, "silent")]),
    # Two hours of that lead were not copied, and one it deleted.
    ([[0, 9 * D + 300]],
     [lead("here", LAST), lead("there", FIRST, lacks=[(9 * D - 60, STILL)], held=[(60, 9 * D)],
                               undone=[(D, D + HOUR), (D + HOUR, D + 2 * HOUR), (0, HOUR)])],
     [(0, HOUR, "undone"), (D, D + 2 * HOUR, "undone")]),
    # A third lead led for 3 minutes in between: they handed over to it...
    ([[0, 9 * D + 200]], [lead("here", (9 * D + 180, STILL, "third", None)),
                          lead("there", (*FIRST[:3], "third"), lacks=[(9 * D - 60, STILL)],
                               held=[(60, 9 * D)])],
     [(9 * D - 60, 9 * D + 200, "led")]),
    # ...on a release that did not record to whom...
    ([[0, 9 * D + 200]], [lead("here", (9 * D + 180, STILL, "third", None)),
                          lead("there", (*FIRST[:3], None), lacks=[(9 * D - 60, STILL)],
                               held=[(60, 9 * D)])],
     [(9 * D - 60, 9 * D + 200, "led")]),
    # ...or this lead does not know it, and took the role as if from the first one.
    ([[0, 9 * D + 200]], [lead("here", LAST),
                          lead("there", (*FIRST[:3], "third"), lacks=[(9 * D - 60, STILL)],
                               held=[(60, 9 * D)])],
     [(9 * D - 60, 9 * D + 200, "led")]),
    # The third one's history is here too. The probe never reported to it.
    ([[9 * D - 60, 9 * D + 200]],
     [lead("here", (9 * D + 180, STILL, "third", None)),
      lead("there", (*FIRST[:3], "third"), lacks=[(9 * D - 60, STILL)]),
      lead("third", (9 * D, 9 * D + 180, "there", "here"), lacks=[(-7 * D, STILL)])], []),
    # It led for a day, and the first one was not copied: that day tells
    # nothing of the time before.
    ([[0, 10 * D + 300]],
     [lead("here", (10 * D, STILL, "third", None)),
      lead("third", (9 * D, 10 * D, "there", "here"), lacks=[(-7 * D, STILL)])],
     [(0, 10 * D + 300, "led")]),
    # That lead took the role itself at day 4, from a third one.
    ([[0, 9 * D + 300]],
     [lead("here", LAST),
      lead("there", (4 * D, 9 * D, "third", "here"), lacks=[(0, 4 * D + 300), (9 * D - 60, STILL)],
           held=[(4 * D, 9 * D)])], [(0, 4 * D + 300, "led")]),
    # It took the role from this lead and gave it back.
    ([[2 * D - 60, 5 * D + 300]],
     [lead("here", (SINCE_SETUP, 2 * D, None, "there"), (5 * D, STILL, "there", None)),
      lead("there", (2 * D, 5 * D, "here", "here"), lacks=[(0, 2 * D + 60), (5 * D - 60, STILL)],
           held=[(2 * D, 5 * D)])], []),
    # The same, from before this lead kept a record of its terms.
    ([[2 * D - 60, 5 * D + 300]],
     [lead("here", (5 * D, STILL, "there", None)),
      lead("there", (2 * D, 5 * D, "here", "here"), lacks=[(0, 2 * D + 60), (5 * D - 60, STILL)],
           held=[(2 * D, 5 * D)])], [(2 * D - 60, 2 * D + 60, "led")]),
    # The role went there and back twice within an hour. One clock is late.
    ([[60, 1200], [1800, 3000]],
     [lead("here", (SINCE_SETUP, 600, None, "there"), (1190, 2000, "there", "there"),
           (2990, STILL, "there", None)),
      lead("there", (590, 1200, "here", "here"), (1990, 3000, "here", "here"),
           lacks=[(-7 * D, 700), (1100, 2100), (2900, STILL)])], []),
    # The role went there, back and there again before the probe reported.
    ([[0, 9 * D + 1800]],
     [lead("here", (9 * D, 9 * D, "there", "there"), (9 * D, STILL, "there", None)),
      lead("there", FIRST, (9 * D, 9 * D, "here", "here"), lacks=[(9 * D, STILL)],
           held=[(60, 9 * D)])], []),
    # The probe reported to that lead once, in the second in which it gave the
    # role back.
    ([[2 * D, 2 * D + 1800]],
     [lead("here", (SINCE_SETUP, D, None, "there"), (2 * D, STILL, "there", None)),
      lead("there", (D, 2 * D, "here", "here"), lacks=[(D, 2 * D), (2 * D, STILL)],
           held=[(2 * D, 2 * D)])], []),
    # That lead was lost at 10:00 of day 9 and came back a day later: it had
    # led until then for all it knew.
    ([[0, 9 * D + 300]],
     [lead("here", LAST),
      lead("there", (SINCE_SETUP, 10 * D, None, "here"), lacks=[(9 * D - 600, STILL)],
           held=[(60, 9 * D)])], []),
])
def test_only_what_is_here_leaves_the_record(gaps, leads, left):
    me, *sources = leads
    assert copyhistory.still_missing(gaps, me._replace(lacks=gaps), sources,
                                     lambda since, until: [(since, until)]) == left


def test_a_record_has_as_many_periods_as_another_lead_takes():
    """The nearest ones are joined: the record says more, never less."""
    gone = [(at * D, at * D + HOUR) for at in range(1, copyhistory.MAX_PERIODS + 1)]
    gone.append((9 * D + 2 * HOUR, 9 * D + 3 * HOUR))
    left = copyhistory.still_missing(
        [[0, 300 * D]], lead("here"),
        [lead("there", held=[(0, 300 * D)], undone=gone)], lambda since, until: [])
    assert len(gone) > copyhistory.MAX_PERIODS
    assert len(left) == copyhistory.MAX_PERIODS
    assert (9 * D, 9 * D + 3 * HOUR, "undone") in left
    assert all(any(a <= since and until <= b for a, b, _why in left) for since, until in gone)


def test_the_values_of_an_hour_whatever_lines_they_are_on():
    series, odd = r"odd\,\ name,k\=ey=a\b\,\=\ c", 'm,t="x"'
    text = r'''text="two
lines 7
b, c=1 5
\" end\\"'''
    joined = f"{series} {text},\"n=1i,x\\ y=2.5e-07 100\n{odd} v=t 7\n{odd} v=t 8\n"
    split = f'{odd} v=t 8\n{series} "n=1i 100\n{series} x\\ y=2.5e-07 100\n' \
            f"{odd} v=t 7\n{series} {text} 100\n"
    assert {(s.decode(), f.decode(), at) for s, f, at in copyhistory._values(
        gzip.compress(joined.encode()))} == {
            (series, text, 100), (series, '"n=1i', 100), (series, r"x\ y=2.5e-07", 100),
            (odd, "v=t", 7), (odd, "v=t", 8)}
    assert sorted(copyhistory._values(gzip.compress(joined.encode()))) == sorted(
        copyhistory._values(gzip.compress(split.encode())))


def gaps(home, url) -> list:
    return json.loads(home.leads[url].registry.node_store(NODE)["gaps"] or "[]")


def times(home, url) -> set[int]:
    """When each point of the probe that the lead at ``url`` holds was measured."""
    return {ns // 10**9 for *_, ns in home.fakes[url].points.get(f"node-{NODE}", {})}


def around(home, hour) -> list:
    """The time around the hour in which this lead has no point."""
    here = times(home, STANDBY_URL)
    return [[max(at for at in here if at < hour), min(at for at in here if at >= hour + HOUR)]]


def drop(home, url, since, until) -> None:
    """The lead at ``url`` loses what it holds of the probe from then."""
    points = home.fakes[url].points[f"node-{NODE}"]
    for key in [k for k in points if since <= k[3] // 10**9 < until]:
        del points[key]


def beside(home, measurement) -> int:
    """This lead gets two values of the ``measurement`` a minute before and
    after a copied point in the middle of its hour. Returns that point's time."""
    at = sorted(at for at in times(home, LEAD_URL) if 900 <= at % HOUR < 1800)[2]
    home.fakes[STANDBY_URL].put(f"node-{NODE}", "".join(
        f"{measurement},target=b loss=0 {at + by}\n" for by in (-60, 60)), "s")
    return at


def assert_missing_on_record(home, url, measured) -> None:
    """The guarantee: what was measured and is not here is on record."""
    lacked = measured - times(home, url)
    assert lacked
    record = gaps(home, url)
    assert not [at for at in lacked if not any(a <= at <= b for a, b in record)]
    assert home.view(url)["history"] is not None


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
    for url in (LEAD_URL, STANDBY_URL):
        home.share(THIRD_URL, url)
    return home


@pytest.mark.parametrize("order", [(LEAD_URL, STANDBY_URL), (STANDBY_URL, LEAD_URL)])
def test_the_record_closes_when_the_history_of_both_earlier_leads_is_here(three, order):
    first, second = order
    copy, said = three.copier(to=THIRD_URL, ref=three.lead_id(first))
    assert whole(copy)
    # What the other one measured is said to be missing, all of it.
    left = gaps(three, THIRD_URL)
    assert left and any("stays on record" in text for text in said)
    other = {LEAD_URL: three.lead_id(LEAD_URL)[:8], STANDBY_URL: "Staging"}[second]
    assert open_(said)[0].splitlines()[2].endswith(f"copy-history --from {other}")
    assert_missing_on_record(three, THIRD_URL, times(three, second))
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
    assert whole(copy)
    [(since, until)] = gaps(three, THIRD_URL)
    assert since <= three.moved_at and until >= int(three.moved_at) + 10 * HOUR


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
    home.share(LEAD_URL, STANDBY_URL)
    assert len(gaps(home, LEAD_URL)) == 1
    before = times(home, LEAD_URL)
    copy, said = home.copier(to=LEAD_URL)
    assert copy.run() is True
    assert times(home, STANDBY_URL) <= times(home, LEAD_URL)
    # A silence is not told from a loss, so it stays.
    first = min(times(home, STANDBY_URL))
    assert gaps(home, LEAD_URL) == ([[max(t for t in before if t < first), first]]
                                    if silent else [])
    assert any("measured nothing then" in text for text in said) is bool(silent)


def test_what_the_other_lead_deleted_before_the_copy_stays_on_record(home):
    """Its retention keeps 10 of the 30 hours."""
    measured = times(home, LEAD_URL)
    drop(home, LEAD_URL, 0, int(home.moved_at - 10 * HOUR) // HOUR * HOUR)
    copy, _ = home.copier()
    assert copy.run() is True
    assert_missing_on_record(home, STANDBY_URL, measured)
    assert gaps(home, STANDBY_URL) == [[home.joined_at, min(times(home, LEAD_URL))]]
    # The same when the probe joined again since: it measured before that.
    with home.leads[STANDBY_URL].registry._db(write=True) as db:
        db.execute("UPDATE nodes SET enrolled_at = enrolled_at + 100000")
    copy, _ = home.copier()
    assert copy.run() is True
    assert_missing_on_record(home, STANDBY_URL, measured)


@pytest.mark.parametrize("kept", [0, 10])
def test_what_the_other_lead_deleted_of_a_probe_that_left_stays_on_record(tmp_path, kept):
    """Its retention keeps the last hours, or none."""
    home = FullHome(tmp_path)
    home.measure(hours=30)
    leaves(home)
    home.clock.advance(5 * HOUR)
    home.move(STANDBY_URL)
    measured, left = times(home, LEAD_URL), max(times(home, LEAD_URL))
    drop(home, LEAD_URL, 0, left + HOUR if kept == 0 else left // HOUR * HOUR - kept * HOUR)
    home.share(STANDBY_URL)
    copy, said = home.copier()
    assert copy.run() is True
    assert_missing_on_record(home, STANDBY_URL, measured)
    assert gaps(home, STANDBY_URL) == [[home.joined_at, min(times(home, LEAD_URL), default=left)]]
    assert any("Kitchen Pi" in text and "stays on record" in text for text in said)


def test_what_a_probe_measured_before_it_joined_stays_on_record(home):
    """The probe had a store when it joined, and sent 30 days of it. The other
    lead deleted them."""
    with home.leads[LEAD_URL].registry._db(write=True, retired_ok=True) as db:
        db.execute("UPDATE nodes SET seed_report = '{}'")
    copy, _ = home.copier()
    assert copy.run() is True
    assert gaps(home, STANDBY_URL) == [[home.joined_at - 30 * 86400, min(times(home, LEAD_URL))]]


def test_the_last_hours_the_other_lead_lost_stay_on_record(home):
    """Its InfluxDB was restored from a backup of 5 hours before the move."""
    measured = times(home, LEAD_URL)
    drop(home, LEAD_URL, home.moved_at - 5 * HOUR, math.inf)
    copy, said = home.copier()
    assert copy.run() is True
    assert_missing_on_record(home, STANDBY_URL, measured)
    assert any("measured nothing then, or its points were deleted" in text for text in said)


def test_hours_deleted_there_during_the_copy_stay_on_record(three):
    measured = times(three, LEAD_URL)
    start = min(measured) // HOUR * HOUR
    copy, _ = three.copier(to=THIRD_URL, ref=three.lead_id(LEAD_URL))
    count = copy.remote.count

    def drops(name, hour):
        if name == f"node-{NODE}" and hour == start + 5 * HOUR:
            drop(three, LEAD_URL, hour, start + 20 * HOUR)
        return count(name, hour)

    copy.remote.count = drops
    assert whole(copy)
    copy, _ = three.copier(to=THIRD_URL, ref=three.lead_id(STANDBY_URL))
    assert copy.run() is True
    assert_missing_on_record(three, THIRD_URL, measured)


@pytest.mark.parametrize("deleted", ["expired", "delete-data"])
@pytest.mark.parametrize("order", [(LEAD_URL, STANDBY_URL), (STANDBY_URL, LEAD_URL)])
def test_a_lead_that_lost_all_of_a_probe_closes_nothing(three, deleted, order):
    measured = times(three, LEAD_URL)
    if deleted == "expired":
        drop(three, LEAD_URL, 0, math.inf)
    else:
        assert three.leads[LEAD_URL].store.delete_data(NODE, frozen=True) == "deleted"
        three.fakes[LEAD_URL].points.pop(f"node-{NODE}")
    for _run in range(2):
        for url in order:
            copy, said = three.copier(to=THIRD_URL, ref=three.lead_id(url))
            assert whole(copy)
            assert_missing_on_record(three, THIRD_URL, measured)
            assert any("Kitchen Pi" in text and "stays on record" in text for text in said)
    # What the second lead held is off the record all the same.
    [(_since, until)] = gaps(three, THIRD_URL)
    assert until <= three.moved_at + HOUR


def test_hours_a_standby_copied_and_the_lead_then_lost_stay_on_record(tmp_path):
    """The lead that lost them could not count them after the move: a late
    point may have come to them."""
    home = FullHome(tmp_path)
    home.start_standby()
    home.measure(hours=30)
    home.share(STANDBY_URL)
    copy, _ = home.copier()
    assert copy.run() is True
    start = min(times(home, LEAD_URL)) // HOUR * HOUR
    drop(home, LEAD_URL, 0, start + 3 * HOUR)  # the first hours of its bucket
    drop(home, LEAD_URL, start + 9 * HOUR, start + 10 * HOUR + 1800)  # one and a half inside
    home.moved_at = home.clock()
    home.move(STANDBY_URL)
    home.measure(hours=3)
    home.report(STANDBY_URL)
    for _run in range(2):
        copy, said = home.copier()
        assert copy.run() is True and any("DELETED on" in text for text in said)
        assert gaps(home, STANDBY_URL) == [[home.joined_at, start + 3 * HOUR],
                                           [start + 9 * HOUR, start + 11 * HOUR]]


@pytest.mark.parametrize("led", [3, 40])
def test_a_third_lead_that_led_for_minutes_stays_on_record(tmp_path, led):
    home = FullHome(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    home.measure(hours=5, every=60)
    home.move(STANDBY_URL)
    home.measure(hours=led / 60, every=60)
    home.move(THIRD_URL)
    home.measure(hours=3, every=60)
    for url in (LEAD_URL, STANDBY_URL):
        home.share(THIRD_URL, url)
    copy, said = home.copier(to=THIRD_URL, ref=home.lead_id(LEAD_URL))
    assert whole(copy) and "--from Staging" in open_(said)[0]
    assert_missing_on_record(home, THIRD_URL, times(home, STANDBY_URL))
    [(since, until)] = gaps(home, THIRD_URL)
    assert until - since < led * 60 + 300
    copy, _ = home.copier(to=THIRD_URL, ref=home.lead_id(STANDBY_URL))
    assert copy.run() is True and gaps(home, THIRD_URL) == []


def test_a_lead_that_was_lost_and_came_back_is_copied_from(tmp_path, monkeypatch):
    """The probe kept what it measured in between, and sent it to this lead."""
    home = FullHome(tmp_path)
    monkeypatch.setattr(protocol, "now_rfc3339", lambda: iso(home.clock()))
    home.measure(hours=10)
    home.start_standby()
    lost = home.leads.pop(LEAD_URL)
    home.measure(hours=4)
    home.take(STANDBY_URL)
    home.measure(hours=3)
    home.leads[LEAD_URL] = lost
    assert stepdown.check_once(lost.paths, lost.lead, lost.ca, lost.registry,
                               Wsgi(**home.leads))
    home.share(STANDBY_URL)
    copy, _ = home.copier()
    assert copy.run() is True and gaps(home, STANDBY_URL) == []
    assert times(home, LEAD_URL) <= times(home, STANDBY_URL)


def test_what_was_copied_to_a_bucket_that_is_gone_is_no_evidence(home):
    copy, _ = home.copier()
    assert copy.run() is True
    name = f"node-{NODE}"
    bucket_id = home.leads[STANDBY_URL].registry.node_store(NODE)["bucket_id"]
    assert copy.ledger.sources(name, bucket_id)[0].held
    assert copy.ledger.sources(name, "another") == []


def test_only_hours_counted_after_the_source_led_last_are_evidence(tmp_path):
    ledger = copyhistory.Ledger(tmp_path / "ledger.db", "there")

    def held(term, span):
        ledger.listed(term, [], {"node-a": ("here", span, [], None)})
        return [s.held for s in ledger.sources("node-a", "here")]

    assert held(None, (0, 0)) == []
    held("first", (0, 0))
    ledger.record("node-a", 0, Row("done", 5, "first", 10, 20))
    assert held("first", None) == [[(10, 20)]]
    assert held("second", None) == [[]]


def test_a_standby_copies_from_a_lead_that_retired_before(tmp_path):
    home = FullHome(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    home.measure(hours=30)
    home.move(STANDBY_URL)
    home.measure(hours=3)
    home.report(STANDBY_URL)
    home.share(THIRD_URL)
    copy, said = home.copier(to=THIRD_URL, ref=home.lead_id(LEAD_URL))
    assert copy.run() is False  # the lead that leads was not asked
    assert [w[4] for w in commands(said) if w[2] == "copy-history"] == ["Staging"]
    assert "once more" not in copyhistory.status_text(home.paths[THIRD_URL])
    home.move(THIRD_URL)
    home.measure(hours=3)
    home.fakes[LEAD_URL].read.clear()
    home.leads[LEAD_URL].history.count = None  # nothing is counted there again
    copy, _ = home.copier(to=THIRD_URL, ref=home.lead_id(LEAD_URL))
    assert whole(copy) and home.fakes[LEAD_URL].read == []
    [(since, until)] = gaps(home, THIRD_URL)  # the second lead's three hours
    assert 3 * HOUR <= until - since < 5 * HOUR
    home.share(THIRD_URL, STANDBY_URL)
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
    home.share(LEAD_URL, STANDBY_URL)
    lacked = gaps(home, LEAD_URL)
    copy, _ = home.copier(to=LEAD_URL, ref=home.lead_id(STANDBY_URL))
    assert whole(copy) and gaps(home, LEAD_URL) == lacked != []
    home.move(LEAD_URL)
    home.measure(hours=1)
    copy, _ = home.copier(to=LEAD_URL, ref=home.lead_id(STANDBY_URL))
    assert whole(copy)
    [(since, _until)] = gaps(home, LEAD_URL)  # the third lead's hours
    assert since > lacked[0][1]


def test_what_one_lead_deleted_stays_on_record_when_the_next_one_is_copied(three):
    measured = times(three, LEAD_URL)
    drop(three, LEAD_URL, 0, int(three.moved_at - 10 * HOUR) // HOUR * HOUR)
    for url in (LEAD_URL, STANDBY_URL):
        copy, _ = three.copier(to=THIRD_URL, ref=three.lead_id(url))
        assert whole(copy)
    assert_missing_on_record(three, THIRD_URL, measured)
    assert gaps(three, THIRD_URL) == [[three.joined_at, min(times(three, LEAD_URL))]]


def test_a_host_that_joined_after_the_move_copies_from_the_old_lead(tmp_path):
    home = FullHome(tmp_path)
    home.move(STANDBY_URL)
    home.join_lead(THIRD_URL, "Third", to=STANDBY_URL)
    home.share(THIRD_URL)
    copy, _ = home.copier(to=THIRD_URL, ref=home.lead_id(LEAD_URL))
    assert whole(copy)
    for name in (f"node-{NODE2}", f"node-{NODE3}", "fleet"):
        assert home.fakes[THIRD_URL].points[name] == home.fakes[LEAD_URL].points[name]


def joins_again(home, url: str, node_id: str) -> None:
    with home.leads[url].registry._db(write=True) as db:
        db.execute("UPDATE nodes SET state = 'active', enrolled_at = ? WHERE node_id = ?",
                   (int(home.clock()), node_id))


@pytest.mark.parametrize("how", ["left before the move", "revoked before its first report",
                                 "joined the other lead, which led again"])
def test_a_copy_does_not_shorten_what_a_probe_sends_when_it_joins_again(tmp_path, how):
    """The probe keeps its own measurements. What was copied here ends where
    it left the other lead, and more of its time may be on a third one."""
    def since(copied: bool) -> int:
        home = FullHome(tmp_path / str(copied))
        home.measure(hours=2)
        home.move(STANDBY_URL)
        new, node_id = home.leads[STANDBY_URL], NODE3
        if how == "revoked before its first report":
            node_id = NODE2
            admin.revoke(home.paths[STANDBY_URL], NODE2, standby_cfg((STANDBY_URL,)))
        if copied:
            home.share(STANDBY_URL)
            copy, _ = home.copier()
            assert copy.run() is True
            assert home.view(STANDBY_URL, node_id)["data"]["state"] == "closed"
        home.clock.advance(10 * 86400)
        if how == "joined the other lead, which led again":
            home.move(LEAD_URL)
            joins_again(home, LEAD_URL, node_id)
            home.clock.advance(5 * 86400)
            new = home.move(STANDBY_URL)
        else:
            joins_again(home, STANDBY_URL, node_id)
        row = new.store.ensure_bucket(node_id)
        assert row["seed_wanted"] and row["closed_at"] is None
        return row["seed_since"] - home.joined_at

    assert since(copied=True) == since(copied=False)


def test_a_copied_probe_with_no_store_that_joins_again_is_verified_from_then(tmp_path):
    """InfluxDB was down when it joined, so its first points waited in its queue."""
    home = FullHome(tmp_path)
    home.move(STANDBY_URL)
    home.share(STANDBY_URL)
    assert home.copier()[0].run() is True
    new, fake = home.leads[STANDBY_URL], home.fakes[STANDBY_URL]
    fake.down = True
    _key, joined = enroll(new, home.paths[STANDBY_URL], node_id=NODE3, name="Shed")
    assert joined.store is None
    fake.down = False
    home.clock.advance(2 * HOUR)
    new.store.check(force=True)
    status, _ = call(new, "POST", "/fleet/heartbeat", heartbeat_body(
        node_id=NODE3, epoch=new.endpoints.epoch, node_name="Shed",
        capabilities=["influxdb", "replication", "reconcile"]), cert_pem=joined.cert_chain[0])
    assert status == 200
    assert new.registry.node_store(NODE3)["seed_since"] == \
        new.registry.node(NODE3)["enrolled_at"]


def leaves(home, url=LEAD_URL) -> None:
    lead = home.leads[url]
    assert lead.registry.set_state(NODE, "left", "drained")
    lead.store.close(NODE)


def comes_back(home, url) -> str:
    """The certificate of the probe, which joined the lead at ``url`` again."""
    lead = home.leads[url]
    status, out = call(lead, "POST", "/fleet/enroll", enroll_body(join_string(lead))[1])
    assert status == 200, out
    return out["cert_chain"][0]


def reports(home, url, certificate, hours=1) -> None:
    """The probe, which has no store, reports to that lead and sends it its
    points."""
    service, name = home.leads[url], f"node-{NODE}"
    for n in range(hours * 4 + 1):
        for store_id in (None, service.store.store_id()):
            status, out = call(service, "POST", "/fleet/heartbeat", dict(heartbeat_body(
                epoch=service.endpoints.epoch, capabilities=["influxdb", "replication",
                                                             "reconcile"]),
                store_id=store_id), cert_pem=certificate)
            assert status == 200, out
        home.fakes[url].put(name, f"latency,target=a loss=0 {int(home.clock())}", "s")
        home.clock.advance(900)


def cut(copy, hour, name=f"node-{NODE}") -> None:
    """InfluxDB here takes one point of that hour, and refuses the rest."""
    write = copy.writer.write_packed

    def one(org, bucket, body):
        lines = gzip.decompress(body).splitlines(True)
        if bucket != name or int(lines[0].rsplit(b" ", 1)[1]) // 10**9 // HOUR * HOUR != hour:
            return write(org, bucket, body)
        write(org, bucket, gzip.compress(lines[0]))
        raise InfluxRefused(400)

    copy.writer.write_packed = one


@pytest.mark.parametrize("how", ["back at the new lead", "back at the next lead",
                                 "the copy was stopped", "copied before the move only",
                                 "the new lead had led before"])
def test_a_lead_does_not_vouch_for_what_its_own_copy_did_not_complete(tmp_path, how):
    """A probe with no store leaves the first lead and joins again later. The
    second lead has part of an hour of it, and the third one copies from the
    second alone."""
    home = FullHome(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    if how == "the new lead had led before":
        for url in (STANDBY_URL, LEAD_URL):
            home.move(url)
            home.measure(hours=3)
    home.measure(hours=10)
    hour = int(home.clock()) // HOUR * HOUR - 4 * HOUR
    leaves(home)
    if how == "copied before the move only":
        home.start_standby()
        home.clock.advance(2 * HOUR)
    else:
        home.move(STANDBY_URL)
    home.share(STANDBY_URL)
    copy, _ = home.copier()
    cut(copy, hour)
    if how == "the copy was stopped":
        copy._end = None
        with pytest.raises(TypeError):
            copy.run()
    else:
        assert copy.run() is False
    if how == "copied before the move only":
        home.move(STANDBY_URL)
    if how != "back at the next lead":
        certificate = comes_back(home, STANDBY_URL)
        reports(home, STANDBY_URL, certificate, hours=3)
        history = home.view(STANDBY_URL)["history"]
        assert history is not None
        if how == "back at the new lead":  # and what is older than that hour is here
            assert history["starts"] is None and len(history["missing"]) == 1
    home.move(THIRD_URL)
    if how == "back at the next lead":
        certificate = comes_back(home, THIRD_URL)
    reports(home, THIRD_URL, certificate, hours=3)

    measured = {at for at in times(home, LEAD_URL) if at // HOUR * HOUR == hour}
    for url, ref in ((STANDBY_URL, STANDBY_URL), (LEAD_URL, LEAD_URL)):
        home.share(THIRD_URL, url)
        copy, _ = home.copier(to=THIRD_URL, ref=home.lead_id(ref))
        assert whole(copy)
        if url == STANDBY_URL:
            assert_missing_on_record(home, THIRD_URL, measured)
    assert not [p for p in gaps(home, THIRD_URL) if p[0] < hour + HOUR and hour < p[1]]


def test_what_a_probe_sent_between_its_last_report_and_its_leaving_stays_on_record(tmp_path):
    home = FullHome(tmp_path)
    home.join_lead(THIRD_URL, "Third")
    home.measure(hours=3)
    leaves(home)
    home.move(STANDBY_URL)
    reports(home, STANDBY_URL, comes_back(home, STANDBY_URL))
    home.fakes[STANDBY_URL].put(f"node-{NODE}", f"latency,target=a loss=0 {int(home.clock())}", "s")
    home.clock.advance(60)
    leaves(home, STANDBY_URL)
    home.clock.advance(4 * HOUR)
    home.move(THIRD_URL)
    home.share(THIRD_URL, LEAD_URL)
    assert whole(home.copier(to=THIRD_URL, ref=home.lead_id(LEAD_URL))[0])
    assert_missing_on_record(home, THIRD_URL, times(home, STANDBY_URL))
    assert gaps(home, THIRD_URL)[-1][1] < home.clock() - 3 * HOUR


@pytest.mark.parametrize("both", [False, True])
def test_a_probe_that_joins_again_after_a_whole_copy_lacks_nothing(tmp_path, both):
    """``both``: it joined the old lead again first, and left it once more.
    That lead then cannot say that it was sent nothing from before."""
    home = FullHome(tmp_path)
    home.measure(hours=10)
    leaves(home)
    home.move(STANDBY_URL)
    home.share(STANDBY_URL)
    copy, _ = home.copier()
    cut(copy, int(home.clock()) // HOUR * HOUR - 4 * HOUR)
    assert copy.run() is False
    assert home.view(STANDBY_URL)["history"]["missing"]
    if both:
        home.move(LEAD_URL)
        reports(home, LEAD_URL, comes_back(home, LEAD_URL), hours=3)
        leaves(home)
        home.move(STANDBY_URL)
        home.share(STANDBY_URL)
    copy, _ = home.copier()
    assert copy.run() is True
    reports(home, STANDBY_URL, comes_back(home, STANDBY_URL), hours=3)
    assert home.view(STANDBY_URL)["history"] == (
        {"starts": iso(min(times(home, LEAD_URL))), "missing": []} if both else None)
    assert gaps(home, STANDBY_URL) == (
        [[home.joined_at - 30 * 86400, min(times(home, LEAD_URL))]] if both else [])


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
    assert copy.run() is False
    copy.ledger.record("fleet", copy.ledger.buckets()["fleet"][0], Row("failed", 5, why="why"))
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
