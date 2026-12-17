from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import episodes
import main
import owners
import status
import store
from fakes import PREFIX, Network, query_for
from test_main import FAR, IPS, TARGETS, routes, run_cycle

from common import episode_request, loss_events
from common.spool import Spool

START = 100_000


def iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def episode_at(now, targets=("D0", "D1")):
    """What detect() returns while an episode that began at START lasts."""
    return {"start": iso(START), "targets": set(targets)}


@pytest.fixture(autouse=True)
def _cap(monkeypatch):
    monkeypatch.setattr(main, "FULL_PER_CYCLE", 2)
    monkeypatch.setattr(main, "WARMUP_PATHS", 3)


def learned(net):
    """Four hourly cycles: the prefix is learned and every destination has
    its address."""
    written = []
    for n in range(4):
        run_cycle(net, 1000 + 3600 * n, written)
    net.calls.clear()


def go(net, now, written, detect=episode_at, limit=60):
    return episodes.round_(now, query=query_for(TARGETS), run=net, write=written.extend,
                           detect_fn=lambda at, query: detect(at),
                           owners=owners.Owners(table=None),
                           rate=20, limit=limit, full_per_cycle=main.FULL_PER_CYCLE)


def lines(points):
    return [p.to_line_protocol() for p in points]


# --- the episode is the alerter's widespread run --------------------------------

def answer(start, end, by_target):
    return {"widespread": [{"start": iso(start), "end": iso(end)}],
            "by_target": [{"target": t, "last_time": iso(at)} for t, at in by_target]}


def test_a_run_whose_last_step_is_recent_is_under_way():
    now = START + 1800
    found = loss_events.under_way(answer(START, now - 300, [("D0_tcp443", now - 300),
                                                         ("D1", START - 600)]), now, 300)
    # Its targets are base names with an event since it began.
    assert found["start"] == iso(START) and found["targets"] == {"D0"}


def test_a_run_that_ended_is_not():
    now = START + 3600
    stale = now - (loss_events.ONGOING_STEPS + 1) * 300
    assert loss_events.under_way(answer(START, stale, [("D0", stale)]), now, 300) is None
    assert loss_events.under_way({"widespread": []}, now, 300) is None


def test_detect_asks_the_shared_loss_events(monkeypatch):
    seen = {}

    def fake(query, hours, threshold=None, cadences=None):
        seen["hours"] = hours
        return answer(START, START + 600, [("D2", START + 600)])
    monkeypatch.setattr(loss_events, "answer", fake)
    found = episodes.detect(START + 900, query=lambda flux: [])
    assert seen["hours"] == loss_events.DETECT_HOURS and found["targets"] == {"D2"}


# --- the rounds ----------------------------------------------------------------

def test_no_episode_no_trace():
    net, written = Network(routes()), []
    learned(net)
    report = go(net, START, written, detect=lambda at: None)
    assert report["traces"] == 0 and net.calls == [] and written == []
    assert status.read()["episodes"]["cap_per_hour"] == 60


def test_a_round_traces_the_affected_first_one_from_hop_1_the_rest_past_the_prefix():
    net, written = Network(routes()), []
    learned(net)
    report = go(net, START, written)
    (full, one), (past, skip) = net.calls
    assert one == 1 and len(full) == 1 and skip == len(PREFIX) + 1
    assert {FAR["D0"], FAR["D1"]} <= set(full) | set(past)
    assert report["traces"] == episodes.per_round(60) == 5 and report["full_traces"] == 1
    # The CPE sits inside the prefix: never traced by a round.
    assert IPS["cpe.example"] not in full + past


def test_round_points_are_tagged_and_never_flag_a_change():
    net, written = Network(routes()), []
    learned(net)
    go(net, START, written)
    traces = [line for line in lines(written) if line.startswith("path_trace")]
    hops = [line for line in lines(written) if line.startswith("path_hop")]
    assert traces and all(",trigger=episode" in line for line in traces + hops)
    assert all(f'episode="{iso(START)}"' in line for line in traces)
    assert all("changed=false" in line and "as_changed=false" in line for line in traces)
    # A trace past the prefix is joined with it, as the hourly ones are.
    joined = next(line for line in traces if "first_hop=6i" in line)
    assert 'path="' + "|".join(PREFIX) in joined
    passes = [line for line in lines(written) if line.startswith("pathmeter_pass")]
    assert len(passes) == 1 and "trigger=episode" in passes[0] and "capped=" in passes[0]


