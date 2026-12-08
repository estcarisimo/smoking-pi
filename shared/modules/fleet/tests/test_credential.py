"""The lead's own InfluxDB credential (fleet/credential.py), and the lead's
whole job done on it, against a fake InfluxDB that checks every call's
permissions as InfluxDB 2.x does (tests/fakeinfluxauth.py)."""

import io
import json
import logging

import pytest
from fakeinflux import ADMIN_TOKEN, ORG, ORG_ID
from fakeinfluxauth import ADMIN_USER, AuthInflux, perm

from fleet import admin, credential, directory
from fleet import store as store_mod
from fleet.influx import Influx, InfluxRefused, InfluxUnreachable
from fleet.protocol import Secret
from leadkit import NODE, NODE2, Clock, attach_store, cfg, make_lead
from test_lead_store import beat, join_node, write


def op_of(fake):
    return Influx(fake.sender(ADMIN_TOKEN))


def scoped_of(fake):
    return lambda token: Influx(fake.sender(token.reveal()))


def mint(fake, current=None, rotate=False, recorded=None):
    """ensure, as the CLI runs it: ``recorded`` is FLEET_LEAD_INFLUX_USER."""
    return credential.ensure(op_of(fake), scoped_of(fake), ORG,
                             Secret(current) if current else None, recorded, rotate)


def settle(fake, keep):
    return credential.settle(op_of(fake), ORG, keep)


def remove(fake, recorded=None):
    return credential.remove(op_of(fake), ORG, recorded)


def get(fake, token, path):
    return fake.sender(token)("GET", path, None).status


BUCKETS = f"/api/v2/buckets?orgID={ORG_ID}"
NOTHING = {"retired": 0, "adopted": 0, "evicted": 0, "orphans": 0}


def run(fake, argv, given, wait=0.0, sleep=None):
    out, err = io.StringIO(), io.StringIO()
    stdin = io.StringIO(json.dumps(given) if isinstance(given, dict) else given)
    import contextlib

    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = credential.main(argv, stdin=stdin, env={"INFLUX_ORG": ORG},
                               sender=lambda url, token: fake.sender(token.reveal()),
                               sleep=sleep or (lambda s: None), wait=wait)
    return code, out.getvalue(), err.getvalue()


# -- what it mints ---------------------------------------------------------------------


def test_a_fresh_influxdb_gets_the_lead_user_and_one_narrow_token():
    fake = AuthInflux()
    out = mint(fake)
    assert out["action"] == "minted" and out["token"]
    user_id = next(uid for uid, n in fake.users.items() if n == credential.USER_NAME)
    made = fake.auths[out["auth_id"]]
    assert made["user_id"] == user_id == out["user_id"] != ADMIN_USER
    assert out["users_deleted"] == 0
    assert made["description"] == credential.DESCRIPTION
    assert set(made["perms"]) == {
        perm("read", "orgs", ORG_ID), perm("read", "buckets", None, ORG_ID),
        perm("write", "buckets", None, ORG_ID), perm("read", "authorizations", None, ORG_ID),
        perm("write", "authorizations", None, ORG_ID), perm("read", "users", user_id),
        perm("write", "users", user_id)}
    # No password, no org membership: the user exists to own tokens.
    assert fake.passwords == {}


def test_a_valid_credential_is_kept_and_rotate_replaces_its_user():
    fake = AuthInflux()
    first = mint(fake)
    old_user = first["user_id"]
    again = mint(fake, first["token"], recorded=old_user)
    assert again == {"action": "kept", "auth_id": first["auth_id"], "user_id": old_user,
                     "users_deleted": 0}
    # An env file from before the id was recorded: found by name, kept.
    assert mint(fake, first["token"]) == again
    rotated = mint(fake, first["token"], rotate=True, recorded=old_user)
    assert rotated["action"] == "minted" and rotated["users_deleted"] == 1
    # A new user, the old one deleted first with every token it held: the
    # old credential is refused at once (the lead's store pauses until it
    # runs on the new one).
    assert rotated["user_id"] != old_user and old_user not in fake.users
    assert first["auth_id"] not in fake.auths
    assert get(fake, first["token"], "/api/v2/me") in (401, 403)
    assert fake.holder(rotated["token"])["user_id"] == rotated["user_id"]
    assert settle(fake, rotated["auth_id"]) == NOTHING


