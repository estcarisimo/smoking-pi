"""Whose history a lead holds after the role moved (docs/fleet.md, "Probes
with no store"). A probe with no store sends every point once, to the lead
of that moment: what it sent to the lead that handed over stays there, and
no lead may say otherwise. Driven with the real agent and two real leads
(tests/movekit.py)."""

import json
import sqlite3

import pytest
from fakeinflux import FakeInflux
from leadkit import LEAD_URL, NODE, attach_store, call, heartbeat_body
from movekit import HOUR, Home
from test_move import fleet2  # noqa: F401 (a fixture)
from test_standby import STANDBY_URL, Wsgi, standby_cfg

from fleet import admin, directory, lead, promote, protocol, registry, standby
from fleet import store as store_mod
from fleet.influx import Influx

STORING = ["influxdb", "replication", "seed", "reconcile"]


def ts(text: str) -> int:
    return int(protocol.parse_time(text).timestamp())


def store_beat(service, resp, epoch, capabilities, store_id=None):
    body = heartbeat_body(epoch=epoch, capabilities=capabilities)
    body["store_id"] = store_id
    return call(service, "POST", "/fleet/heartbeat", body, cert_pem=resp.cert_chain[0])[1]


@pytest.fixture
def moved(tmp_path):
    """48 hours on the first lead, then 30 on the one the role moved to."""
    home = Home(tmp_path)
    home.measure(hours=48)
    home.moved_at = int(home.clock())
    home.move(STANDBY_URL)
    home.measure(hours=30)
    # The premise: nothing from before the move is on the new lead.
    old, new = home.stored(LEAD_URL), home.stored(STANDBY_URL)
    assert min(old) == home.joined_at and max(old) <= home.moved_at <= min(new)
    return home


def test_the_new_lead_does_not_leave_an_unanswered_request_for_history(moved):
    """A probe with no store answers ``start_seed`` with ``ignored``."""
    row = moved.leads[STANDBY_URL].registry.node_store(moved.node_id)
    assert row["seed_result"] != "ignored"


def test_the_new_lead_says_the_history_here_starts_at_the_move(moved):
    view = moved.view(STANDBY_URL)
    assert view["data"]["state"] == "replicating"
    assert directory.data_text(view) != "replicating"
    assert ts(view["reconcile"]["since"]) >= moved.moved_at


def test_the_probe_does_not_call_the_copy_complete_from_before_the_move(moved):
    assert ts(moved.agent.data_report()["reconcile"]["since"]) >= moved.moved_at


# -- the state the move leaves --------------------------------------------------------


def test_every_view_says_where_the_history_here_starts(moved):
    view = moved.view(STANDBY_URL)
    starts = view["history"]["starts"]
    assert moved.moved_at <= ts(starts) <= moved.moved_at + HOUR
    assert view["history"]["missing"] == [] and view["keeps_history"] is False
    said = f"replicating, history here starts {starts[:16].replace('T', ' ')}"
    assert directory.data_text(view) == said
    text = admin.nodes_text([view], moved.clock())
    assert said in text and "History not here: Kitchen Pi kept no measurements of its own" in text
    text = admin.nodes_text([view, dict(view, node_name="Attic")], moved.clock())
    assert "History not here: Kitchen Pi, Attic kept no measurements of their own when" in text
    assert '"Bringing the history over"' in text
    # The lead that handed over still has every point, and says no gap.
    assert moved.view(LEAD_URL)["history"] is None
    assert min(moved.stored(LEAD_URL)) == moved.joined_at


def test_the_directory_and_the_agent_say_it_too(moved):
    service = moved.leads[STANDBY_URL]
    writer = directory.Directory(service.store, views=lambda: [moved.view(STANDBY_URL)],
                                 influx=Influx(moved.fakes[STANDBY_URL].send),
                                 clock=moved.clock)
    writer.tick()
    [entry] = writer.facts()["history"]
    assert entry["node_name"] == "Kitchen Pi" and ts(entry["starts"]) >= moved.moved_at
    assert moved.agent.data_report()["reconcile"]["starts_late"] is True


