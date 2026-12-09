"""Moving the lead role (fleet lead promote), end to end in-process: two real
leads and a probe, their HTTP through the WSGI application in memory.
The handover, what each lead and the probe see after it, running it twice,
an interruption at each step, the move back, the refusals, the history
copy asked of each probe, and the stall signals across a move."""

import io
import json

import pytest
from leadkit import (LEAD_URL, NODE, Clock, attach_store, call, cfg, enroll,
                     heartbeat_body, rebuild)
from test_standby import STANDBY_URL, Wsgi, fleet_json, run_join, standby_cfg, token

from fleet import admin, directory, lead, pki, promote, protocol, registry, statefile
from fleet.standby import StandbyFailed


@pytest.fixture
def fleet2(tmp_path):
    """An active lead with a probe (NODE), and a standby joined to it."""
    from leadkit import make_lead
    clock = Clock()
    apaths, active = make_lead(tmp_path / "active", clock=clock)
    active.paths = apaths
    _key, resp = enroll(active, apaths)
    spaths, result, *_ = run_join(tmp_path, apaths, active, token(apaths))
    return apaths, active, spaths, result, resp, clock


def _promote(spaths, *leads, name="Staging"):
    said = []
    out = promote.promote(standby_cfg(), spaths, Wsgi(**dict(leads)), said.append)
    return out, said


def _beat(service, resp, epoch, cert=None):
    return call(service, "POST", "/fleet/heartbeat", heartbeat_body(epoch=epoch),
                cert_pem=cert or resp.cert_chain[0])


def _serving(paths, clock, urls=(STANDBY_URL,)):
    service, *_ = lead.build(standby_cfg(urls), paths)
    service.paths, service.clock, service.registry.clock = paths, clock, clock
    return service


# -- the move ------------------------------------------------------------------------


def test_the_planned_move_hands_over_in_one_step_and_probes_follow(fleet2):
    apaths, active, spaths, result, resp, clock = fleet2
    epoch = active.endpoints.epoch
    out, said = _promote(spaths, (LEAD_URL, active))
    assert out["promoted"] and out["epoch"] == epoch + 1 and out["nodes"] == 1
    assert out["urls"] == [STANDBY_URL] and out["old_lead"]["urls"] == [LEAD_URL]
    # The first lead has no name: named by its short id and its URL.
    short = out["old_lead"]["lead_id"][:8]
    assert out["old_lead"]["described"] == f"lead {short} at {LEAD_URL}"
    assert any("handed over" in s for s in said)
    # The old lead: retired, keeps its keys, serves no probe, points at the new one.
    af = fleet_json(apaths)
    roles = {e["lead_id"]: e["role"] for e in af["leads"]}
    assert roles[active.lead.lead_id] == "retired" and roles[result["lead_id"]] == "active"
    assert af["lead_list"]["current"] == STANDBY_URL and af["retired_at"]
    assert apaths.intermediate_key.exists() and apaths.root_key.exists()
    assert not active.lead.serving
    status, body = _beat(active, resp, epoch)
    assert status == 421 and body["lead_endpoints"]["epoch"] == epoch + 1
    assert body["lead_endpoints"]["current"] == STANDBY_URL
    # The new lead first; the retired lead last, still pinned, so a probe
    # can reach it when every other lead is gone (fleet lead promote
    # --old-lead-gone on it).
    pins = body["lead_endpoints"]["lead_intermediates"]
    assert pins == [result["intermediate_sha256"], pki.fingerprint(active.ca.intermediate)]
    assert body["lead_endpoints"]["urls"] == [STANDBY_URL, LEAD_URL]
    # The new lead: active, the registry imported, a new store, and the probe
    # served with its old certificate, asked to renew from the new intermediate.
    sf = fleet_json(spaths)
    assert sf["lead_list"]["epoch"] == epoch + 1 and sf["promoted_at"]
    new = _serving(spaths, clock)
    assert new.lead.serving and new.lead.role == "active"
    reg = registry.Registry(spaths.registry)
    assert reg.node(NODE)["state"] == "active"
    assert reg.seed_hint(NODE) == reg.node(NODE)["enrolled_at"] - 30 * 86400
    status, body = _beat(new, resp, epoch)
    assert status == 200
    kinds = [type(d).__name__ for d in protocol.HeartbeatResponse.from_wire(body).directives]
    assert "SetLeadEndpoints" in kinds and "RenewNow" in kinds


