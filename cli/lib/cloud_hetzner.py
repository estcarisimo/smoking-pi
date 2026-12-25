"""What a dedicated lead on Hetzner Cloud would create and cost, and what exists.

The internals of ``smoking-pi cloud`` (cli/lib/cloud.sh), which checks what a
person typed and calls this; never run on its own. It only looks: it sends
Hetzner's API nothing but GET, and runs only ``tofu init`` and ``tofu plan``.

The token comes in HCLOUD_TOKEN. It goes to that API and to OpenTofu's
environment, never into a file or an argument.

A lead's settings have one owner, its OpenTofu states
(CLOUD_DIR/NAME/{keep,host}/terraform.tfstate): what a person does not give is
read from there.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

ENDPOINT = "https://api.hetzner.cloud/v1"
LABEL = "managed-by=smoking-pi"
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
DEFAULTS = {
    "location": "nbg1",
    "server_type": "cx23",
    "volume_gb": 10,
    "public": False,
}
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

    def labeled(self, kind: str, name: str = "") -> list[dict]:
        """What the modules label as a lead's: of lead `name`, or of any."""
        selector = f"{LABEL},lead={name}" if name else LABEL
        return self.all(kind, label_selector=selector)

    def leads(self, name: str = "") -> dict[str, dict[str, list[dict]]]:
        """The same of every collection: lead, then collection, then resources."""
        found: dict[str, dict[str, list[dict]]] = {}
        for kind in COLLECTIONS:
            for resource in self.labeled(kind, name):
                lead = found.setdefault(
                    resource["labels"].get("lead", "?"), {k: [] for k in COLLECTIONS}
                )
                lead[kind].append(resource)
        return found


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
        #: Module, then OpenTofu's type of a resource, then its attributes.
        self.modules = {m: self._read(home / m / "terraform.tfstate") for m in MODULES}

    @staticmethod
    def _read(path: Path) -> dict[str, dict]:
        text = path.read_text() if path.exists() else ""
        if not text:
            return {}
        try:
            return {
                r["type"]: r["instances"][0]["attributes"]
                for r in json.loads(text)["resources"]
                if r["instances"]
            }
        except (ValueError, KeyError):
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
        return {str(self.get(tofu_type).get("id"))}

    def settings(self) -> dict:
        """The variables these resources were created with, as far as it holds."""
        volume, address = self.get("hcloud_volume"), self.get("hcloud_primary_ip")
        server, firewall = self.get("hcloud_server"), self.get("hcloud_firewall")
        key = self.get("hcloud_ssh_key")
        attachment = self.get("hcloud_volume_attachment")
        known: dict = {}
        # The ids that host was given, for when the state of keep is lost.
        if server:
            known |= {k: server[k] for k in ("server_type", "location")}
            if kept := server["public_net"][0]["ipv4"]:
                known["ipv4_id"] = kept
        if attachment:
            known["volume_id"] = attachment["volume_id"]
        if volume:
            known |= {
                "location": volume["location"],
                "volume_gb": volume["size"],
                "volume_id": volume["id"],
                "public": bool(address),
            }
        if address:
            known["ipv4_id"] = address["id"]
        if firewall:
            sources = {rule["port"]: rule["source_ips"] for rule in firewall["rule"]}
            known["ssh_from"] = sources.get("22", [])
            known["public"] = "8443" in sources
        if key:
            known["ssh_public_key"] = key["public_key"]
        return known


# --- OpenTofu -----------------------------------------------------------------


class Tofu:
    def __init__(self, binary: str, modules: Path, home: Path) -> None:
        self.binary, self.modules, self.home = binary, modules, home

    def _run(self, module: str, *args: str) -> subprocess.CompletedProcess:
        # Not the person's own OpenTofu settings: TF_WORKSPACE would look at
        # another state, and TF_VAR_* would answer for a variable.
        env = {k: v for k, v in os.environ.items() if not k.startswith("TF_")}
        env |= {
            "TF_DATA_DIR": str(self.home / module / "data"),
            "TF_PLUGIN_CACHE_DIR": os.environ["TF_PLUGIN_CACHE_DIR"],
        }
        return subprocess.run(
            [self.binary, f"-chdir={self.modules / module}", *args],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )

    def plan(self, module: str, settings: dict) -> dict[str, str]:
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
        # A plan writes no state, so it waits for no lock and leaves no file.
        planned = self._run(
            module,
            "plan",
            "-json",
            "-input=false",
            "-lock=false",
            *(
                f"-var={name}={value if isinstance(value, str) else json.dumps(value)}"
                for name, value in variables(module, settings).items()
            ),
        )
        events = [json.loads(line) for line in planned.stdout.splitlines()]
        if planned.returncode:
            errors = [
                f"  {e['diagnostic']['summary']}\n  {e['diagnostic']['detail']}"
                for e in events
                if e["type"] == "diagnostic" and e["diagnostic"]["severity"] == "error"
            ]
            raise Refused(
                f"OpenTofu refuses this plan ({module}):\n"
                + ("\n".join(errors) or planned.stderr.strip())
            )
        actions = {
            e["change"]["resource"]["resource_type"]: e["change"]["action"]
            for e in events
            if e["type"] == "planned_change"
        }
        return {word: actions[t] for t, word in WORDS.items() if t in actions}


def variables(module: str, settings: dict) -> dict:
    """The module's variables (shared/cloud/hetzner/*/variables.tf)."""
    public = settings["public"]
    given = {k: settings[k] for k in ("name", "location", "public")}
    if module == "keep":
        # Leaving public mode releases the address, and the plan says so.
        return given | {"volume_gb": settings["volume_gb"], "protect_ipv4": public}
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


