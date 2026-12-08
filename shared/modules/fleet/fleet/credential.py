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
    Keep the current credential when it is this user's, unique and holds
    exactly :func:`wanted`; otherwise mint one. Prints ``{"action":
    "kept"|"minted", "auth_id": ..., "token": ...}`` (the token only when
    minted: stdout is the CLI's pipe to the env file).
``settle --keep AUTH_ID [--evict]``
    Once the lead runs with AUTH_ID: delete the user's other lead
    credentials, any token of the user that is not a probe's (one minted
    with a taken-over credential), and the probe tokens an earlier release
    minted as the operator (the lead's own user cannot delete those).
    ``--evict`` (``fleet lead credential --rotate``) deletes every token of
    the user but AUTH_ID, probe tokens included. A probe whose token
    is deleted is held, not dropped (its writes stay queued), and gets a
    new one from the lead at its next heartbeat.
``remove``
    Delete every token of the lead user (``disable fleet-lead``, ``fleet
    lead leave``): its credential, the probes' tokens (re-issued when the
    lead is enabled again), anything minted with it.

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
    permission_key, split_url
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


def lead_user(op: Influx) -> str:
    """The lead's user id, created when missing."""
    user_id = op.find_user(USER_NAME)
    if user_id is not None:
        return user_id
    try:
        return op.create_user(USER_NAME)
    except InfluxRefused:
        # Created by a concurrent run: look again.
        user_id = op.find_user(USER_NAME)
        if user_id is None:
            raise
        return user_id


def credentials(auths: list[dict], user_id: str) -> list[dict]:
    """The lead credentials among ``auths``: this user's, this description."""
    return [a for a in auths if a["description"] == DESCRIPTION and a["user_id"] == user_id]


def ensure(op: Influx, scoped: Callable[[Secret], Influx], org: str,
           current: Secret | None, rotate: bool = False) -> dict:
    """``ensure``'s answer (module docstring)."""
    org_id = op.org_id(org)
    user_id = lead_user(op)
    mine = credentials(op.authorizations(org_id), user_id)
    if current is not None and not rotate and len(mine) == 1 \
            and mine[0]["status"] == "active" \
            and mine[0]["permissions"] == wanted_keys(org_id, user_id):
        try:
            holder, _name = scoped(current).me()
        except InfluxError:
            holder = None
        if holder == user_id:
            return {"action": "kept", "auth_id": mine[0]["id"]}
    auth_id, token = op.create_authorization(org_id, user_id, DESCRIPTION,
                                             wanted(org_id, user_id))
    return {"action": "minted", "auth_id": auth_id, "token": token.reveal()}


def settle(op: Influx, org: str, keep: str, evict: bool = False) -> dict:
    """``settle``'s answer: how many old credentials (``retired``),
    operator-owned probe tokens (``adopted``) and other tokens of the lead
    user (``evicted``) were deleted.

    The credential may mint tokens as wide as itself, so whoever took the
    lead over could have left one behind. Every run deletes the lead user's
    tokens that are neither a lead credential nor a probe token; with
    ``evict`` (``--rotate``) every one of its tokens but ``keep`` goes,
    probe tokens included: each probe gets a new one at its next heartbeat,
    its writes held meanwhile."""
    org_id = op.org_id(org)
    user_id = op.find_user(USER_NAME)
    if user_id is None:
        raise CredentialError("InfluxDB has no smoking-pi-fleet-lead user: run ensure first")
    auths = op.authorizations(org_id)
    if not any(a["id"] == keep for a in credentials(auths, user_id)):
        raise CredentialError("the credential to keep is not the lead's: nothing deleted")
    retired = adopted = evicted = 0
    for a in auths:
        if a["id"] == keep:
            continue
        probe = a["description"].startswith(STORE_TOKEN_PREFIX)
        if a["user_id"] != user_id:
            if probe:
                adopted += op.delete_token(a["id"])
        elif a["description"] == DESCRIPTION:
            retired += op.delete_token(a["id"])
        elif evict or not probe:
            evicted += op.delete_token(a["id"])
    return {"retired": retired, "adopted": adopted, "evicted": evicted}


def remove(op: Influx, org: str) -> dict:
    """Every token of the lead user: its credential, anything minted with
    it, and the probes' tokens (the lead service is off, so nothing writes
    with them; enabling it again re-issues each probe's)."""
    org_id = op.org_id(org)
    user_id = op.find_user(USER_NAME)
    removed = 0
    if user_id is not None:
        for a in op.authorizations(org_id):
            if a["user_id"] == user_id:
                removed += op.delete_token(a["id"])
    return {"removed": removed}


def _read_stdin(stream) -> tuple[Secret, Secret | None]:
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
    return Secret(operator.strip()), (Secret(current) if current else None)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m fleet.credential")
    sub = p.add_subparsers(dest="action", required=True)
    e = sub.add_parser("ensure")
    e.add_argument("--rotate", action="store_true")
    s = sub.add_parser("settle")
    s.add_argument("--keep", required=True)
    s.add_argument("--evict", action="store_true")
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
        operator, current = _read_stdin(stdin or sys.stdin)
        op = Influx(sender(url, operator))
        _answering(op, org, sleep, wait)
        if args.action == "ensure":
            out = ensure(op, lambda t: Influx(sender(url, t)), org, current, args.rotate)
        elif args.action == "settle":
            out = settle(op, org, args.keep, args.evict)
        else:
            out = remove(op, org)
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
