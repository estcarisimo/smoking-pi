"""A fake of the Hetzner Cloud API: a test fixture. Only the tests run it.

It keeps the resources in memory, on a loopback port, and answers the calls
that provider 1.72.0 makes for these modules. It follows Hetzner's documented
rules where a test depends on one: names and SSH keys are unique in a
project, a server names keys that exist, a protected resource is not deleted,
an address made with the server goes away with it, a deleted server lets go of
its volume, and a volume does not shrink. It proves nothing about the real API.

test_modules.py uses it as an object. cli/tests/cloud.bats runs this file, and
reads the address to call from its output and every request from --log.
"""

import argparse
import copy
import itertools
import json
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

Resource = dict[str, Any]

CREATED = "2026-01-01T00:00:00+00:00"
LOCATION = {
    "id": 2,
    "name": "nbg1",
    "description": "",
    "country": "DE",
    "city": "",
    "latitude": 0,
    "longitude": 0,
    "network_zone": "eu-central",
}


def price(net: str) -> Resource:
    """A price as the API writes one, with 19% VAT."""
    return {"net": f"{net}000000", "gross": f"{Decimal(net) * Decimal('1.19'):.10f}"}


def server_type(
    id: int,
    name: str,
    architecture: str,
    size: tuple[int, int, int],
    net: dict[str, str],
    storage: str = "local",
) -> Resource:
    """`net` is the monthly price in each location that has the type."""
    cores, memory, disk = size
    return {
        "id": id,
        "name": name,
        "description": "",
        "cores": cores,
        "memory": float(memory),
        "disk": disk,
        "prices": [
            {"location": location, "price_monthly": price(monthly)}
            for location, monthly in net.items()
        ],
        "storage_type": storage,
        "cpu_type": "shared",
        "architecture": architecture,
        "locations": [
            {"id": 2, "name": location, "deprecation": None, "available": True}
            for location in net
        ],
    }


# Invented prices, no two alike, so that a test sees which one was read.
SERVER_TYPES = [
    server_type(21, "cx13", "x86", (1, 2, 20), {"nbg1": "3.1000"}),
    server_type(22, "cx23", "x86", (2, 4, 40), {"nbg1": "5.4900", "hel1": "5.7900"}),
    server_type(23, "cax11", "arm", (2, 4, 40), {"nbg1": "5.9900"}),
    server_type(24, "cx33", "x86", (4, 8, 80), {"nbg1": "8.4900"}),
    server_type(25, "cx13-net", "x86", (1, 2, 40), {"nbg1": "3.9000"}, "network"),
]
PRICING = {
    "currency": "EUR",
    "vat_rate": "19.000000",
    "primary_ips": [
        {
            "type": kind,
            "prices": [
                {"location": location, "price_monthly": price(net)}
                for location in ("nbg1", "hel1")
            ],
        }
        for kind, net in (("ipv6", "0.0000"), ("ipv4", "0.5000"))
    ],
    "volume": {"price_per_gb_month": price("0.0572")},
    "server_types": [
        {"id": t["id"], "name": t["name"], "prices": t["prices"]} for t in SERVER_TYPES
    ],
}
IMAGE = {
    "id": 9,
    "type": "system",
    "status": "available",
    "name": "ubuntu-24.04",
    "description": "",
    "image_size": None,
    "disk_size": 5,
    "created": CREATED,
    "created_from": None,
    "bound_to": None,
    "os_flavor": "ubuntu",
    "os_version": "24.04",
    "rapid_deploy": True,
    "protection": {"delete": False},
    "deprecated": None,
    "labels": {},
    "architecture": "x86",
}
CATALOG = {"locations": [LOCATION], "server_types": SERVER_TYPES, "images": [IMAGE]}


@dataclass(frozen=True)
class Request:
    """A call that changes something, as the provider sent it."""

    method: str
    path: str
    body: Resource