def test_promote_run_twice_is_a_no_op_the_second_time(fleet2):
    apaths, active, spaths, result, resp, clock = fleet2
    _promote(spaths, (LEAD_URL, active))
    again, _said = _promote(spaths, (LEAD_URL, active))
    assert again["promoted"] and again["already"]


def test_a_lost_answer_is_answered_again(fleet2):
    """The handover route, asked twice by the same lead: the second time the
    old lead has retired, and answers the same way (no new epoch)."""
    apaths, active, spaths, result, resp, clock = fleet2
    from fleet import standby
    sb = standby.CopyState()  # noqa: F841 - the module is what matters here
    transport = Wsgi(**{LEAD_URL: active})
    req = protocol.LeadHandoverRequest(protocol=1, protocol_min=1, lead_id=result["lead_id"],
                                       held_epoch=2)
    tls = promote.Tls(root=spaths.root_cert, chain=spaths.lead_client, key=spaths.lead_client)
    first = transport.request("POST", LEAD_URL + protocol.LEAD_HANDOVER_PATH,
                              protocol.encode_json(req).encode(), tls)
    second = transport.request("POST", LEAD_URL + protocol.LEAD_HANDOVER_PATH,
                               protocol.encode_json(req).encode(), tls)
    a, b = json.loads(first[1]), json.loads(second[1])
    assert first[0] == second[0] == 200
    assert a["lead_list"] == b["lead_list"] and a["handover"]["epoch"] == 3


@pytest.mark.parametrize("step", ["import", "commit"])
def test_an_interrupted_promote_is_finished_by_running_it_again(fleet2, monkeypatch, step):
    apaths, active, spaths, result, resp, clock = fleet2
    real_import = registry.Registry.import_snapshot
    real_write = statefile.write_bytes

    def boom_import(*a, **k):
        raise OSError("power cut")

    def boom_write(path, *a, **k):
        if path == spaths.fleet:
            raise OSError("power cut")
        return real_write(path, *a, **k)

    if step == "import":
        monkeypatch.setattr(registry.Registry, "import_snapshot", boom_import)
    else:
        monkeypatch.setattr(promote.statefile, "write_bytes", boom_write)
    with pytest.raises(OSError):
        _promote(spaths, (LEAD_URL, active))
    # The old lead has retired; this Pi is still a standby: no lead serves.
    assert not active.lead.serving
    assert {e["lead_id"]: e["role"] for e in fleet_json(spaths)["leads"]}[
        result["lead_id"]] == "standby"
    monkeypatch.setattr(registry.Registry, "import_snapshot", real_import)
    monkeypatch.setattr(promote.statefile, "write_bytes", real_write)
    out, _ = _promote(spaths, (LEAD_URL, active))
    assert out["promoted"] and not out["already"] and out["epoch"] == 3
    assert _serving(spaths, clock).lead.serving


def test_the_entry_point_says_what_to_do_when_it_fails_after_the_handover(fleet2, monkeypatch):
    apaths, active, spaths, result, resp, clock = fleet2

    def boom(*a, **k):
        raise RuntimeError("disk")
    monkeypatch.setattr(registry.Registry, "import_snapshot", boom)
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setenv("FLEET_LEAD_URLS", STANDBY_URL)
    code = promote.main([], stdout=out, stderr=err, paths=spaths,
                        transport=Wsgi(**{LEAD_URL: active}))
    assert code == 1 and json.loads(out.getvalue())["promoted"] is False
    assert "promote' again" in err.getvalue()


