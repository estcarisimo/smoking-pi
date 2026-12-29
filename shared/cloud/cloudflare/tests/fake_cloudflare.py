"""A fake of the Cloudflare API: a test fixture. Only the tests run it.

It keeps the resources in memory, on a loopback port, and answers the calls that
provider 5.30.0 makes for this module, and the ones of cli/lib/cloud_access.py.
It follows what Cloudflare documents where a test depends on it: an application
names policies that exist, a name has one CNAME, and a tunnel with a connector is
not deleted. The answer to a new tunnel also has its secret and its token, which the
API gave before. Nobody has seen what the real API does with a tunnel that is deleted
already, or a record whose name is outside its zone. This one refuses every call for
that tunnel but GET, which has two answers (`gone`), and puts the zone's name after
the record's. It also ignores the filters of a list. It proves nothing about the
real API.

test_module.py uses it as an object. cli/tests/access.bats runs this file, and
reads the address to call from its output and every request from --log.
"""

import argparse
import base64
import contextlib
import json
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

Resource = dict[str, Any]

ACCOUNT = "0123456789abcdef0123456789abcdef"
ZONE = "fedcba9876543210fedcba9876543210"
DOMAIN = "example.com"
#: How much a page of a list has, whatever was asked for: few, so that a second
#: page is needed.
PAGE = 2
CREATED = "2026-01-01T00:00:00Z"
#: Each collection's path below /client/v4, and our word for it.
KINDS = {
    f"accounts/{ACCOUNT}/access/policies": "policies",
    f"accounts/{ACCOUNT}/access/apps": "apps",
    f"accounts/{ACCOUNT}/cfd_tunnel": "tunnels",
    f"zones/{ZONE}/dns_records": "dns_records",
}


@dataclass(frozen=True)
class Request:
    """A call that changes something: what, on which kind, and with what body."""

    method: str
    kind: str
    body: Resource


