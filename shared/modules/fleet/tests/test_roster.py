"""The fleet-wide lead list epoch and the lead roster (fleet/roster.py), on
the lead: the migration from the registry, refusals of a lead that does
not serve, catching up with an epoch a probe holds, being superseded, and
what agents of v2.56-v2.58 (no ``lead_id``, no pins) get from a new lead."""

import dataclasses
import json
import uuid

import pytest
from leadkit import (LEAD_URL, NODE, Clock, call, cfg, enroll, heartbeat_body,
                     make_lead, rebuild, store_write)

from fleet import admin, lead, pki, protocol, roster, statefile
from fleet.registry import Registry

OTHER_LEAD = "9e8d7c6b-5a49-4382-a716-151413121110"


def leaf_of(resp) -> str:
    return resp.cert_chain[0]


def fleet_file(paths) -> dict:
    return json.loads(paths.fleet.read_text())


def as_v258(paths, epoch: int, urls=(LEAD_URL,), mode="node") -> None:
    """Turn a lead's state into what v2.58.0 left: fleet.json without the
    roster or the lead list, the epoch in the registry only."""
    f = fleet_file(paths)
    for k in ("leads", "lead_list", "superseded"):
        f.pop(k, None)
    paths.fleet.write_text(json.dumps(f, indent=1) + "\n")
    Registry(paths.registry).mirror_epoch(epoch, tuple(urls), mode)


def set_roster(paths, leads) -> None:
    f = fleet_file(paths)
    f["leads"] = leads
    paths.fleet.write_text(json.dumps(f, indent=1) + "\n")


@pytest.fixture
def joined(tmp_path):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    _key, resp = enroll(service, paths)
    return paths, service, clock, resp


def beat(service, resp, epoch, lead_id=None):
    body = heartbeat_body(epoch=epoch)
    if lead_id is not None:
        body["lead_id"] = lead_id
    return call(service, "POST", "/fleet/heartbeat", body, cert_pem=leaf_of(resp))


# -- a new fleet --------------------------------------------------------------------


def test_a_new_fleet_has_its_lead_active_and_a_pinned_list_at_epoch_1(tmp_path):
    paths, service = make_lead(tmp_path / "lead")
    f = fleet_file(paths)
    inter = pki.fingerprint(service.ca.intermediate)
    assert f["leads"] == [{"lead_id": f["lead_id"], "role": "active", "urls": [LEAD_URL],
                           "intermediate_sha256": inter}]
    e = service.endpoints
    assert (e.epoch, e.current, e.urls, e.lead_id) == (1, LEAD_URL, (LEAD_URL,), f["lead_id"])
    assert e.lead_intermediates == (inter,)
    assert f["lead_list"] == protocol.encode(e)
    # The registry keeps the old form, for a downgrade.
    assert Registry(paths.registry).legacy_epoch() == 1
    assert service.lead.serving and "superseded" not in f


def test_a_restart_publishes_the_same_epoch_and_writes_nothing(tmp_path):
    paths, service = make_lead(tmp_path / "lead")
    before = paths.fleet.stat().st_mtime_ns, paths.fleet.read_bytes()
    again = rebuild(paths)
    assert again.endpoints == service.endpoints
    assert (paths.fleet.stat().st_mtime_ns, paths.fleet.read_bytes()) == before


def test_a_changed_url_or_mode_is_one_new_epoch(tmp_path):
    paths, service = make_lead(tmp_path / "lead")
    moved = rebuild(paths, urls=("https://new.example", LEAD_URL))
    assert moved.endpoints.epoch == 2 and moved.endpoints.current == "https://new.example"
    assert fleet_file(paths)["leads"][0]["urls"] == ["https://new.example", LEAD_URL]
    assert rebuild(paths, urls=("https://new.example", LEAD_URL), mode="dedicated"
                   ).endpoints.epoch == 3
    assert Registry(paths.registry).legacy_epoch() == 3


# -- the migration from v2.58.0 ---------------------------------------------------