def test_nothing_changes_when_the_active_lead_cannot_be_reached(fleet2):
    apaths, active, spaths, result, resp, clock = fleet2
    with pytest.raises(StandbyFailed) as err:
        _promote(spaths)  # no lead answers
    assert err.value.code == "unreachable"
    assert active.lead.serving
    assert fleet_json(spaths)["lead_list"]["epoch"] == 2


def test_a_removed_standby_cannot_take_the_role(fleet2):
    apaths, active, spaths, result, resp, clock = fleet2
    admin.lead_remove(apaths, "Staging", result["lead_id"])
    again = rebuild(apaths, clock=clock)
    again.paths = apaths
    with pytest.raises(StandbyFailed) as err:
        _promote(spaths, (LEAD_URL, again))
    assert err.value.code == "removed" and again.lead.serving
    # It recorded what the active lead said: refused from then on, without
    # asking anyone, the unplanned way too.
    assert admin.lead_self(spaths)["role"] == "removed"
    for attempt in (lambda: _promote(spaths, (LEAD_URL, again)),
                    lambda: promote.promote_unplanned(standby_cfg(), spaths, Wsgi(),
                                                      lambda s: None, None)):
        with pytest.raises(StandbyFailed) as err:
            attempt()
        assert err.value.code == "removed"


def test_the_move_back_needs_no_root_key(fleet2):
    apaths, active, spaths, result, resp, clock = fleet2
    _promote(spaths, (LEAD_URL, active))
    new = _serving(spaths, clock)
    apaths.root_key.unlink()  # the root key offline: not needed to move back
    old_cfg = standby_cfg((LEAD_URL,))
    out = promote.promote(old_cfg, apaths, Wsgi(**{STANDBY_URL: new}), lambda s: None)
    assert out["promoted"] and out["epoch"] == 4 and out["urls"] == [LEAD_URL]
    back = _serving(apaths, clock, urls=(LEAD_URL,))
    assert back.lead.serving and back.endpoints.current == LEAD_URL
    assert not new.lead.serving and new.lead.role == "retired"
    # The probe, which had moved, follows again, and its certificate from the
    # standby's intermediate is renewed by the first lead's.
    status, body = _beat(back, resp, 3)
    assert status == 200


# -- what the stores do ---------------------------------------------------------------


def test_the_new_lead_asks_each_probe_for_the_range_the_old_lead_held(fleet2):
    from fakeinflux import FakeInflux
    apaths, active, spaths, result, resp, clock = fleet2
    _promote(spaths, (LEAD_URL, active))
    new = _serving(spaths, clock)
    store = attach_store(new, FakeInflux())
    enrolled = registry.Registry(spaths.registry).node(NODE)["enrolled_at"]
    row = store.ensure_bucket(NODE)
    assert row["seed_since"] == enrolled - 30 * 86400 and row["seed_wanted"] == 1
    assert registry.Registry(spaths.registry).seed_hint(NODE) is None  # used once


def test_retiring_closes_the_old_leads_stores_and_keeps_their_data(fleet2):
    from fakeinflux import FakeInflux
    apaths, active, spaths, result, resp, clock = fleet2
    store = attach_store(active, FakeInflux())
    store.ensure_bucket(NODE)
    store.issue(NODE, "enroll")
    _promote(spaths, (LEAD_URL, active))
    row = registry.Registry(apaths.registry).node_store(NODE)
    assert row["closed_at"] is not None and row["auth_id"] is None
    assert registry.Registry(apaths.registry).token_deletions()  # queued, not the bucket


def test_a_retired_lead_names_its_own_urls_whatever_its_env_says(fleet2):
    apaths, active, spaths, result, resp, clock = fleet2
    _promote(spaths, (LEAD_URL, active))
    # On the old lead, `fleet join` (as a probe of the new one) set
    # FLEET_LEAD_URLS to the new lead's address.
    service, *_ = lead.build(cfg(urls=(STANDBY_URL,)), apaths)
    assert service.lead.role == "retired"
    chain = apaths.server_cert.read_text()
    leaf = pki.load_cert(chain[:chain.index("-----END CERTIFICATE-----") + 25])
    assert pki.server_hosts(leaf) == ["lead.example"]