@pytest.mark.parametrize("current", ["operator", "deleted", "wider", "two"])
def test_anything_but_the_one_narrow_credential_is_replaced(current):
    fake = AuthInflux()
    first = mint(fake)
    token = first["token"]
    if current == "operator":
        token = ADMIN_TOKEN  # an env file where someone pasted INFLUX_TOKEN
    elif current == "deleted":
        del fake.auths[first["auth_id"]]
    elif current == "wider":
        # A later release wants other permissions: the stored set differs.
        fake.auths[first["auth_id"]]["perms"].append(perm("read", "tasks", None, ORG_ID))
    else:
        # A second lead credential of the same user (an older release's
        # rotation whose settle never ran).
        op_of(fake).create_authorization(ORG_ID, first["user_id"], credential.DESCRIPTION,
                                         credential.wanted(ORG_ID, first["user_id"]))
    again = mint(fake, token, recorded=first["user_id"])
    assert again["action"] == "minted"
    if current != "operator":
        # The same user: only a rotation (or a tampered record) replaces it.
        assert again["user_id"] == first["user_id"] and again["users_deleted"] == 0
    settle(fake, again["auth_id"])
    assert credential.credentials(op_of(fake).authorizations(ORG_ID),
                                  again["user_id"]) != []
    assert [a for a in op_of(fake).authorizations(ORG_ID)
            if a["description"] == credential.DESCRIPTION] == [
        a for a in op_of(fake).authorizations(ORG_ID) if a["id"] == again["auth_id"]]


def test_settle_replaces_probe_tokens_the_operator_minted_and_nothing_else():
    fake = AuthInflux()
    bucket = op_of(fake).ensure_bucket(ORG_ID, f"node-{NODE}", 0)[0].id
    legacy, _ = op_of(fake).create_write_token(
        ORG_ID, bucket, store_mod.TOKEN_DESCRIPTION.format(store_id="s1", node_id=NODE))
    grafana, _ = op_of(fake).create_write_token(ORG_ID, bucket, "grafana writer")
    made = mint(fake)
    scoped = Influx(fake.sender(made["token"]))
    # The lead's own user cannot delete a token the operator owns (InfluxDB
    # checks write on the token's owner): that is why settle runs as the
    # operator.
    with pytest.raises(InfluxRefused) as refused:
        scoped.delete_token(legacy)
    assert refused.value.status == 401
    assert settle(fake, made["auth_id"]) == dict(NOTHING, adopted=1)
    assert legacy not in fake.auths
    assert {grafana, made["auth_id"], "00000000000b0001"} <= set(fake.auths)


def test_settle_refuses_to_keep_a_token_that_is_not_the_leads():
    fake = AuthInflux()
    mint(fake)
    with pytest.raises(credential.CredentialError):
        credential.settle(op_of(fake), ORG, "00000000000b0001")
    assert len(fake.auths) == 2


def lead_with_tokens(fake):
    """A minted credential, a probe token it made, and a stray token minted
    with it (what a taken-over lead could leave behind, as wide as itself)."""
    made = mint(fake)
    lead = Influx(fake.sender(made["token"]))
    bucket, _ = lead.ensure_bucket(ORG_ID, f"node-{NODE}", 0)
    probe, _ = lead.create_write_token(ORG_ID, bucket.id, "smoking-pi fleet store x: node y")
    user_id = lead.me()[0]
    stray, _ = lead.create_authorization(ORG_ID, user_id, "backup job",
                                         credential.wanted(ORG_ID, user_id))
    grafana, _ = op_of(fake).create_write_token(ORG_ID, bucket.id, "grafana writer")
    return made, probe, stray, grafana


def test_every_settle_deletes_a_stray_token_the_credential_minted():
    fake = AuthInflux()
    made, probe, stray, grafana = lead_with_tokens(fake)
    assert settle(fake, made["auth_id"]) == dict(NOTHING, evicted=1)
    assert stray not in fake.auths
    assert {made["auth_id"], probe, grafana} <= set(fake.auths)