def test_hourly_points_carry_no_trigger_tag():
    net, written = Network(routes()), []
    run_cycle(net, 1000, written)
    assert not any("trigger=" in line for line in lines(written))


def test_the_cap_holds_over_any_hour_and_over_a_restart():
    net, written = Network(routes()), []
    learned(net)
    traced = []
    for n in range(24):                       # two hours of rounds, 12 an hour
        traced.append(go(net, START + n * episodes.EVERY, written, limit=8)["traces"])
    # 8 an hour: a round's share is 1, and the ledger stops any hour at 8.
    for n in range(24):
        assert sum(traced[n:n + 12]) <= 8
    assert sum(traced) > 0
    # The ledger lives in the state volume: a new process counts it too.
    assert store.load(episodes.STATE)["rounds"]


def test_the_router_gets_at_most_one_trace_a_round():
    net, written = Network(routes()), []
    learned(net)
    for n in range(12):
        go(net, START + n * episodes.EVERY, written, limit=600)
    assert all(len(dsts) <= episodes.FULL_PER_ROUND for dsts, first in net.calls if first == 1)


def test_destinations_take_turns_over_a_long_episode():
    net, written = Network(routes()), []
    learned(net)
    seen = set()
    for n in range(6):
        go(net, START + n * episodes.EVERY, written, limit=12,   # one a round
           detect=lambda at: episode_at(at, targets=FAR))
        seen |= {ip for dsts, _ in net.calls for ip in dsts}
    assert seen == set(FAR.values())


def test_the_affected_go_before_the_others():
    net, written = Network(routes()), []
    learned(net)
    for n in range(4):
        go(net, START + n * episodes.EVERY, written, limit=12)
    assert {ip for dsts, _ in net.calls for ip in dsts} == {FAR["D0"], FAR["D1"]}


def test_one_episode_keeps_one_id_past_the_window_it_is_read_from():
    net, written = Network(routes()), []
    learned(net)
    go(net, START, written)
    later = {"start": iso(START + 3600), "targets": {"D0"}}
    report = go(net, START + episodes.EVERY, written, detect=lambda at: later)
    assert report["episode"] == iso(START)


def test_no_prefix_only_the_hop_1_trace_runs():
    net, written = Network(routes()), []
    learned(net)
    state = store.load(main.STATE)
    state["prefix"] = []
    store.save(main.STATE, state)
    report = go(net, START, written)
    assert [first for _, first in net.calls] == [1] and report["traces"] == 1


def test_off_means_not_even_asked():
    net, written = Network(routes()), []
    learned(net)

    def boom(at):
        raise AssertionError("asked")
    report = go(net, START, written, detect=boom, limit=0)
    assert report["traces"] == 0 and not report["failed"]


def test_a_failed_check_costs_the_round_only():
    net, written = Network(routes()), []
    learned(net)

    def boom(at):
        raise RuntimeError("influx down")
    assert go(net, START, written, detect=boom)["failed"] == 1


def test_the_hourly_cycle_keeps_the_rounds_report():
    net, written = Network(routes()), []
    learned(net)
    go(net, START, written)
    run_cycle(net, START + 600, written)
    assert status.read()["episodes"]["traces"] == 5


def test_cap_from_the_environment(monkeypatch):
    assert episodes.cap() == episodes.DEFAULT_CAP
    monkeypatch.setenv("PATHMETER_EPISODE_TRACES_PER_HOUR", "0")
    assert episodes.cap() == 0
    monkeypatch.setenv("PATHMETER_EPISODE_TRACES_PER_HOUR", "99999")
    assert episodes.cap() == episodes.MAX_CAP
    monkeypatch.setenv("PATHMETER_EPISODE_TRACES_PER_HOUR", "lots")
    assert episodes.cap() == episodes.DEFAULT_CAP


def test_the_hosts_own_uplink_or_dns_is_not_traced():
    now = START + 900
    for reading in loss_events.NOT_ON_THE_PATH:
        run = answer(START, now - 300, [("D0", now - 300)])
        run["widespread"][0]["reading"] = reading
        assert loss_events.under_way(run, now, 300) is None
    run = answer(START, now - 300, [("D0", now - 300)])
    run["widespread"][0]["reading"] = "internet_down"
    assert loss_events.under_way(run, now, 300)["targets"] == {"D0"}


