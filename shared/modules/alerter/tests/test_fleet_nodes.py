"""A fleet lead alerting for the probes that cannot alert for themselves
(fleet_nodes.py): which nodes, the same pipeline per node, a probe that
stops sending, and an installation with no such probe unchanged."""

import json

import fleet_nodes
import main
import pytest
import templates

NODE = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
OTHER = "0b1e2f3a-0000-4000-8000-000000000001"
T = 1_765_000_000.0


def row(node_id=NODE, **kw):
    out = {"node_id": node_id, "alerts_by_lead": True, "bucket": f"node-{node_id}",
           "label": "cabin · lake", "state": "active", "is_lead": False,
           "newest_point": T - 120, "written_at": T}
    out.update(kw)
    return out


def step(query, deliver, now=T, **kw):
    """fleet_nodes.step with directory rows as the serving lead writes them:
    fresh at ``now``."""
    return fleet_nodes.step(lambda q: [{**r, "written_at": now} for r in query(q)],
                            deliver, now=now, **kw)


class Proc:
    """A node run, as fleet_nodes keeps it: ``code`` None while it runs."""

    def __init__(self, code=0):
        self.code, self.killed = code, False

    def poll(self):
        return self.code

    def kill(self):
        self.killed = True

    def wait(self):
        return self.code


@pytest.fixture(autouse=True)
def _no_runs(monkeypatch):
    monkeypatch.setattr(fleet_nodes, "_running", {})


@pytest.fixture
def lead(monkeypatch):
    monkeypatch.setenv("COMPOSE_PROFILES", "influxdb,alerts,fleet,fleet-lead")


# -- which nodes ----------------------------------------------------------------


def test_only_nodes_that_asked_and_never_the_lead():
    rows = [row(), row(OTHER, alerts_by_lead=False), row(OTHER, alerts_by_lead=None),
            row(OTHER, is_lead=True), row(OTHER, bucket="smokeping"),
            row(OTHER, state="revoked"), row("not-a-uuid", bucket="node-not-a-uuid")]
    assert [n["node_id"] for n in fleet_nodes.eligible(rows, T)] == [NODE]


def test_a_silent_node_is_still_one_the_lead_answers_for():
    assert fleet_nodes.eligible([row(state="silent")], T)[0]["node_id"] == NODE


def test_not_a_lead_reads_nothing(monkeypatch):
    monkeypatch.setenv("COMPOSE_PROFILES", "influxdb,alerts,fleet")
    queries = []
    assert fleet_nodes.step(lambda q: queries.append(q) or [], lambda c, p: None) == []
    assert queries == []


# -- an installation with no such probe: unchanged -----------------------------


def test_a_lead_with_no_probe_to_alert_for_sends_and_keeps_exactly_what_it_did(
        monkeypatch, lead, state_file):
    """The lead's own cycle is untouched (it runs first, as before), and the
    fleet step after it reads the directory once and does nothing else: no
    state written, nothing delivered, no child process."""
    sent, runs = [], []
    monkeypatch.setattr(main.notifier, "send",
                        lambda payload, image=None: sent.append(payload) or "sent")
    monkeypatch.setattr(fleet_nodes, "spawn_node",
                        lambda node, env: runs.append(node) or Proc())
    queries = []

    def query(src):
        queries.append(src)
        import time
        return [row(alerts_by_lead=False, written_at=time.time()),
                row(OTHER, is_lead=True, written_at=time.time())]

    monkeypatch.setattr(main.evaluator, "_query", query)
    main.fleet_iteration()
    assert len(queries) == 1 and "fleet_node" in queries[0]
    assert sent == [] and runs == [] and not state_file.exists()


def test_the_message_of_this_installation_is_byte_for_byte_what_it_was():
    event = {"type": "alert", "message": "🔴 Internet down\nall targets lost"}
    assert templates.format_message(event) == templates._format_message(
        event, templates.TG_TEXT_LIMIT)
    assert "Probe" not in templates.format_message(event)


# -- a node's run ------------------------------------------------------------------


