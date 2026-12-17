"""A fleet lead telling that a probe with no store is in a loss episode
(trace_request.py): when a row is written, what it says, and that it costs
nothing in quiet hours and never an alert."""

from datetime import datetime, timezone

import main
import pytest
import trace_request

from common import loss_events

NODE = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
T = 1_765_000_000
WIDE = [{"rule": "outage"}]


def iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def found(start, until):
    return {"start": iso(start), "targets": {"a"}, "until": until}


class Bucket:
    def __init__(self):
        self.lines = []

    def __call__(self, points, bucket=None):
        assert bucket == "fleet"  # never the probe's own bucket
        self.lines += [p.to_line_protocol() for p in points]


def tell(state, incidents, bucket, now=T, query=None):
    trace_request.tell(state, incidents, {}, now, query, write=bucket,
                       env={"FLEET_NODE_ID": NODE})


def test_quiet_hours_ask_and_write_nothing(monkeypatch):
    monkeypatch.setattr(loss_events, "detect", lambda *a: pytest.fail("queried"))
    bucket, state = Bucket(), {}
    tell(state, [], bucket)
    tell(state, [{"rule": "target_down"}, {"rule": "high_loss"}], bucket)
    assert bucket.lines == [] and state == {}


def test_an_episode_is_told_every_cycle_and_withdrawn_once(monkeypatch):
    answers = [found(T - 600, T + 600), found(T - 600, T + 900), None, None]
    monkeypatch.setattr(loss_events, "detect", lambda *a: answers.pop(0))
    bucket, state = Bucket(), {}
    for n in range(4):
        tell(state, WIDE, bucket, now=T + 60 * n)
    head = f"fleet_episode,node_id={NODE} "
    assert bucket.lines == [f"{head}start={T - 600}i,until={T + 600}i {T}",
                            f"{head}start={T - 600}i,until={T + 900}i {T + 60}",
                            f"{head}start=0i,until=0i {T + 120}"]


def test_the_rule_is_the_path_meters_over_the_probes_own_loss(monkeypatch):
    """Ten targets lose half their pings in the last two cycles: the rule
    pathmeter applies on a host with a store, unmocked."""
    end = T // 300 * 300
    lossy = [{"_time": datetime.fromtimestamp(end - 300 * n, timezone.utc), "target": f"t{i}",
              "_measurement": "latency", "category": "custom", "_value": 0.5}
             for n in range(2) for i in range(10)]
    counts = [{"_time": datetime.fromtimestamp(end - 300 * n, timezone.utc),
               "_measurement": "latency", "category": "custom", "_value": 10}
              for n in range(2)]

    def query(flux):
        if "limit(n:" in flux:
            return lossy
        if "r.category ==" in flux or "http_latency" in flux or "_value > 0.0" in flux:
            return []
        return counts
    bucket = Bucket()
    tell({}, WIDE, bucket, now=end + 120, query=query)
    (line,) = bucket.lines
    assert f"start={end - 300}i,until={end + 300 * loss_events.ONGOING_STEPS}i" in line


@pytest.mark.parametrize("node", [True, False])
def test_only_a_probes_run_asks_and_before_anything_is_delivered(monkeypatch, state_file, node):
    done = []
    monkeypatch.setattr(main.evaluator, "evaluate_with_context", lambda records=None: (
        [], {"windows": {"step": 300}, "cadences": {}}))
    monkeypatch.setattr(main, "_push", lambda *a, **k: done.append("push"))
    monkeypatch.setattr(main.watchdog_events, "collect", lambda *a: [])
    monkeypatch.setattr(main.incident_history, "maybe_record", lambda *a: None)
    monkeypatch.setattr(main.weekly, "check", lambda current: None)
    monkeypatch.setattr(main.dead_man, "check_in", lambda **k: None)
    monkeypatch.setattr(main.evaluator, "_query", lambda flux: [])

    def ask(*a):
        done.append("ask")
        raise RuntimeError("influx down")  # costs the trace, never the alert
    monkeypatch.setattr(main.trace_request, "tell", ask)
    main.run_iteration(node=node)
    assert done == (["ask", "push"] if node else ["push"])
