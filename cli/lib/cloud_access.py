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
ROUTE = "cloudflare_zero_trust_tunnel_cloudflared_config"
APPLICATION = "cloudflare_zero_trust_access_application"
#: OpenTofu's type of each resource and our word for it, in the order that the
#: module creates them.
WORDS = {
    "cloudflare_zero_trust_access_policy": "Access policy",
    APPLICATION: "Access application",
    TUNNEL: "tunnel",
    ROUTE: "the tunnel's route",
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

    def forget(self, module: str, copy: Path, *kinds: str) -> None:
        """Take resources out of a copy of the state."""
        self.init(module)
        names = {r["type"]: r["name"] for r in self.state(module)["resources"]}
        gone = [f"{kind}.{names[kind]}" for kind in kinds if kind in names]
        shutil.copyfile(self.home / module / "terraform.tfstate", copy)
        files = (f"-state={copy}", f"-backup={copy}.backup")
        done = self._run(module, "state", "rm", "-no-color", *files, *gone)
        if done.returncode:
            raise Refused(f"OpenTofu keeps {gone}:\n{done.stderr.strip()}")

    def state(self, module: str) -> dict:
        return read_json(self.home / module / "terraform.tfstate")


class Missing(Refused):
    """Cloudflare answers that there is no such thing."""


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
        kind = Missing if exc.code == 404 else Refused
        raise kind(f"Cloudflare's API answered {exc.code} to {path}.") from None
    except (OSError, ValueError, KeyError) as exc:
        raise Refused(f"Cloudflare's API did not answer: {exc}") from None


class Access:
    """One name: what a person chose for it, and what OpenTofu created."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.host = args.host
        self.home = args.dir / args.host
        self.chosen = read_json(self.home / "access.json")
        # What a run has before a person confirms, and then throws away: the
        # plan, what OpenTofu reads (`asked`, which becomes access.json), and the
        # state without a tunnel that is gone (which becomes the state).
        self.draft = self.home / "draft"
        self.asked = self.draft / "asked.json"
        self.without = self.draft / "terraform.tfstate"
        self.tofu = AccessTofu(args.tofu, args.modules, self.home)
        if self.state() and not self.chosen:
            raise Refused(
                f"{self.home} has the state of this name and no access.json. Copy the"
                " whole directory from the machine that created it."
            )

    def state(self) -> dict[str, dict]:
        """What OpenTofu created: its type of a resource, then the attributes."""
        return {
            r["type"]: r["instances"][0]["attributes"]
            for r in self.tofu.state(MODULE).get("resources", ())
            if r["instances"]
        }

    def forget_deleted_tunnel(self) -> list[str]:
        """Cloudflare goes on answering for a tunnel that somebody deleted, with
        the date, and the provider takes that for one that exists. (One that is
        not found is no matter: the provider drops it from the state.) Gives the
        option for a plan on the state without it."""
        if TUNNEL not in (state := self.state()):
            return []
        path = f"accounts/{self.chosen['account_id']}/cfd_tunnel/{state[TUNNEL]['id']}"
        try:
            deleted = get(path).get("deleted_at")
        except Missing:
            return []
        if not deleted:
            return []
        print(f"Somebody deleted the tunnel of {self.host} at Cloudflare.")
        self.tofu.forget(MODULE, self.without, ROUTE, TUNNEL)
        return [f"-state={self.without}"]

    def changes(self, settings: dict, *options: str) -> dict[str, str]:
        """What OpenTofu would do to have it as in `settings`. It writes only in
        the draft."""
        shutil.rmtree(self.draft, ignore_errors=True)
        self.draft.mkdir(parents=True)
        state = self.forget_deleted_tunnel()
        self.asked.write_text(json.dumps(settings, indent=2) + "\n")
        # A file, because OpenTofu evaluates a list in -var: "%{if ...}" in an
        # address would let in another one than the person confirmed.
        return self.tofu.changes(
            MODULE,
            {"hostname": self.host},
            f"-var-file={self.asked}",
            *state,
            *options,
            lock="-lock-timeout=60s",
        )

    def carry_out(
        self,
        args: argparse.Namespace,
        settings: dict,
        show: Callable[[dict[str, str]], None],
        *options: str,
    ) -> None:
        """Show a saved plan, have a person confirm it, and make it. A destroy is
        always confirmed: after it, this machine forgets the name."""
        saved = self.draft / "plan"
        try:
            changes = self.changes(settings, f"-out={saved}", *options)
            show(changes)
            if changes or "-destroy" in options:
                confirm(args)
            self.asked.replace(self.home / "access.json")
            if self.without.exists():
                self.without.replace(self.home / MODULE / "terraform.tfstate")
            if changes:
                self.tofu.make(MODULE, saved)
        finally:
            shutil.rmtree(self.draft, ignore_errors=True)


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


def records(access: Access, settings: dict) -> list[dict]:
    """The DNS records that Cloudflare has with exactly this name."""
    path = f"zones/{settings['zone_id']}/dns_records"
    found = get(path, **{"name.exact": access.host})
    return [record for record in found if record["name"] == access.host]


def refuse_strangers(access: Access, settings: dict) -> None:
    """Before anything is created: the DNS record would be refused last."""
    if records(access, settings):
        raise Refused(
            f"{access.host} already has a DNS record at Cloudflare, and this machine"
            " has no state of it. Nothing was changed. If a run of this command was"
            " cut here, delete the record in Cloudflare's dashboard, and run it again."
            f" If another machine created it, copy its {access.home} here. If you made"
            " it by hand, use another name, or delete the record, and the Access"
            " application and the tunnel if they are only for this name."
        )


def refuse_another_domain(access: Access, settings: dict) -> None:
    """Without the permission to look the domain up, this is what tells."""
    if not records(access, settings):
        raise Refused(
            "OpenTofu created the DNS record, and Cloudflare has none named"
            f" {access.host} in the domain of --zone-id. It is probably the ID of"
            " another domain, and the record has that domain's name at its end."
            f" Delete it: smoking-pi cloud access destroy {access.host}. Then apply"
            " again with the ID of the right domain."
        )


def show(access: Access, settings: dict, changes: dict[str, str]) -> None:
    # The plan is made, so the module took these values.
    if changes.get(WORDS[RECORD]) == "create":
        refuse_strangers(access, settings)
    elif WORDS[RECORD] not in changes:
        refuse_another_domain(access, settings)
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
    with lock(args):
        access = Access(args)
        settings = settings_of(args, access)
        try:
            changes = access.changes(settings)
        finally:
            shutil.rmtree(access.draft, ignore_errors=True)
        show(access, settings, changes)
    if changes:
        print(f"Nothing was created or changed. To do it: {args.apply}")
    return 0


def apply(args: argparse.Namespace) -> int:
    with lock(args):
        access = Access(args)
        settings = settings_of(args, access)
        access.carry_out(args, settings, lambda c: show(access, settings, c))
        refuse_another_domain(access, settings)
    return 0


def created(args: argparse.Namespace) -> Access:
    access = Access(args)
    # Not the state, which is empty when only the last look at Cloudflare failed.
    if not access.chosen:
        raise Refused(
            f"This machine has no state of {args.host} ({access.home}), so it knows of"
            " nothing to delete."
        )
    return access


def destroy(args: argparse.Namespace) -> int:
    def show_deleted(changes: dict[str, str]) -> None:
        things = [word for word in reversed(WORDS.values()) if word in changes]
        if not things:
            print(
                f"Cloudflare has nothing of what this machine created for {args.host}."
                " This deletes nothing there, and makes this machine forget the name."
            )
            return
        print(f"This deletes, in this order: {', '.join(things)}.")
        print(
            "Turn the connector off first, on the lead: sudo smoking-pi tunnel disable."
            " Cloudflare does not delete a tunnel while its connector runs."
        )

    with lock(args):
        access = created(args)
        access.carry_out(args, access.chosen, show_deleted, "-destroy")
        left = records(access, access.chosen)
        shutil.rmtree(access.home)
    if left:
        raise Refused(
            f"What this machine knew of {args.host} is deleted, but Cloudflare still"
            " has a DNS record with that name. This machine has no state of it: a run may"
            " have been cut, or somebody else made it. Look at it in Cloudflare's"
            " dashboard, and delete it there if it is not in use."
        )
    print(
        f"What this machine created for {args.host} is deleted, and Cloudflare has no"
        " DNS record with that name."
    )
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