def test_a_current_node_runs_the_pipeline_with_its_own_bucket_state_and_name(
        monkeypatch, lead, state_file):
    runs = []
    monkeypatch.setattr(fleet_nodes, "spawn_node",
                        lambda node, env: runs.append(env) or Proc())
    step(lambda q: [row()], lambda c, p: None, now=T,
                     grafana_base=lambda: "http://lead.local:3000")
    (env,) = runs
    assert env["INFLUX_BUCKET"] == f"node-{NODE}"
    assert env["ALERT_STATE_FILE"] == str(state_file.parent / "nodes" / NODE / "state.json")
    assert env["ALERT_NODE_LABEL"] == "cabin · lake"
    assert (env["SMOKING_PI_ROLE"], env["FLEET_NODE_ID"]) == ("probe", NODE)
    assert env["FLEET_LEAD_GRAFANA_URL"] == "http://lead.local:3000"
    assert env["ALERT_DEADMAN_URL"] == ""


def test_a_nodes_run_skips_the_leads_history_weekly_and_check_in(monkeypatch):
    seen = []
    monkeypatch.setattr(main.dead_man, "check_in", lambda ok, now=None: seen.append("dead"))
    monkeypatch.setattr(main.incident_history, "merge", lambda c: seen.append("history"))
    monkeypatch.setattr(main.weekly, "check", lambda c: seen.append("weekly"))
    monkeypatch.setattr(main.state, "load_state", lambda: {})
    monkeypatch.setattr(main.state, "save_state", lambda s: seen.append("saved"))
    monkeypatch.setattr(main.evaluator, "evaluate_with_context", lambda **_: (
        [], {"mean_rows": [], "micro_rows": [], "wifi_rows": {}, "uplink_changes": [],
             "windows": {"mean": 900, "step": 300}, "cadences": {}, "judged": set()}))
    main.run_iteration(node=True)
    assert seen == ["saved"]


def test_a_nodes_message_names_the_probe_first(monkeypatch):
    monkeypatch.setenv("ALERT_NODE_LABEL", "cabin · lake")
    text = templates.format_message({"type": "alert", "message": "🔴 Internet down"})
    assert text.splitlines()[0] == "📍 Probe cabin · lake"
    long = templates.format_message({"type": "alert", "message": "x" * 5000},
                                    templates.TG_CAPTION_LIMIT)
    assert len(long) <= templates.TG_CAPTION_LIMIT and long.startswith("📍 Probe")


def test_the_agent_is_told_which_probe(monkeypatch):
    monkeypatch.setenv("ALERT_NODE_LABEL", "cabin · lake")
    text = templates.agent_message({"kind": "down", "message": "🔴 Internet down"})
    assert "Probe: cabin · lake" in text


def test_a_webhook_says_which_probe(monkeypatch):
    import notifier
    monkeypatch.setenv("ALERT_NODE_LABEL", "cabin · lake")
    monkeypatch.setenv("FLEET_NODE_ID", NODE)
    monkeypatch.setenv("ALERT_WEBHOOK_URL", "http://127.0.0.1:9/hook")
    bodies = []

    class Resp:
        status_code = 204

    class Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, **k):
            bodies.append(json)
            return Resp()

    monkeypatch.setattr(notifier.httpx, "Client", Client)
    monkeypatch.setattr(notifier.httpx, "post", lambda url, json=None, **k:
                        bodies.append(json) or Resp())
    notifier._notify_webhook({"type": "alert", "message": "m"}, "m")
    assert bodies and bodies[0]["node"] == {"id": NODE, "label": "cabin · lake"}


# -- late data, and a probe that stops sending ----------------------------------------


def test_a_node_behind_its_shipper_is_not_judged(monkeypatch, lead, state_file):
    runs = []
    monkeypatch.setattr(fleet_nodes, "spawn_node",
                        lambda node, env: runs.append(node) or Proc())
    step(lambda q: [row(newest_point=T - fleet_nodes.BEHIND_S - 1)],
                     lambda c, p: None, now=T)
    assert runs == []
    step(lambda q: [row(newest_point=None)], lambda c, p: None, now=T)
    assert runs == []


