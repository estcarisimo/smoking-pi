"""The lead's own InfluxDB credential: ``python -m fleet.credential``.

The ``fleet-lead`` container is the one service probes reach. Until this
module it held the host's InfluxDB operator token, so whoever took it over
was InfluxDB's administrator. It now holds a token that can do what the
lead does and no more (docs/fleet-reference.md, "Who holds which
credential"):

* ``read`` the organization (by id), to look it up by name;
* ``read`` and ``write`` the organization's **buckets**, all of them: a
  probe's ``node-<id>`` bucket is created when it enrolls, so its id cannot
  be named in advance, and InfluxDB 2 matches a permission on a resource
  type in an org or on one id, never on a name or a prefix;
* ``read`` and ``write`` the organization's **authorizations**, to mint and
  delete each probe's write-only token. InfluxDB lets a token grant only
  permissions it holds itself (``VerifyPermissions``), so it can mint
  bucket tokens and nothing wider;
* ``read`` and ``write`` its **own user** (``users/<id>``, no org):
  InfluxDB checks write on the owner of a token it creates or deletes.

That last line is why the token belongs to a user of its own,
:data:`USER_NAME`, with no password and no organization membership: write
on the operator's user would let it set the operator's password. Its
tokens (the lead's credential and every probe token it mints) are that
user's; the operator can still delete any of them.

This module runs as the operator, in a one-off container the CLI starts
(``compose run --rm``), never inside the serving lead. The operator token
and the current lead credential come on stdin as JSON (``operator``,
``current``), never in an argument or the environment. Actions:

``ensure [--rotate]``
    Keep the current credential when it is the lead user's, unique and
    holds exactly :func:`wanted`; otherwise mint one. Prints ``{"action":
    "kept"|"minted", "auth_id", "user_id", "users_deleted", "token"}`` (the
    token only when minted: stdout is the CLI's pipe to the env file, which
    also records ``user_id`` as FLEET_LEAD_INFLUX_USER).
    With ``--rotate`` -- and when the recorded user was renamed -- the user
    itself is replaced: the old one is deleted with every token it holds,
    then a new one is created. The credential can give its own user a
    password, and InfluxDB rebuilds a session's permissions from the user's
    tokens on every request, so a login made with a stolen credential would
    follow the user to its next credential; deleting the user ends it
    (InfluxDB looks the user up on every request). The lead's store pauses
    until the lead runs on the new credential.
``settle --keep AUTH_ID``
    Once the lead runs with AUTH_ID: delete its user's other lead
    credentials and any of its tokens that is not a probe's (one minted
    with a taken-over credential), the probe tokens an earlier release
    minted as the operator (the lead's own user cannot delete those), and
    the tokens of users that no longer exist. A probe whose token is
    deleted is held, not dropped (its writes stay queued), and gets a new
    one from the lead at its next heartbeat.
``remove``
    Delete every lead user and all its tokens (``disable fleet-lead``,
    ``fleet lead leave``): its credential, the probes' tokens (re-issued
    when the lead is enabled again), anything minted with it, and any login
    made with it.

The lead user is told apart by the id the CLI recorded (``user_id`` on
stdin, from FLEET_LEAD_INFLUX_USER) and by its name; nothing else is ever
deleted, the operator's user never.

Errors are literal sentences on stderr, exit 1; nothing printed or logged
is built from an exception or holds a token but the minted one on stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Callable

from .influx import Influx, InfluxError, InfluxRefused, InfluxUnreachable, http_sender, \
    permission_key, split_url, valid_id
from .protocol import Secret
from .store import DEFAULT_INFLUX_URL, LEAD_USER, TOKEN_DESCRIPTION

#: The InfluxDB user that owns the lead's credential and the probe tokens
#: it mints. No password, no organization membership.
USER_NAME = LEAD_USER

#: The lead credential's description: how ``settle`` and ``remove`` find it.
DESCRIPTION = "smoking-pi fleet-lead: the lead's own credential"

#: What every probe write token's description starts with, whatever the
#: store id (store.TOKEN_DESCRIPTION).
STORE_TOKEN_PREFIX = TOKEN_DESCRIPTION.split("{", 1)[0]

#: Bytes read from stdin at most (two tokens and some JSON).
STDIN_MAX = 16 * 1024


class CredentialError(Exception):
    """A literal sentence for the person running the command."""


def wanted(org_id: str, user_id: str) -> list[dict]:
    """The lead credential's permissions (module docstring)."""
    in_org = {"orgID": org_id}
    return [
        {"action": "read", "resource": {"type": "orgs", "id": org_id}},
        {"action": "read", "resource": dict(type="buckets", **in_org)},
        {"action": "write", "resource": dict(type="buckets", **in_org)},
        {"action": "read", "resource": dict(type="authorizations", **in_org)},
        {"action": "write", "resource": dict(type="authorizations", **in_org)},
        {"action": "read", "resource": {"type": "users", "id": user_id}},
        {"action": "write", "resource": {"type": "users", "id": user_id}},
    ]