def test_a_v258_lead_keeps_its_epoch_and_publishes_the_pinned_list_one_above(tmp_path):
    paths, _service = make_lead(tmp_path / "lead")
    as_v258(paths, 7)
    service = rebuild(paths)
    assert service.lead.migrated_from == 7
    assert service.endpoints.epoch == 8
    assert service.endpoints.lead_intermediates == (pki.fingerprint(service.ca.intermediate),)
    assert fleet_file(paths)["lead_list"]["epoch"] == 8
    assert Registry(paths.registry).legacy_epoch() == 8
    # Idempotent: the next start is a plain restart.
    again = rebuild(paths)
    assert again.endpoints.epoch == 8 and again.lead.migrated_from is None


def test_a_migration_cut_between_its_two_writes_ends_the_same(tmp_path):
    paths, _service = make_lead(tmp_path / "lead")
    as_v258(paths, 7)
    rebuild(paths)
    # The power went before the registry's mirror was written.
    Registry(paths.registry).mirror_epoch(7, (LEAD_URL,), "node")
    service = rebuild(paths)
    assert service.endpoints.epoch == 8
    assert Registry(paths.registry).legacy_epoch() == 8


def test_a_migration_that_never_wrote_runs_again_from_the_same_number(tmp_path):
    paths, _service = make_lead(tmp_path / "lead")
    as_v258(paths, 7)
    # fleet.json's atomic write: a crash before the rename leaves the old
    # file (and at most a .tmp), so the next start migrates from 7 again.
    (paths.fleet.parent / "fleet.json.tmp").write_text("{half")
    assert rebuild(paths).endpoints.epoch == 8


def test_a_downgrade_that_published_a_higher_epoch_is_never_undercut(tmp_path):
    paths, _service = make_lead(tmp_path / "lead")
    as_v258(paths, 7)
    rebuild(paths)  # 8, pinned
    # Downgraded to v2.58, which bumped its registry epoch for new URLs...
    Registry(paths.registry).mirror_epoch(9, ("https://other.example",), "node")
    # ...and upgraded again, with the first URLs: above what probes may hold.
    assert rebuild(paths).endpoints.epoch == 10


def test_a_probe_at_the_v258_epoch_is_sent_the_pinned_list(tmp_path):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    _key, resp = enroll(service, paths)
    as_v258(paths, 7)
    service = rebuild(paths, clock=clock)
    status, out = beat(service, resp, 7)  # a v2.58 agent: no lead_id
    assert status == 200
    (d,) = protocol.HeartbeatResponse.from_wire(out).directives
    assert isinstance(d, protocol.SetLeadEndpoints) and d.lead_endpoints.epoch == 8
    assert d.lead_endpoints.lead_intermediates


# -- agents of v2.56-v2.58 against this lead --------------------------------------


@dataclasses.dataclass(frozen=True, kw_only=True)
class V258LeadEndpoints:
    """LeadEndpoints as v2.56.0-v2.58.0 decode it: no lead_id, no pins."""

    epoch: int = protocol.spec("int", "", min=1, max=2**53)
    current: str = protocol.spec("https_url", "")
    urls: tuple = protocol.spec("list", "", of=protocol.Spec("https_url", ""), min=1, max=16)
    lead_mode: str = protocol.spec("token", "")


def test_an_older_agent_reads_the_new_list_and_drops_what_it_does_not_know(tmp_path):
    _paths, service = make_lead(tmp_path / "lead")
    wire = json.loads(json.dumps(protocol.encode(service.endpoints)))
    assert {"lead_id", "lead_intermediates"} <= set(wire)
    old = protocol.decode(V258LeadEndpoints, wire)
    assert (old.epoch, old.current, old.urls) == (1, LEAD_URL, (LEAD_URL,))


def test_an_older_agent_ahead_of_this_lead_changes_nothing_and_is_counted(joined, caplog):
    paths, service, _clock, resp = joined
    status, out = beat(service, resp, 5)  # no lead_id: v2.58 or older
    assert status == 200 and service.lead.serving
    assert service.endpoints.epoch == 1 and "superseded" not in fleet_file(paths)
    facts = lead.lead_facts(paths, service.ca, service.registry, None, service.lead)
    assert facts["nodes_ahead"] == 1 and facts["role"] == "active" and facts["epoch"] == 1
    assert sum("holds lead list epoch 5" in r.getMessage() for r in caplog.records) == 1
    beat(service, resp, 5)
    assert sum("holds lead list epoch 5" in r.getMessage() for r in caplog.records) == 1