def test_a_rotation_deletes_every_token_of_the_old_user():
    fake = AuthInflux()
    made, probe, stray, grafana = lead_with_tokens(fake)
    new = mint(fake, made["token"], rotate=True, recorded=made["user_id"])
    # The old user's three tokens (credential, probe, stray) went with it.
    assert not {made["auth_id"], probe, stray} & set(fake.auths)
    assert [aid for aid, a in fake.auths.items()
            if a["user_id"] == new["user_id"]] == [new["auth_id"]]
    assert settle(fake, new["auth_id"]) == NOTHING
    assert grafana in fake.auths and ADMIN_TOKEN in fake.tokens()


def test_remove_deletes_the_lead_user_with_its_tokens_and_nothing_else():
    fake = AuthInflux()
    made, probe, stray, grafana = lead_with_tokens(fake)
    assert remove(fake, made["user_id"]) == {"removed": 3, "users_deleted": 1}
    assert not {made["auth_id"], probe, stray} & set(fake.auths)
    assert grafana in fake.auths and ADMIN_TOKEN in fake.tokens()
    assert made["user_id"] not in fake.users
    assert remove(fake) == {"removed": 0, "users_deleted": 0}


def test_another_users_token_in_the_env_file_is_replaced_its_user_left_alone():
    # Review 2, blocker: a token of a legitimate second user pasted into
    # FLEET_LEAD_INFLUX_TOKEN must not get that user deleted.
    fake = AuthInflux()
    alice = op_of(fake).create_user("alice")
    alices, alice_token = op_of(fake).create_authorization(
        ORG_ID, alice, "alice's", credential.wanted(ORG_ID, alice))
    for rotate in (False, True):
        out = mint(fake, alice_token.reveal(), rotate=rotate)
        assert out["action"] == "minted" and out["user_id"] != alice
        settle(fake, out["auth_id"])
    remove(fake, out["user_id"])
    assert alice in fake.users and alices in fake.auths


def test_a_recorded_user_renamed_and_without_a_credential_is_still_deleted():
    # Review 2: a holder renames the user and deletes the credential, so
    # neither the name nor the token leads to it. The recorded id does.
    for then in ("upgrade", "rotate", "remove"):
        fake = AuthInflux()
        made = mint(fake)
        session = login_with(fake, made["token"])
        hidden = made["user_id"]
        send = fake.sender(made["token"])
        assert send("PATCH", f"/api/v2/users/{hidden}", {"name": "innocent"}).status == 200
        assert send("DELETE", f"/api/v2/authorizations/{made['auth_id']}", None).status == 204
        if then == "remove":
            assert remove(fake, hidden)["users_deleted"] == 1
        else:
            out = mint(fake, made["token"], rotate=then == "rotate", recorded=hidden)
            assert out["action"] == "minted" and out["users_deleted"] == 1
            assert out["user_id"] != hidden
            assert fake.users[out["user_id"]] == credential.USER_NAME
        assert hidden not in fake.users
        assert get(fake, session, BUCKETS) == 403


def test_settle_sweeps_the_lead_and_probe_tokens_of_deleted_users_only():
    fake = AuthInflux()
    gone = op_of(fake).create_user("gone")
    read = [{"action": "read", "resource": {"type": "buckets", "orgID": ORG_ID}}]
    orphan, _ = op_of(fake).create_authorization(ORG_ID, gone, credential.DESCRIPTION, read)
    theirs, _ = op_of(fake).create_authorization(ORG_ID, gone, "someone's job", read)
    del fake.users[gone]
    made = mint(fake)
    assert settle(fake, made["auth_id"]) == dict(NOTHING, orphans=1)
    assert orphan not in fake.auths and theirs in fake.auths
    assert ADMIN_TOKEN in fake.tokens()


def test_a_wide_token_under_a_probes_description_is_evicted():
    # Review 3: a holder parks a copy of the credential under a probe
    # token's description; only one bucket write is a probe's.
    fake = AuthInflux()
    made, probe, stray, grafana = lead_with_tokens(fake)
    lead = Influx(fake.sender(made["token"]))
    parked, _ = lead.create_authorization(ORG_ID, made["user_id"],
                                          "smoking-pi fleet store x: node z",
                                          credential.wanted(ORG_ID, made["user_id"]))
    assert settle(fake, made["auth_id"]) == dict(NOTHING, evicted=2)
    assert not {parked, stray} & set(fake.auths) and probe in fake.auths