def test_behind_for_half_an_hour_is_told_once_and_its_end_once(monkeypatch, lead,
                                                                 state_file):
    monkeypatch.setattr(fleet_nodes, "spawn_node", lambda node, env: Proc())
    told = []
    deliver = lambda current, payload: told.append(payload)  # noqa: E731
    last = T - 600
    for minute in range(0, 40):
        now = T + 60 * minute
        step(lambda q: [row(newest_point=last)], deliver, now=now)
    # Behind from T + 300 (newest + 900), told once its newest point is 30
    # minutes old (T + 1200), and only once.
    assert [p["kind"] for p in told] == ["node_behind"]
    assert told[0]["message"].startswith("🟠 Probe cabin · lake: no measurements since")
    assert not told[0].get("silent")  # it sounds: a probe stopped
    step(lambda q: [row(newest_point=T + 2400)], deliver, now=T + 2460)
    assert [p["kind"] for p in told] == ["node_behind", "node_back"]
    assert told[1]["silent"] is True and "missing since" in told[1]["message"]
    step(lambda q: [row(newest_point=T + 2460)], deliver, now=T + 2520)
    assert len(told) == 2


def test_a_short_delay_is_never_told(monkeypatch, lead, state_file):
    monkeypatch.setattr(fleet_nodes, "spawn_node", lambda node, env: Proc())
    told = []
    for minute, newest in [(0, T - 1000), (10, T - 1000), (20, T + 1150)]:
        step(lambda q: [row(newest_point=newest)],
                         lambda c, p: told.append(p), now=T + 60 * minute)
    assert told == []
    book = json.loads(state_file.read_text())["fleet_nodes"]
    assert book == {NODE: {}}


def test_a_node_that_no_longer_asks_is_forgotten_without_a_word(monkeypatch, lead,
                                                                 state_file):
    monkeypatch.setattr(fleet_nodes, "spawn_node", lambda node, env: Proc())
    told = []
    step(lambda q: [row(newest_point=None), row(OTHER)],
         lambda c, p: told.append(p), now=T)
    later = T + fleet_nodes.SILENT_ALERT_S + 60
    step(lambda q: [row(OTHER, newest_point=later - 60)],
         lambda c, p: told.append(p), now=later)
    last = later + fleet_nodes.FORGET_S
    step(lambda q: [row(OTHER, newest_point=last - 60)],
         lambda c, p: told.append(p), now=last)
    assert told == []
    assert list(json.loads(state_file.read_text())["fleet_nodes"]) == [OTHER]


def test_the_directory_query_reads_only_its_own_bucket_and_fields():
    src = fleet_nodes.directory_flux()
    assert 'from(bucket: "fleet")' in src and "range(start: -5m)" in src
    assert "pivot" not in src  # fields of different types: merged in Python
    for field in ("alerts_by_lead", "bucket", "newest_point", "is_lead"):
        assert f'r._field == "{field}"' in src


def test_the_directory_rows_come_one_per_field_and_are_merged_per_node():
    from datetime import datetime, timezone
    at = datetime.fromtimestamp(T - 30, timezone.utc)
    rows = [{"node_id": NODE, "_field": f, "_value": v, "_time": at}
            for f, v in row().items() if f not in ("node_id", "written_at")]
    rows.append({"node_id": OTHER, "_field": "alerts_by_lead", "_value": False, "_time": at})
    (node,) = fleet_nodes.eligible(fleet_nodes.by_node(rows), T)
    assert node == {"node_id": NODE, "bucket": f"node-{NODE}", "label": "cabin · lake",
                    "newest": T - 120}


def test_a_lead_that_restarts_mid_outage_tells_at_once(monkeypatch, lead, state_file):
    monkeypatch.setattr(fleet_nodes, "spawn_node", lambda node, env: Proc())
    told = []
    step(lambda q: [row(newest_point=T - 7200)], lambda c, p: told.append(p),
                     now=T)
    assert [p["kind"] for p in told] == ["node_behind"]


# -- two leads, and the lead's own cycle ------------------------------------------------


def test_rows_a_lead_stopped_writing_are_not_alerted_for(monkeypatch, lead, state_file):
    """A standby writes no directory; a lead that handed the role over stops
    writing it. Its last rows stay readable, and must not make it alert for
    the probe beside the lead that serves now."""
    runs = []
    monkeypatch.setattr(fleet_nodes, "spawn_node",
                        lambda node, env: runs.append(node) or Proc())
    old = T - fleet_nodes.DIRECTORY_FRESH_S - 1
    assert fleet_nodes.step(lambda q: [row(written_at=old)], lambda c, p: None, now=T) == []
    assert runs == [] and not state_file.exists()
    assert fleet_nodes.eligible([row(written_at=None)], T) == []  # never assumed fresh