def test_nothing_is_verified_before_the_first_hour_settles(tmp_path):
    home = Home(tmp_path)
    home.measure(hours=48)
    home.move(STANDBY_URL)
    home.measure(hours=0.3)
    assert directory.verified_through(home.view(STANDBY_URL)) is None
    facts = home.agent.data_report()["reconcile"]
    assert facts is None or facts["verified_through"] is None


def test_moving_back_says_which_period_is_missing_and_moving_again_adds_one(moved):
    left_second = int(moved.clock())
    moved.move(LEAD_URL)
    moved.measure(hours=30)
    view = moved.view(LEAD_URL)
    [gap] = view["history"]["missing"]
    assert view["history"]["starts"] is None
    assert ts(gap["since"]) <= moved.moved_at <= ts(gap["since"]) + HOUR
    assert left_second <= ts(gap["until"]) <= left_second + HOUR
    stored = moved.stored(LEAD_URL)
    assert min(stored) == moved.joined_at
    assert not [t for t in stored if ts(gap["since"]) + HOUR < t < left_second - HOUR]
    assert ts(view["reconcile"]["since"]) >= left_second
    assert ", lacks " in directory.data_text(view)

    third = int(moved.clock())
    moved.move(STANDBY_URL)
    moved.measure(hours=3)
    history = moved.view(STANDBY_URL)["history"]
    assert moved.moved_at <= ts(history["starts"]) < left_second
    [gap] = history["missing"]
    assert ts(gap["since"]) <= left_second and third <= ts(gap["until"]) <= third + HOUR


def test_a_probe_with_no_store_that_never_saw_a_move_has_no_gap(tmp_path):
    home = Home(tmp_path)
    home.measure(hours=30)
    view = home.view(LEAD_URL)
    assert view["history"] is None and directory.data_text(view) == "replicating"
    row = home.leads[LEAD_URL].registry.node_store(home.node_id)
    assert row["seed_sent_at"] is None and not row["seed_wanted"]
    assert home.agent.data_report()["reconcile"]["starts_late"] is False


@pytest.mark.parametrize("seed_days", ["30", "0"])
def test_a_lead_whose_influxdb_was_away_at_the_join_has_the_whole_copy(tmp_path, seed_days):
    """The spool kept every point since the join and sends it here: no other
    lead has any of it."""
    home = Home(tmp_path, store_ready=False, store_env={"FLEET_STORE_SEED_DAYS": seed_days})
    home.measure(hours=5)
    home.start_store()
    home.measure(hours=5)
    assert min(home.stored(LEAD_URL)) == home.joined_at
    assert home.view(LEAD_URL)["history"] is None
    facts = home.agent.data_report()["reconcile"]
    assert not facts["starts_late"]
    assert ts(facts["since"]) <= home.joined_at + HOUR


def test_a_bucket_made_again_is_not_history_on_another_lead(tmp_path):
    """The lead lost its InfluxDB: its copy starts at the new bucket, and no
    other lead led."""
    home = Home(tmp_path)
    home.measure(hours=5)
    home.fakes[LEAD_URL] = FakeInflux()
    home.start_store()
    lost_at = int(home.clock())
    home.leads[LEAD_URL].registry.update_store(NODE, closed_at=lost_at)
    home.measure(hours=5)
    facts = home.agent.data_report()["reconcile"]
    assert ts(facts["since"]) >= lost_at and not facts["starts_late"]


def test_a_probe_with_a_store_is_asked_for_its_history_as_before(fleet2):
    _ap, active, spaths, _res, resp, clock = fleet2
    attach_store(active, FakeInflux(), clock=clock).check(force=True)
    store_beat(active, resp, 1, STORING)
    assert promote.plan(spaths, Wsgi(**{LEAD_URL: active})) == {
        "risks": [], "notes": [], "old_lead": promote.plan(
            spaths, Wsgi(**{LEAD_URL: active}))["old_lead"]}
    promote.promote(standby_cfg(), spaths, Wsgi(**{LEAD_URL: active}), lambda _s: None)
    service, *_ = lead.build(standby_cfg(), spaths)
    service.clock = service.registry.clock = clock
    store = attach_store(service, FakeInflux(), clock=clock)
    store.check(force=True)
    store_beat(service, resp, 3, STORING)
    out = store_beat(service, resp, 3, STORING, store_id=service.registry.store_id())
    assert "start_seed" in [d["type"] for d in out["directives"]]
    row = service.registry.node_store(NODE)
    assert row["gap_since"] is None and row["gaps"] is None