class Failing(Influx):
    """The operator's client, refused once at one call."""

    def __init__(self, send, fail):
        super().__init__(send)
        self.fail = fail

    def create_authorization(self, *a, **k):
        if self.fail == "mint":
            self.fail = None
            raise InfluxRefused(500)
        return super().create_authorization(*a, **k)


def test_a_rotation_that_fails_after_the_delete_says_so_and_the_next_run_recovers():
    fake = AuthInflux()
    made = mint(fake)
    op = Failing(fake.sender(ADMIN_TOKEN), "mint")
    with pytest.raises(credential.CredentialError) as said:
        credential.ensure(op, scoped_of(fake), ORG, Secret(made["token"]), made["user_id"],
                          rotate=True)
    assert "previous InfluxDB user was already deleted" in said.value.args[0]
    assert made["user_id"] not in fake.users
    # The rerun (`smoking-pi fleet lead credential`, nothing changed in the
    # env file): the old id is gone, the new empty user found by name.
    again = credential.ensure(op, scoped_of(fake), ORG, Secret(made["token"]),
                              made["user_id"])
    assert again["action"] == "minted" and again["user_id"] != made["user_id"]
    assert fake.users[again["user_id"]] == credential.USER_NAME
    assert Influx(fake.sender(again["token"])).org_id(ORG) == ORG_ID


# -- what the credential can and cannot do ----------------------------------------------


def test_the_credential_does_the_leads_management_calls():
    fake = AuthInflux()
    lead = Influx(fake.sender(mint(fake)["token"]))
    assert lead.org_id(ORG) == ORG_ID
    assert lead.me()[1] == credential.USER_NAME
    bucket, created = lead.ensure_bucket(ORG_ID, f"node-{NODE}", 0)
    assert created
    lead.set_retention(bucket.id, 86400)
    auth_id, token = lead.create_write_token(ORG_ID, bucket.id, "smoking-pi fleet store s: n")
    assert auth_id in dict(lead.list_tokens(ORG_ID))
    fleet_bucket, _ = lead.ensure_bucket(ORG_ID, directory.BUCKET, 0)
    lead.write_lines(ORG_ID, directory.BUCKET, ["fleet_node,node_id=x up=1i 1"])
    lead.query(ORG_ID, 'from(bucket: "node-x") |> range(start: -1h)')
    # The host's own bucket: the lead's row in `fleet nodes` reads its id.
    assert lead.find_bucket(ORG_ID, "smokeping") is not None
    assert lead.delete_token(auth_id) is True
    assert lead.delete_bucket(bucket.id) is True


@pytest.mark.parametrize("call", ["all_access_token", "read_tasks_token", "create_user",
                                  "operator_password", "operator_token_listed",
                                  "delete_operator_token", "own_user_in_org"])
def test_the_credential_cannot_climb(call):
    fake = AuthInflux()
    made = mint(fake)
    lead = Influx(fake.sender(made["token"]))
    user_id = lead.me()[0]
    send = fake.sender(made["token"])
    if call == "all_access_token":
        answer = send("POST", "/api/v2/authorizations", {
            "orgID": ORG_ID, "description": "x",
            "permissions": [{"action": a, "resource": {"type": t}}
                            for t in ("buckets", "users", "orgs") for a in ("read", "write")]})
    elif call == "read_tasks_token":
        answer = send("POST", "/api/v2/authorizations", {
            "orgID": ORG_ID, "description": "x",
            "permissions": [{"action": "read", "resource": {"type": "tasks", "orgID": ORG_ID}}]})
    elif call == "create_user":
        answer = send("POST", "/api/v2/users", {"name": "mallory"})
    elif call == "operator_password":
        answer = send("POST", f"/api/v2/users/{ADMIN_USER}/password", {"password": "x"})
    elif call == "operator_token_listed":
        listed = {a["id"] for a in lead.authorizations(ORG_ID)}
        assert "00000000000b0001" not in listed and made["auth_id"] in listed
        return
    elif call == "delete_operator_token":
        answer = send("DELETE", "/api/v2/authorizations/00000000000b0001", None)
    else:
        # A users permission tied to an org is refused outright.
        answer = send("POST", "/api/v2/authorizations", {
            "orgID": ORG_ID, "description": "x",
            "permissions": [{"action": "write",
                             "resource": {"type": "users", "id": user_id, "orgID": ORG_ID}}]})
    assert answer.status in (400, 401)
    assert ADMIN_TOKEN in fake.tokens() and fake.passwords == {}