class ApiError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def action(command: str) -> Resource:
    return {
        "id": 1,
        "command": command,
        "status": "success",
        "progress": 100,
        "started": CREATED,
        "finished": CREATED,
        "resources": [],
        "error": None,
    }


def listing(kind: str, items: list[Resource], page: int, per_page: int) -> Resource:
    last = max(1, -(-len(items) // per_page))
    pagination = {
        "page": page,
        "per_page": per_page,
        "previous_page": page - 1 if page > 1 else None,
        "next_page": page + 1 if page < last else None,
        "last_page": last,
        "total_entries": len(items),
    }
    start = (page - 1) * per_page
    return {kind: items[start : start + per_page], "meta": {"pagination": pagination}}


def selected(resource: Resource, selector: str) -> bool:
    """Whether a resource has the labels of a `key=value,key=value` selector."""
    wanted = [term.partition("=") for term in selector.split(",") if term]
    return all(resource["labels"].get(key) == value for key, _, value in wanted)


class FakeHetzner:
    """The API of one project. Use it as a context manager."""

    def __init__(
        self,
        token: str,
        log: Path | None = None,
        sold_out: tuple[str, ...] = (),
        max_per_page: int = 50,
        hold_detach: Path | None = None,
    ) -> None:
        self.token = token
        self.max_per_page = max_per_page
        self.catalog = copy.deepcopy(CATALOG)
        for server_type in self.catalog["server_types"]:
            for location in server_type["locations"]:
                location["available"] = server_type["name"] not in sold_out
        self.resources: dict[str, dict[int, Resource]] = {
            kind: {}
            for kind in ("volumes", "primary_ips", "ssh_keys", "firewalls", "servers")
        }
        self.requests: list[Request] = []
        # Each kind has its own, because OpenTofu creates several at once, in no
        # order that a test could know.
        self._ids = {
            "volumes": itertools.count(101),
            "primary_ips": itertools.count(102),
            "ssh_keys": itertools.count(301),
            "firewalls": itertools.count(401),
            "servers": itertools.count(501),
        }
        self._lock = threading.Lock()

        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def respond(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                url = urlparse(self.path)
                if log:
                    with api._lock, log.open("a") as lines:
                        lines.write(f"{self.command} {self.path}\n")
                try:
                    if self.headers.get("Authorization") != f"Bearer {api.token}":
                        raise ApiError(401, "unauthorized")
                    with api._lock:
                        status, answer = api.handle(
                            self.command, url.path, parse_qs(url.query), body
                        )
                except ApiError as exc:
                    status = exc.status
                    answer = {"error": {"code": exc.code, "message": exc.code}}
                if hold_detach and url.path.endswith("/actions/detach"):
                    while hold_detach.exists():
                        time.sleep(0.05)
                payload = b"" if answer is None else json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PUT = do_DELETE = respond

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.endpoint = f"http://127.0.0.1:{self._server.server_port}/v1"

    def __enter__(self) -> "FakeHetzner":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def only(self, kind: str) -> Resource:
        """The one resource of a kind; fails when there is not exactly one."""
        (resource,) = self.resources[kind].values()
        return resource

    def handle(
        self, method: str, path: str, query: dict[str, list[str]], body: Resource
    ) -> tuple[int, Resource | None]:
        if method != "GET":
            self.requests.append(Request(method, path, body))
        kind, *rest = path.removeprefix("/v1/").split("/")

        def page_of(items: list[Resource]) -> Resource:
            per_page = min(int(query.get("per_page", ["25"])[0]), self.max_per_page)
            return listing(kind, items, int(query.get("page", ["1"])[0]), per_page)

        if kind == "actions":
            return 200, page_of([action("any")])
        if kind == "pricing":
            return 200, {"pricing": PRICING}
        if kind in self.catalog:
            items = self.catalog[kind]
            if rest:
                return 200, {
                    kind.removesuffix("s"): next(
                        i for i in items if rest[0] in (str(i["id"]), i["name"])
                    )
                }
            names = query.get("name")
            return 200, page_of([i for i in items if not names or i["name"] in names])
        if kind not in self.resources:
            raise ApiError(404, "not_found")

        match method, rest:
            case "GET", []:
                names = query.get("name")
                selector = query.get("label_selector", [""])[0]
                return 200, page_of(
                    [
                        r
                        for r in self.resources[kind].values()
                        if (not names or r["name"] in names) and selected(r, selector)
                    ]
                )
            case "POST", []:
                return 201, self.create(kind, body)
            case "GET", [ref]:
                return 200, {kind.removesuffix("s"): self.find(kind, ref)}
            case "PUT", [ref]:
                self.find(kind, ref).update(body)
                return 200, {kind.removesuffix("s"): self.find(kind, ref)}
            case "DELETE", [ref]:
                self.delete(kind, self.find(kind, ref))
                if kind == "servers":
                    return 200, {"action": action("delete_server")}
                return 204, None
            case "POST", [ref, "actions", command]:
                self.act(self.find(kind, ref), command, body)
                return 201, {"action": action(command), "actions": [action(command)]}
        raise ApiError(404, "not_found")

    def find(self, kind: str, ref: str) -> Resource:
        try:
            return self.resources[kind][int(ref)]
        except KeyError:
            raise ApiError(404, "not_found") from None

    def add(self, kind: str, name: str, labels: Resource, **fields: Any) -> Resource:
        resource = {
            "id": next(self._ids[kind]),
            "name": name,
            "labels": labels,
            "created": CREATED,
            "protection": {"delete": False, "rebuild": False},
            **fields,
        }
        self.resources[kind][resource["id"]] = resource
        return resource

    def add_address(self, name: str, labels: Resource, auto_delete: bool) -> Resource:
        address = self.add(
            "primary_ips",
            name,
            labels,
            type="ipv4",
            assignee_id=None,
            assignee_type="server",
            auto_delete=auto_delete,
            blocked=False,
            dns_ptr=[],
            location=LOCATION,
        )
        # The id makes it a different address each time one is created.
        address["ip"] = f"203.0.113.{address['id']}"
        return address

    def create(self, kind: str, body: Resource) -> Resource:
        name, labels = body["name"], body.get("labels") or {}
        for other in self.resources[kind].values():
            same_key = kind == "ssh_keys" and other["public_key"] == body["public_key"]
            if other["name"] == name or same_key:
                raise ApiError(409, "uniqueness_error")
        answer: Resource = {"action": action("create"), "next_actions": []}
        match kind:
            case "volumes":
                resource = self.add(
                    kind,
                    name,
                    labels,
                    size=body["size"],
                    format=body.get("format"),
                    server=None,
                    location=LOCATION,
                    status="available",
                )
                resource["linux_device"] = (
                    f"/dev/disk/by-id/scsi-0HC_Volume_{resource['id']}"
                )
            case "primary_ips":
                resource = self.add_address(name, labels, body["auto_delete"])
            case "ssh_keys":
                resource = self.add(
                    kind, name, labels, public_key=body["public_key"], fingerprint="00"
                )
            case "firewalls":
                resource = self.add(
                    kind, name, labels, rules=body.get("rules") or [], applied_to=[]
                )
                answer = {"actions": []}
            case "servers":
                resource = self.create_server(name, labels, body)
                answer["root_password"] = None
        return {kind.removesuffix("s"): resource, **answer}

    def create_server(self, name: str, labels: Resource, body: Resource) -> Resource:
        for key in body.get("ssh_keys") or []:
            self.find("ssh_keys", key)
        kept = body["public_net"].get("ipv4")
        address = (
            self.find("primary_ips", kept)
            if kept
            else self.add_address(f"{name}-auto", {}, auto_delete=True)
        )
        server = self.add(
            "servers",
            name,
            labels,
            status="running",
            public_net={
                "ipv4": {
                    "id": address["id"],
                    "ip": address["ip"],
                    "blocked": False,
                    "dns_ptr": "",
                },
                "ipv6": None,
                "floating_ips": [],
                "firewalls": [
                    {"id": f["firewall"], "status": "applied"}
                    for f in body.get("firewalls") or []
                ],
            },
            private_net=[],
            server_type=self.server_type(body["server_type"]),
            location=LOCATION,
            image=IMAGE,
            iso=None,
            rescue_enabled=False,
            locked=False,
            backup_window=None,
            outgoing_traffic=0,
            ingoing_traffic=0,
            included_traffic=1,
            volumes=[],
            load_balancers=[],
            placement_group=None,
        )
        server["primary_disk_size"] = server["server_type"]["disk"]
        address["assignee_id"] = server["id"]
        return server

    def server_type(self, ref: str) -> Resource:
        return next(
            t
            for t in self.catalog["server_types"]
            if str(ref) in (t["name"], str(t["id"]))
        )

    def change_type(self, server: Resource, body: Resource) -> None:
        old, new = server["server_type"], self.server_type(body["server_type"])
        if server["status"] != "off":
            raise ApiError(422, "server_not_stopped")
        if (
            any(old[same] != new[same] for same in ("architecture", "storage_type"))
            or new["disk"] < server["primary_disk_size"]
        ):
            raise ApiError(422, "invalid_server_type")
        server["server_type"] = new
        if body["upgrade_disk"]:
            server["primary_disk_size"] = new["disk"]
        server["status"] = "running"

    def delete(self, kind: str, resource: Resource) -> None:
        if resource["protection"]["delete"]:
            raise ApiError(423, "protected")
        if resource.get("locked"):
            raise ApiError(423, "locked")
        if kind == "volumes" and resource["server"] is not None:
            raise ApiError(423, "locked")
        del self.resources[kind][resource["id"]]
        if kind != "servers":
            return
        for volume in self.resources["volumes"].values():
            if volume["server"] == resource["id"]:
                volume["server"] = None
        for address in list(self.resources["primary_ips"].values()):
            if address["assignee_id"] == resource["id"]:
                address["assignee_id"] = None
                if address["auto_delete"]:
                    del self.resources["primary_ips"][address["id"]]

    def act(self, resource: Resource, command: str, body: Resource) -> None:
        if resource.get("locked"):
            raise ApiError(423, "locked")
        match command:
            case "change_protection":
                resource["protection"]["delete"] = body["delete"]
            case "attach":
                resource["server"] = body["server"]
            case "detach":
                resource["server"] = None
            case "set_rules":
                resource["rules"] = body["rules"]
            case "apply_to_resources":
                for to in body["apply_to"]:
                    server = self.find("servers", to["server"]["id"])
                    server["public_net"]["firewalls"].append(
                        {"id": resource["id"], "status": "applied"}
                    )
            case "poweroff":
                resource["status"] = "off"
            case "poweron":
                resource["status"] = "running"
            case "change_type":
                self.change_type(resource, body)
            case "resize":
                if body["size"] < resource["size"]:
                    raise ApiError(422, "unprocessable_entity")
                resource["size"] = body["size"]
            case _:
                raise ApiError(404, "not_found")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token", required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--sold-out", action="append", default=[], metavar="TYPE")
    parser.add_argument("--max-per-page", type=int, default=50)
    parser.add_argument(
        "--hold-detach", type=Path, metavar="FILE", help="answer once FILE is gone"
    )
    args = parser.parse_args()
    with FakeHetzner(
        args.token,
        args.log,
        tuple(args.sold_out),
        args.max_per_page,
        args.hold_detach,
    ) as fake:
        print(fake.endpoint, flush=True)
        threading.Event().wait()


if __name__ == "__main__":
    main()
