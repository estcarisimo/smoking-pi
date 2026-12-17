"""What the fleet agent leaves in the spool for the path meter about a loss
episode the lead saw."""

from common import episode_request
from common.spool import Spool

T = 1_765_000_000


def get(path, now=T):
    return episode_request.get(now, {"SPOOL_PATH": path})


def test_each_answer_of_the_lead_reads_back(tmp_path):
    path = str(tmp_path / "s.db")
    Spool(path).remember("a-writer", 1)
    assert get(path) == (False, None)  # nothing answered yet
    episode_request.put(path, True, None, T)
    assert get(path) == (True, None)
    episode_request.put(path, True, T - 900, T)
    assert get(path) == (True, T - 900)
    episode_request.put(path, True, None, T)  # over
    assert get(path) == (True, None)
    episode_request.put(path, False, None, T)  # a lead that does not say
    assert get(path) == (False, None)


def test_a_lead_that_does_not_say_lets_an_episode_run_out(tmp_path):
    """A lead that just restarted knows of no episode yet."""
    path = str(tmp_path / "s.db")
    Spool(path).remember("a-writer", 1)
    episode_request.put(path, True, T - 900, T)
    episode_request.put(path, False, None, T + 60)
    assert get(path, T + 60) == (True, T - 900)
    late = T + episode_request.FRESH_S + 1
    episode_request.put(path, False, None, late)
    assert get(path, late) == (False, None)


def test_an_episode_lasts_only_while_it_is_told(tmp_path):
    path = str(tmp_path / "s.db")
    Spool(path).remember("a-writer", 1)
    episode_request.put(path, True, T - 900, T)
    assert get(path, T + episode_request.FRESH_S) == (True, T - 900)
    assert get(path, T + episode_request.FRESH_S + 1) == (True, None)


def test_no_spool_is_created_by_either_side(tmp_path):
    path = tmp_path / "s.db"
    episode_request.put(str(path), True, T, T)
    assert get(str(path)) == (False, None) and not path.exists()


def test_quiet_hours_write_nothing(tmp_path, monkeypatch):
    path = str(tmp_path / "s.db")
    Spool(path).remember("a-writer", 1)
    episode_request.put(path, True, None, T)
    monkeypatch.setattr(Spool, "remember", lambda *a: 1 / 0)
    episode_request.put(path, True, None, T + 60)


def test_the_row_is_no_measurement(tmp_path):
    """The shipper sends rows of ``batch``; this is not one."""
    path = str(tmp_path / "s.db")
    Spool(path).remember("a-writer", 1)
    episode_request.put(path, True, T, T)
    assert Spool(path).peek(1 << 20) == [] and Spool(path).stats().batches == 0