# -- the lead's whole job, on its own credential --------------------------------------


@pytest.fixture
def scoped_lead(tmp_path):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    fake = AuthInflux()
    token = mint(fake)["token"]
    store = attach_store(service, fake, clock=clock)
    store.influx = Influx(fake.sender(token))
    assert store.check(force=True) == "ready"
    return clock, paths, service, fake, token


def test_enroll_write_reissue_revoke_and_delete_data_on_the_credential(scoped_lead):
    clock, paths, service, fake, _token = scoped_lead
    assert service.store.credential == "own"
    node_token = join_node(service, paths).store.write_token.reveal()
    owner = fake.holder(node_token)["user_id"]
    assert fake.users[owner] == credential.USER_NAME
    assert write(service, NODE, node_token)[0] == 204
    # A node that lost its token gets another (the old one deleted).
    clock.advance(store_mod.REISSUE_SECONDS)
    assert beat(service, NODE, store_id=None)
    service.store.flush_deletions()
    assert fake.holder(node_token) is None
    # Revoke deletes its token; delete-data its bucket.
    admin.revoke(paths, NODE, cfg())
    assert service.store.flush_deletions() == 0
    assert not [a for a in fake.auths.values() if a["bucket"]]
    assert service.store.delete_data(NODE) == "deleted"
    assert f"node-{NODE}" not in {b["name"] for b in fake.buckets.values()}
    assert service.store.reconcile_tokens(force=True) == 0
    assert service.store.state == "ready"


def test_a_probe_token_the_operator_minted_stays_queued_without_breaking_the_store(
        scoped_lead):
    clock, paths, service, fake, _token = scoped_lead
    join_node(service, paths, NODE2)
    bucket = service.registry.node_store(NODE2)["bucket_id"]
    legacy, _ = op_of(fake).create_write_token(ORG_ID, bucket, "smoking-pi fleet store old")
    service.registry.queue_token_deletion(legacy, NODE2)
    assert service.store.flush_deletions() == 1
    # Not allowed is not unreachable: the store keeps serving.
    assert service.store.state == "ready"
    credential.settle(op_of(fake), ORG, next(
        aid for aid, a in fake.auths.items() if a["description"] == credential.DESCRIPTION))
    assert service.store.flush_deletions() == 0  # gone: 404 is "already deleted"


def test_the_directory_writes_and_reads_on_the_credential(scoped_lead):
    clock, paths, service, fake, token = scoped_lead
    join_node(service, paths, NODE)
    d = directory.Directory(service.store, views=lambda: admin.node_views(
        service.registry, admin_cfg(), service.store), influx=Influx(fake.sender(token)),
        clock=clock)
    d.tick()
    assert d.facts()["state"] == "ok", d.facts()
    assert fake.lines.get(directory.BUCKET)


def admin_cfg():
    from fleet import settings

    return settings.load({"FLEET_LEAD_MODE": "dedicated"})


def test_a_lead_on_the_operator_token_says_so(tmp_path, caplog):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    fake = AuthInflux()
    store = attach_store(service, fake, clock=clock)
    store.influx = Influx(fake.sender(ADMIN_TOKEN))
    with caplog.at_level(logging.WARNING, logger="fleet.store"):
        assert store.check(force=True) == "ready"
    assert store.credential == "operator" and store.facts()["credential"] == "operator"
    said = [r for r in caplog.records if "operator" in r.getMessage()]
    assert len(said) == 1
    # Formatted as a handler would: never the token.
    assert ADMIN_TOKEN not in logging.Formatter().format(said[0])


