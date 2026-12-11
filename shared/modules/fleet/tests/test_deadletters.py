"""`python -m fleet.deadletters`: what the lead refused for good, and
sending it again by hand. Nothing here deletes a measurement, and a
requeued line the lead refuses again comes back counted."""

import io
import json

import pytest
from common.spool import Spool, SpoolWriteApi
from test_shipper import FakeForwarder, P, drain

from fleet import deadletters
from fleet.forwarder import Reply
from fleet.shipper import Shipper

#: Three points, each in its own UTC hour, and the hours they start in.
TIMES = (1765000001, 1765003601, 1765007201)  # 2025-12-06 05:46:41, 06:46:41, 07:46:41 UTC
HOURS = ("2025-12-06T05:00:00Z", "2025-12-06T06:00:00Z", "2025-12-06T07:00:00Z")


def run(*args, **kw):
    out, err = io.StringIO(), io.StringIO()
    code = deadletters.main(list(args), stdout=out, stderr=err, **kw)
    text = out.getvalue()
    return code, (json.loads(text) if text.strip() else None), err.getvalue()


@pytest.fixture
def spool(tmp_path):
    """A spool whose three lines, one per hour, the lead all refused."""
    s = Spool(str(tmp_path / "s.db"))
    api = SpoolWriteApi(s)
    for ts in TIMES:
        api.write(bucket="b", record=P(f"m x=1 {ts}"))
    ids = [b.id for b in s.peek(1 << 20)]
    s.settle(ids, "s", [(f"m x=1 {ts}".encode(), 400) for ts in TIMES])
    return s


def test_the_hours_are_the_ones_the_points_start_in(spool, tmp_path):
    code, result, err = run("list", path=str(tmp_path / "s.db"))
    assert code == 0
    assert result["groups"] == [
        {"hour": h, "status": 400, "lines": 1, "bytes": len(b"m x=1 1765000001"),
         "held_since": result["groups"][i]["held_since"], "tries": 1}
        for i, h in enumerate(HOURS)]
    assert result["lines"] == 3 and result["bytes"] == 3 * len(b"m x=1 1765000001")
    assert all(g["held_since"].endswith("Z") for g in result["groups"])
    assert "never deleted" in err and HOURS[0] in err


def test_a_status_of_its_own_is_a_group_of_its_own(spool, tmp_path):
    """The lead's reason matters: 422 lines may be worth requeueing when
    400 ones are not."""
    spool.requeue([deadletters.parse_hour(HOURS[0])])
    spool.settle([spool.peek(1)[0].id], "s", [(f"m x=1 {TIMES[0]}".encode(), 422)])
    _code, result, _err = run("list", path=str(tmp_path / "s.db"))
    assert [(g["hour"], g["status"], g["tries"]) for g in result["groups"]] == [
        (HOURS[0], 422, 2), (HOURS[1], 400, 1), (HOURS[2], 400, 1)]


def test_requeue_all_puts_every_line_back_and_deletes_nothing(spool, tmp_path):
    code, result, err = run("requeue", "--all", path=str(tmp_path / "s.db"))
    assert code == 0
    assert result == {"requeued_lines": 3, "requeued_bytes": 3 * len(b"m x=1 1765000001"),
                      "hours": list(HOURS)}
    assert "sending order" in err
    st = spool.stats()
    assert (st.lines, st.dead_lines) == (3, 0)
    code, result, _err = run("list", path=str(tmp_path / "s.db"))
    assert code == 0 and result == {"groups": [], "lines": 0, "bytes": 0}


def test_one_hour_at_a_time_and_the_hour_can_be_any_second_in_it(spool, tmp_path):
    code, result, _err = run("requeue", "--hour", "2025-12-06T06:33:17Z",
                             path=str(tmp_path / "s.db"))
    assert code == 0 and result["hours"] == [HOURS[1]] and result["requeued_lines"] == 1
    assert [b.body for b in spool.peek(1 << 20)] == [f"m x=1 {TIMES[1]}".encode()]
    code, result, _err = run("requeue", "--hour", HOURS[0], "--hour", HOURS[2],
                             path=str(tmp_path / "s.db"))
    assert code == 0 and result["hours"] == [HOURS[0], HOURS[2]]
    assert spool.stats().dead_lines == 0


