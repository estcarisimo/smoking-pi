"""A fake InfluxDB 2 that checks each call's token, for the lead's own
credential (fleet/credential.py).

It is fakeinflux.FakeInflux (buckets, writes, queries) plus users and
tokens that carry permissions, checked the way InfluxDB 2.x OSS checks them
(main-2.x, read 2026-12-08):

* a permission matches (``authz.go`` ``matchesV1``) when the action and
  type are equal and it names no org and no id (type-wide), or names the
  org only and the org is equal (org-wide), or names the id and the id is
  equal (and the org, when it names one); a ``users``/``orgs`` permission
  that names an org never matches;
* a token's permission set is exactly its permissions (``auth.go``
  ``PermissionSet``): nothing implicit;
* creating a token (``authorization/middleware_auth.go``) needs write on
  the org's authorizations, write on its owner's user, and every
  permission it grants (``VerifyPermissions``); a ``users``/``orgs``
  permission with an id and an org is refused, as is a bucket id that
  does not exist; with no ``userID`` it is the caller's;
* deleting one needs write on it (the org's authorizations do) and write
  on its owner's user; listing drops those the caller cannot read, or
  whose owner it cannot read (``authorize_find.go``);
* buckets (``tenant/middleware_bucket_auth.go``): create and delete need
  write, update needs write and read, find drops those it cannot read; the
  org lookup needs read on that org (``middleware_org_auth.go``); setting a
  user's password needs write on that user (``middleware_user_auth.go``).

* sessions (``session/service.go``, ``http/authentication_middleware.go``):
  a sign-in with the user's password opens one; its permissions are
  rebuilt on every request from the user's tokens (and its own user), so
  they follow the user to a new token; a password change ends no session;
  every request, by session or token, is refused 403 when its user no
  longer exists or is inactive.

What the source did not settle is assumed here and listed in the PR's
staging recipe: ``/api/v2/me`` and ``/api/v2/users?name=`` need read on the
user, creating a user needs type-wide write on users, a Flux query needs
read on the buckets of the org. A refusal is 401 (``EUnauthorized``).
"""

from __future__ import annotations

import json
import secrets
from urllib.parse import parse_qs, urlsplit

from fakeinflux import ADMIN_TOKEN, ORG_ID, FakeInflux, _go

from fleet.influx import Answer, InfluxUnreachable

ADMIN_USER = "00000000000a0001"
DENIED = Answer(401, b'{"code":"unauthorized","message":"unauthorized access"}')


def perm(action, type_, id_=None, org=None) -> tuple:
    return (action, type_, id_, org)


def matches(held: tuple, want: tuple) -> bool:
    h_action, h_type, h_id, h_org = held
    w_action, w_type, w_id, w_org = want
    if h_action != w_action or h_type != w_type:
        return False
    if h_org is None and h_id is None:
        return True
    if h_id is None:
        return h_org == w_org
    if h_org is not None and h_type in ("users", "orgs"):
        return False
    if h_id != w_id:
        return False
    return h_org is None or h_org == w_org


def key_of(p: dict) -> tuple:
    r = p.get("resource") or {}
    return (p.get("action"), r.get("type"), r.get("id") or None, r.get("orgID") or None)


