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


def mint(fake, current=None, rotate=False):
    return credential.ensure(op_of(fake), scoped_of(fake), ORG,
                             Secret(current) if current else None, rotate)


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
    assert made["user_id"] == user_id != ADMIN_USER
    assert made["description"] == credential.DESCRIPTION
    assert set(made["perms"]) == {
        perm("read", "orgs", ORG_ID), perm("read", "buckets", None, ORG_ID),
        perm("write", "buckets", None, ORG_ID), perm("read", "authorizations", None, ORG_ID),
        perm("write", "authorizations", None, ORG_ID), perm("read", "users", user_id),
        perm("write", "users", user_id)}
    # No password, no org membership: the user exists to own tokens.
    assert fake.passwords == {}


def test_a_valid_credential_is_kept_and_rotate_replaces_it():
    fake = AuthInflux()
    first = mint(fake)
    again = mint(fake, first["token"])
    assert again == {"action": "kept", "auth_id": first["auth_id"]}
    old_user = fake.holder(first["token"])["user_id"]
    rotated = mint(fake, first["token"], rotate=True)
    assert rotated["action"] == "minted" and rotated["auth_id"] != first["auth_id"]
    # A new user: the old one renamed, named for settle to retire.
    assert rotated["retire"] == old_user
    assert fake.users[old_user] == credential.RETIRED_PREFIX + old_user
    assert fake.holder(rotated["token"])["user_id"] != old_user
    # Both work until settle, run once the lead uses the new one.
    assert Influx(fake.sender(first["token"])).org_id(ORG) == ORG_ID
    out = credential.settle(op_of(fake), ORG, rotated["auth_id"], retire=rotated["retire"])
    assert out == {"retired": 0, "adopted": 0, "evicted": 1, "users_deleted": 1}
    assert first["auth_id"] not in fake.auths and rotated["auth_id"] in fake.auths
    assert old_user not in fake.users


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
        mint(fake, rotate=True)  # a rotation whose settle never ran
    assert mint(fake, token)["action"] == "minted"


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
    out = credential.settle(op_of(fake), ORG, made["auth_id"])
    assert out == {"retired": 0, "adopted": 1, "evicted": 0, "users_deleted": 0}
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
    out = credential.settle(op_of(fake), ORG, made["auth_id"])
    assert out == {"retired": 0, "adopted": 0, "evicted": 1, "users_deleted": 0}
    assert stray not in fake.auths
    assert {made["auth_id"], probe, grafana} <= set(fake.auths)


def test_a_rotation_evicts_every_token_of_the_lead_user_but_the_new_one():
    fake = AuthInflux()
    made, probe, stray, grafana = lead_with_tokens(fake)
    new = mint(fake, made["token"], rotate=True)
    out = credential.settle(op_of(fake), ORG, new["auth_id"], evict=True,
                            retire=new["retire"])
    # The old user's three tokens (credential, probe, stray) went with it.
    assert out == {"retired": 0, "adopted": 0, "evicted": 3, "users_deleted": 1}
    lead_user = fake.holder(new["token"])["user_id"]
    assert [aid for aid, a in fake.auths.items() if a["user_id"] == lead_user] == [new["auth_id"]]
    assert grafana in fake.auths and ADMIN_TOKEN in fake.tokens()


def test_remove_deletes_every_token_of_the_lead_user_and_nothing_else():
    fake = AuthInflux()
    made, probe, stray, grafana = lead_with_tokens(fake)
    remove = lambda current=None: credential.remove(  # noqa: E731
        op_of(fake), scoped_of(fake), ORG, Secret(current) if current else None)
    assert remove(made["token"]) == {"removed": 3, "users_deleted": 1}
    assert not {made["auth_id"], probe, stray} & set(fake.auths)
    assert grafana in fake.auths and ADMIN_TOKEN in fake.tokens()
    assert credential.USER_NAME not in fake.users.values()
    assert remove() == {"removed": 0, "users_deleted": 0}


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


# -- the command ------------------------------------------------------------------------


def test_main_ensure_prints_the_token_on_stdout_only():
    fake = AuthInflux()
    code, out, err = run(fake, ["ensure"], {"operator": ADMIN_TOKEN, "current": ""})
    assert code == 0 and err == ""
    made = json.loads(out)
    assert made["action"] == "minted" and fake.holder(made["token"])
    code, out, err = run(fake, ["ensure"], {"operator": ADMIN_TOKEN, "current": made["token"]})
    assert json.loads(out) == {"action": "kept", "auth_id": made["auth_id"]}
    code, out, _ = run(fake, ["settle", "--keep", made["auth_id"]],
                       {"operator": ADMIN_TOKEN, "current": made["token"]})
    assert code == 0 and json.loads(out) == {"retired": 0, "adopted": 0, "evicted": 0,
                                             "users_deleted": 0}
    code, out, _ = run(fake, ["remove"], {"operator": ADMIN_TOKEN})
    assert code == 0 and json.loads(out) == {"removed": 1, "users_deleted": 1}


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
    new = mint(fake, made["token"], rotate=True)
    credential.settle(op_of(fake), ORG, new["auth_id"], evict=True, retire=new["retire"])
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
    credential.remove(op_of(fake), scoped_of(fake), ORG, Secret(made["token"]))
    assert fake.sender(session)("GET", f"/api/v2/buckets?orgID={ORG_ID}", None).status == 403


def test_a_lead_user_renamed_by_its_holder_is_replaced_and_retired():
    # A holder renames the user so no rotation finds it by name.
    fake = AuthInflux()
    made = mint(fake)
    session = login_with(fake, made["token"])
    old_user = fake.holder(made["token"])["user_id"]
    assert fake.sender(made["token"])("PATCH", f"/api/v2/users/{old_user}",
                                      {"name": "innocent"}).status == 200
    # The next upgrade: the credential's user is not the lead user any more.
    out = mint(fake, made["token"])
    assert out["action"] == "minted" and out["retire"] == old_user
    credential.settle(op_of(fake), ORG, out["auth_id"], retire=out["retire"])
    assert old_user not in fake.users
    assert fake.sender(session)("GET", f"/api/v2/buckets?orgID={ORG_ID}", None).status == 403


def test_the_operator_is_never_retired():
    fake = AuthInflux()
    out = mint(fake, ADMIN_TOKEN)  # an env file where someone pasted INFLUX_TOKEN
    assert "retire" not in out
    out = mint(fake, ADMIN_TOKEN, rotate=True)
    assert "retire" not in out and fake.users[ADMIN_USER] == "admin"
    credential.settle(op_of(fake), ORG, out["auth_id"], evict=True, retire=ADMIN_USER)
    assert ADMIN_USER in fake.users and ADMIN_TOKEN in fake.tokens()