# -- mixed versions -------------------------------------------------------------------


def test_a_row_v2_68_0_left_at_ignored_is_mended_after_the_upgrade(moved):
    reg = moved.leads[STANDBY_URL].registry
    reg.update_store(moved.node_id, gaps=None, gap_since=None, seed_wanted=1,
                     seed_since=moved.joined_at - 30 * 24 * HOUR, seed_until=moved.moved_at,
                     seed_sent_at=moved.moved_at, seed_directive="d", seed_result="ignored")
    moved.measure(hours=2)
    assert ts(moved.view(STANDBY_URL)["history"]["starts"]) == moved.moved_at
    assert ts(moved.view(STANDBY_URL)["reconcile"]["since"]) >= moved.moved_at


def test_a_move_by_v2_68_0_with_no_history_copy_is_mended_too(tmp_path):
    """FLEET_STORE_SEED_DAYS=0 there: no request was sent, so no answer
    tells. The row is as that release wrote it at the first report."""
    home = Home(tmp_path, store_env={"FLEET_STORE_SEED_DAYS": "0"})
    home.measure(hours=48)
    home.move(STANDBY_URL)
    home.measure(hours=1)
    reg = home.leads[STANDBY_URL].registry
    reg.update_store(NODE, gaps=None, gap_since=None, seed_since=home.joined_at)
    created = reg.node_store(NODE)["created_at"]
    home.measure(hours=3)
    view = home.view(STANDBY_URL)
    assert ts(view["history"]["starts"]) == created
    assert ts(view["reconcile"]["since"]) >= created
    assert home.agent.data_report()["reconcile"]["starts_late"] is True


def test_a_v2_68_0_lead_asks_and_the_probe_claims_nothing_from_before(tmp_path, monkeypatch):
    """That lead asks a probe with no store for its history and puts the
    verified scope's start before it."""
    home = Home(tmp_path)
    home.measure(hours=48)
    monkeypatch.setattr(store_mod.Store, "_settle_gap", lambda _self, _id, row, _now: row)
    moved_at = int(home.clock())
    home.move(STANDBY_URL)
    home.measure(hours=6)
    assert home.leads[STANDBY_URL].registry.node_store(NODE)["seed_result"] == "ignored"
    facts = home.agent.data_report()["reconcile"]
    assert ts(facts["since"]) >= moved_at and not facts["starts_late"]  # it does not say
    # What the lead gets is its own scope, as it sent it.
    assert ts(home.view(STANDBY_URL)["reconcile"]["since"]) < moved_at
    home.start_agent()  # kept across a restart
    home.measure(hours=0.5)
    assert ts(home.agent.data_report()["reconcile"]["since"]) >= moved_at


def test_a_registry_of_v2_68_0_gains_the_columns_and_stays_readable_there(tmp_path):
    reg = registry.Registry(tmp_path / "r.db")
    reg.create()
    with sqlite3.connect(tmp_path / "r.db") as conn:
        conn.execute("ALTER TABLE node_stores DROP COLUMN gaps")
        conn.execute("ALTER TABLE node_stores DROP COLUMN gap_since")
        before = conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
    reg.migrate()
    reg.migrate()
    with sqlite3.connect(tmp_path / "r.db") as conn:
        have = {r[1] for r in conn.execute("PRAGMA table_info(node_stores)")}
        assert {"gaps", "gap_since"} <= have
        assert conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone() == before


# -- before the move ------------------------------------------------------------------


def _plan(home, to=STANDBY_URL, **wsgi):
    others = {u: s for u, s in home.leads.items() if u != to}
    return promote.plan(home.paths[to], Wsgi(**others, **wsgi))


def test_the_plan_names_the_probe_and_says_where_its_history_stays(tmp_path):
    home = Home(tmp_path)
    home.measure(hours=2)
    before = (home.paths[LEAD_URL].fleet.read_bytes(),
              home.paths[STANDBY_URL].fleet.read_bytes())
    out = _plan(home)
    [risk] = out["risks"]
    assert f"Kitchen Pi ({NODE[:8]})" in risk and LEAD_URL in risk
    assert "only there" in risk and "Nothing is deleted" in risk
    assert out["notes"] == []
    assert before == (home.paths[LEAD_URL].fleet.read_bytes(),
                      home.paths[STANDBY_URL].fleet.read_bytes())


