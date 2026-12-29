"""Grafana behind Cloudflare Access: what a run would change at Cloudflare, and
its changes.

The internals of ``smoking-pi cloud access`` (cli/lib/cloudaccess.sh), over the
module in shared/cloud/cloudflare; never run on its own. This sends Cloudflare's
API nothing but GET. Every change goes through OpenTofu: ``apply`` and
``destroy`` show a saved plan, have a person confirm it, and make that plan and no
other.

The API token comes in CLOUDFLARE_API_TOKEN. It goes to that API and to OpenTofu's
environment, never into a file or an argument. The tunnel's token is asked for
when the lead needs it (``token``), and is written to standard output only.

A name is one directory, DIR/HOST. access.json has what a person chose, which is
what they do not have to give again, and none of it is a secret.
cloudflare/terraform.tfstate has what OpenTofu created.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from cloud_tofu import Refused, Tofu, read_json

ENDPOINT = "https://api.cloudflare.com/client/v4"
MODULE = "cloudflare"
RECORD = "cloudflare_dns_record"
TUNNEL = "cloudflare_zero_trust_tunnel_cloudflared"
APPLICATION = "cloudflare_zero_trust_access_application"
#: OpenTofu's type of each resource and our word for it, in the order that the
#: module creates them.
WORDS = {
    "cloudflare_zero_trust_access_policy": "Access policy",
    APPLICATION: "Access application",
    TUNNEL: "tunnel",
    "cloudflare_zero_trust_tunnel_cloudflared_config": "the tunnel's route",
    RECORD: "DNS record",
}
#: What a person gives the first time: the module's variable, and the option.
OPTIONS = {
    "team": "--team TEAM",
    "emails": "--email ADDRESS",
    "account_id": "--account-id ID",
    "zone_id": "--zone-id ID",
}
#: The module checks the name too. Here it is also the name of a directory.
HOST = re.compile(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")


class AccessTofu(Tofu):
    words = WORDS


def get(path: str, **query: str) -> object:
    """The `result` of one GET to Cloudflare's API."""
    endpoint = os.environ.get("CLOUDFLARE_BASE_URL") or ENDPOINT
    request = urllib.request.Request(
        f"{endpoint}/{path}?{urllib.parse.urlencode(query)}",
        headers={
            "Authorization": f"Bearer {os.environ['CLOUDFLARE_API_TOKEN']}",
            "User-Agent": "smoking-pi",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            return json.load(answer)["result"]
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401, 403):
            raise Refused(
                f"Cloudflare refused the API token for {path} ({exc.code}). It needs"
                " three permissions, for this account and this domain: Cloudflare"
                " Tunnel Edit, Access: Apps and Policies Edit, and DNS Edit. Check"
                " --account-id and --zone-id too."
            ) from None
        raise Refused(f"Cloudflare's API answered {exc.code} to {path}.") from None
    except (OSError, ValueError, KeyError) as exc:
        raise Refused(f"Cloudflare's API did not answer: {exc}") from None


class Access:
    """One name: what a person chose for it, and what OpenTofu created."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.host = args.host
        self.home = args.dir / args.host
        self.chosen = read_json(self.home / "access.json")
        self.tofu = AccessTofu(args.tofu, args.modules, self.home)
        if self.state() and not self.chosen:
            raise Refused(
                f"{self.home} has the state of this name and no access.json. Copy the"
                " whole directory from the machine that created it."
            )

    def state(self) -> dict[str, dict]:
        """What OpenTofu created: its type of a resource, then the attributes."""
        state = read_json(self.home / MODULE / "terraform.tfstate")
        return {
            r["type"]: r["instances"][0]["attributes"]
            for r in state.get("resources", ())
            if r["instances"]
        }

    def choose(self, settings: dict) -> None:
        part = self.home / "access.json.part"
        part.write_text(json.dumps(settings, indent=2) + "\n")
        part.replace(self.home / "access.json")

    def changes(self, settings: dict, *options: str, lock: str) -> dict[str, str]:
        given = settings | {"hostname": self.host}
        return self.tofu.changes(MODULE, given, *options, lock=lock)

    def carry_out(
        self,
        args: argparse.Namespace,
        settings: dict,
        show: Callable[[dict[str, str]], None],
        *options: str,
    ) -> None:
        """Show a saved plan, have a person confirm it, and make it."""
        saved = self.home / MODULE / "plan"
        try:
            changes = self.changes(
                settings, f"-out={saved}", *options, lock="-lock-timeout=60s"
            )
            show(changes)
            if changes:
                confirm(args)
            self.choose(settings)
            if changes:
                self.tofu.make(MODULE, saved)
        finally:
            saved.unlink(missing_ok=True)


def confirm(args: argparse.Namespace) -> None:
    typed = args.confirm
    if not typed:
        if not sys.stdin.isatty():
            raise Refused(
                "Nobody is here to confirm that. Run it on a terminal, or add --confirm"
                f" {args.host}. Nothing was changed."
            )
        print(f"Type the name ({args.host}) to go on: ", end="", file=sys.stderr)
        sys.stderr.flush()
        typed = sys.stdin.readline().strip()
    if typed != args.host:
        raise Refused(f"That is not {args.host}. Nothing was changed.")


def lock(args: argparse.Namespace) -> TextIO:
    """One run at a time for each name, while this file is open."""
    args.dir.mkdir(parents=True, exist_ok=True)
    file = (args.dir / f"{args.host}.lock").open("a")
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refused(
            f'Another "smoking-pi cloud access" is at work on {args.host} on this'
            " machine, or waits for an answer in another terminal. Nothing was"
            " changed. Run this again when that one has ended."
        ) from None
    return file


def settings_of(args: argparse.Namespace, access: Access) -> dict:
    """What a person gives now, over what they chose before."""
    team = (args.team or "").lower().removeprefix("https://").removesuffix("/")
    given = {
        "team": team.removesuffix(".cloudflareaccess.com"),
        "emails": sorted({email.lower() for email in args.email}),
        "account_id": args.account_id,
        "zone_id": args.zone_id,
    }
    settings = access.chosen | {k: v for k, v in given.items() if v}
    if missing := [o for name, o in OPTIONS.items() if name not in settings]:
        raise Refused(
            f"The first time, this command also needs {', '.join(missing)}."
            " docs/cloudflare-tunnel-setup.md says where Cloudflare shows each one."
        )
    if access.state() and any(
        settings[k] != access.chosen[k] for k in ("account_id", "zone_id")
    ):
        raise Refused(
            f"{args.host} was created in another account or domain, and nothing moves"
            f" it. First: smoking-pi cloud access destroy {args.host}"
        )
    return settings


def refuse_strangers(access: Access, settings: dict) -> None:
    """Before anything is created: the DNS record would be refused last."""
    if RECORD in access.state():
        return
    if get(f"zones/{settings['zone_id']}/dns_records", **{"name.exact": access.host}):
        raise Refused(
            f"{access.host} already has a DNS record at Cloudflare, and this machine"
            " did not create it. Nothing was changed. If another machine did, copy its"
            f" {access.home} here. If you made it by hand, use another name, or delete"
            " the record, and the Access application and the tunnel if they are only"
            " for this name."
        )


def show(access: Access, settings: dict, changes: dict[str, str]) -> None:
    print(f"https://{access.host}, behind Cloudflare Access")
    print(f"  login       {settings['team']}.cloudflareaccess.com")
    print(f"  let in      {', '.join(settings['emails'])}, and nobody else")
    print("  behind it   http://grafana:3000 on the lead, through a tunnel")
    if not changes:
        print("OpenTofu would change nothing. What Cloudflare has is as asked for.")
        return
    print("OpenTofu would, at Cloudflare:")
    for action in dict.fromkeys(changes.values()):
        things = ", ".join(w for w, a in changes.items() if a == action)
        print(f"  {action:11} {things}")


def plan(args: argparse.Namespace) -> int:
    access = Access(args)
    settings = settings_of(args, access)
    refuse_strangers(access, settings)
    changes = access.changes(settings, lock="-lock=false")
    show(access, settings, changes)
    if changes:
        print(f"Nothing was created or changed. To do it: {args.apply}")
    return 0


def apply(args: argparse.Namespace) -> int:
    with lock(args):
        access = Access(args)
        settings = settings_of(args, access)
        refuse_strangers(access, settings)
        access.carry_out(args, settings, lambda c: show(access, settings, c))
    return 0


def created(args: argparse.Namespace) -> Access:
    access = Access(args)
    if not access.state():
        raise Refused(
            f"This machine has no state of {args.host} ({access.home}), so it knows of"
            " nothing to delete."
        )
    return access


def destroy(args: argparse.Namespace) -> int:
    def show_deleted(changes: dict[str, str]) -> None:
        things = [word for word in reversed(WORDS.values()) if word in changes]
        print(f"This deletes, in this order: {', '.join(things) or 'nothing'}.")
        print(
            "Turn the connector off first, on the lead: sudo smoking-pi tunnel disable."
            " Cloudflare does not delete a tunnel while its connector runs."
        )

    with lock(args):
        access = created(args)
        access.carry_out(args, access.chosen, show_deleted, "-destroy")
        shutil.rmtree(access.home)
    print(f"Cloudflare has nothing of {args.host} now.")
    return 0


def check(args: argparse.Namespace) -> int:
    """Refuse what this machine can tell is wrong, before anybody types a token."""
    settings_of(args, Access(args))
    return 0


def check_destroy(args: argparse.Namespace) -> int:
    created(args)
    return 0


def handover(args: argparse.Namespace) -> int:
    """The team and the audience tag, for the lead's commands."""
    access = Access(args)
    print(args.host, access.chosen["team"], access.state()[APPLICATION]["aud"])
    return 0


def token(args: argparse.Namespace) -> int:
    """The tunnel's token, for the lead's standard input."""
    access = Access(args)
    account, tunnel = access.chosen["account_id"], access.state()[TUNNEL]["id"]
    print(get(f"accounts/{account}/cfd_tunnel/{tunnel}/token"))
    return 0


def host(given: str) -> str:
    name = given.lower().removeprefix("https://").removesuffix("/")
    if not HOST.fullmatch(name):
        # (Not shown: it may be a secret that is in the wrong place.)
        raise Refused(
            "That is not a public hostname: one is like grafana.example.com, with no"
            " port and no path."
        )
    return name


COMMANDS = {
    "check-plan": check,
    "check-apply": check,
    "check-destroy": check_destroy,
    "plan": plan,
    "apply": apply,
    "destroy": destroy,
    "handover": handover,
    "token": token,
}


def main() -> int:
    # cloudaccess.sh is the only caller, and gives each command what it reads.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--host")
    parser.add_argument("--dir", type=Path)
    parser.add_argument("--modules", type=Path)
    parser.add_argument("--tofu")
    parser.add_argument("--team")
    parser.add_argument("--email", action="append", default=[])
    parser.add_argument("--account-id")
    parser.add_argument("--zone-id")
    parser.add_argument("--confirm")
    parser.add_argument("--apply")
    args = parser.parse_args()
    # The provider would take these over the token, or beside it.
    for other in ("API_KEY", "EMAIL", "API_USER_SERVICE_KEY"):
        os.environ.pop(f"CLOUDFLARE_{other}", None)
    try:
        args.host = host(args.host)
        if args.confirm and args.confirm != args.host:
            raise Refused(f"--confirm is not {args.host}. Nothing was changed.")
        return COMMANDS[args.command](args)
    except Refused as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