@pytest.mark.parametrize("recorded,named,says", [
    ("lead", None, "own"),             # the recorded user, whatever its name
    ("lead", "innocent", "own"),
    ("other", None, "operator"),       # a token of a user other than the recorded one
    ("", None, "own"),                 # nothing recorded (an older env): by name
    ("", "smoking-pi-fleet-lead-x", "operator"),  # ... exactly, not a prefix
])
def test_the_store_tells_its_own_credential_by_the_recorded_user(tmp_path, recorded,
                                                                 named, says):
    clock = Clock()
    paths, service = make_lead(tmp_path / "lead", clock=clock)
    fake = AuthInflux()
    made = mint(fake)
    if named:
        fake.users[made["user_id"]] = named
    user = {"lead": made["user_id"], "other": "00000000000a0999", "": ""}[recorded]
    store = attach_store(service, fake, env={"FLEET_LEAD_INFLUX_USER": user}, clock=clock)
    store.influx = Influx(fake.sender(made["token"]))
    assert store.check(force=True) == "ready"
    assert store.credential == says


# -- the command ------------------------------------------------------------------------


def test_main_ensure_prints_the_token_on_stdout_only():
    fake = AuthInflux()
    code, out, err = run(fake, ["ensure"], {"operator": ADMIN_TOKEN, "current": ""})
    assert code == 0 and err == ""
    made = json.loads(out)
    assert made["action"] == "minted" and fake.holder(made["token"])
    given = {"operator": ADMIN_TOKEN, "current": made["token"], "user_id": made["user_id"]}
    code, out, err = run(fake, ["ensure"], given)
    assert json.loads(out) == {"action": "kept", "auth_id": made["auth_id"],
                               "user_id": made["user_id"], "users_deleted": 0}
    code, out, _ = run(fake, ["settle", "--keep", made["auth_id"]], given)
    assert code == 0 and json.loads(out) == NOTHING
    # The recorded user is found by its id even renamed.
    fake.users[made["user_id"]] = "innocent"
    code, out, _ = run(fake, ["remove"], dict(given, user_id=made["user_id"]))
    assert code == 0 and json.loads(out) == {"removed": 1, "users_deleted": 1}
    assert made["user_id"] not in fake.users
    # A user_id that is not an InfluxDB id is ignored, not sent anywhere.
    code, out, _ = run(fake, ["remove"], {"operator": ADMIN_TOKEN, "user_id": "../orgs"})
    assert code == 0 and json.loads(out) == {"removed": 0, "users_deleted": 0}


@pytest.mark.parametrize("given,said", [
    ("not json", "stdin: not JSON"),
    ("[]", "stdin: not a JSON object"),
    ({"operator": ""}, "no operator token"),
    ({"operator": "WRONG-TOKEN-SENTINEL"}, "refused the operator token"),
    ("x" * (credential.STDIN_MAX + 1), "over the size limit"),
])
def test_main_refusals_are_literal_and_hold_no_token(given, said):
    fake = AuthInflux()
    code, out, err = run(fake, ["ensure"], given)
    assert code == 1 and out == "" and said in err
    assert "SENTINEL" not in err and ADMIN_TOKEN not in err


def test_main_waits_for_an_influxdb_that_is_starting():
    fake = AuthInflux()
    fake.down = True
    slept = []

    def sleep(s):
        slept.append(s)
        if len(slept) == 3:
            fake.down = False

    code, out, _err = run(fake, ["ensure"], {"operator": ADMIN_TOKEN}, wait=30, sleep=sleep)
    assert code == 0 and json.loads(out)["action"] == "minted" and len(slept) == 3


def test_main_gives_up_on_an_influxdb_that_never_answers():
    fake = AuthInflux()
    fake.down = True
    code, out, err = run(fake, ["ensure"], {"operator": ADMIN_TOKEN}, wait=6)
    assert code == 1 and out == "" and err.strip() == "InfluxDB did not answer"


def test_unreachable_is_raised_not_retried_inside_ensure():
    fake = AuthInflux()
    fake.down = True
    with pytest.raises(InfluxUnreachable):
        mint(fake)


def test_a_refused_credential_is_a_store_failure_another_users_token_is_not(scoped_lead):
    clock, paths, service, fake, token = scoped_lead
    join_node(service, paths, NODE2)
    bucket = service.registry.node_store(NODE2)["bucket_id"]
    legacy, _ = op_of(fake).create_write_token(ORG_ID, bucket, "smoking-pi fleet store old")
    service.registry.queue_token_deletion(legacy, NODE2)
    service.store.flush_deletions()
    assert service.store.state == "ready"
    # The credential itself deleted (an env restored onto another InfluxDB):
    # the same 401 on a delete now says the store cannot work.
    del fake.auths[next(aid for aid, a in fake.auths.items() if a["token"] == token)]
    service.store.flush_deletions()
    assert service.store.state == "unreachable"