def test_an_hour_with_nothing_in_it_requeues_nothing_and_is_not_an_error(spool, tmp_path):
    code, result, err = run("requeue", "--hour", "2026-01-01T00:00:00Z",
                            path=str(tmp_path / "s.db"))
    assert code == 0 and result == {"requeued_lines": 0, "requeued_bytes": 0, "hours": []}
    assert "nothing to requeue" in err and spool.stats().dead_lines == 3


@pytest.mark.parametrize("args", [(), ("show",), ("list", "--all"), ("requeue",),
                                  ("requeue", "--hour"), ("requeue", "--hour", "yesterday"),
                                  ("requeue", "--hour", "2026-01-01"),
                                  ("requeue", "--all", "--hour", HOURS[0]),
                                  ("requeue", "--hour", HOURS[0], "--all"),
                                  ("requeue", "--force")])
def test_arguments_that_make_no_sense_change_nothing(spool, tmp_path, args):
    code, result, err = run(*args, path=str(tmp_path / "s.db"))
    assert code == 2 and "error" in result and "usage" in err
    assert spool.stats().dead_lines == 3  # nothing moved, nothing lost


def test_no_spool_at_all_is_an_error_not_an_empty_answer(tmp_path):
    code, result, err = run("list", path=str(tmp_path / "none.db"))
    assert code == 1 and "no spool" in result["error"] and "none.db" in err
    assert not (tmp_path / "none.db").exists()  # reading never creates one


def test_an_unreadable_spool_says_so_with_its_kind(tmp_path):
    bad = tmp_path / "s.db"
    bad.write_bytes(b"\x07" * 8192)
    for args in (("list",), ("requeue", "--all")):
        code, result, _err = run(*args, path=str(bad))
        assert code == 1 and "cannot be read" in result["error"]


def test_the_spool_is_the_one_the_settings_name(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOL_PATH", str(tmp_path / "wherever.db"))
    code, result, _err = run("list")
    assert code == 1 and "wherever.db" in result["error"]


def test_the_agent_picks_a_requeued_line_up_without_a_restart(spool, tmp_path):
    """The shipper is already running: its next look finds the rows, so
    requeueing is a command a person runs, not a restart."""
    token = tmp_path / "token"
    token.write_text("T")
    fw = FakeForwarder(*[Reply(204)] * 4)
    sh = Shipper(str(tmp_path / "s.db"), fw, token)
    assert sh.step() == 5.0 and fw.sent == []  # nothing pending: only dead letters
    assert run("requeue", "--all", path=str(tmp_path / "s.db"))[0] == 0
    drain(sh)
    assert [b for _t, b in fw.sent] == [b"\n".join(f"m x=1 {ts}".encode() for ts in TIMES)]
    assert spool.stats().dead_lines == 0


def test_a_requeued_line_the_lead_refuses_again_is_dead_once_more(spool, tmp_path):
    token = tmp_path / "token"
    token.write_text("T")
    fw = FakeForwarder(*[Reply(400, upstream_status=400)] * 40)
    sh = Shipper(str(tmp_path / "s.db"), fw, token)
    run("requeue", "--hour", HOURS[0], path=str(tmp_path / "s.db"))
    for _ in range(6):  # DEAD_STREAK tries before the lines are kept apart
        sh.step()
    _code, result, _err = run("list", path=str(tmp_path / "s.db"))
    assert [(g["hour"], g["tries"]) for g in result["groups"]] == [
        (HOURS[0], 2), (HOURS[1], 1), (HOURS[2], 1)]
    assert result["lines"] == 3  # the same three lines, never a copy