def test_the_errors_older_agents_know_are_the_ones_a_new_lead_sends():
    # not_current_lead was in the protocol from its first version: an agent
    # of v2.56-v2.58 tries the next lead, and takes a higher list from it.
    assert protocol.ERROR_STATUS["not_current_lead"] == 421
    assert protocol.agent_action("not_current_lead") == "next_lead"
    assert protocol.agent_action("unavailable") == "backoff"


# -- catching up, being superseded ------------------------------------------------


def test_a_probe_holding_this_leads_own_list_higher_makes_it_catch_up(joined):
    paths, service, _clock, resp = joined
    me = service.lead.lead_id
    status, out = beat(service, resp, 6, lead_id=me)
    assert status == 200 and service.lead.serving
    (d,) = protocol.HeartbeatResponse.from_wire(out).directives
    assert d.lead_endpoints.epoch == 7 and d.lead_endpoints.lead_id == me
    assert fleet_file(paths)["lead_list"]["epoch"] == 7
    assert Registry(paths.registry).legacy_epoch() == 7
    assert rebuild(paths).endpoints.epoch == 7


def test_an_unknown_lead_ahead_changes_nothing(joined):
    paths, service, _clock, resp = joined
    status, _out = beat(service, resp, 9, lead_id=str(uuid.uuid4()))
    assert status == 200 and service.lead.serving
    assert service.endpoints.epoch == 1 and "superseded" not in fleet_file(paths)


def superseded(joined):
    paths, service, clock, resp = joined
    f = fleet_file(paths)
    leads = f["leads"] + [{"lead_id": OTHER_LEAD, "role": "standby",
                           "urls": ["https://lead2.example:8443"],
                           "intermediate_sha256": "ab" * 32}]
    set_roster(paths, leads)
    service = rebuild(paths, clock=clock)
    assert service.endpoints.epoch == 2  # the standby joined the list
    status, out = beat(service, resp, 3, lead_id=OTHER_LEAD)
    return paths, service, clock, resp, status, out


def test_a_newer_list_of_another_roster_lead_supersedes_this_one(joined):
    paths, service, clock, resp, status, out = superseded(joined)
    assert status == 421 and out["code"] == "not_current_lead"
    assert out["lead_endpoints"]["epoch"] == 2
    assert not service.lead.serving
    rec = fleet_file(paths)["superseded"]
    assert rec["epoch"] == 3 and rec["lead_id"] == OTHER_LEAD and rec["node_id"] == NODE
    # Every probe route now says where the lead is, even at the old epoch...
    status, out = beat(service, resp, 2)
    assert status == 421 and out["code"] == "not_current_lead"
    # ...the root is still served...
    status, out = call(service, "GET", "/fleet/root")
    assert status == 200
    # ...and a restart does not resume serving, nor publish a new epoch.
    again = rebuild(paths, urls=("https://changed.example",), clock=clock)
    assert not again.lead.serving and again.endpoints.epoch == 2
    status, _out = beat(again, resp, 2)
    assert status == 421
    facts = lead.lead_facts(paths, again.ca, again.registry, None, again.lead)
    assert facts["superseded"]["lead_id"] == OTHER_LEAD


def test_a_lead_that_does_not_serve_holds_store_writes_without_dropping_them(joined):
    _paths, service, _clock, resp, _status, _out = superseded(joined)
    code, headers, out, _ = store_write(service, leaf_of(resp), b"x",
                                        "bucket=b&org=o", token="t" * 20)
    assert code == 503 and headers["Retry-After"] == "60"
    assert headers[protocol.STORE_REFUSED_HEADER] == "unavailable"
    assert json.loads(out)["code"] == "unavailable"


@pytest.mark.parametrize("role", ["standby", "retired"])
def test_a_standby_or_retired_lead_answers_where_the_lead_is(tmp_path, role):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    _key, resp = enroll(service, paths)
    me = fleet_file(paths)["lead_id"]
    set_roster(paths, [
        {"lead_id": OTHER_LEAD, "role": "active", "urls": ["https://lead2.example:8443"],
         "intermediate_sha256": "ab" * 32},
        {"lead_id": me, "role": role, "urls": [LEAD_URL],
         "intermediate_sha256": pki.fingerprint(service.ca.intermediate)}])
    before = fleet_file(paths)["lead_list"]
    service = rebuild(paths, clock=clock)
    assert not service.lead.serving and service.lead.role == role
    # It never publishes an epoch of its own.
    assert fleet_file(paths)["lead_list"] == before
    status, out = beat(service, resp, 1)
    assert status == 421 and "lead_endpoints" in out
    # Without a client certificate: the refusal only, not where the leads are.
    _k, body = enroll_body_for(paths)
    status, out = call(service, "POST", "/fleet/enroll", body)
    assert status == 421 and "lead_endpoints" not in out


