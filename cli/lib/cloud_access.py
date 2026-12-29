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
import itertools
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
POLICY = "cloudflare_zero_trust_access_policy"
APPLICATION = "cloudflare_zero_trust_access_application"
#: OpenTofu's type of each resource and our word for it, in the order that the
#: module creates them.
WORDS = {
    POLICY: "Access policy",
    APPLICATION: "Access application",
    TUNNEL: "tunnel",
    ROUTE: "the tunnel's route",
    RECORD: "DNS record",
}
#: Where the API has each of them, and what `tofu import` wants before its ID. The
#: route has no ID of its own: it is a setting of its tunnel, is written whole, and
#: goes with it.
PLACES = {
    POLICY: ("accounts/{account_id}/access/policies", "{account_id}/"),
    APPLICATION: ("accounts/{account_id}/access/apps", "accounts/{account_id}/"),
    TUNNEL: ("accounts/{account_id}/cfd_tunnel", "{account_id}/"),
    RECORD: ("zones/{zone_id}/dns_records", "{zone_id}/"),
}
#: The module's name for each.
NAMES = {
    POLICY: "people",
    APPLICATION: "grafana",
    TUNNEL: "lead",
    ROUTE: "lead",
    RECORD: "grafana",
}
#: What a person gives the first time: the module's variable, and the option.
OPTIONS = {
    "team": "--team TEAM",
    "emails": "--email ADDRESS",
    "account_id": "--account-id ID",
    "zone_id": "--zone-id ID",
}
#: The module checks these too. Here an ID is also part of a URL, and the name is a
#: directory's.
ID = re.compile(r"[0-9a-f]{32}")
HOST = re.compile(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")


class AccessTofu(Tofu):
    words = WORDS

    def edit(self, copy: Path, *command: str) -> None:
        """Change a copy of the state. Cloudflare is only read."""
        verb, *rest = command
        files = (f"-state={copy}", f"-backup={copy}.backup")
        done = self._run(MODULE, *verb.split(), "-no-color", *files, *rest)
        if done.returncode:
            raise Refused(f"tofu {verb} failed:\n{done.stderr.strip()}")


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


def listed(path: str, **query: str) -> list[dict]:
    """Everything in a list: its pages, until one has nothing new."""
    found: dict[str, dict] = {}
    for page in itertools.count(1):
        new = {r["id"]: r for r in get(path, **query, page=str(page), per_page="100")}
        if new.keys() <= found.keys():
            return list(found.values())
        found |= new


def fetch(path: str) -> dict | None:
    """What Cloudflare has there. It goes on answering for a deleted tunnel, with
    the date."""
    try:
        thing = get(path)
    except Missing:
        return None
    return None if thing.get("deleted_at") else thing


def label(kind: str, thing: dict) -> str:
    return f'{WORDS[kind]} "{thing.get("name")}" {thing["id"]}'


def target(tunnel: str) -> str:
    return f"{tunnel}.cfargotunnel.com"


class Access:
    """One name: what a person chose for it, and what OpenTofu created."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.host = args.host
        self.command = args.command
        self.home = args.dir / args.host
        self.chosen = read_json(self.home / "access.json")
        # What a run has before a person confirms, and then throws away: the
        # plan, what OpenTofu reads (`asked`, which becomes access.json), and a
        # copy of the state, as Cloudflare says it should be (which becomes it).
        self.draft = self.home / "draft"
        self.asked = self.draft / "asked.json"
        self.kept = self.home / MODULE / "terraform.tfstate"
        self.copy = self.draft / "terraform.tfstate"
        #: Every tunnel of this name that this run saw.
        self.tunnels: set[str] = set()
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
            for r in read_json(self.kept).get("resources", ())
            if r["instances"]
        }

    def ours(self, kind: str, settings: dict) -> list[dict]:
        """What Cloudflare has of this command for this name, found by what the
        module writes. (No list is trusted to be filtered.)"""
        path = PLACES[kind][0].format(**settings)
        if kind != RECORD:
            name = f"smoking-pi {self.host}"
            things = listed(path)
            return [
                r for r in things if r.get("name") == name and not r.get("deleted_at")
            ]
        to_tunnels = [
            r
            for tunnel in sorted(self.tunnels)
            for r in listed(path, **{"content.exact": target(tunnel)})
        ]
        return [
            r
            for r in [*to_tunnels, *records(self, settings)]
            if self.at_name(r) and self.to_our_tunnel(r, settings)
        ]

    def at_name(self, record: dict) -> bool:
        # The API may add the domain to a name that is outside it.
        return f"{record['name']}.".startswith(f"{self.host}.")

    def to_our_tunnel(self, record: dict, settings: dict) -> bool:
        """Whether it is a CNAME to a tunnel of this name, or to one that Cloudflare
        says was deleted. (One that it does not find may be in another account, and
        in use.)"""
        tunnel = record["content"].removesuffix(target(""))
        if record["type"] != "CNAME" or record["content"] != target(tunnel):
            return False
        if tunnel in self.tunnels:
            return True
        try:
            found = get(f"{PLACES[TUNNEL][0].format(**settings)}/{tunnel}")
        except Missing:
            return False
        return bool(found.get("deleted_at"))

    def serves(self, kind: str, thing: dict, things: dict, settings: dict) -> set[str]:
        """The names that a thing of ours is for, as Cloudflare has it."""
        if kind == POLICY:
            ours = things.get(APPLICATION, {}).get("id")
            return {
                self.host if app["id"] == ours else f"application {app.get('name')}"
                for app in listed(PLACES[APPLICATION][0].format(**settings))
                if any(p["id"] == thing["id"] for p in app.get("policies") or ())
            }
        if kind == APPLICATION:
            names = [thing.get("domain"), *(thing.get("self_hosted_domains") or ())]
            others = [
                ", ".join(f"{key} {value}" for key, value in d.items() if value)
                for d in thing.get("destinations") or ()
                if d.get("uri") != self.host
            ]
            return {name for name in [*names, *others] if name}
        if kind == TUNNEL:
            path = f"{PLACES[TUNNEL][0].format(**settings)}/{thing['id']}"
            config = (fetch(f"{path}/configurations") or {}).get("config") or {}
            private = (config.get("warp-routing") or {}).get("enabled")
            return ({"private networks (WARP routing)"} if private else set()) | {
                rule.get("hostname") or f"every name, to {rule.get('service')}"
                for rule in config.get("ingress") or ()
                if rule.get("hostname") or rule.get("service") != "http_status:404"
            }
        return {self.host if self.at_name(thing) else thing["name"]}

    def refuse_shared(self, things: dict[str, dict], settings: dict) -> None:
        """What this command takes over, changes or deletes serves this name and
        nothing else."""
        shared = []
        for kind, thing in things.items():
            if other := self.serves(kind, thing, things, settings) - {self.host}:
                status = f" (connector: {thing['status']})" if "status" in thing else ""
                shared.append(
                    f"  {label(kind, thing)}{status}: {', '.join(sorted(other))}"
                )
        if shared:
            way_out = (
                f"delete there yourself what only {self.host} used"
                if self.command == "destroy"
                else "use another name"
            )
            raise Refused(
                f"This command found these for {self.host} at Cloudflare, and they"
                " serve something else:\n"
                + "\n".join(shared)
                + "\nIt stopped, and changed none of them. Take that off them in"
                f" Cloudflare's dashboard and run this again, or {way_out}."
            )

    def look(self, settings: dict, state: dict[str, dict]) -> tuple[list, dict]:
        """What is in the state and no longer ours at Cloudflare, and what is there
        and not in the state. A run that is killed leaves both: OpenTofu writes the
        state when it ends."""
        gone, things = [], {}
        for kind, (path, _) in PLACES.items():
            ref = state[kind]["id"] if kind in state else None
            if kind == TUNNEL and ref:
                self.tunnels.add(ref)
            known = fetch(f"{path.format(**settings)}/{ref}") if ref else None
            if kind == RECORD and known and not self.to_our_tunnel(known, settings):
                known = None
            if ref and not known:
                gone.append(kind)
            same = [*([known] if known else ()), *self.ours(kind, settings)]
            same = list({thing["id"]: thing for thing in same}.values())
            if len(same) > 1:
                raise Refused(
                    f"Cloudflare has more than one {WORDS[kind]} of {self.host}:"
                    f" {', '.join(r['id'] for r in same)}. This command does not guess"
                    " which one to keep. Delete the others in Cloudflare's dashboard,"
                    " and run it again."
                )
            if same:
                (things[kind],) = same
            if kind == TUNNEL:
                self.tunnels |= {thing["id"] for thing in same}
        self.refuse_shared(things, settings)
        known = state.keys() - gone
        return gone, {kind: r for kind, r in things.items() if kind not in known}

    def changes(self, settings: dict, *options: str) -> tuple[bool, dict[str, str]]:
        """Whether the state was wrong about Cloudflare, and what OpenTofu would do
        to have it as in `settings`. It writes only in the draft."""
        shutil.rmtree(self.draft, ignore_errors=True)
        self.draft.mkdir(parents=True)
        self.asked.write_text(json.dumps(settings, indent=2) + "\n")
        if self.kept.exists():
            shutil.copyfile(self.kept, self.copy)
        # A file, because OpenTofu evaluates a list in -var: "%{if ...}" in an
        # address would let in another one than the person confirmed.
        given = f"-var-file={self.asked}"

        gone, found = self.look(settings, self.state())
        if gone or found:
            self.tofu.init(MODULE)
        if gone:
            print(
                "This is in the state here. Cloudflare no longer has it, or it no longer"
                " goes to this name's tunnel:"
            )
            for kind in gone:
                print(f"  {WORDS[kind]}")
            out = [*gone, ROUTE] if TUNNEL in gone and ROUTE in self.state() else gone
            self.tofu.edit(self.copy, "state rm", *(f"{k}.{NAMES[k]}" for k in out))
        if found:
            print(
                "Cloudflare has this for the name, and this machine has no record of it."
                " A run that was cut here may have made it, or another machine. This"
                " command takes it over:"
            )
        for kind, thing in found.items():
            print(f"  {label(kind, thing)}")
            self.tofu.edit(
                self.copy,
                "import",
                "-input=false",
                given,
                f"-var=hostname={self.host}",
                f"{kind}.{NAMES[kind]}",
                PLACES[kind][1].format(**settings) + thing["id"],
            )
        return bool(gone or found), self.tofu.changes(
            MODULE,
            {"hostname": self.host},
            given,
            f"-state={self.copy}",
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
            wrong, changes = self.changes(settings, f"-out={saved}", *options)
            show(changes)
            if wrong or changes or "-destroy" in options:
                confirm(args)
            self.asked.replace(self.home / "access.json")
            if self.copy.exists():
                self.copy.replace(self.kept)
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
    # An OpenTofu that outlived its run has no lock of ours, but its own on the
    # state, and it writes that when it ends.
    state = args.dir / args.host / MODULE / "terraform.tfstate"
    if state.exists():
        with state.open("a") as opened:
            try:
                fcntl.lockf(opened, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Refused(
                    f"OpenTofu is still at work on {args.host}, from a run that was"
                    " killed. Nothing was changed. Run this again in a minute."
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
    for name in ("account_id", "zone_id"):
        if not ID.fullmatch(settings[name]):
            raise Refused(
                f"{OPTIONS[name]}: an ID has 32 characters, 0 to 9 and a to f. The"
                " overview page of your domain at Cloudflare shows it."
            )
    if access.chosen and any(
        settings[k] != access.chosen[k] for k in ("account_id", "zone_id")
    ):
        raise Refused(
            f"{args.host} was applied to another account or domain, and nothing moves"
            f" it. First: smoking-pi cloud access destroy {args.host}"
        )
    return settings


def records(access: Access, settings: dict) -> list[dict]:
    """The DNS records of this name that leave no place for ours, or are it."""
    path = PLACES[RECORD][0].format(**settings)
    return [
        r
        for r in listed(path, **{"name.exact": access.host})
        if r["name"] == access.host and r["type"] in ("A", "AAAA", "CNAME")
    ]


def refuse_strangers(access: Access, settings: dict) -> None:
    """Before anything is created: the DNS record would be refused last."""
    for record in records(access, settings):
        raise Refused(
            f"{access.host} already has a DNS record at Cloudflare that does not go to"
            f" its tunnel: {record['type']} {record['content']}. Nothing was changed."
            " Use another name, or delete that record in Cloudflare's dashboard if"
            " nothing uses it."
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
            _, changes = access.changes(settings)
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
                "Cloudflare has no Access policy, Access application or tunnel of"
                f" {args.host}, and no DNS record to its tunnel. This deletes nothing"
                " there, and makes this machine forget the name."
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
        # Again, because this is what the last lines say.
        _, left = access.look(access.chosen, {})
        if left:
            things = ", ".join(label(kind, thing) for kind, thing in left.items())
            raise Refused(
                f"Cloudflare still has this of {args.host}: {things}. Run this again."
            )
        others = records(access, access.chosen)
        shutil.rmtree(access.home)
    print(
        f"Cloudflare has no Access policy, Access application or tunnel of {args.host}"
        " now, and no DNS record to its tunnel."
    )
    for record in others:
        print(
            f"It has a DNS record with that name that does not go to its tunnel:"
            f" {record['type']} {record['content']}. It stays. `apply` refuses the name"
            " while it is there. If nothing uses it, delete it in Cloudflare's dashboard."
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