class AuthInflux(FakeInflux):
    """FakeInflux whose every call names its token: ``sender(token)``."""

    TYPES = ("authorizations", "buckets", "dashboards", "orgs", "sources", "tasks",
             "telegrafs", "users", "variables", "scrapers", "secrets", "labels", "views",
             "documents", "notificationRules", "notificationEndpoints", "checks",
             "dbrp", "notebooks", "annotations", "remotes", "replications")

    def __init__(self):
        super().__init__()
        self.users = {ADMIN_USER: "admin"}
        # The operator token: every action on every type, no org, no id.
        self.auths["00000000000b0001"] = {
            "token": ADMIN_TOKEN, "user_id": ADMIN_USER, "org_id": ORG_ID,
            "description": "admin's Token", "status": "active", "bucket": None,
            "perms": [perm(a, t) for t in self.TYPES for a in ("read", "write")]}
        self.passwords: dict[str, str] = {}
        #: session id -> user id (sessions live until the user is gone).
        self.sessions: dict[str, str] = {}

    # -- helpers ---------------------------------------------------------------

    def holder(self, token: str) -> dict | None:
        """The authorization a request acts as: a token's, or a session's
        (``session:<id>``), its permissions those of every token of the
        user plus its own user. None: unknown (401)."""
        if token.startswith("session:"):
            uid = self.sessions.get(token[len("session:"):])
            if uid is None:
                return None
            perms = [p for a in self.auths.values() if a["user_id"] == uid
                     for p in a["perms"]]
            perms += [perm("read", "users", uid), perm("write", "users", uid)]
            return {"token": token, "user_id": uid, "org_id": ORG_ID, "perms": perms,
                    "status": "active", "description": "session", "bucket": None}
        return next((a for a in self.auths.values()
                     if a["token"] == token and a.get("status") == "active"), None)

    def signin(self, name: str, password: str) -> str | None:
        """``POST /api/v2/signin``: a session credential, or None (401)."""
        uid = next((u for u, n in self.users.items() if n == name), None)
        if uid is None or not password or self.passwords.get(uid) != password:
            return None
        sid = secrets.token_hex(8)
        self.sessions[sid] = uid
        return "session:" + sid

    @staticmethod
    def allowed(auth: dict, want: tuple) -> bool:
        return any(matches(h, want) for h in auth["perms"])

    def add_token(self, user_id: str, perms: list[tuple], description: str,
                  bucket: str | None = None) -> tuple[str, str]:
        aid = self.new_id()
        token = "tk_" + secrets.token_urlsafe(24)
        self.auths[aid] = {"token": token, "user_id": user_id, "org_id": ORG_ID,
                           "description": description, "status": "active",
                           "bucket": bucket, "perms": list(perms)}
        return aid, token

    def sender(self, token: str):
        def send(method, path, body):
            return self.call(token, method, path, body)
        return send

    def send(self, method, path, body):  # the parent's tests call it bare
        return self.call(ADMIN_TOKEN, method, path, body)

    # -- the API -----------------------------------------------------------------

    def call(self, token: str, method: str, path: str, body) -> Answer:
        if self.down:
            raise InfluxUnreachable()
        a = self.holder(token)
        if a is None:
            self.calls.append((method, path))
            return DENIED
        if a["user_id"] not in self.users:
            # The authentication middleware: the user is looked up on
            # every request, a deleted one refused (InactiveUserError).
            self.calls.append((method, path))
            return Answer(403, b'{"code":"forbidden","message":"user is inactive"}')
        url = urlsplit(path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        p = url.path
        ok = lambda want: self.allowed(a, want)  # noqa: E731

        if method == "GET" and p == "/api/v2/me":
            self.calls.append((method, path))
            if not ok(perm("read", "users", a["user_id"])):
                return DENIED
            return Answer(200, json.dumps({"id": a["user_id"],
                                           "name": self.users[a["user_id"]]}).encode())
        if method == "GET" and p == "/api/v2/users":
            self.calls.append((method, path))
            items = [{"id": uid, "name": name} for uid, name in self.users.items()
                     if ("name" not in q or name == q["name"])
                     and ok(perm("read", "users", uid))]
            if "name" not in q:
                return Answer(200, json.dumps({"users": _go(items)}).encode())
            return Answer(200 if items else 404, json.dumps({"users": _go(items)}).encode())
        if method in ("GET", "PATCH", "DELETE") and p.startswith("/api/v2/users/") \
                and p.count("/") == 4:
            self.calls.append((method, path))
            uid = p.rsplit("/", 1)[1]
            need = [perm("read", "users", uid)] if method == "GET" \
                else [perm("write", "users", uid)]
            if method == "PATCH":
                need.append(perm("read", "users", uid))
            if not all(ok(w) for w in need):
                return DENIED
            if uid not in self.users:
                return Answer(404, b"{}")
            if method == "GET":
                return Answer(200, json.dumps({"id": uid, "name": self.users[uid]}).encode())
            if method == "DELETE":
                # The user, its password and mappings; NOT its tokens or
                # sessions (tenant/storage_user.go): those are refused from
                # now on by the per-request user check above.
                del self.users[uid]
                self.passwords.pop(uid, None)
                return Answer(204, b"")
            if any(n == body.get("name") for u, n in self.users.items() if u != uid):
                return Answer(422, b'{"code":"conflict"}')
            self.users[uid] = body["name"]
            return Answer(200, json.dumps({"id": uid, "name": body["name"]}).encode())
        if method == "POST" and p == "/api/v2/users":
            self.calls.append((method, path))
            if not ok(perm("write", "users")):
                return DENIED
            if body["name"] in self.users.values():
                return Answer(422, b'{"code":"conflict"}')
            uid = self.new_id()
            self.users[uid] = body["name"]
            return Answer(201, json.dumps({"id": uid, "name": body["name"]}).encode())
        if method == "POST" and p.startswith("/api/v2/users/") and p.endswith("/password"):
            self.calls.append((method, path))
            uid = p.split("/")[4]
            if not ok(perm("write", "users", uid)):
                return DENIED
            self.passwords[uid] = body.get("password", "")
            return Answer(204, b"")
        if method == "GET" and p == "/api/v2/orgs":
            if not ok(perm("read", "orgs", ORG_ID)):
                self.calls.append((method, path))
                return Answer(404, json.dumps({"orgs": None}).encode())
            return super().send(method, path, body)
        if p == "/api/v2/buckets" and method == "GET":
            answer = super().send(method, path, body)
            data = json.loads(answer.body)
            kept = [b for b in data.get("buckets") or []
                    if ok(perm("read", "buckets", b["id"], ORG_ID))]
            return Answer(200, json.dumps({"buckets": _go(kept)}).encode())
        if p == "/api/v2/buckets" and method == "POST":
            if not ok(perm("write", "buckets", None, body.get("orgID"))):
                self.calls.append((method, path))
                return DENIED
            return super().send(method, path, body)
        if p.startswith("/api/v2/buckets/"):
            bid = p.rsplit("/", 1)[1]
            need = [perm("write", "buckets", bid, ORG_ID)]
            if method == "PATCH":
                need.append(perm("read", "buckets", bid, ORG_ID))
            if not all(ok(w) for w in need):
                self.calls.append((method, path))
                return DENIED
            return super().send(method, path, body)
        if method == "POST" and p == "/api/v2/write":
            found = self.bucket_named(q.get("bucket", ""))
            if found and not ok(perm("write", "buckets", found[0], ORG_ID)):
                self.calls.append((method, path))
                return DENIED
            return super().send(method, path, body)
        if method == "POST" and p == "/api/v2/query":
            if not ok(perm("read", "buckets", None, ORG_ID)):
                self.calls.append((method, path))
                return DENIED
            return super().send(method, path, body)
        if method == "POST" and p == "/api/v2/authorizations":
            self.calls.append((method, path))
            org = body.get("orgID")
            owner = body.get("userID") or a["user_id"]
            wanted = [key_of(x) for x in body.get("permissions") or []]
            if not ok(perm("write", "authorizations", None, org)) \
                    or not ok(perm("write", "users", owner)):
                return DENIED
            for w in wanted:
                if w[1] in ("users", "orgs") and w[2] and w[3]:
                    return Answer(400, b'{"code":"invalid"}')
                if w[1] == "buckets" and w[2] and w[3] and w[2] not in self.buckets:
                    return Answer(400, b'{"code":"invalid"}')
                if not ok(w):
                    return DENIED
                if w[2] and w[3] is None and not any(
                        h[3] is None and matches(h, w) for h in a["perms"]):
                    return DENIED
            bucket = next((w[2] for w in wanted if w[1] == "buckets" and w[0] == "write"
                           and w[2]), None)
            aid, tok = self.add_token(owner, wanted, body.get("description", ""), bucket)
            return Answer(201, json.dumps({"id": aid, "token": tok,
                                           "userID": owner}).encode())
        if method == "GET" and p == "/api/v2/authorizations":
            self.calls.append((method, path))
            items = []
            for aid, x in self.auths.items():
                if ok(perm("read", "authorizations", aid, x["org_id"])) \
                        and ok(perm("read", "users", x["user_id"])):
                    items.append({"id": aid, "description": x["description"],
                                  "userID": x["user_id"], "orgID": x["org_id"],
                                  "status": x["status"], "token": "",
                                  "permissions": [
                                      {"action": h[0], "resource": {
                                          k: v for k, v in (("type", h[1]), ("id", h[2]),
                                                            ("orgID", h[3])) if v}}
                                      for h in x["perms"]]})
            return Answer(200, json.dumps({"authorizations": _go(items)}).encode())
        if method == "DELETE" and p.startswith("/api/v2/authorizations/"):
            self.calls.append((method, path))
            aid = p.rsplit("/", 1)[1]
            x = self.auths.get(aid)
            if x is None:
                return Answer(404, b"{}")
            if not ok(perm("write", "authorizations", aid, x["org_id"])) \
                    or not ok(perm("write", "users", x["user_id"])):
                return DENIED
            del self.auths[aid]
            return Answer(204, b"")
        self.calls.append((method, path))
        return Answer(404, b"{}")