def enroll_body_for(paths):
    """An enrollment request (the token is never looked at: a lead that does
    not serve refuses before; and it makes no token itself)."""
    from leadkit import enroll_body
    js = protocol.JoinString(fleet_id=fleet_file(paths)["fleet_id"], lead_urls=(LEAD_URL,),
                             token=protocol.Secret("X" * 43), root_sha256="ab" * 32)
    return enroll_body(js)


def test_a_lead_missing_from_its_own_roster_does_not_serve(tmp_path):
    paths, service = make_lead(tmp_path / "lead")
    set_roster(paths, [{"lead_id": OTHER_LEAD, "role": "active",
                        "urls": ["https://lead2.example:8443"],
                        "intermediate_sha256": "ab" * 32}])
    again = rebuild(paths)
    assert again.lead.role == "unlisted" and not again.lead.serving


@pytest.mark.parametrize("leads", [
    "not a list",
    [{"lead_id": "x", "role": "active", "urls": [], "intermediate_sha256": ""}],
    [{"lead_id": OTHER_LEAD, "role": "boss", "urls": [], "intermediate_sha256": ""}],
])
def test_a_malformed_roster_is_reported_and_nothing_is_written(tmp_path, leads):
    paths, _service = make_lead(tmp_path / "lead")
    set_roster(paths, leads)
    before = paths.fleet.read_bytes()
    report, line = lead.describe(lead.settings.load({"FLEET_LEAD_URLS": LEAD_URL}), paths)
    assert report["state"] == "ca_broken" and roster.ROSTER_PROBLEM in line
    with pytest.raises(roster.RosterError):
        rebuild(paths)
    assert paths.fleet.read_bytes() == before


def test_two_active_leads_is_a_malformed_roster(tmp_path):
    paths, service = make_lead(tmp_path / "lead")
    f = fleet_file(paths)
    set_roster(paths, f["leads"] + [dict(f["leads"][0], lead_id=OTHER_LEAD)])
    with pytest.raises(roster.RosterError):
        rebuild(paths)


def test_fleet_json_keeps_its_mode_and_holds_no_secret(tmp_path):
    paths, service = make_lead(tmp_path / "lead")
    as_v258(paths, 3)
    rebuild(paths)
    assert paths.fleet.stat().st_mode & 0o777 == 0o644
    text = paths.fleet.read_text()
    assert "PRIVATE KEY" not in text
    assert statefile.read_object(paths.fleet)["fleet_id"]


# -- the review's findings: bounds and failures ------------------------------------


def test_a_claim_at_the_end_of_the_range_is_refused_and_counted(joined, caplog):
    paths, service, clock, resp = joined
    me = service.lead.lead_id
    status, out = beat(service, resp, 2**53 - 1, lead_id=me)
    assert status == 200 and service.lead.serving
    assert protocol.HeartbeatResponse.from_wire(out).directives == ()
    assert service.endpoints.epoch == 1 and fleet_file(paths)["lead_list"]["epoch"] == 1
    assert Registry(paths.registry).legacy_epoch() == 1
    assert service.lead.catch_up_refused == 1
    facts = lead.lead_facts(paths, service.ca, service.registry, None, service.lead)
    assert facts["catch_up_refused"] == 1 and facts["nodes_ahead"] == 1
    assert any("more than a restored backup" in r.getMessage()
               for r in caplog.records)
    # The lead's own changes still have their room.
    assert rebuild(paths, urls=("https://new.example",), clock=clock).endpoints.epoch == 2


def test_the_catch_up_bound_edge(joined):
    paths, service, _clock, resp = joined
    me = service.lead.lead_id
    status, _out = beat(service, resp, 1 + roster.CATCH_UP_MAX + 1, lead_id=me)
    assert service.endpoints.epoch == 1 and service.lead.catch_up_refused == 1
    status, out = beat(service, resp, 1 + roster.CATCH_UP_MAX, lead_id=me)
    assert status == 200 and service.endpoints.epoch == roster.CATCH_UP_MAX + 2
    (d,) = protocol.HeartbeatResponse.from_wire(out).directives
    assert d.lead_endpoints.epoch == roster.CATCH_UP_MAX + 2