def test_a_failed_run_still_counts_against_the_cap():
    net, written = Network(routes()), []
    learned(net)

    def broken(dsts, rate, first_hop=1):
        raise RuntimeError("scamper died")
    for n in range(3):
        report = episodes.round_(START + n * episodes.EVERY, query=query_for(TARGETS),
                                 run=broken, write=written.extend,
                                 detect_fn=lambda at, query: episode_at(at),
                                 rate=20, limit=10, full_per_cycle=2)
        assert report["failed"] == 1
    # 10 an hour, a round's share 1: three rounds started three traces.
    assert sum(r[1] for r in store.load(episodes.STATE)["rounds"]) == 3


def test_turned_off_the_cycle_drops_the_rounds_report(monkeypatch):
    net, written = Network(routes()), []
    learned(net)
    go(net, START, written)
    monkeypatch.setenv("PATHMETER_EPISODE_TRACES_PER_HOUR", "0")
    run_cycle(net, START + 600, written)
    assert "episodes" not in status.read()


def test_a_cap_that_is_not_a_multiple_of_twelve_holds_over_any_hour():
    net, written = Network(routes()), []
    learned(net)
    traced = [go(net, START + n * episodes.EVERY, written,
                 detect=lambda at: episode_at(at, targets=FAR), limit=7)["traces"]
              for n in range(30)]
    assert all(sum(traced[n:n + 12]) <= 7 for n in range(30)) and sum(traced[:12]) == 7


# --- a probe with no store: the lead says when -----------------------------------

@pytest.fixture
def no_store(monkeypatch, tmp_path):
    """A probe with no store whose spool exists; tell(...) is its fleet
    agent keeping what the lead answered."""
    path = str(tmp_path / "s.db")
    Spool(path).remember("a-writer", 1)
    monkeypatch.setenv("MEASUREMENT_SINK", "spool")
    monkeypatch.setenv("SPOOL_PATH", path)
    monkeypatch.setenv("PATHMETER_TARGETS", str(tmp_path / "Targets"))
    (tmp_path / "Targets").write_text("")
    monkeypatch.setattr(episodes.targets, "wanted",
                        lambda query=None: episodes.targets.by_base(
                            (name, "custom", host) for name, host in TARGETS.items()))
    return lambda watched, since=None, at=START: episode_request.put(path, watched, since, at)


def look(net, now, last):
    """One look of main's loop with no store: the round's report, or ``last``."""
    if not episodes.due(now, last):
        return last
    return episodes.round_(now, query=None, run=net, write=lambda points: None,
                           owners=owners.Owners(table=None), rate=20,
                           full_per_cycle=main.FULL_PER_CYCLE)


def test_a_lead_that_does_not_say_leaves_the_rounds_off_and_the_cycle_says_why(no_store):
    for tell in (lambda: None, lambda: no_store(False)):
        tell()
        assert episodes.cap() == 0 and "lead does not say" in episodes.off_reason()
        assert not episodes.due(START, None)
    # Looked at all the same: a lead upgraded meanwhile turns them on.
    assert episodes.look_every() == episodes.ASK_EVERY
    run_cycle(Network(routes()), 1_000_000, [])
    assert status.read()["episodes_off"] == episodes.off_reason()
    no_store(True)
    assert episodes.off_reason() is None and episodes.cap() == episodes.DEFAULT_CAP
    look(Network(routes()), START, None)
    assert "episodes_off" not in status.read() and "episodes" in status.read()


def test_an_episode_the_lead_tells_of_is_traced_like_one_read_here(no_store):
    net, written = Network(routes()), []
    learned(net)
    no_store(True, START - 600, START)
    report = episodes.round_(START, query=None, run=net, write=written.extend,
                             owners=owners.Owners(table=None), rate=20,
                             full_per_cycle=main.FULL_PER_CYCLE)
    assert report["traces"] == 5 and report["full_traces"] == 1
    traces = [line for line in lines(written) if line.startswith("path_trace")]
    assert traces and all(",trigger=episode" in line and f'episode="{iso(START - 600)}"' in line
                          for line in traces)
    # Every destination counts as affected: the lead names none.
    assert report["capped"] == len(FAR) - 5


def test_the_lead_telling_every_minute_gets_no_more_than_a_round_every_five_and_the_cap(
        no_store, monkeypatch):
    monkeypatch.setenv("PATHMETER_EPISODE_TRACES_PER_HOUR", "24")
    net = Network(routes())
    learned(net)
    last, rounds, traces = None, [], 0
    for minute in range(120):
        now = START + 60 * minute
        # Told, withdrawn and told again, as often as a heartbeat allows.
        no_store(True, START if minute % 2 else None, now)
        new = look(net, now, last)
        if new is not last and new["traces"]:
            rounds.append(now)
            traces += new["traces"]
        last = new
    assert all(b - a >= episodes.EVERY for a, b in zip(rounds, rounds[1:]))
    assert rounds and traces <= 2 * 24
    assert all(len(dsts) <= episodes.FULL_PER_ROUND for dsts, first in net.calls if first == 1)