class ApiError(Exception):
    def __init__(self, status: int, code: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


NOT_FOUND = ApiError(404, 7003, "Could not route to that, or it does not exist")


def in_domain(kind: str, body: Resource) -> Resource:
    if kind != "dns_records" or f".{body['name']}".endswith(f".{DOMAIN}"):
        return body
    return body | {"name": f"{body['name']}.{DOMAIN}"}


class FakeCloudflare:
    """The API of one account with one domain. Use it as a context manager."""

    def __init__(
        self,
        token: str,
        log: Path | None = None,
        connector: Path | None = None,
        denied: tuple[str, ...] = (),
        gone: str = "deleted_at",
        failing: Path | None = None,
    ) -> None:
        self.token = token
        #: While this file exists, a connector runs the tunnel.
        self.connector = connector
        #: The kinds that the token has no permission for.
        self.denied = denied
        #: What GET answers for a deleted tunnel: "deleted_at", or "404".
        self.gone = gone
        #: While this file exists, requests fail: "STATUS METHOD PART-OF-THE-PATH".
        #: With "hold" for the status, they are carried out and not answered; with
        #: "ignore", answered and not carried out. The part may also be of the name
        #: that a program gives itself (User-Agent).
        self.failing = failing
        self.resources: dict[str, dict[str, Resource]] = {
            kind: {} for kind in KINDS.values()
        }
        self.configurations: dict[str, Resource] = {}
        self.requests: list[Request] = []
        #: Every tunnel's secret, in the forms that the API writes it.
        self.secrets: list[str] = []
        self._tokens: dict[str, str] = {}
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
                asked = f"{self.path} {self.headers.get('User-Agent')}"
                answer = {"success": True, "errors": [], "messages": []}
                with api._lock:
                    if log:
                        # With the headers of a global API key, if there are any.
                        keys = [h for h in self.headers if h.startswith("X-Auth-")]
                        with log.open("a") as lines:
                            print(self.command, self.path, *keys, file=lines)
                    try:
                        code = api.told_to_fail(self.command, asked)
                        if code == "hold" and log:
                            with log.open("a") as lines:
                                print("HELD", asked, file=lines)
                        if code == "ignore":
                            body, self.command = {}, "GET"
                        elif code not in ("", "hold"):
                            raise ApiError(int(code), 0, "The test asked for it")
                        if self.headers.get("Authorization") != f"Bearer {api.token}":
                            raise ApiError(401, 10000, "Authentication error")
                        status = 200
                        answer["result"] = api.handle(
                            self.command,
                            url.path.removeprefix("/client/v4/"),
                            body,
                        )
                    except ApiError as exc:
                        status = exc.status
                        error = {"code": exc.code, "message": str(exc)}
                        answer |= {"success": False, "errors": [error], "result": None}
                while code == "hold" == api.told_to_fail(self.command, asked):
                    time.sleep(0.05)
                if isinstance(answer["result"], list):
                    found = answer["result"]
                    page = int(parse_qs(url.query).get("page", ["1"])[0])
                    answer["result"] = found[(page - 1) * PAGE : page * PAGE]
                    answer["result_info"] = {
                        "page": page,
                        "per_page": PAGE,
                        "count": len(answer["result"]),
                        "total_count": len(found),
                    }
                payload = json.dumps(answer).encode()
                # A test may have killed who asked.
                with contextlib.suppress(ConnectionError):
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = respond

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.endpoint = f"http://127.0.0.1:{self._server.server_port}/client/v4"

    def __enter__(self) -> "FakeCloudflare":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def told_to_fail(self, method: str, path: str) -> str:
        """What `failing` has for this request."""
        if not self.failing or not self.failing.exists():
            return ""
        code, verb, part = self.failing.read_text().split() or ("", "", "")
        return code if verb == method and part in path else ""

    def only(self, kind: str) -> Resource:
        """The one resource of a kind; fails when there is not exactly one."""
        (resource,) = self.resources[kind].values()
        return resource

    def left(self) -> list[str]:
        """The kinds of which the account still has something."""
        return [
            kind
            for kind, found in self.resources.items()
            if any(not r.get("deleted_at") for r in found.values())
        ]

    def handle(self, method: str, path: str, body: Resource) -> Any:
        prefix = next((p for p in KINDS if path == p or path.startswith(p + "/")), None)
        if prefix is None:
            raise ApiError(403, 9109, "Unauthorized to access requested resource")
        kind, rest = KINDS[prefix], path.removeprefix(prefix).split("/")[1:]
        if kind in self.denied:
            raise ApiError(403, 10000, "Authentication error")
        if method != "GET":
            what = "configurations" if rest[1:] == ["configurations"] else kind
            self.requests.append(Request(method, what, body))
        match method, rest:
            case "GET", []:
                return [self.shown(kind, r) for r in self.resources[kind].values()]
            case "POST", []:
                return self.create(kind, body)
            case "GET", [ref]:
                if self.gone == "deleted_at" and ref in self.resources[kind]:
                    return self.shown(kind, self.resources[kind][ref])
                return self.shown(kind, self.find(kind, ref))
            case "PUT" | "PATCH", [ref]:
                self.find(kind, ref).update(in_domain(kind, body))
                return self.shown(kind, self.find(kind, ref))
            case "DELETE", [ref]:
                self.delete(kind, self.find(kind, ref))
                return {"id": ref}
            case "GET", [ref, "token"] if kind == "tunnels":
                self.find(kind, ref)
                return self._tokens[ref]
            case _, [ref, "configurations"] if kind == "tunnels":
                self.find(kind, ref)
                return self.configure(method, ref, body)
        raise NOT_FOUND

    def find(self, kind: str, ref: str) -> Resource:
        found = self.resources[kind].get(ref)
        if found is None or found.get("deleted_at"):
            raise NOT_FOUND
        return found

    def shown(self, kind: str, resource: Resource) -> Resource:
        """A resource as the API writes it: with what other resources say."""
        if kind == "apps":
            # The API writes out the policies that an application names.
            policies = [
                self.find("policies", p["id"]) | {"precedence": p["precedence"]}
                for p in resource["policies"]
            ]
            return resource | {"policies": policies}
        if kind == "tunnels":
            on = bool(self.connector and self.connector.exists())
            return resource | {"status": "healthy" if on else "inactive"}
        return resource

    def create(self, kind: str, body: Resource) -> Resource:
        body = in_domain(kind, body)
        for other in self.resources[kind].values():
            if other.get("deleted_at"):
                continue
            if (
                kind == "dns_records"
                and other["name"] == body["name"]
                and {other["type"], body["type"]} <= {"A", "AAAA", "CNAME"}
            ):
                raise ApiError(
                    400, 81053, "An A, AAAA, or CNAME record with that host exists"
                )
            if kind == "tunnels" and other["name"] == body["name"]:
                raise ApiError(409, 1013, "You already have a tunnel with this name")
        ref = str(uuid.uuid4())
        resource = {"id": ref, "created_at": CREATED, "updated_at": CREATED} | body
        secret: Resource = {}
        match kind:
            case "policies":
                # No session length: the API gives one only when somebody set it.
                resource = {
                    "app_count": 0,
                    "exclude": [],
                    "require": [],
                    "reusable": True,
                    "uid": ref,
                } | resource
            case "apps":
                for policy in body["policies"]:
                    self.find("policies", policy["id"])
                resource = {
                    "aud": uuid.uuid4().hex * 2,
                    "allowed_idps": [],
                    "app_launcher_visible": True,
                    "auto_redirect_to_identity": False,
                    "destinations": [{"type": "public", "uri": body["domain"]}],
                    "enable_binding_cookie": False,
                    "http_only_cookie_attribute": True,
                    "options_preflight_bypass": False,
                    "self_hosted_domains": [body["domain"]],
                    "session_duration": "24h",
                    "tags": [],
                } | resource
            case "tunnels":
                resource |= {
                    "account_tag": ACCOUNT,
                    "connections": [],
                    "conns_active_at": None,
                    "conns_inactive_at": CREATED,
                    "deleted_at": None,
                    "metadata": {},
                    "remote_config": True,
                    "tun_type": "cfd_tunnel",
                }
                secret = self.make_secret(ref)
            case "dns_records":
                resource = {
                    "created_on": CREATED,
                    "meta": {},
                    "modified_on": CREATED,
                    "proxiable": True,
                    "settings": {},
                    "tags": [],
                } | resource
        self.resources[kind][ref] = resource
        return self.shown(kind, resource) | secret

    def make_secret(self, tunnel: str) -> Resource:
        """A tunnel's secret, as the API answers a new tunnel with it."""
        secret = base64.b64encode(f"NotARealSecret{uuid.uuid4().hex}".encode()).decode()
        token = base64.b64encode(
            json.dumps({"a": ACCOUNT, "t": tunnel, "s": secret}).encode()
        ).decode()
        self._tokens[tunnel] = token
        self.secrets += [secret, token]
        file = {"AccountTag": ACCOUNT, "TunnelID": tunnel, "TunnelSecret": secret}
        return {"credentials_file": file, "token": token, "tunnel_secret": secret}

    def configure(self, method: str, tunnel: str, body: Resource) -> Resource:
        made = self.configurations.get(tunnel, {"version": 0, "config": None})
        if method == "PUT":
            config = json.loads(json.dumps(body["config"]))
            # The API writes this where nobody set it.
            for rule in config["ingress"]:
                rule.setdefault("originRequest", {})
            made = {"version": made["version"] + 1, "config": config}
            self.configurations[tunnel] = made
        elif method == "DELETE":
            self.configurations.pop(tunnel, None)
        return made | {
            "tunnel_id": tunnel,
            "account_id": ACCOUNT,
            "source": "cloudflare",
            "created_at": CREATED,
        }

    def delete(self, kind: str, resource: Resource) -> None:
        ref = resource["id"]
        match kind:
            case "tunnels":
                if self.connector and self.connector.exists():
                    raise ApiError(
                        400, 1022, "Cannot delete tunnel because it has connections"
                    )
                resource["deleted_at"] = CREATED
            case "policies":
                if any(
                    ref == p["id"]
                    for app in self.resources["apps"].values()
                    for p in app["policies"]
                ):
                    raise ApiError(409, 12131, "policy is in use")
                del self.resources[kind][ref]
            case _:
                del self.resources[kind][ref]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token", required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--connector", type=Path, metavar="FILE")
    parser.add_argument("--denied", action="append", default=[], choices=KINDS.values())
    parser.add_argument("--gone", default="deleted_at", choices=("deleted_at", "404"))
    parser.add_argument("--failing", type=Path, metavar="FILE")
    args = parser.parse_args()
    with FakeCloudflare(
        args.token,
        args.log,
        args.connector,
        tuple(args.denied),
        args.gone,
        args.failing,
    ) as fake:
        print(fake.endpoint, flush=True)
        threading.Event().wait()


if __name__ == "__main__":
    main()