def test_no_catch_up_into_the_last_part_of_the_range(tmp_path):
    paths, service = make_lead(tmp_path / "lead")
    as_v258(paths, roster.EPOCH_LIMIT - 5)
    service = rebuild(paths)
    own = service.endpoints.epoch
    assert roster.catch_up(paths, service.lead, service.registry, roster.EPOCH_LIMIT,
                           (LEAD_URL,)) == "refused"
    assert service.endpoints.epoch == own


def test_a_catch_up_that_cannot_be_written_changes_nothing_in_memory(joined, monkeypatch):
    paths, service, _clock, resp = joined

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(roster, "_write", broken)
    status, out = beat(service, resp, 3, lead_id=service.lead.lead_id)
    assert status == 200 and service.endpoints.epoch == 1
    assert protocol.HeartbeatResponse.from_wire(out).directives == ()
    assert fleet_file(paths)["lead_list"]["epoch"] == 1


def test_a_supersede_that_cannot_be_written_still_stops_serving(joined, monkeypatch, caplog):
    paths, service, clock, resp = joined
    f = fleet_file(paths)
    set_roster(paths, f["leads"] + [{"lead_id": OTHER_LEAD, "role": "standby",
                                     "urls": ["https://lead2.example:8443"],
                                     "intermediate_sha256": "ab" * 32}])
    service = rebuild(paths, clock=clock)

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(roster, "_write", broken)
    status, out = beat(service, resp, 9, lead_id=OTHER_LEAD)
    assert status == 421 and not service.lead.serving
    assert service.lead.superseded["saved"] is False
    assert "superseded" not in fleet_file(paths)
    facts = lead.lead_facts(paths, service.ca, service.registry, None, service.lead)
    assert facts["superseded"]["lead_id"] == OTHER_LEAD  # the doctor fails on it
    assert any(r.levelname == "CRITICAL" for r in caplog.records)
    # After a restart the next such heartbeat supersedes it again.
    monkeypatch.undo()
    again = rebuild(paths, clock=clock)
    assert again.lead.serving
    status, _out = beat(again, resp, 9, lead_id=OTHER_LEAD)
    assert status == 421 and fleet_file(paths)["superseded"]["epoch"] == 9


def test_a_supersede_with_fleet_json_unreadable_stops_serving_and_stays_stopped(joined):
    paths, service, clock, resp = joined
    f = fleet_file(paths)
    set_roster(paths, f["leads"] + [{"lead_id": OTHER_LEAD, "role": "standby",
                                     "urls": ["https://lead2.example:8443"],
                                     "intermediate_sha256": "ab" * 32}])
    service = rebuild(paths, clock=clock)
    paths.fleet.write_text("{not json")
    status, _out = beat(service, resp, 9, lead_id=OTHER_LEAD)
    assert status == 421 and not service.lead.serving
    report, _line = lead.describe(lead.settings.load({"FLEET_LEAD_URLS": LEAD_URL}), paths)
    assert report["state"] == "state_corrupt"  # a restart does not serve either


# -- second pass: one line per claim, one catch-up per window, a way out ----------


def test_a_refused_claim_is_logged_once_and_recorded_with_its_node(joined, caplog):
    paths, service, clock, resp = joined
    me = service.lead.lead_id
    for _ in range(3):
        beat(service, resp, 500, lead_id=me)
    assert sum("claims this lead's own list" in r.getMessage() for r in caplog.records) == 1
    assert service.lead.catch_up_refused == 3
    last = service.lead.last_refused
    assert last["node_id"] == NODE and last["epoch"] == 500 and last["at"].endswith("Z")
    facts = lead.lead_facts(paths, service.ca, service.registry, None, service.lead)
    assert facts["catch_up_refused_last"] == last
    beat(service, resp, 501, lead_id=me)  # another claim: its own line
    assert sum("claims this lead's own list" in r.getMessage() for r in caplog.records) == 2