def test_a_move_being_finished_is_not_asked_to_accept_what_already_happened(tmp_path,
                                                                            monkeypatch):
    home = Home(tmp_path)
    home.measure(hours=2)
    def stopped(*_a, **_k):
        raise OSError("power cut")

    with monkeypatch.context() as m, pytest.raises(OSError):
        m.setattr(registry.Registry, "import_snapshot", stopped)
        home.move(STANDBY_URL, start=False)
    out = _plan(home)
    assert out["risks"] == [] and "Kitchen Pi" in out["notes"][0]


def test_the_lead_that_moves_back_asks_the_lead_of_now(moved):
    [risk] = _plan(moved, LEAD_URL)["risks"]
    assert "Kitchen Pi" in risk and STANDBY_URL in risk


def test_a_probe_that_never_reported_is_a_note(fleet2):
    _ap, active, spaths, *_ = fleet2
    out = promote.plan(spaths, Wsgi(**{LEAD_URL: active}))
    assert out["risks"] == []
    assert "no report yet from" in out["notes"][0] and NODE[:8] in out["notes"][0]


def test_an_older_lead_and_a_silent_one_are_notes(tmp_path, monkeypatch):
    home = Home(tmp_path)
    home.measure(hours=2)
    out = promote.plan(home.paths[STANDBY_URL], Wsgi())
    assert out["risks"] == [] and "did not answer which" in out["notes"][0]
    monkeypatch.setattr(type(home.leads[LEAD_URL]), "_left_behind", lambda _self: None)
    out = _plan(home)
    assert out["risks"] == [] and "a release that does not say which" in out["notes"][0]


def test_more_probes_than_the_answer_holds_are_counted():
    nodes = [{"node_id": f"{i:08x}-x", "node_name": f"p{i}", "keeps_history": False}
             for i in range(3)]
    [said], unknown = promote.history_left(nodes, "Home", 4)
    assert unknown == []
    assert said.startswith("7 probe(s)") and "p2 (00000002) and 4 more" in said


def test_promote_plan_prints_one_json_object(tmp_path, monkeypatch, capsys):
    home = Home(tmp_path)
    home.measure(hours=2)
    monkeypatch.setattr(admin, "HttpsTransport", lambda **_k: Wsgi(**home.leads))
    monkeypatch.setattr(admin, "lead_paths", lambda *_a, **_k: home.paths[STANDBY_URL])
    assert admin.main(["promote-plan"]) == 0
    assert "Kitchen Pi" in json.loads(capsys.readouterr().out)["risks"][0]


# -- without the old lead -------------------------------------------------------------


def _copied(home):
    """The standby's registry copy, as its copy loop takes it."""
    paths = home.paths[STANDBY_URL]
    service, *_ = lead.build(standby_cfg(), paths)
    copy = standby.CopyState()
    standby.copy_once(paths, service.lead, service.fleet.fleet_id, service.ca,
                      Wsgi(**home.leads), copy, (STANDBY_URL,))
    assert copy.state == "ok", copy.last_error


def test_old_lead_gone_names_the_probe_as_a_note(tmp_path):
    home = Home(tmp_path)
    home.measure(hours=2)
    _copied(home)
    about = promote.promote_unplanned(standby_cfg(), home.paths[STANDBY_URL], Wsgi(),
                                      lambda _s: None, None, now=home.clock)
    assert about["risks"] == []
    assert any("Kitchen Pi" in n and "only there" in n for n in about["notes"])
    # A copy taken from a lead of v2.68.0 does not say.
    snap = json.loads(home.paths[STANDBY_URL].snapshot.read_text())
    for node in snap["registry"]["nodes"]:
        del node["keeps_history"]
    home.paths[STANDBY_URL].snapshot.write_text(json.dumps(snap))
    about = promote.promote_unplanned(standby_cfg(), home.paths[STANDBY_URL], Wsgi(),
                                      lambda _s: None, None, now=home.clock)
    assert any("does not say which probes keep no measurements" in n for n in about["notes"])