# -- a login made with the credential (staging A12) --------------------------------------


def login_with(fake, token):
    """What a holder of the credential can do: give its own user a password
    and sign in. The session carries the user's tokens' permissions."""
    lead = Influx(fake.sender(token))
    user_id = lead.me()[0]
    send = fake.sender(token)
    assert send("POST", f"/api/v2/users/{user_id}/password",
                {"password": "stolen-pass-1"}).status == 204
    session = fake.signin(credential.USER_NAME, "stolen-pass-1")
    assert session is not None
    return session


def test_a_login_made_with_the_credential_has_its_rights_and_no_more():
    fake = AuthInflux()
    made = mint(fake)
    # No password until someone sets one: no sign-in.
    assert fake.signin(credential.USER_NAME, "") is None
    session = Influx(fake.sender(login_with(fake, made["token"])))
    assert session.find_bucket(ORG_ID, "smokeping") is not None
    send = fake.sender(login_with(fake, made["token"]))
    assert send("POST", "/api/v2/users", {"name": "mallory"}).status == 401
    assert send("POST", f"/api/v2/users/{ADMIN_USER}/password",
                {"password": "x"}).status == 401
    assert send("POST", "/api/v2/authorizations", {
        "orgID": ORG_ID, "description": "x", "permissions": [
            {"action": "read", "resource": {"type": "tasks", "orgID": ORG_ID}}]}).status == 401


def test_without_a_rotation_a_login_follows_the_user_to_its_next_token():
    # Why rotation replaces the user: a new token alone (the same user)
    # would hand its permissions to a login made with the old one.
    fake = AuthInflux()
    made = mint(fake)
    session = login_with(fake, made["token"])
    del fake.auths[made["auth_id"]]
    # With no token left the session holds nothing...
    assert Influx(fake.sender(session)).find_bucket(ORG_ID, "smokeping") is None
    again = mint(fake)  # ...a new token of the same user: what a rotation must not be
    assert fake.holder(again["token"])["user_id"] == fake.sessions[session.split(":")[1]]
    assert Influx(fake.sender(session)).find_bucket(ORG_ID, "smokeping") is not None


def test_a_rotation_ends_a_login_made_with_the_old_credential():
    fake = AuthInflux()
    made = mint(fake)
    session = login_with(fake, made["token"])
    new = mint(fake, made["token"], rotate=True, recorded=made["user_id"])
    settle(fake, new["auth_id"])
    # The old session and the old token: refused on every request.
    assert fake.sender(session)("GET", f"/api/v2/buckets?orgID={ORG_ID}", None).status == 403
    assert fake.sender(made["token"])("GET", "/api/v2/me", None).status in (401, 403)
    # The old password signs in as nobody: the name is the new user's,
    # which has none.
    assert fake.signin(credential.USER_NAME, "stolen-pass-1") is None
    # The lead works on the new one.
    assert Influx(fake.sender(new["token"])).me()[1] == credential.USER_NAME


def test_disable_ends_a_login_made_with_the_credential():
    fake = AuthInflux()
    made = mint(fake)
    session = login_with(fake, made["token"])
    remove(fake, made["user_id"])
    assert fake.sender(session)("GET", f"/api/v2/buckets?orgID={ORG_ID}", None).status == 403


def test_the_operator_is_never_deleted():
    fake = AuthInflux()
    # An env file where someone pasted INFLUX_TOKEN, and recorded the
    # operator's own id.
    for rotate in (False, True):
        out = mint(fake, ADMIN_TOKEN, rotate=rotate, recorded=ADMIN_USER)
        assert out["user_id"] != ADMIN_USER and out["users_deleted"] == (1 if rotate else 0)
        settle(fake, out["auth_id"])
    assert remove(fake, ADMIN_USER)["users_deleted"] == 1  # the lead user only
    assert fake.users[ADMIN_USER] == "admin" and ADMIN_TOKEN in fake.tokens()