def test_at_most_one_catch_up_per_window(joined):
    paths, service, clock, resp = joined
    me = service.lead.lead_id
    beat(service, resp, 5, lead_id=me)
    assert service.endpoints.epoch == 6
    before = paths.fleet.read_bytes()
    status, out = beat(service, resp, 9, lead_id=me)  # within 10 minutes
    assert status == 200 and service.endpoints.epoch == 6
    assert paths.fleet.read_bytes() == before
    assert service.lead.catch_up_refused == 0  # not a refusal: later
    clock.advance(roster.CATCH_UP_EVERY + 1)
    status, out = beat(service, resp, 9, lead_id=me)
    assert service.endpoints.epoch == 10
    (d,) = protocol.HeartbeatResponse.from_wire(out).directives
    assert d.lead_endpoints.epoch == 10


def test_a_restored_lead_is_caught_up_by_a_person(joined):
    paths, service, clock, resp = joined
    beat(service, resp, 200)  # probes hold a list far ahead (no lead_id: v2.58)
    about = admin.catch_up(paths, cfg())
    assert about == {"epoch": 1, "target": 201, "done": False, "nodes": [
        {"node_id": NODE, "node_name": "Kitchen Pi", "lead_epoch": 200}]}
    assert fleet_file(paths)["lead_list"]["epoch"] == 1  # nothing written yet
    with pytest.raises(admin.Refusal):
        admin.catch_up(paths, cfg(), confirm="202")
    assert admin.catch_up(paths, cfg(), confirm="201")["done"] is True
    assert fleet_file(paths)["lead_list"]["epoch"] == 201
    assert Registry(paths.registry).legacy_epoch() == 201
    again = rebuild(paths, clock=clock)
    assert again.endpoints.epoch == 201 and again.endpoints.lead_intermediates
    status, out = beat(again, resp, 200)
    (d,) = protocol.HeartbeatResponse.from_wire(out).directives
    assert d.lead_endpoints.epoch == 201
    # Nothing left to catch up with.
    beat(again, resp, 201)
    with pytest.raises(admin.Refusal):
        admin.catch_up(paths, cfg())


def test_the_person_catch_up_refuses_a_lead_that_does_not_serve(joined):
    paths, service, clock, resp = joined
    beat(service, resp, 50)
    f = fleet_file(paths)
    f["superseded"] = {"epoch": 60, "lead_id": OTHER_LEAD, "at": "x", "node_id": NODE}
    paths.fleet.write_text(json.dumps(f))
    with pytest.raises(admin.Refusal):
        admin.catch_up(paths, cfg())
    assert fleet_file(paths)["lead_list"]["epoch"] == 1


def test_the_person_catch_up_through_the_admin_entry_point(joined, monkeypatch, capsys):
    paths, service, clock, resp = joined
    beat(service, resp, 70)
    monkeypatch.setenv("FLEET_STATE_DIR", str(paths.root))
    monkeypatch.setenv("FLEET_LEAD_URLS", LEAD_URL)
    assert admin.main(["catch-up"]) == 0
    assert json.loads(capsys.readouterr().out)["target"] == 71
    assert admin.main(["catch-up", "--confirm", "71"]) == 0
    assert fleet_file(paths)["lead_list"]["epoch"] == 71


def test_a_lead_is_named_by_its_name_or_its_short_id_and_its_first_url():
    lead_id = "0ca55c2b-1111-4222-8333-444455556666"
    two = ["https://192.0.2.27:8443", "https://100.64.0.77:8443"]
    unnamed = {"lead_id": lead_id, "urls": two}
    assert roster.lead_label(unnamed) == "lead 0ca55c2b"
    assert roster.lead_described(unnamed) == (
        "lead 0ca55c2b at https://192.0.2.27:8443 (also https://100.64.0.77:8443)")
    named = dict(unnamed, name="Kitchen", urls=two[:1])
    assert roster.lead_described(named) == "Kitchen at https://192.0.2.27:8443"
    assert roster.lead_label(dict(unnamed, name="  ")) == "lead 0ca55c2b"
    about = roster.lead_about(unnamed)
    assert about["name"] is None and about["urls"] == two and about["label"] == "lead 0ca55c2b"
    # The short id is what every command that takes a lead accepts.
    assert admin._roster_match([dict(unnamed, role="retired")], "0ca55c2b")["lead_id"] == lead_id
