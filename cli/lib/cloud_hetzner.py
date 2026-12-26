"""A dedicated lead on Hetzner Cloud: what it costs, what exists, and its changes.

The internals of ``smoking-pi cloud`` (cli/lib/cloud.sh), which checks what a
person typed and calls this; never run on its own. It sends Hetzner's API
nothing but GET. Every change goes through OpenTofu, and in two steps: ``plan
--propose`` or ``plan-destroy`` shows what it would do and gives the same to
cloud.sh, which has a person confirm it and passes it to ``apply`` or
``destroy``. That makes those changes and no others. The proposal is in no
file, so a run can only carry out its own, and cloud.sh holds the lead's lock
(``lock``) from the proposal to its end.

The token comes in HCLOUD_TOKEN. It goes to that API and to OpenTofu's
environment, never into a file or an argument.

A lead is one directory, CLOUD_DIR/NAME. lead.json has what a person chose,
which is what they do not have to give again. {keep,host}/terraform.tfstate
have what OpenTofu created.
"""

from __future__ import annotations

import argparse
import fcntl
import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

ENDPOINT = "https://api.hetzner.cloud/v1"
#: The user that the host module's cloud-init creates (host/main.tf).
SSH_USER = "smokingpi"
MODULES = ("keep", "host")
#: OpenTofu's type of each resource, the API's collection, and our word for it.
RESOURCES = (
    ("hcloud_volume", "volumes", "volume"),
    ("hcloud_primary_ip", "primary_ips", "IPv4"),
    ("hcloud_ssh_key", "ssh_keys", "SSH key"),
    ("hcloud_firewall", "firewalls", "firewall"),
    ("hcloud_server", "servers", "server"),
    ("hcloud_volume_attachment", None, "volume attachment"),
)
WORDS = {tofu_type: word for tofu_type, _, word in RESOURCES}
COLLECTIONS = {kind: word for _, kind, word in RESOURCES if kind}
#: What the keep module calls what it keeps.
KEPT = {"volume": "hcloud_volume.data", "IPv4": "hcloud_primary_ip.lead"}
#: A change of these alone costs nothing, deletes no data and stops no lead.
FREE = {"firewall", "SSH key"}
DEFAULTS = {
    "location": "nbg1",
    "server_type": "cx23",
    "volume_gb": 10,
    "public": False,
}
#: What a changed resource says when OpenTofu is done with it.
DONE = {"create": "created", "update": "changed", "delete": "deleted"}
#: A release of smoking-pi, spelled as its package.
RELEASE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:~rc\.([0-9]+))?")
#: Stands for an id that Hetzner has not given yet. Only a plan sees it.
NO_ID_YET = 1


class Refused(Exception):
    """Why the command stops, in words for a person."""


# --- Hetzner's API ------------------------------------------------------------