def wanted_keys(org_id: str, user_id: str) -> frozenset:
    return frozenset(permission_key(p) for p in wanted(org_id, user_id))


def credentials(auths: list[dict], user_id: str) -> list[dict]:
    """The lead credentials among ``auths``: this user's, this description."""
    return [a for a in auths if a["description"] == DESCRIPTION and a["user_id"] == user_id]


def _holder(scoped: Callable[[Secret], Influx], current: Secret | None) -> str | None:
    """The user id the current lead credential belongs to, as InfluxDB says
    (whatever that user is called now); None when it does not work."""
    if current is None:
        return None
    try:
        return scoped(current).me()[0]
    except InfluxError:
        return None


def lead_users(op: Influx, recorded: str | None, operator_id: str) -> list[str]:
    """The users that are provably the lead's: the id the command recorded
    (FLEET_LEAD_INFLUX_USER, outside anything the credential can change,
    whatever that user is called now) and the user named :data:`USER_NAME`
    (only this command creates it; the credential can rename only its own
    user). Never the operator's, never anyone else's: a token of another
    user pasted into the env file is replaced, its user left alone."""
    found = []
    if valid_id(recorded) and op.user_exists(recorded):
        found.append(recorded)
    named = op.find_user(USER_NAME)
    if named is not None and named not in found:
        found.append(named)
    return [u for u in found if u != operator_id]


def _delete_user(op: Influx, auths: list[dict], user_id: str) -> int:
    """Every token of ``user_id``, then the user. InfluxDB looks a request's
    user up on every request, so its sessions and any token missed here are
    refused from now on (403). The number of tokens deleted."""
    deleted = 0
    for a in auths:
        if a["user_id"] == user_id:
            deleted += op.delete_token(a["id"])
    op.delete_user(user_id)
    return deleted


def ensure(op: Influx, scoped: Callable[[Secret], Influx], org: str,
           current: Secret | None, recorded: str | None = None,
           rotate: bool = False) -> dict:
    """``ensure``'s answer (module docstring)."""
    org_id = op.org_id(org)
    operator_id = op.me()[0]
    holder = _holder(scoped, current)
    ours = lead_users(op, recorded, operator_id)
    auths = op.authorizations(org_id)
    users_deleted = 0
    # The recorded user under another name: renamed with the credential, to
    # hide it from a rotation. Replaced like one.
    tampered = any(u == recorded and u != op.find_user(USER_NAME) for u in ours)
    if rotate or tampered or len(ours) > 1:
        # A new user, not only a new token: whoever held the credential may
        # have given its user a password, and a login as it carries every
        # permission the user's tokens hold (InfluxDB rebuilds a session's
        # permissions from them on each request). The old user goes first,
        # so its holder is refused at once and cannot take the name back;
        # the lead's store pauses until the lead runs on the new one.
        for user_id in ours:
            _delete_user(op, auths, user_id)
            users_deleted += 1
        ours = []
        auths = op.authorizations(org_id)
    gone = (" The lead's previous InfluxDB user was already deleted: the lead is refused "
            "until 'smoking-pi fleet lead credential' succeeds.") if users_deleted else ""
    if ours:
        user_id = ours[0]
    else:
        try:
            user_id = op.create_user(USER_NAME)
        except InfluxRefused:
            raise CredentialError("InfluxDB refused to create the user smoking-pi-fleet-lead "
                                  "(is the name taken?): nothing was minted." + gone) from None
    mine = credentials(auths, user_id)
    if holder == user_id and not users_deleted and len(mine) == 1 \
            and mine[0]["status"] == "active" \
            and mine[0]["permissions"] == wanted_keys(org_id, user_id):
        return {"action": "kept", "auth_id": mine[0]["id"], "user_id": user_id,
                "users_deleted": 0}
    try:
        auth_id, token = op.create_authorization(org_id, user_id, DESCRIPTION,
                                                 wanted(org_id, user_id))
    except InfluxRefused:
        raise CredentialError("InfluxDB refused to mint the lead's credential: nothing was "
                              "minted." + gone) from None
    return {"action": "minted", "auth_id": auth_id, "token": token.reveal(),
            "user_id": user_id, "users_deleted": users_deleted}


def _probe_token(a: dict) -> bool:
    """A probe write token as the lead mints it: its description, and one
    permission, write on one bucket. Anything wider under a probe's
    description is not one (a holder could park a copy of itself there)."""
    if not a["description"].startswith(STORE_TOKEN_PREFIX) or len(a["permissions"]) != 1:
        return False
    action, kind, rid, _org = next(iter(a["permissions"]))
    return action == "write" and kind == "buckets" and rid is not None