def test_a_new_episode_is_traced_at_the_next_look_not_five_minutes_later(no_store):
    net = Network(routes())
    learned(net)
    no_store(True)
    quiet = look(net, START, None)
    assert quiet["episode"] is None and not episodes.due(START + 60, quiet)
    no_store(True, START, START + 100)
    assert episodes.due(START + 120, quiet)
    traced = look(net, START + 120, quiet)
    assert traced["traces"] and not episodes.due(START + 180, traced)


def run_loop(monkeypatch, until, at=lambda now: None):
    """main's loop on a fake clock: the seconds (from START) of its cycles
    and of its rounds. ``at(seconds)`` runs after each sleep."""
    clock = {"t": float(START)}
    cycles, rounds = [], []

    class Over(Exception):
        pass

    def sleep(seconds):
        clock["t"] += seconds
        if clock["t"] >= START + until:
            raise Over
        at(clock["t"] - START)

    def round_(now, **kw):
        rounds.append(now - START)
        return {"at": now, "episode": (episodes.detect(now) or {}).get("start")}
    monkeypatch.setattr(main, "time", SimpleNamespace(time=lambda: clock["t"], sleep=sleep))
    monkeypatch.setattr(episodes, "time", SimpleNamespace(time=lambda: clock["t"]))
    monkeypatch.setattr(main.lookup, "use_table",
                        lambda path: SimpleNamespace(refresh=lambda: None))
    monkeypatch.setattr(main, "cycle", lambda now: cycles.append(now - START))
    monkeypatch.setattr(episodes, "round_", round_)
    with pytest.raises(Over):
        main.main()
    return cycles, rounds


def test_the_loop_looks_every_minute_with_no_store(no_store, monkeypatch):
    def lead(seconds):
        told = START + 600 if 600 <= seconds < 1300 else None
        no_store(True, told, START + int(seconds))
    cycles, rounds = run_loop(monkeypatch, 3000, lead)
    assert cycles == [main.START_DELAY]
    quiet = [r for r in rounds if r < 600]
    assert rounds[len(quiet)] - 600 <= 60  # at once, not at the next 300 s
    told = rounds[len(quiet):]
    assert all(b - a >= 300 for a, b in zip(told, told[1:]))


def test_the_loop_checks_every_five_minutes_with_a_store(monkeypatch):
    monkeypatch.setattr(episodes, "detect", lambda now: None)
    cycles, rounds = run_loop(monkeypatch, main.START_DELAY + 1000)
    assert cycles == [main.START_DELAY]
    assert rounds == [main.START_DELAY + 300 * n for n in (1, 2, 3)]


def test_an_episode_last_told_long_ago_is_over(no_store):
    no_store(True, START, START)
    assert episodes.detect(START + episode_request.FRESH_S)["start"] == iso(START)
    assert episodes.detect(START + episode_request.FRESH_S + 1) is None
    assert episodes.detect(START - 60) is None  # a clock set back


def test_turned_off_here_the_lead_turns_nothing_on(no_store, monkeypatch):
    monkeypatch.setenv("PATHMETER_EPISODE_TRACES_PER_HOUR", "0")
    no_store(True, START, START)
    assert episodes.cap() == 0 and not episodes.due(START, None)
    assert episodes.look_every() is None


def test_with_a_store_nothing_is_read_from_the_spool(monkeypatch):
    monkeypatch.setattr(episode_request, "get", lambda *a: pytest.fail("read the spool"))
    assert episodes.off_reason() is None and episodes.due(START, {"at": START, "episode": None})
    assert episodes.look_every() == episodes.EVERY


def test_with_no_store_and_no_targets_the_cycle_says_so(monkeypatch, tmp_path):
    monkeypatch.setenv("MEASUREMENT_SINK", "spool")
    monkeypatch.setenv("SPOOL_PATH", str(tmp_path / "s.db"))
    monkeypatch.setenv("PATHMETER_TARGETS", str(tmp_path / "Targets"))
    report = run_cycle(Network(routes()), 1_000_000, [])
    assert report["no_targets"] == str(tmp_path / "Targets")  # none there: said