class Hetzner:
    """The API of one project, read only."""

    def __init__(self) -> None:
        self.endpoint = os.environ.get("HCLOUD_ENDPOINT") or ENDPOINT

    def get(self, path: str, **query: str | int) -> dict:
        request = urllib.request.Request(
            f"{self.endpoint}/{path}?{urllib.parse.urlencode(query)}",
            headers={
                "Authorization": f"Bearer {os.environ['HCLOUD_TOKEN']}",
                "User-Agent": "smoking-pi",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                return json.load(answer)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise Refused(
                    "Hetzner refused the token. Make one in the project's console:"
                    " Security, API tokens."
                ) from None
            raise Refused(f"Hetzner's API answered {exc.code} to {path}.") from None
        except (OSError, ValueError) as exc:
            raise Refused(f"Hetzner's API did not answer: {exc}") from None

    def all(self, kind: str, **query: str) -> list[dict]:
        items, page = [], 1
        while page:
            answer = self.get(kind, **query, page=page, per_page=50)
            items += answer[kind]
            page = answer["meta"]["pagination"]["next_page"]
        return items


def monthly(prices: list[dict], location: str) -> Decimal:
    """The price without VAT in a location, from the API's list by location."""
    for price in prices:
        if price["location"] == location:
            return Decimal(price["price_monthly"]["net"])
    raise Refused(f"Hetzner gives no price for this in {location}.")


@dataclass(frozen=True)
class ServerType:
    """A server type in one location."""

    name: str
    location: str
    cores: int
    memory: float
    disk: int
    storage: str
    arch: str
    price: Decimal
    available: bool

    @classmethod
    def read(cls, raw: dict, location: str) -> ServerType:
        return cls(
            name=raw["name"],
            location=location,
            cores=raw["cores"],
            memory=raw["memory"],
            disk=raw["disk"],
            storage=raw["storage_type"],
            arch={"x86": "amd64", "arm": "arm64"}.get(
                raw["architecture"], raw["architecture"]
            ),
            price=monthly(raw["prices"], location),
            available=any(
                here["name"] == location and here["available"]
                for here in raw["locations"]
            ),
        )

    def __str__(self) -> str:
        return f"{self.name}, {self.cores} vCPU, {self.memory:g} GB, {self.arch}"


class Prices:
    """What is not part of a server's own price."""

    def __init__(self, api: Hetzner) -> None:
        self._raw = api.get("pricing")["pricing"]

    def show(self, amount: Decimal) -> str:
        return f"{self._raw['currency']} {amount:.2f}/month"

    def volume(self, gigabytes: int) -> Decimal:
        return gigabytes * Decimal(self._raw["volume"]["price_per_gb_month"]["net"])

    def ipv4(self, location: str) -> Decimal:
        (prices,) = [
            p["prices"] for p in self._raw["primary_ips"] if p["type"] == "ipv4"
        ]
        return monthly(prices, location)


# --- this machine's states ----------------------------------------------------


class State:
    """What OpenTofu created for one lead from this machine."""

    def __init__(self, home: Path) -> None:
        self.home = home
        raw = {m: self.read(home / m / "terraform.tfstate") for m in MODULES}
        #: Module, then OpenTofu's type of a resource, then its attributes. Not
        #: the outputs: a destroy deletes those first, and may stop there.
        self.modules = {
            module: {
                r["type"]: r["instances"][0]["attributes"]
                for r in state.get("resources", ())
                if r["instances"]
            }
            for module, state in raw.items()
        }

    @staticmethod
    def read(path: Path) -> dict:
        text = path.read_text() if path.exists() else ""
        try:
            return json.loads(text or "{}")
        except ValueError:
            raise Refused(f"{path} is not a state this command can read.") from None

    def __bool__(self) -> bool:
        return any(self.modules.values())

    def get(self, tofu_type: str) -> dict:
        for resources in self.modules.values():
            if tofu_type in resources:
                return resources[tofu_type]
        return {}

    def ids(self, kind: str) -> set[str]:
        (tofu_type,) = [t for t, k, _ in RESOURCES if k == kind]
        resource = self.get(tofu_type)
        return {str(resource["id"])} if resource else set()

    def kept(self) -> dict:
        """The ids that keep gives to host, or that host was given: for when
        the state of keep is lost."""
        kept = {}
        if server := self.get("hcloud_server"):
            kept["ipv4_id"] = server["public_net"][0]["ipv4"]
        if attachment := self.get("hcloud_volume_attachment"):
            kept["volume_id"] = attachment["volume_id"]
        for name, tofu_type in (
            ("volume_id", "hcloud_volume"),
            ("ipv4_id", "hcloud_primary_ip"),
        ):
            if resource := self.get(tofu_type):
                kept[name] = resource["id"]
        return {name: value for name, value in kept.items() if value}


class Lead:
    """One lead's directory on this machine."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.name = args.name
        self.home = args.dir / args.name
        self.state = State(self.home)
        #: What a person chose: `settings` for the modules, and `install` for the
        #: server. And two servers: `installed`, where the install finished, and
        #: `replacing`, the one that an unfinished run replaces. And
        #: `data_release`, the newest release known to have run on the volume.
        self.chosen = State.read(self.home / "lead.json")
        self.tofu = Tofu(args.tofu, args.modules, self.home)
        if self.state and not self.chosen:
            raise Refused(
                f"{self.home} has the state of a lead and no lead.json. Copy the whole"
                " directory from the machine that created the lead."
            )

    def choose(self, **chosen: object) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        part = self.home / "lead.json.part"
        part.write_text(json.dumps(self.chosen | chosen, indent=2) + "\n")
        part.replace(self.home / "lead.json")

    def settings(self) -> dict:
        """What was chosen, or the defaults."""
        return {"name": self.name} | DEFAULTS | self.chosen.get("settings", {})


# --- OpenTofu -----------------------------------------------------------------


class Tofu:
    def __init__(self, binary: str, modules: Path, home: Path) -> None:
        self.binary, self.modules, self.home = binary, modules, home

    def _call(self, module: str, *args: str) -> dict:
        # Not the person's own OpenTofu settings: TF_WORKSPACE would look at
        # another state, and TF_VAR_* would answer for a variable.
        env = {k: v for k, v in os.environ.items() if not k.startswith("TF_")}
        env |= {
            "TF_DATA_DIR": str(self.home / module / "data"),
            "TF_PLUGIN_CACHE_DIR": os.environ["TF_PLUGIN_CACHE_DIR"],
        }
        return {
            "args": [self.binary, f"-chdir={self.modules / module}", *args],
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "text": True,
            # Ctrl-C is for this process to handle.
            "start_new_session": True,
        }

    def _run(self, module: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            **self._call(module, *args), stderr=subprocess.PIPE, check=False
        )

    def plan(
        self,
        module: str,
        settings: dict,
        *options: str,
        protect: bool = True,
        lock: str = "-lock=false",
    ) -> dict[str, str]:
        """What an apply would do now: our word for a resource, then the action."""
        state = self.home / module / "terraform.tfstate"
        ready = self._run(
            module,
            "init",
            "-reconfigure",
            "-input=false",
            "-no-color",
            "-lockfile=readonly",
            f"-backend-config=path={state}",
        )
        if ready.returncode:
            raise Refused(f"tofu init failed in {module}:\n{ready.stderr.strip()}")
        # Only to look, it writes no state, waits for no lock and leaves no file.
        planned = self._run(
            module,
            "plan",
            "-json",
            "-input=false",
            lock,
            *options,
            *(
                f"-var={name}={value if isinstance(value, str) else json.dumps(value)}"
                for name, value in variables(module, settings, protect).items()
            ),
        )
        events = [json.loads(line) for line in planned.stdout.splitlines()]
        if planned.returncode:
            raise Refused(
                f"OpenTofu refuses this plan ({module}):\n"
                + (errors(events) or planned.stderr.strip())
            )
        actions = {
            e["change"]["resource"]["resource_type"]: e["change"]["action"]
            for e in events
            if e["type"] == "planned_change"
        }
        return {word: actions[t] for t, word in WORDS.items() if t in actions}

    def check(
        self,
        module: str,
        settings: dict,
        confirmed: dict[str, str],
        *options: str,
        **how: bool | str,
    ) -> None:
        """Plan again, and refuse what a person did not confirm."""
        changes = self.plan(module, settings, *options, **how)
        if other := dict(changes.items() - confirmed.items()):
            what = ", ".join(f"{action} {word}" for word, action in other.items())
            raise Refused(
                f"What Hetzner has is not what it was a moment ago: this would now"
                f" {what}, and nobody confirmed that. It was not done. Run this"
                " again to see what it would do."
            )

    def apply(
        self,
        module: str,
        settings: dict,
        confirmed: dict[str, str],
        *options: str,
        protect: bool = True,
    ) -> None:
        """Make the changes that a person confirmed, and no other."""
        saved = self.home / module / "plan"
        try:
            self.check(
                module,
                settings,
                confirmed,
                f"-out={saved}",
                *options,
                protect=protect,
                lock="-lock-timeout=60s",
            )
            # With nothing to change, too: it may have been cut before the
            # module's outputs.
            self._make(module, saved)
        finally:
            saved.unlink(missing_ok=True)

    def _make(self, module: str, saved: Path) -> None:
        """Apply a saved plan, so that OpenTofu always gets to write its state.

        A resource that is created and not in the state is one that no command
        here can find again. So OpenTofu is asked to stop once, as Ctrl-C does,
        and waited for. It also outlives this process: its output goes to a
        file, because a pipe that nobody reads kills it.
        """
        output = saved.with_name("output")
        with output.open("w") as file:
            tofu = subprocess.Popen(
                **self._call(module, "apply", "-json", "-input=false", str(saved))
                | {"stdout": file},
                stderr=subprocess.STDOUT,
            )
        stopped = []

        def stop(signum: int, frame: object) -> None:
            if not stopped:
                os.killpg(tofu.pid, signal.SIGINT)
            stopped.append(signum)

        signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        before = {number: signal.signal(number, stop) for number in signals}
        events, other = [], []
        for line in follow(output, tofu):
            try:
                event = json.loads(line)
            except ValueError:
                other.append(line)
                continue
            events.append(event)
            if event["type"] == "apply_complete":
                hook = event["hook"]
                if word := WORDS.get(hook["resource"]["resource_type"]):
                    say(f"  {word} {DONE[hook['action']]}")
        if stopped or tofu.returncode:
            self._keep_what_exists(module)
        for number, handler in before.items():
            signal.signal(number, handler)
        output.unlink()
        if stopped:
            raise Refused(
                "Stopped. What was made is in this machine's state, and"
                " 'smoking-pi cloud status' shows what it costs. The same command"
                " again goes on from there."
            )
        if tofu.returncode:
            raise Refused(
                f"OpenTofu stopped in {module}:\n"
                + (errors(events) or "".join(other).strip())
                + "\nWhat was made before that is in this machine's state. The same"
                " command again goes on from there."
            )

    def _keep_what_exists(self, module: str) -> None:
        """Untaint what OpenTofu was in the middle of creating.

        It exists, and the next apply would delete it to create it again. What
        is missing on it is an update, such as a volume's protection.
        """
        state = State.read(self.home / module / "terraform.tfstate")
        for resource in state.get("resources", ()):
            for instance in resource["instances"]:
                if instance.get("status") == "tainted":
                    index = instance.get("index_key")
                    self._run(
                        module,
                        "untaint",
                        f"{resource['type']}.{resource['name']}"
                        + (f"[{index}]" if index is not None else ""),
                    )


def follow(path: Path, process: subprocess.Popen) -> Iterator[str]:
    """The lines that a process writes to a file, until it ends."""
    line = ""
    with path.open() as file:
        while True:
            ended = process.poll() is not None
            while piece := file.readline():
                line += piece
                if line.endswith("\n"):
                    yield line
                    line = ""
            if ended:
                return
            time.sleep(0.1)


def errors(events: list[dict]) -> str:
    """What OpenTofu says went wrong, from its -json output."""
    return "\n".join(
        f"  {e['diagnostic']['summary']}\n  {e['diagnostic']['detail']}".rstrip()
        for e in events
        if e["type"] == "diagnostic" and e["diagnostic"]["severity"] == "error"
    )


def say(line: str) -> None:
    """Print, or not: a terminal that closed is no reason to stop half-way."""
    try:
        print(line, flush=True)
    except OSError:
        pass


def variables(module: str, settings: dict, protect: bool) -> dict:
    """The module's variables (shared/cloud/hetzner/*/variables.tf). Without
    `protect`, which only a destroy --with-data asks for, keep can be deleted."""
    public = settings["public"]
    given = {k: settings[k] for k in ("name", "location", "public")}
    if module == "keep":
        return given | {
            "volume_gb": settings["volume_gb"],
            "protect_volume": protect,
            "protect_ipv4": protect,
        }
    given |= {k: settings[k] for k in ("server_type", "ssh_public_key", "ssh_from")}
    given["volume_id"] = settings.get("volume_id", NO_ID_YET)
    if public:
        given["ipv4_id"] = settings.get("ipv4_id", NO_ID_YET)
    return given


# --- the commands ---------------------------------------------------------------


def print_costs(prices: Prices, rows: list[tuple[str, str, str, Decimal]]) -> None:
    """Rows of what it is, its details, a note, and its price a month."""
    rows = [*rows, ("total", "", "", sum((r[3] for r in rows), Decimal(0)))]
    details, notes = (max(len(row[i]) for row in rows) for i in (1, 2))
    for what, detail, note, price in rows:
        print(f"  {what:9}{detail:{details}}  {note:{notes}}  {prices.show(price)}")


def not_in_state(state: State, found: dict[str, list[dict]]) -> str:
    """What Hetzner has of a lead that this machine's states do not name."""
    return ", ".join(
        f"{COLLECTIONS[kind]} {r['name']} (id {r['id']})"
        for kind, resources in found.items()
        for r in resources
        if str(r["id"]) not in state.ids(kind)
    )


def owned(api: Hetzner, states: dict[str, State]) -> dict[str, dict[str, list[dict]]]:
    """What the project has of each lead: lead, then collection, then resources.

    A resource is a lead's when this machine's state has it, or by the modules'
    labels. Labels alone are not enough: anyone can edit them in the console.
    """
    found: dict[str, dict[str, list[dict]]] = {}
    for kind in COLLECTIONS:
        ours = {i: name for name, state in states.items() for i in state.ids(kind)}
        for resource in api.all(kind):
            labels = resource["labels"]
            name = ours.get(str(resource["id"]))
            if name is None and labels.get("managed-by") == "smoking-pi":
                name = labels.get("lead", "?")
            if name is not None:
                found.setdefault(name, {k: [] for k in COLLECTIONS})[kind].append(
                    resource
                )
    return found


def find(api: Hetzner, state: State, name: str) -> dict[str, list[dict]]:
    """What the project has of one lead, by collection. Empty: nothing."""
    found = owned(api, {name: state}).get(name, {})
    if state and not found:
        raise Refused(
            f'This machine has the state of a lead "{name}", and this Hetzner project'
            " has nothing of it. The token may be another project's. If the lead was"
            f" deleted in Hetzner's console, delete its state too: {state.home}"
        )
    return found


def no_lead(name: str) -> str:
    return (
        f'This Hetzner project has no lead "{name}", and this machine has no state of'
        " one."
    )


def no_stock(
    name: str, location: str, types: list[ServerType], prices: Prices
) -> Refused:
    # Any type for a name Hetzner does not know: a lead needs 2 GB.
    memory = max((t.memory for t in types if t.name == name), default=2)
    others = [t for t in types if t.available and t.memory >= memory]
    others.sort(key=lambda t: t.price)
    instead = [
        f"\n  --type {t.name} --location {t.location}   {t}, {prices.show(t.price)}"
        for t in others[:4]
    ]
    return Refused(
        f"Hetzner has no server {name} to give in {location} now. With that memory or"
        f" more it has:{''.join(instead) or ' none.'}"
    )


def obstacle(server: dict, to: ServerType) -> str:
    """Why Hetzner would not make a server another type, or nothing.

    What it documents: docs.hetzner.com/cloud/servers/faq, and the change_type
    action in its API's description.
    """
    now = ServerType.read(server["server_type"], server["location"]["name"])
    disk = server["primary_disk_size"]
    if now.arch != to.arch:
        return f"{now.name} is {now.arch}, and {to.name} is {to.arch}"
    if now.storage != to.storage:
        return (
            f"{now.name} has {now.storage} storage, and {to.name} has"
            f" {to.storage} storage"
        )
    if to.disk < disk:
        return f"its disk has {disk:g} GB, and {to.name} has {to.disk:g} GB"
    return ""


def choose(args: argparse.Namespace, lead: Lead) -> dict:
    """The settings given now over the ones chosen before."""
    given = {
        "location": args.location,
        "server_type": args.type,
        "volume_gb": args.volume_gb,
        "public": args.listen and args.listen == "public",
        "ssh_from": args.ssh_from,
        "ssh_public_key": args.ssh_public_key,
    }
    before = lead.settings()
    settings = before | {k: v for k, v in given.items() if v is not None}
    volume = lead.state.get("hcloud_volume")
    if volume and settings["location"] != volume["location"]:
        raise Refused(
            f"The lead's volume is in {volume['location']}, and Hetzner does not"
            " move a volume to another location."
        )
    if lead.state and settings["public"] != before["public"]:
        raise Refused(
            f"The lead was created with --listen {listen(before)}, and its probes look"
            " for it at that address. This command does not move a lead to another"
            " one. If it has no probes and no history yet, delete it with its data"
            f" (smoking-pi cloud destroy {lead.name} --with-data) and create it again."
        )
    return settings


def as_large_as_it_is(lead: Lead, settings: dict, found: dict) -> dict:
    """The settings with the size that the volume has, when that is more. Somebody
    can make it larger in Hetzner's console, and Hetzner never makes it smaller."""
    ours = lead.state.ids("volumes")
    sizes = [v["size"] for v in found.get("volumes", ()) if str(v["id"]) in ours]
    return settings | {"volume_gb": max([settings["volume_gb"], *sizes])}


def too_old(args: argparse.Namespace, wrote: str) -> str:
    """Why the release that a new server gets cannot run on the lead's data, or
    nothing."""

    def order(release: str) -> list[float]:
        # A candidate comes before its release.
        return [float(n or "inf") for n in RELEASE.fullmatch(release).groups()]

    if order(args.installs) >= order(wrote):
        return ""
    again = re.sub(r" --version \S+", "", args.apply)
    return (
        f"smoking-pi {wrote} wrote the data on the volume, and {args.installs} is older"
        f" and may not read it. Install that one, or a newer one: {again} --version"
        f" {wrote}"
    )


def listen(settings: dict) -> str:
    return "public" if settings["public"] else "tailscale"


def refuse_strangers(lead: Lead, found: dict[str, list[dict]]) -> None:
    if strangers := not_in_state(lead.state, found):
        raise Refused(
            f'This project has a lead "{lead.name}", and this machine has no state for:'
            f" {strangers}. Nothing here can change or delete those, and creating"
            " them again would fail. If another machine created the lead, copy its"
            f" {lead.home} here. If a run was cut a moment ago, OpenTofu may still be"
            " finishing: wait a minute, and run this again. What the lead has and"
            f" costs: smoking-pi cloud status {lead.name}"
        )


def refuse_untouchable(server: dict, change: str) -> None:
    """What Hetzner would refuse, before the lead is stopped for it."""
    if change in ("replace", "delete") and server["protection"]["delete"]:
        raise Refused(
            "The server is protected in Hetzner's console, and Hetzner would refuse to"
            " delete it. Turn that off there first. Nothing was changed."
        )
    if server["locked"]:
        raise Refused(
            "Hetzner has the server locked, as it does while it works on one. Run this"
            " again in some minutes. Nothing was changed."
        )


def lock(args: argparse.Namespace) -> int:
    """Take a lead's lock on --fd, a file that cloud.sh keeps open until it ends."""
    try:
        fcntl.flock(args.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refused(
            f'Another "smoking-pi cloud" is at work on the lead "{args.name}" on this'
            " machine, or waits for an answer in another terminal. Nothing was"
            " changed. Run this again when that one has ended."
        ) from None
    return 0


def propose(
    args: argparse.Namespace,
    command: str,
    server: str,
    confirm: str,
    cost: str = "",
    **what: object,
) -> None:
    """Give cloud.sh what was just shown, on file descriptor 3.

    The first line is for cloud.sh, which needs no other program to read it: what
    becomes of the server (it `goes`, it `stops`, or it `stays` as it is), how a
    person confirms this (by `name`, by having it `shown`, or `no`), and the cost.
    The second is for `command`.
    """
    with os.fdopen(3, "w") as out:
        print(server, confirm, cost, file=out)
        json.dump({"lead": args.name, "command": command} | what, out)


def read_proposal(args: argparse.Namespace, command: str) -> dict:
    """What cloud.sh got from this run's proposal and a person confirmed."""
    sys.stdin.readline()
    proposed = json.load(sys.stdin)
    if (proposed["lead"], proposed["command"]) != (args.name, command):
        raise Refused(
            f"What was confirmed is not '{command}' of the lead \"{args.name}\"."
            " Nothing was changed."
        )
    return proposed


def replace_option(replace: bool) -> list[str]:
    return ["-replace=hcloud_server.lead"] if replace else []


def plan(args: argparse.Namespace) -> int:
    """What `cloud apply` would do; with --propose, for `apply` to do it."""
    api, lead = Hetzner(), Lead(args)
    settings = choose(args, lead)
    given = {
        "mode": args.mode,
        "urls": args.urls,
        "name": args.lead_name,
        "version": args.version,
    }
    install = lead.chosen.get("install", {}) | {k: v for k, v in given.items() if v}
    location, public = settings["location"], settings["public"]

    found = find(api, lead.state, args.name)
    refuse_strangers(lead, found)
    asked_gb = settings["volume_gb"]
    settings = as_large_as_it_is(lead, settings, found)
    gigabytes = settings["volume_gb"]
    if args.volume_gb and gigabytes > asked_gb:
        raise Refused(
            f"The lead's volume has {gigabytes} GB, and Hetzner does not shrink one."
        )
    key = settings["ssh_public_key"].split()
    for other in api.all("ssh_keys"):
        mine = str(other["id"]) in lead.state.ids("ssh_keys")
        if other["public_key"].split()[:2] == key[:2] and not mine:
            raise Refused(
                f'The project already has this SSH key, as "{other["name"]}", and'
                " Hetzner takes a key only once. Give another one with --ssh-key"
                " FILE.pub, or delete that entry in Hetzner's console if no lead"
                " uses it."
            )

    prices = Prices(api)
    types = [
        ServerType.read(raw, price["location"])
        for raw in api.all("server_types")
        for price in raw["prices"]
    ]
    asked = (settings["server_type"], location)
    server = next((t for t in types if (t.name, t.location) == asked), None)
    if server is None:
        raise no_stock(*asked, types, prices)

    current = next(iter(found.get("servers", ())), None)
    other_type = bool(current) and current["server_type"]["name"] != server.name
    replacing, why = lead.chosen.get("replacing"), ""
    if other_type:
        why = obstacle(current, server)
    if current and args.replace and not why:
        # The same command again, after a run that was cut: once is enough.
        if replacing in (None, current["id"]):
            why = "--replace asks for it"
        else:
            print(
                "The run before this one replaced the server and did not finish. This"
                " one goes on with the new server, and does not replace it again. If"
                f" that one is broken, delete it (smoking-pi cloud destroy {args.name})"
                f" and create another (smoking-pi cloud apply {args.name}). The volume"
                " stays."
            )
    if why:
        replacing = current["id"]
    ids = lead.state.kept()
    changes = {
        "keep": lead.tofu.plan("keep", settings),
        "host": lead.tofu.plan("host", settings | ids, *replace_option(bool(why))),
    }
    server_change = changes["host"].get("server")
    new_server = server_change in ("create", "replace")
    # A new server takes one from the stock, and so does another type.
    takes_one = new_server or other_type
    if takes_one and not server.available:
        raise no_stock(*asked, types, prices)
    known = lead.chosen.get("data_release")
    if changes["keep"].get("volume") == "create" or not new_server:
        known = None
    if known and (why_not := too_old(args, known)):
        raise Refused(f"{why_not}\nNothing was changed.")

    print(
        f'Lead "{args.name}" on Hetzner, {location}'
        " (prices read now from Hetzner, without VAT)"
    )
    released = "kept by destroy" if public else "released by destroy"
    rows = [
        ("server", str(server), "available" if takes_one else "", server.price),
        ("IPv4", "", released, prices.ipv4(location)),
        ("volume", f"{gigabytes} GB", "kept by destroy", prices.volume(gigabytes)),
    ]
    print_costs(prices, rows)
    ssh_from = ", ".join(settings["ssh_from"])
    opened = [f"22 from {ssh_from} only"] if ssh_from else []
    opened += ["8443 from everywhere, for the probes"] if public else []
    for ports in opened or ["nothing"]:
        print(f"  open     {ports} (listen: {listen(settings)})")
    if not public:
        print(
            "  tailnet  Tailscale on the server, installed and signed in with your key"
            " if it is not"
        )
    print("  SSH key  " + " ".join([key[0], f"...{key[1][-12:]}", *key[2:]]))
    if new_server or lead.chosen.get("installed") != str(current["id"]):
        version = args.version_text
    else:
        version = "not read or changed here. On the server: sudo smoking-pi upgrade"
    print(f"  version  {version}")

    if any(changes.values()):
        print("OpenTofu would, in the lead's two states:")
        for module, actions in changes.items():
            for action in sorted(set(actions.values())):
                things = ", ".join(w for w, a in actions.items() if a == action)
                print(f"  {module}     {action:9}{things}")
    else:
        print("OpenTofu would change nothing. What exists at Hetzner is as asked for.")
    attachment = changes["host"].get("volume attachment")
    # The provider powers a server off for another type, and for no other update
    # that these modules and what somebody changes in the console can lead to.
    becomes = "stays"
    if current and server_change in ("replace", "delete"):
        becomes = "goes"
    elif current and (
        (server_change == "update" and other_type)
        or attachment in ("replace", "delete")
    ):
        becomes = "stops"
    if becomes != "stays":
        refuse_untouchable(current, server_change)
        print("The lead is stopped and its volume unmounted first, over SSH.")
    if server_change == "replace":
        print(
            "The new server is a new machine"
            + (f" ({why})" if why else "")
            + ". The volume stays, and with it the lead."
        )
        if not public:
            print(
                "Its sign-in to your tailnet is on the volume too, and with it its"
                " address there."
            )
    if gigabytes > asked_gb:
        print(
            f"The volume has {gigabytes} GB, more than the {asked_gb} GB asked for. It"
            " keeps them, and its filesystem grows to them."
        )
    if changes["keep"].get("volume") == "create" and lead.state.get("hcloud_volume"):
        print(
            "The volume that this machine knows is not at Hetzner any more. The one"
            " created now is empty, and so is the lead on it."
        )

    if args.propose:
        total = sum((row[3] for row in rows), Decimal(0))
        things = {*changes["keep"], *changes["host"]}
        confirm = "shown" if things else "no"
        if becomes != "stays" or things - FREE:
            confirm = "name"
        propose(
            args,
            "apply",
            becomes,
            confirm,
            prices.show(total),
            settings=settings,
            install=install,
            replacing=replacing,
            replace=bool(why),
            changes=changes,
        )
    elif any(changes.values()):
        print(f"Nothing was created or changed. To do it: {args.apply}", end="")
        print("" if install.get("mode") else " --init")
        if not install.get("mode"):
            print(
                "(--init creates a fleet. With --join in its place, the lead joins the"
                " one you have, as a standby.)"
            )
    return 0


def apply(args: argparse.Namespace) -> int:
    """Do what plan --propose showed, once a person said yes, or with --check see
    whether it is still that. It has no way to delete what keep holds."""
    lead, proposed = Lead(args), read_proposal(args, "apply")
    settings, changes = proposed["settings"], proposed["changes"]
    options = replace_option(proposed["replace"])
    if args.check:
        ids = lead.state.kept()
        lead.tofu.check("keep", settings, changes["keep"])
        lead.tofu.check("host", settings | ids, changes["host"], *options)
        return 0
    # Before the first request: a run that is cut goes on from this.
    chosen = {k: proposed[k] for k in ("settings", "install", "replacing")}
    if changes["keep"].get("volume") == "create":
        chosen["data_release"] = None
    lead.choose(**chosen)
    lead.tofu.apply("keep", settings, changes["keep"])
    settings |= State(lead.home).kept()
    lead.tofu.apply("host", settings, changes["host"], *options)
    return 0


def destroy_command(args: argparse.Namespace) -> str:
    return "destroy --with-data" if args.with_data else "destroy"


def plan_destroy(args: argparse.Namespace) -> int:
    """What `cloud destroy` would delete, for `destroy` to do it."""
    api, lead = Hetzner(), Lead(args)
    found = find(api, lead.state, args.name)
    refuse_strangers(lead, found)
    if not lead.state:
        raise Refused(no_lead(args.name))
    settings = as_large_as_it_is(lead, lead.settings(), found)
    changes = {"keep": {}, "host": {}}
    if lead.state.modules["host"]:
        ids = lead.state.kept()
        changes["host"] = lead.tofu.plan("host", settings | ids, "-destroy")
    if args.with_data:
        changes["keep"] = lead.tofu.plan("keep", settings, "-destroy", protect=False)

    prices = Prices(api)
    print(f'Lead "{args.name}" on Hetzner (prices read now from Hetzner, without VAT)')
    print_costs(prices, costs(prices, found))
    goes = [*changes["host"], *changes["keep"]]
    server_goes = "server" in changes["host"]
    if server_goes:
        for server in found["servers"]:
            refuse_untouchable(server, "delete")
        if not settings["public"]:
            goes.append("server's IPv4")
    if goes:
        print(f"This deletes: {', '.join(goes)}.")
    else:
        print("There is no server to delete.")
    if args.with_data:
        print(
            "With the volume this is lost, and Hetzner has no copy: the lead's keys and"
            " its place in the fleet, the history that the probes sent it, its settings"
            " and its passwords. A standby lead that is up to date can take over: "
            "docs/fleet.md. A copy to keep: 'sudo smoking-pi backup' on the server."
        )
        if settings["public"]:
            print("The IPv4 address is lost too, and the probes look for it there.")
        else:
            print(
                "Your tailnet goes on listing the server. Remove it in Tailscale's"
                " admin console."
            )
    else:
        print(
            f"It keeps the volume{' and the IPv4' if settings['public'] else ''}, and"
            f" the lead comes back on it with: smoking-pi cloud apply {args.name}"
        )
    propose(
        args,
        destroy_command(args),
        "goes" if server_goes else "stays",
        "name" if goes else "no",
        changes=changes,
        volume_gb=settings["volume_gb"],
    )
    return 0


def destroy(args: argparse.Namespace) -> int:
    """Do what plan-destroy showed, once a person said yes, or with --check see
    whether it is still that. Only --with-data on this command, and not the
    proposal, deletes what keep holds."""
    lead = Lead(args)
    proposed = read_proposal(args, destroy_command(args))
    changes = proposed["changes"]
    keep = changes["keep"]
    size = {"volume_gb": proposed["volume_gb"]}
    settings = lead.settings() | size | lead.state.kept()
    if args.check:
        lead.tofu.check("host", settings, changes["host"], "-destroy")
        if args.with_data:
            lead.tofu.check("keep", settings, keep, "-destroy", protect=False)
        return 0
    if lead.state.modules["host"]:
        lead.tofu.apply("host", settings, changes["host"], "-destroy")
    if args.with_data and keep:
        # The provider does not lift Hetzner's own protection in a destroy.
        lead.tofu.apply(
            "keep",
            settings,
            dict.fromkeys(keep, "update"),
            *(f"-target={KEPT[word]}" for word in keep),
            protect=False,
        )
        lead.tofu.apply("keep", settings, keep, "-destroy", protect=False)
    api = Hetzner()
    left = find(api, State(lead.home), args.name)
    if not left:
        shutil.rmtree(lead.home)
        print(f'Hetzner has nothing of the lead "{args.name}" now, and bills nothing.')
        return 0
    prices = Prices(api)
    print("What is left, and Hetzner bills until it is deleted too:")
    print_costs(prices, costs(prices, left))
    print(f"The lead comes back on it with: smoking-pi cloud apply {args.name}")
    print(f"To delete this too: smoking-pi cloud destroy {args.name} --with-data")
    return 0


def where(args: argparse.Namespace) -> int:
    """The server for cloud.sh to log in to: its id, USER@ADDRESS and the data
    device. Only the id when the state has no address, and nothing without a
    server."""
    state = Lead(args).state
    if server := state.get("hcloud_server"):
        found = [server["id"]]
        if address := server.get("ipv4_address"):
            device = state.get("hcloud_volume").get("linux_device", "")
            found += [f"{SSH_USER}@{address}", device]
        print(*found)
    return 0


def stopped(args: argparse.Namespace) -> int:
    """What to do about a lead that was stopped for a change that then failed."""
    state = Lead(args).state
    server = state.get("hcloud_server")
    if server and state.get("hcloud_volume_attachment"):
        print(
            "The lead is stopped, and its volume is unmounted. To start it again: ssh"
            f" {SSH_USER}@{server['ipv4_address']} sudo systemctl start docker"
            " smoking-pi\nIf the server is off, turn it on in Hetzner's console: the"
            " lead starts with it."
        )
    elif state.get("hcloud_volume"):
        print(
            "The lead is stopped, and its volume is on no server. The data stays on it."
            f" To bring the lead back: smoking-pi cloud apply {args.name}"
        )
    return 0


def data_release(args: argparse.Namespace) -> int:
    """Remember the release that wrote the data, as the server says it, for when no
    server does. With --installs, refuse an older one for a new server."""
    if not RELEASE.fullmatch(args.wrote):
        if args.installs:
            print(
                "Which release wrote the data on the volume could not be checked. If it"
                f" is newer than {args.installs}, the lead does not start on the new"
                " server: stop here, and add --version with that release."
            )
        return 0
    Lead(args).choose(data_release=args.wrote)
    if args.installs and (why_not := too_old(args, args.wrote)):
        raise Refused(why_not)
    return 0


def finished(args: argparse.Namespace) -> int:
    """The lead is on its server: another --replace, and a --version that was
    given, are for another time."""
    lead = Lead(args)
    lead.choose(
        install={k: v for k, v in lead.chosen["install"].items() if k != "version"},
        installed=lead.state.get("hcloud_server")["id"],
        replacing=None,
    )
    return 0


def chosen(args: argparse.Namespace) -> int:
    """What a person chose before, by its keys in lead.json."""
    value = Lead(args).chosen
    for key in args.keys:
        value = (value or {}).get(key)
    if value is not None:
        print(",".join(value) if isinstance(value, list) else value)
    return 0


def address(args: argparse.Namespace) -> int:
    """The public IPv4 of a lead's server, for cloud.sh to try its ports."""
    for server in find(Hetzner(), Lead(args).state, args.name).get("servers", ()):
        if own := server["public_net"]["ipv4"]:
            print(own["ip"])
    return 0


def costs(prices: Prices, found: dict[str, list[dict]]) -> list[tuple]:
    """What Hetzner bills: a stopped server and an address that is free, too."""
    rows, addresses = [], {}
    for server in found["servers"]:
        here = server["location"]["name"]
        size = ServerType.read(server["server_type"], here)
        rows.append(("server", str(size), f"{server['status']}, {here}", size.price))
        if own := server["public_net"]["ipv4"]:
            addresses[own["ip"]] = ("released by destroy", here)
    # In public mode the server's address is this one, and is billed once.
    for kept in found["primary_ips"]:
        addresses[kept["ip"]] = ("kept by destroy", kept["location"]["name"])
    for ip, (note, here) in addresses.items():
        rows.append(("IPv4", ip, note, prices.ipv4(here)))
    for volume in found["volumes"]:
        size = volume["size"]
        rows.append(("volume", f"{size} GB", "kept by destroy", prices.volume(size)))
    return rows


def firewall_opens(api: Hetzner, server: dict) -> list[str]:
    """What the firewalls that are on the server let in, labeled or not."""
    applied = server["public_net"]["firewalls"]
    if not applied:
        return ["every port, from everywhere: no firewall is on the server"]
    return [
        f"{rule['port'] or rule['protocol']} from "
        + (
            "everywhere"
            if "0.0.0.0/0" in rule["source_ips"]
            else ", ".join(rule["source_ips"])
        )
        for on in applied
        for rule in api.get(f"firewalls/{on['id']}")["firewall"]["rules"]
        if rule["direction"] == "in"
    ] or ["nothing"]


#: What a planned change says of what exists.
DIFFERS = {
    "create": "is missing",
    "update": "is not as asked for",
    "replace": "is not as asked for, and only a new one would be",
    "delete": "is not asked for",
}


def status(args: argparse.Namespace) -> int:
    api, lead = Hetzner(), Lead(args)
    found = find(api, lead.state, args.name)
    if not found:
        raise Refused(no_lead(args.name))
    prices = Prices(api)
    print(f'Lead "{args.name}" on Hetzner (prices read now from Hetzner, without VAT)')
    print_costs(prices, costs(prices, found))
    # Hetzner takes a server's name once per project, so a lead has one at most.
    for server in found["servers"]:
        for opened in firewall_opens(api, server):
            print(f"  open     {opened}")
        print(
            f"  answers  {', '.join(args.answered) or 'no port'}"
            f" (tried from this machine: {', '.join(args.tried)})"
        )
    if not found["servers"]:
        print("There is no server now. Hetzner bills what is listed all the same.")

    problems = []
    if strangers := not_in_state(lead.state, found):
        problems.append(
            f"This machine has no state for: {strangers}. If another machine created"
            f" the lead, copy its {lead.home} here."
        )
    asked = lead.settings()
    settings = as_large_as_it_is(lead, asked, found)
    if settings != asked:
        problems.append(
            f"The volume has {settings['volume_gb']} GB, and {asked['volume_gb']} GB was"
            f" asked for. This takes the new size over, and grows the filesystem to it:"
            f" smoking-pi cloud apply {args.name}"
        )
    settings |= lead.state.kept()
    for module in MODULES:
        # A destroyed host is not missing.
        if lead.state.modules[module]:
            problems += [
                f"The {thing} {DIFFERS[action]}."
                for thing, action in lead.tofu.plan(module, settings).items()
            ]
    # Only a public lead keeps an IPv4.
    expected = {"22", "8443"} if found["primary_ips"] else {"22"}
    if unexpected := [port for port in args.answered if port not in expected]:
        problems.append(f"These ports answer and should not: {', '.join(unexpected)}.")

    for problem in problems:
        print(problem)
    if not problems:
        print("It is as the modules of this release ask for.")
    return 1 if problems else 0


def leads(args: argparse.Namespace) -> int:
    """Every lead of this machine's states and, with a token, of its project."""
    states = {d.name: state for d in args.dir.glob("*") if (state := State(d))}
    api = Hetzner() if os.environ["HCLOUD_TOKEN"] else None
    found = owned(api, states) if api else {}
    for name in sorted({*states, *found}):
        where = []
        if name in states:
            server = states[name].get("hcloud_server")
            where.append(
                f"{server['server_type']} in {server['location']},"
                f" {server['ipv4_address']}"
                if server
                else "no server, only what a destroy keeps"
            )
        else:
            where.append("no state on this machine")
        if name in found:
            prices = Prices(api)
            where.append(
                prices.show(sum((r[3] for r in costs(prices, found[name])), Decimal(0)))
            )
        elif api:
            where.append("not in this token's project")
        print(f"  {name:16} {', '.join(where)}")
    if not states and not found:
        print("No leads" + ("." if api else " in this machine's states."))
    if not api:
        print("Set HCLOUD_TOKEN to look for leads in its Hetzner project too.")
    return 0


def networks(args: argparse.Namespace) -> int:
    """--ssh-from as the firewall takes it, one network a line."""
    for given in args.ssh_from:
        try:
            network = ipaddress.ip_network(given, strict=False)
        except ValueError:
            raise Refused(
                f"--ssh-from {given}: an IPv4 address or network, such as"
                " 203.0.113.9 or 203.0.113.0/24."
            ) from None
        if network.prefixlen == 0:
            raise Refused(
                f"--ssh-from {given} opens SSH to the whole Internet, and this command"
                " never does. Give your own address, or a network of /16 or smaller."
            )
        if network.version != 4:
            raise Refused(f"--ssh-from {given}: the server has no IPv6 address.")
        if network.prefixlen < 16:
            raise Refused(f"--ssh-from {given} is too wide: /16 or smaller.")
        print(network)
    return 0


COMMANDS = {
    "lock": lock,
    "plan": plan,
    "apply": apply,
    "plan-destroy": plan_destroy,
    "destroy": destroy,
    "where": where,
    "stopped": stopped,
    "data-release": data_release,
    "finished": finished,
    "chosen": chosen,
    "status": status,
    "address": address,
    "leads": leads,
    "networks": networks,
}


def main() -> int:
    # cloud.sh is the only caller, and gives each command what it reads.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--name")
    parser.add_argument("--dir", type=Path)
    parser.add_argument("--modules", type=Path)
    parser.add_argument("--tofu")
    parser.add_argument("--type")
    parser.add_argument("--location")
    parser.add_argument("--volume-gb", type=int)
    parser.add_argument("--listen", choices=("tailscale", "public"))
    parser.add_argument("--ssh-from", action="append")
    parser.add_argument("--ssh-public-key")
    parser.add_argument("--mode", choices=("init", "join"))
    parser.add_argument("--urls")
    parser.add_argument("--lead-name")
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--version")
    parser.add_argument("--version-text")
    parser.add_argument("--installs")
    parser.add_argument("--wrote")
    parser.add_argument("--apply")
    parser.add_argument("--propose", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--keys", nargs="+")
    parser.add_argument("--fd", type=int)
    parser.add_argument("--with-data", action="store_true")
    parser.add_argument("--tried", nargs="*", default=[])
    parser.add_argument("--answered", nargs="*", default=[])
    args = parser.parse_args()
    try:
        return COMMANDS[args.command](args)
    except Refused as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