def find(api: Hetzner, state: State, name: str) -> dict[str, list[dict]]:
    """What the project has of a lead, by collection. Empty: nothing."""
    found = api.leads(name).get(name, {})
    if state and not found:
        raise Refused(
            f'This machine has the state of a lead "{name}", and this Hetzner project'
            " has nothing of it. The token may be another project's. If the lead was"
            f" deleted in Hetzner's console, delete its state too: {state.home}"
        )
    return found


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


def plan(args: argparse.Namespace) -> int:
    api, state = Hetzner(), State(args.dir / args.name)
    given = {
        "location": args.location,
        "server_type": args.type,
        "volume_gb": args.volume_gb,
        "public": args.listen and args.listen == "public",
        "ssh_from": args.ssh_from,
        "ssh_public_key": args.ssh_public_key,
    }
    known = state.settings()
    settings = {"name": args.name} | DEFAULTS | known
    settings |= {k: v for k, v in given.items() if v is not None}
    location, public = settings["location"], settings["public"]

    found = find(api, state, args.name)
    if strangers := not_in_state(state, found):
        raise Refused(
            f'This project already has a lead "{args.name}", and this machine has no'
            f" state for: {strangers}. Creating it again would fail."
            f" See it with: smoking-pi cloud status {args.name}"
        )
    if "volume_gb" in known:
        if location != known["location"]:
            raise Refused(
                f"The lead's volume is in {known['location']}, and Hetzner does not"
                " move a volume to another location."
            )
        if settings["volume_gb"] < known["volume_gb"]:
            raise Refused(
                f"The lead's volume has {known['volume_gb']} GB, and Hetzner does not"
                " shrink one."
            )
    key = settings["ssh_public_key"].split()
    for other in api.all("ssh_keys"):
        mine = str(other["id"]) in state.ids("ssh_keys")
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
    tofu = Tofu(args.tofu, args.modules, state.home)
    changes = {module: tofu.plan(module, settings) for module in MODULES}
    server_change = changes["host"].get("server")
    new_server = server_change in ("create", "replace")
    if server_change == "update":
        for current in found["servers"]:
            if reason := obstacle(current, server):
                raise Refused(
                    f"Hetzner does not change this server to {server.name}: {reason}."
                )
    # A new server takes one from the stock, and so does another type.
    takes_one = new_server or known["server_type"] != server.name
    if takes_one and not server.available:
        raise no_stock(*asked, types, prices)

    print(
        f'Lead "{args.name}" on Hetzner, {location}'
        " (prices read now from Hetzner, without VAT)"
    )
    gigabytes = settings["volume_gb"]
    released = "kept by destroy" if public else "released by destroy"
    print_costs(
        prices,
        [
            ("server", str(server), "available" if takes_one else "", server.price),
            ("IPv4", "", released, prices.ipv4(location)),
            ("volume", f"{gigabytes} GB", "kept by destroy", prices.volume(gigabytes)),
        ],
    )
    listen = "public" if public else "tailscale"
    ssh_from = ", ".join(settings["ssh_from"])
    opened = [f"22 from {ssh_from} only"] if ssh_from else []
    opened += ["8443 from everywhere, for the probes"] if public else []
    for ports in opened or ["nothing"]:
        print(f"  open     {ports} (listen: {listen})")
    print("  SSH key  " + " ".join([key[0], f"...{key[1][-12:]}", *key[2:]]))
    upgrade = "not read or changed here. On the server: sudo smoking-pi upgrade"
    print(f"  version  {args.version_text if new_server else upgrade}")

    if not any(changes.values()):
        print("OpenTofu would change nothing. What exists at Hetzner is as asked for.")
        return 0
    print("OpenTofu would, in the lead's two states:")
    for module, actions in changes.items():
        for action in sorted(set(actions.values())):
            things = ", ".join(w for w, a in actions.items() if a == action)
            print(f"  {module}     {action:9}{things}")
    if server_change == "replace":
        print("A replaced server is a new machine. The volume stays.")
    if changes["keep"].get("IPv4") == "delete":
        print("Probes that reach the lead at its kept IPv4 will lose it.")
    print(f"Nothing was created or changed. To do it: {args.apply}")
    print("This release does not have that command yet.")
    return 0


def address(args: argparse.Namespace) -> int:
    """The public IPv4 of a lead's server, for cloud.sh to try its ports."""
    for server in Hetzner().labeled("servers", args.name):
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
    api, state = Hetzner(), State(args.dir / args.name)
    found = find(api, state, args.name)
    if not found:
        raise Refused(
            f'This Hetzner project has no lead "{args.name}", and this machine has no'
            " state of one."
        )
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
    if strangers := not_in_state(state, found):
        problems.append(
            f"This machine has no state for: {strangers}. If another machine created"
            f" the lead, copy its {state.home} here."
        )
    # A lead that was half created has no firewall or key to read these from.
    settings = {
        "name": args.name,
        **DEFAULTS,
        "ssh_from": [],
        "ssh_public_key": "ssh-ed25519 AAAA",
        **state.settings(),
    }
    tofu = Tofu(args.tofu, args.modules, state.home)
    for module in MODULES:
        # A destroyed host is not missing.
        if state.modules[module]:
            problems += [
                f"The {thing} {DIFFERS[action]}."
                for thing, action in tofu.plan(module, settings).items()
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
    found = api.leads() if api else {}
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
    "plan": plan,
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
    parser.add_argument("--version-text")
    parser.add_argument("--apply")
    parser.add_argument("--tried", nargs="*", default=[])
    parser.add_argument("--answered", nargs="*", default=[])
    args = parser.parse_args()
    try:
        return COMMANDS[args.command](args)
    except Refused as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