def test_the_leads_cycle_never_waits_for_a_probes_and_a_slow_run_is_never_doubled(
        monkeypatch, lead, state_file):
    """A node run hands its opening to a slow agent turn: it is left to
    finish (killed, it would send the same opening again next cycle), never
    started twice, and at most MAX_RUNNING run at once, the longest waiting
    first."""
    procs = {}

    def spawn(node, env):
        procs[node["node_id"]] = Proc(code=None)  # still running
        return procs[node["node_id"]]

    monkeypatch.setattr(fleet_nodes, "spawn_node", spawn)
    ids = [f"0b1e2f3a-0000-4000-8000-00000000000{i}" for i in range(4)]
    rows = lambda q: [row(i) for i in ids]  # noqa: E731
    clock = {"t": 0.0}
    step(rows, lambda c, p: None, now=T, elapsed=lambda: clock["t"])
    assert list(procs) == ids[:2]  # MAX_RUNNING, and step returned at once
    clock["t"] = 200.0
    step(rows, lambda c, p: None, now=T + 60, elapsed=lambda: clock["t"])
    assert list(procs) == ids[:2] and not any(p.killed for p in procs.values())
    procs[ids[0]].code = 0  # the first finished its delivery
    step(rows, lambda c, p: None, now=T + 120, elapsed=lambda: clock["t"])
    assert list(procs) == ids[:3]  # the next one waiting, not the first again
    clock["t"] = 200.0 + fleet_nodes.HARD_LIMIT_S
    fleet_nodes.reap(lambda: clock["t"])
    assert procs[ids[1]].killed and ids[1] not in fleet_nodes._running


def test_a_one_off_run_on_a_lead_judges_the_lead_alone(monkeypatch, lead):
    seen = []
    monkeypatch.setattr(main, "run_iteration", lambda node=False: seen.append("own"))
    monkeypatch.setattr(main, "fleet_iteration", lambda: seen.append("fleet"))
    monkeypatch.setattr(main.notifier, "preflight", lambda: True)
    assert main.main(["--once"]) == 0
    assert seen == ["own"]


def test_a_stopped_probe_told_is_not_forgotten_on_a_directory_hiccup(
        monkeypatch, lead, state_file):
    monkeypatch.setattr(fleet_nodes, "spawn_node", lambda node, env: Proc())
    told = []
    deliver = lambda c, p: told.append(p["kind"])  # noqa: E731
    step(lambda q: [row(newest_point=T - 3600)], deliver, now=T)
    step(lambda q: [], deliver, now=T + 60)  # the directory unreadable a while
    step(lambda q: [row(newest_point=T - 3600)], deliver, now=T + 120)
    assert told == ["node_behind"]  # not told again
    step(lambda q: [], deliver, now=T + 180)  # gone: forgotten an hour later
    step(lambda q: [], deliver, now=T + 180 + fleet_nodes.FORGET_S)
    assert json.loads(state_file.read_text())["fleet_nodes"] == {}


def test_the_probe_line_fits_every_limit_whatever_its_name(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("NOTIFY_MODE", "telegram")
    monkeypatch.setenv("ALERT_NODE_LABEL", "<&>" * 60)
    for limit in (templates.TG_CAPTION_LIMIT, templates.TG_TEXT_LIMIT):
        text = templates.format_message({"type": "alert", "message": "x" * 6000}, limit)
        assert len(text) <= limit and text.startswith("📍")


def test_the_ledger_files_a_stopped_probe_as_monitor_and_its_return_as_recovery():
    import notifications
    node = {"node_id": NODE, "label": "cabin", "newest": T}
    assert notifications.kind_of(fleet_nodes.silent_payload(node, T, T)) == "monitor"
    assert notifications.kind_of(fleet_nodes.back_payload(node, T, T)) == "recovery"


def test_a_nodes_run_checks_no_delivery_endpoint(monkeypatch):
    checked = []
    monkeypatch.setattr(main.notifier, "preflight", lambda: checked.append(1) or True)
    monkeypatch.setattr(main, "run_iteration", lambda node=False: None)
    assert main.main(["--once", "--node"]) == 0
    assert checked == []