def test_fleet_nodes_on_a_retired_lead_says_so(fleet2, monkeypatch, capsys):
    apaths, active, spaths, result, resp, clock = fleet2
    _promote(spaths, (LEAD_URL, active))
    monkeypatch.setenv("FLEET_STATE_DIR", str(apaths.root))
    monkeypatch.setenv("FLEET_LEAD_URLS", LEAD_URL)
    assert admin.main(["nodes"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("This lead was retired at") and STANDBY_URL in out


# -- the stall signals across a move ----------------------------------------------------


def test_a_just_promoted_lead_does_not_call_every_probe_silent(fleet2):
    """Right after a move no probe has a point on the new lead yet, and the
    probes joined long ago: silence counts from the move, not from then. A
    probe still silent 30 minutes after the move is named."""
    apaths, active, spaths, result, resp, clock = fleet2
    _promote(spaths, (LEAD_URL, active))
    new = _serving(spaths, clock)
    assert new.store.active_since is not None
    views = admin.node_views(new.registry, standby_cfg(), new.store)
    probe = next(v for v in views if v["node_id"] == NODE)
    probe = dict(probe, data={"state": "token_sent"})
    now = new.store.active_since + 600
    assert not directory.sends_nothing(probe, None, now)
    assert directory.sends_nothing(probe, None, new.store.active_since + 1900)
    # Its history copy brings old points: still counted from the move.
    assert not directory.sends_nothing(probe, int(now) - 40 * 86400, now)


# -- the agents after a move (the #496 review's open note) ------------------------------


def test_an_agent_on_a_retired_lead_puts_the_new_lead_first(tmp_path):
    """A Pi that was the lead and is now retired and a probe of the new
    lead: FLEET_LEAD_URLS may still hold its own (retired) address. The
    agent's order is the held list (the new lead current, the retired one
    not in it), the env value last; a retired lead answers 421 with the
    list."""
    import random

    from fakelead import LEAD2, NODE as FNODE, enrolled

    from fleet import agent, layout, settings
    paths = layout.node_paths(tmp_path / "agent")
    lead_ = enrolled(paths, None, LEAD2)
    a = agent.Agent(settings.load({"FLEET_NODE_ID": FNODE, "FLEET_LEAD_URLS": LEAD_URL}),
                    paths, lead_, rng=random.Random(1))
    a.step()
    assert a.lead_order(a.local.endpoints) == [LEAD2, LEAD_URL]


def test_an_enrollment_without_a_lead_list_never_falls_back_to_the_env(tmp_path):
    """S6 of the #496 review: no lead list in the enrollment is a corrupt
    enrollment (the agent sends nothing and says so), never a fall back to
    FLEET_LEAD_URLS, which on a standby or lead is its own address."""
    from fakelead import LEAD2, NODE as FNODE, enrolled

    from fleet import agent, layout, settings
    paths = layout.node_paths(tmp_path / "agent")
    lead_ = enrolled(paths, None, LEAD2)
    e = json.loads(paths.enrollment.read_text())
    e.pop("lead_endpoints")
    paths.enrollment.write_text(json.dumps(e))
    a = agent.Agent(settings.load({"FLEET_NODE_ID": FNODE, "FLEET_LEAD_URLS": STANDBY_URL}),
                    paths, lead_)
    lead_.calls.clear()
    a.step()
    assert a.report()["state"] == "state_corrupt" and lead_.calls == []


# -- the review of #499 ------------------------------------------------------------


def _handover(service, spaths, lead_id, held=2, cert_pem=None):
    req = protocol.LeadHandoverRequest(protocol=1, protocol_min=1, lead_id=lead_id,
                                       held_epoch=held)
    tls = promote.Tls(root=spaths.root_cert, chain=spaths.lead_client, key=spaths.lead_client)
    if cert_pem is not None:
        return call(service, "POST", protocol.LEAD_HANDOVER_PATH, protocol.encode(req),
                    cert_pem=cert_pem)
    status, data = Wsgi(**{LEAD_URL: service}).request(
        "POST", LEAD_URL + protocol.LEAD_HANDOVER_PATH, protocol.encode_json(req).encode(),
        tls)
    return status, json.loads(data)


def test_stores_close_even_when_the_lead_stops_between_retiring_and_closing(
        fleet2, monkeypatch):
    """S1: stopped after fleet.json said retired and before its stores were
    closed: the repeated handover closes them, and so does the retired
    lead's next start. A move back then copies the gap from the probe."""
    from fakeinflux import FakeInflux
    apaths, active, spaths, result, resp, clock = fleet2
    old_influx = FakeInflux()  # the old lead's own InfluxDB, kept through the moves
    store = attach_store(active, old_influx)
    store.ensure_bucket(NODE)
    store.issue(NODE, "enroll")
    real_close = registry.Registry.close_all_stores
    calls = []

    def stopped(self):
        calls.append(1)
        raise RuntimeError("power cut")
    monkeypatch.setattr(registry.Registry, "close_all_stores", stopped)
    status, _out = _handover(active, spaths, result["lead_id"])
    assert status == 500 and not active.lead.serving  # retired, stores still open
    assert registry.Registry(apaths.registry).node_store(NODE)["closed_at"] is None
    monkeypatch.setattr(registry.Registry, "close_all_stores", real_close)
    # The standby asks again: the repeated answer closes them.
    status, out = _handover(active, spaths, result["lead_id"])
    assert status == 200 and out["handover"]["epoch"] == 3
    row = registry.Registry(apaths.registry).node_store(NODE)
    assert row["closed_at"] is not None and row["auth_id"] is None
    # And a retired lead's start closes what is still open, idempotently.
    reg = registry.Registry(apaths.registry)
    with reg._db(write=True, retired_ok=True) as conn:
        conn.execute("UPDATE node_stores SET closed_at = NULL")
    service, *_ = lead.build(cfg(), apaths)
    assert registry.Registry(apaths.registry).node_store(NODE)["closed_at"] is not None
    closed_at = registry.Registry(apaths.registry).node_store(NODE)["closed_at"]
    # The move back: the reopened bucket copies the gap since then.
    promote.promote(standby_cfg(), spaths, Wsgi(**{LEAD_URL: service}), lambda s: None)
    new = _serving(spaths, clock)
    back = promote.promote(standby_cfg((LEAD_URL,)), apaths, Wsgi(**{STANDBY_URL: new}),
                           lambda s: None)
    assert back["promoted"]
    old = _serving(apaths, clock, urls=(LEAD_URL,))
    st = attach_store(old, old_influx)
    row = st.ensure_bucket(NODE)
    assert row["closed_at"] is None and row["seed_wanted"] == 1
    assert row["seed_since"] == closed_at - 3600


def test_a_write_in_flight_after_the_final_copy_is_refused_never_lost(fleet2):
    """S3: the final copy is read in the same transaction that marks the
    registry retired. An enrollment or renewal that committed before is in
    the copy; one past the dispatch that would commit after it is refused
    (421), never committed to a registry nobody reads again."""
    from leadkit import enroll_body, new_join
    apaths, active, spaths, result, resp, clock = fleet2
    js = new_join(apaths)  # made while the lead serves
    _key, body = enroll_body(js, node_id="7a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d")
    status, out = _handover(active, spaths, result["lead_id"])
    assert status == 200
    copied = {n["node_id"] for n in out["registry"]["nodes"]}
    # A handler that got past the dispatch before the role moved: here, the
    # role is forced back for the dispatch only.
    active.lead.role = "active"
    status, refused = call(active, "POST", "/fleet/enroll", body)
    active.lead.role = "retired"
    assert status == 421 and refused["code"] == "not_current_lead"
    assert "7a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d" not in copied
    reg = registry.Registry(apaths.registry)
    assert reg.node("7a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d") is None
    with pytest.raises(registry.RegistryRetired):
        reg.set_state(NODE, "revoked", "operator")
    with pytest.raises(admin.Refusal):  # and the admin says why, naming no change
        admin.revoke(apaths, NODE, cfg())


def test_a_probe_certificate_or_another_leads_id_cannot_ask_for_the_role(fleet2):
    apaths, active, spaths, result, resp, clock = fleet2
    status, out = _handover(active, spaths, result["lead_id"], cert_pem=resp.cert_chain[0])
    assert status == 401 and out["code"] == "unauthenticated"
    status, out = _handover(active, spaths, "9e8d7c6b-5a49-4382-a716-151413121110")
    assert status == 401
    assert active.lead.serving  # nothing moved


def test_admin_writes_only_on_the_active_lead(fleet2, monkeypatch):
    """S2: token, revoke, label (and the lead commands) refuse anywhere but
    the active lead; nodes and lead list read anywhere; delete-data on a
    retired lead deletes its frozen copy, with its confirmation."""
    from fakeinflux import FakeInflux
    apaths, active, spaths, result, resp, clock = fleet2
    store = attach_store(active, FakeInflux())
    store.ensure_bucket(NODE)
    # On the standby: no registry change at all.
    for fn in (lambda: admin.token(spaths, standby_cfg(), 900, None, None),
               lambda: admin.revoke(spaths, NODE, standby_cfg()),
               lambda: admin.label(spaths, NODE, "X", None, False, standby_cfg()),
               lambda: admin.delete_data(spaths, standby_cfg(), NODE, None)):
        with pytest.raises(admin.Refusal) as err:
            fn()
        assert "not the fleet's active lead" in str(err.value)
    _promote(spaths, (LEAD_URL, active))
    # On the retired lead: the same, naming where the lead is.
    with pytest.raises(admin.Refusal) as err:
        admin.revoke(apaths, NODE, cfg())
    assert STANDBY_URL in str(err.value)
    assert admin.nodes(apaths, cfg())  # reads
    assert admin.lead_list(apaths)["leads"]
    monkeypatch.setattr(admin, "make_store", lambda *_a, **_k: store)
    about = admin.delete_data(apaths, cfg(), NODE, None)
    assert about["frozen"] is True and about["deleted"] is False
    assert admin.delete_data(apaths, cfg(), NODE, NODE)["deleted"] is True


def test_a_seed_hint_left_by_a_stop_is_harmless_and_cleaned(fleet2, monkeypatch):
    from fakeinflux import FakeInflux
    apaths, active, spaths, result, resp, clock = fleet2
    _promote(spaths, (LEAD_URL, active))
    new = _serving(spaths, clock)
    store = attach_store(new, FakeInflux())
    real = registry.Registry.drop_seed_hint
    monkeypatch.setattr(registry.Registry, "drop_seed_hint", lambda *a: None)
    first = store.ensure_bucket(NODE)  # stopped before dropping the hint
    monkeypatch.setattr(registry.Registry, "drop_seed_hint", real)
    again = store.ensure_bucket(NODE)  # the row exists: the hint changes nothing
    assert again["seed_since"] == first["seed_since"]
    assert registry.Registry(spaths.registry).seed_hint(NODE) is None


# -- the second pass on #499 -------------------------------------------------------


def test_an_enrollment_at_the_retirement_is_copied_and_its_store_closed(fleet2, monkeypatch):
    """R1: the final copy is taken first, then the stores close. An
    enrollment (with its store and write token) that commits just before the
    copy is in it and its store is closed with the rest; one that tries
    after the copy is refused, so no open store is left behind."""
    from fakeinflux import FakeInflux
    apaths, active, spaths, result, resp, clock = fleet2
    store = attach_store(active, FakeInflux())
    late = "7a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
    later = "8b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d6e"
    from leadkit import enroll_body, new_join
    _key, body = enroll_body(new_join(apaths), node_id=late, instance="9c4d5e6f-7a8b-4c9d-8e1f-2a3b4c5d6e7f")
    real = registry.Registry.retire_and_snapshot
    after = []

    def racing(self):
        # A handler past the dispatch before the role moved (as in S3).
        active.lead.role = "active"
        status, _out = call(active, "POST", "/fleet/enroll", body)
        active.lead.role = "retired"
        assert status == 200
        assert store.issue(late, "enroll") is not None  # its store, a live token
        final = real(self)
        with pytest.raises(registry.RegistryRetired):  # after the copy: refused
            store.issue(later, "enroll")
        after.append(final)
        return final
    monkeypatch.setattr(registry.Registry, "retire_and_snapshot", racing)
    status, out = _handover(active, spaths, result["lead_id"])
    assert status == 200 and after
    assert late in {n["node_id"] for n in out["registry"]["nodes"]}
    row = registry.Registry(apaths.registry).node_store(late)
    assert row["closed_at"] is not None and row["auth_id"] is None
    assert registry.Registry(apaths.registry).node_store(later) is None


def test_a_busy_registry_at_the_handover_says_run_it_again(fleet2, monkeypatch):
    """R2: the old lead's registry locked past SQLite's wait: 503, and the
    promote says the old lead was busy, nothing on this Pi changed, run it
    again; the repeat finishes the move."""
    import sqlite3
    apaths, active, spaths, result, resp, clock = fleet2
    real = registry.Registry.close_all_stores

    def locked(self):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(registry.Registry, "close_all_stores", locked)
    with pytest.raises(StandbyFailed) as err:
        _promote(spaths, (LEAD_URL, active))
    assert err.value.code == "busy"
    assert "busy" in err.value.message and "promote' again" in err.value.message
    assert fleet_json(spaths)["lead_list"]["epoch"] == 2  # this Pi unchanged
    monkeypatch.setattr(registry.Registry, "close_all_stores", real)
    out, _said = _promote(spaths, (LEAD_URL, active))
    assert out["promoted"] and out["epoch"] == 3


def test_a_lead_from_before_the_roster_writes_it_at_start_and_lead_commands_wait(fleet2):
    """R3: a fleet.json an older release made (no roster, no list) is an
    active lead. The node commands go on; the lead commands refuse until it
    starts once on this release, and its start writes the roster."""
    from test_roster import as_v258
    apaths, active, spaths, result, resp, clock = fleet2
    as_v258(apaths, 2)
    for fn in (lambda: admin.lead_token(apaths, cfg(), 900, None),
               lambda: admin.lead_approve(apaths, "Staging", None),
               lambda: admin.lead_remove(apaths, "Staging", None)):
        with pytest.raises(admin.Refusal) as err:
            fn()
        assert "Start it once" in str(err.value) and "Nothing was changed" in str(err.value)
    assert admin.token(apaths, cfg(), 900, None, None)  # a node still joins
    assert "leads" not in fleet_json(apaths)
    lead.build(cfg(), apaths)  # the start writes the roster
    leads = fleet_json(apaths)["leads"]
    assert [e["role"] for e in leads] == ["active"]
    assert admin.lead_token(apaths, cfg(), 900, None)[0]


def test_the_root_key_is_restored_on_an_active_or_retired_lead_never_a_standby(fleet2):
    """R4: `fleet ca restore-root` acts on this host's copy: refused on a
    standby (it signs nothing), allowed on the active lead and on a retired
    one, which still holds the root it was left with after a move."""
    apaths, active, spaths, result, resp, clock = fleet2
    key = admin.export_root_key(apaths)
    with pytest.raises(admin.Refusal) as err:
        admin.restore_root_key(spaths, key)
    assert "standby" in str(err.value) and not spaths.root_key.exists()
    _promote(spaths, (LEAD_URL, active))
    assert apaths.root_key.exists()  # the move copies it nowhere
    admin.remove_root_key(apaths, key)  # taken offline on the retired lead
    assert not apaths.root_key.exists()
    assert "back" in admin.restore_root_key(apaths, key)
    assert apaths.root_key.exists() and not spaths.root_key.exists()