def settle(op: Influx, org: str, keep: str) -> dict:
    """``settle``'s answer: how many old credentials (``retired``),
    operator-minted probe tokens (``adopted``), stray tokens of the lead
    user (``evicted``) and tokens of users that no longer exist
    (``orphans``) were deleted. The lead user is the owner of ``keep``,
    which must be a lead credential."""
    org_id = op.org_id(org)
    auths = op.authorizations(org_id)
    kept = next((a for a in auths if a["id"] == keep), None)
    if kept is None or kept["description"] != DESCRIPTION or not kept["user_id"]:
        raise CredentialError("the credential to keep is not the lead's: nothing deleted")
    user_id = kept["user_id"]
    ours = {a["id"]: a["user_id"] for a in auths if a["description"] == DESCRIPTION
            or a["description"].startswith(STORE_TOKEN_PREFIX)}
    exists = {u: op.user_exists(u) for u in set(ours.values()) if u}
    retired = adopted = evicted = orphans = 0
    for a in auths:
        if a["id"] == keep:
            continue
        probe = _probe_token(a)
        if ours.get(a["id"]) and not exists[a["user_id"]]:
            # A lead or probe token of a user that no longer exists (a lead
            # user deleted by hand, or an older release's): refused on every
            # request already; deleted for good. Nobody else's is touched.
            orphans += op.delete_token(a["id"])
        elif a["user_id"] == user_id:
            if a["description"] == DESCRIPTION:
                retired += op.delete_token(a["id"])
            elif not probe:
                evicted += op.delete_token(a["id"])
        elif probe:
            adopted += op.delete_token(a["id"])
    return {"retired": retired, "adopted": adopted, "evicted": evicted, "orphans": orphans}


def remove(op: Influx, org: str, recorded: str | None = None) -> dict:
    """Every lead user (:func:`lead_users`) with all its tokens: its
    credential, anything minted with it, the probes' tokens (only the lead
    writes with them; enabling it again re-issues each) and any login."""
    org_id = op.org_id(org)
    operator_id = op.me()[0]
    auths = op.authorizations(org_id)
    ours = lead_users(op, recorded, operator_id)
    removed = sum(_delete_user(op, auths, u) for u in ours)
    return {"removed": removed, "users_deleted": len(ours)}


def _read_stdin(stream) -> tuple[Secret, Secret | None, str | None]:
    data = stream.read(STDIN_MAX + 1)
    if len(data) > STDIN_MAX:
        raise CredentialError("stdin: over the size limit")
    try:
        given = json.loads(data or "{}")
    except ValueError:
        raise CredentialError("stdin: not JSON") from None
    if not isinstance(given, dict):
        raise CredentialError("stdin: not a JSON object")
    operator, current = given.get("operator"), given.get("current")
    if not isinstance(operator, str) or not operator.strip():
        raise CredentialError("stdin: no operator token (INFLUX_TOKEN is empty)")
    current = current.strip() if isinstance(current, str) else ""
    recorded = given.get("user_id")
    return (Secret(operator.strip()), (Secret(current) if current else None),
            recorded if valid_id(recorded) else None)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m fleet.credential")
    sub = p.add_subparsers(dest="action", required=True)
    e = sub.add_parser("ensure")
    e.add_argument("--rotate", action="store_true")
    s = sub.add_parser("settle")
    s.add_argument("--keep", required=True)
    sub.add_parser("remove")
    return p


#: How long a run waits for an InfluxDB that does not answer yet (the
#: upgrade runs this right after recreating it).
WAIT_SECONDS = 90
WAIT_STEP = 3


def _answering(op: Influx, org: str, sleep: Callable[[float], None],
               wait: float) -> None:
    """Return once InfluxDB answers the org lookup; InfluxUnreachable when
    it has not within ``wait`` seconds (a refusal is raised at once)."""
    waited = 0.0
    while True:
        try:
            op.org_id(org)
            return
        except InfluxUnreachable:
            if waited >= wait:
                raise
        sleep(WAIT_STEP)
        waited += WAIT_STEP


def main(argv: list[str] | None = None, stdin=None, env=None,
         sender: Callable | None = None, sleep: Callable[[float], None] = time.sleep,
         wait: float = WAIT_SECONDS) -> int:
    args = _parser().parse_args(argv)
    env = os.environ if env is None else env
    url = (env.get("INFLUX_URL") or "").strip() or DEFAULT_INFLUX_URL
    org = (env.get("INFLUX_ORG") or "").strip() or "smokeping"
    sender = sender or http_sender
    try:
        split_url(url)
        operator, current, recorded = _read_stdin(stdin or sys.stdin)
        op = Influx(sender(url, operator))
        _answering(op, org, sleep, wait)
        if args.action == "ensure":
            out = ensure(op, lambda t: Influx(sender(url, t)), org, current, recorded,
                         args.rotate)
        elif args.action == "settle":
            out = settle(op, org, args.keep)
        else:
            out = remove(op, org, recorded)
    except CredentialError as err:
        print(err.args[0], file=sys.stderr)
        return 1
    except ValueError:
        print("INFLUX_URL is not an http(s) base URL", file=sys.stderr)
        return 1
    except InfluxUnreachable:
        print("InfluxDB did not answer", file=sys.stderr)
        return 1
    except InfluxError:
        print("InfluxDB refused the operator token's request (is INFLUX_TOKEN this "
              "InfluxDB's operator token, and INFLUX_ORG its organization?)",
              file=sys.stderr)
        return 1
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
