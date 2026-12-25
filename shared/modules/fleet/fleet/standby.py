"""A standby lead: joining a fleet as its second lead, and keeping a copy of
the active lead's registry (docs/fleet.md, "A second lead";
docs/fleet-reference.md, "A standby lead").

``python -m fleet.standby join [--name NAME] [--wait SECONDS]`` is run by
``smoking-pi fleet lead join`` in the fleet image, in the ``fleet-lead``
service's volume, with the lead join string on stdin (never an argument)
and this host's own lead URLs in FLEET_LEAD_URLS:

1. Refuse when this host already has lead state (a lead, a standby, or an
   unfinished one), when the lead join string is not one, or when this
   host's URLs are the active lead's.
2. Fetch the root from the active lead and refuse, before sending
   anything, one whose SHA-256 is not the string's (fleet/join.py's check).
3. Make this lead's intermediate key and a request for it (the key never
   leaves this host) and send ``POST /fleet/lead/enroll`` with the token,
   again every ``retry_after`` seconds while the answer is ``pending``: a
   person approves it on the active lead, where the root key signs it.
4. ``approved``: check the intermediate (signed by the pinned root, for
   this key and this fleet), then write, in a scratch directory renamed
   into place: the root, the intermediate and its key, an empty registry,
   the server certificate for this host's URLs, a client certificate for
   the registry copy, and ``fleet.json`` with the roster (this lead as a
   standby) and the lead list. Nothing of a join that did not finish is
   kept.

Output: sentences on stderr, one JSON object on stdout without any secret.
Exit 0 joined, 1 refused or failed, 2 not a lead join string.

The serving process of a standby (fleet/lead.py) runs :func:`copy_loop`:
every SNAPSHOT_SECONDS it fetches ``GET /fleet/lead/snapshot`` from the
active lead over mTLS with its lead client certificate (pinned to the
active lead's intermediate) and keeps it in ``lead/snapshot.json`` (0600),
and takes the roster and lead list from it when they are newer.
"""

from __future__ import annotations

import json
import logging
import shutil
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from . import join as node_join
from . import pki, protocol, roster, settings, statefile
from .agent import EDITION, software_version
from .layout import LeadPaths, lead_paths
from .registry import Registry
from .transport import BadAnswer, HttpsTransport, LeadError, Tls, Transport, TransportError
from .transport import call as lead_call

log = logging.getLogger("fleet")

#: How often a standby copies the registry, and how big a copy may be.
SNAPSHOT_SECONDS = 600
SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024
#: How long `fleet lead join` waits for a person to approve, by default.
JOIN_WAIT_DEFAULT = 1800
SCRATCH_PREFIX = ".standby-"


class StandbyFailed(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 1):
        self.code, self.message, self.exit_code = code, message, exit_code
        super().__init__(code)


# ---------------------------------------------------------------------------
# Joining
# ---------------------------------------------------------------------------


def check_local(paths: LeadPaths, urls: tuple[str, ...], js) -> None:
    if paths.fleet.exists() or paths.fleet.parent.exists():
        raise StandbyFailed(
            "already_lead",
            "This host already has lead state (it leads a fleet, is a standby, or holds "
            "what a lead join left). Nothing was changed. 'smoking-pi fleet lead list' says "
            "which; a standby that should start over leaves first: 'smoking-pi fleet lead "
            "leave'.")
    if not urls:
        raise StandbyFailed("no_urls", "This host's lead URLs are not set (--url).",
                            exit_code=2)
    theirs = {u.rstrip("/") for u in js.lead_urls}
    if any(u.rstrip("/") in theirs for u in urls):
        raise StandbyFailed(
            "same_urls",
            "This host's lead URLs are the active lead's: give this host's own address "
            "(--url). Nothing was changed.", exit_code=2)


def _ask(js, transport: Transport, request, root_file: Path) -> tuple[Any, str]:
    busy: list[str] = []
    for url in js.lead_urls:
        try:
            return lead_call(transport, url, "POST", protocol.LEAD_ENROLL_PATH, request,
                             protocol.LeadEnrollResponse, Tls(root=root_file)), url
        except TransportError:
            continue
        except BadAnswer:
            raise StandbyFailed("bad_answer",
                                f"The lead at {url} answered outside the protocol: is it a "
                                "release with the standby lead? Nothing was kept.") from None
        except LeadError as err:
            if err.code in ("token_invalid", "rate_limited"):
                raise StandbyFailed(
                    "token_invalid",
                    "The active lead refused the lead join token: unknown, already used, or "
                    "expired. Ask for a new one ('smoking-pi fleet lead token' on the active "
                    "lead). Nothing was kept.") from None
            if err.code == "lead_exists":
                raise StandbyFailed(
                    "lead_exists",
                    "The active lead already has a lead with this id or one of these URLs. "
                    "Nothing was kept here; 'smoking-pi fleet lead list' on the active lead "
                    "shows its roster.") from None
            if err.code == "not_current_lead":
                raise StandbyFailed(
                    "not_current_lead",
                    f"{url} is not the fleet's active lead; the lead join string must come "
                    "from the active one. Nothing was kept.") from None
            if err.code == "bad_request":
                raise StandbyFailed("bad_request", "The active lead did not accept the "
                                    "request (see its log). Nothing was kept.") from None
            busy.append(f"{url}: {err.code}")
    return None, "; ".join(busy) or "no answer"


def _check_approved(resp, js, lead_id: str, key, root, urls) -> Any:
    if resp.fleet_id != js.fleet_id or resp.lead_id != lead_id:
        raise StandbyFailed("bad_answer", "The answer is for another fleet or lead. Nothing "
                            "was kept.")
    try:
        inter = pki.load_cert(resp.intermediate_pem or "")
    except ValueError:
        raise StandbyFailed("bad_answer", "The answer has no usable intermediate. Nothing "
                            "was kept.") from None
    ok = (pki.verify_issued_by(inter, root)
          and pki.same_public_key(inter.public_key(), key.public_key()))
    try:
        bc = inter.extensions.get_extension_for_class(x509.BasicConstraints).value
        ok = ok and bc.ca
    except x509.ExtensionNotFound:
        ok = False
    me = next((e for e in resp.leads if e.lead_id == lead_id), None)
    if (not ok or me is None or me.role != "standby"
            or me.intermediate_sha256 != pki.fingerprint(inter)
            or resp.lead_endpoints is None
            or not all(u in resp.lead_endpoints.urls for u in urls)):
        raise StandbyFailed("chain_invalid",
                            "REFUSED: the intermediate or roster the active lead sent does not "
                            "match this request. Nothing was kept here; on the active lead, "
                            "'smoking-pi fleet lead remove' this lead before trying again.")
    return inter


def _write(paths: LeadPaths, resp, js, lead_id: str, key, root, inter, urls) -> None:
    """Everything, in a scratch directory renamed into place."""
    paths.root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=paths.root))
    try:
        staged = LeadPaths(scratch)
        pki.write_public(staged.root_cert, pki.cert_pem(root).encode())
        pki.write_public(staged.intermediate_cert, pki.cert_pem(inter).encode())
        pki.write_private(staged.intermediate_key, pki.key_pem(key))
        Registry(staged.registry).create()
        ca = pki.CA(root=root, intermediate=inter, intermediate_key=key)
        pki.ensure_server_cert(staged, ca, lead_id, pki.url_hosts(urls))
        pki.ensure_lead_client(staged, ca, lead_id)
        fleet = {"fleet_id": js.fleet_id, "lead_id": lead_id,
                 "name": resp.fleet_name or "fleet", "created_at": protocol.now_rfc3339(),
                 "joined_as": "standby",
                 "leads": [protocol.encode(e) for e in resp.leads],
                 "lead_list": protocol.encode(resp.lead_endpoints)}
        statefile.write_bytes(staged.fleet, (json.dumps(fleet, indent=1) + "\n").encode(),
                              0o644)
        staged.fleet.parent.rename(paths.fleet.parent)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def join(js: protocol.LeadJoinString, cfg: settings.Settings, paths: LeadPaths,
         transport: Transport, name: str, wait: float, say: Callable[[str], None],
         clock: Callable[[], float] = time.monotonic,
         sleep: Callable[[float], None] = time.sleep) -> dict:
    urls = tuple(cfg.lead_urls)
    check_local(paths, urls, js)
    if not protocol.valid_name(name):
        raise StandbyFailed("bad_name", "--name: 1 to 64 letters, digits, spaces and "
                            ". _ - ' ( )", exit_code=2)
    try:
        _first, root = node_join.fetch_root(js, transport)
    except node_join.JoinFailed as err:
        raise StandbyFailed(err.code, err.message) from None
    lead_id = str(uuid.uuid4())
    key = pki.new_key()
    request = protocol.LeadEnrollRequest(
        protocol=protocol.PROTOCOL_MAX, protocol_min=protocol.PROTOCOL_MIN,
        join_token=js.token, fleet_id=js.fleet_id, lead_id=lead_id, lead_name=name,
        urls=urls, csr_pem=pki.intermediate_csr(js.fleet_id, lead_id, key).public_bytes(
            serialization.Encoding.PEM).decode(),
        software=protocol.Software(version=software_version(), edition=EDITION))
    paths.root.mkdir(parents=True, exist_ok=True)
    pin_dir = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX + "root-", dir=paths.root))
    try:
        root_file = pin_dir / "root.pem"
        statefile.write_bytes(root_file, pki.cert_pem(root).encode(), 0o644)
        deadline = clock() + wait
        said = False
        while True:
            resp, why = _ask(js, transport, request, root_file)
            if resp is not None and resp.state == "approved":
                break
            if resp is not None and not said:
                said = True
                say(f"Waiting for approval. On the active lead, run:\n"
                    f"  sudo smoking-pi fleet lead approve {name}\n"
                    f"(with --root-key FILE if its root key is offline), and check that it "
                    f"shows this lead's id and key:\n"
                    f"  lead id:         {lead_id}\n"
                    f"  its key SHA-256: {pki.public_key_sha256(key.public_key())}\n"
                    f"This waits up to {int(wait)} s.")
            if clock() >= deadline:
                raise StandbyFailed(
                    "not_approved" if resp is not None else "unreachable",
                    ("Nobody approved this lead in time. Nothing was kept here, and the "
                     "token is spent on this request: print a new string on the active lead "
                     "('smoking-pi fleet lead token'), then run 'smoking-pi fleet lead join' "
                     "again.") if resp is not None
                    else (f"The active lead did not answer ({why}). Nothing was kept; run "
                          "the same join again."))
            sleep(float(resp.retry_after or 10) if resp is not None else 10.0)
        inter = _check_approved(resp, js, lead_id, key, root, urls)
        _write(paths, resp, js, lead_id, key, root, inter, urls)
    finally:
        shutil.rmtree(pin_dir, ignore_errors=True)
        key = None
    return {"joined": True, "fleet_id": js.fleet_id, "lead_id": lead_id, "role": "standby",
            "epoch": resp.lead_endpoints.epoch, "active": resp.lead_endpoints.current,
            "intermediate_sha256": pki.fingerprint(inter)}


def remove_leftovers(paths: LeadPaths) -> None:
    for p in paths.root.glob(SCRATCH_PREFIX + "*"):
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)


# ---------------------------------------------------------------------------
# The registry copy
# ---------------------------------------------------------------------------


class CopyState:
    """What `fleet status` and the doctor read about the registry copy."""

    def __init__(self) -> None:
        self.state = "starting"       # starting, ok, failing, refused
        self.taken_at: str | None = None
        self.from_url: str | None = None
        self.nodes: int | None = None
        self.last_error: str | None = None
        self.failures = 0

    def facts(self) -> dict:
        return {"state": self.state, "taken_at": self.taken_at, "from": self.from_url,
                "nodes": self.nodes, "last_error": self.last_error,
                "failures": self.failures, "every_seconds": SNAPSHOT_SECONDS}


def valid_snapshot(data: Any, fleet_id: str) -> bool:
    if not isinstance(data, dict) or data.get("snapshot") != 1:
        return False
    if data.get("fleet_id") != fleet_id:
        return False
    reg = data.get("registry")
    return (isinstance(reg, dict)
            and all(isinstance(reg.get(k), list) for k in ("sites", "nodes", "certs",
                                                           "instances"))
            and isinstance(data.get("leads"), list) and isinstance(data.get("lead_list"), dict))


def _code(body: bytes) -> str | None:
    try:
        code = json.loads(body).get("code")
    except (ValueError, AttributeError):
        return None
    return code if isinstance(code, str) else None


def copy_once(paths: LeadPaths, state: roster.LeadState, fleet_id: str, ca: pki.CA,
              transport: Transport, copy: CopyState, own_urls: tuple[str, ...]) -> None:
    """Fetch the registry copy from the leads in the list (the active one
    first), keep it, and take a newer roster and list from it."""
    try:
        pki.ensure_lead_client(paths, ca, state.lead_id)
    except (OSError, ValueError) as err:
        copy.state, copy.last_error = "failing", f"client certificate ({type(err).__name__})"
        copy.failures += 1
        return
    # Its own addresses: FLEET_LEAD_URLS, and those the roster gives it (the
    # active lead may have changed them: `fleet lead addresses`), never one
    # the roster also gives to another lead. Skipping that lead as "itself"
    # would cut this lead off from it (a v2.66.0 roster entry could hold the
    # other lead's addresses); asking an address that turns out to be its
    # own costs one refused request per copy.
    mine = ({roster.url_key(u) for u in own_urls} | {
        roster.url_key(u) for e in state.roster if e["lead_id"] == state.lead_id
        for u in e["urls"]}) - roster.others_url_keys(state.roster, state.lead_id)
    tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
              pins=tuple(state.endpoints.lead_intermediates))
    order = [state.endpoints.current] + [u for u in state.endpoints.urls
                                         if u != state.endpoints.current]
    errors: list[str] = []
    for url in order:
        if roster.url_key(url) in mine:
            continue
        try:
            status, body = transport.request("GET", url.rstrip("/") +
                                             protocol.LEAD_SNAPSHOT_PATH, None, tls)
        except TransportError as err:
            errors.append(f"{url}: {err.reason}")
            continue
        if status == 403 and _code(body) == "lead_removed":
            roster.mark_removed(paths, state, state.endpoints.lead_id, protocol.now_rfc3339())
            copy.state, copy.from_url = "removed", url
            copy.last_error = (f"{url} says this lead was removed from the fleet: it takes no "
                               "role any more")
            copy.failures += 1
            return
        if status == 401:
            copy.state, copy.from_url = "refused", url
            copy.last_error = (f"{url} refused this lead's certificate: it is not a standby "
                               "of that lead's roster (removed?)")
            copy.failures += 1
            return
        if status == 413 or len(body) > SNAPSHOT_MAX_BYTES:
            errors.append(f"{url}: the copy is larger than {SNAPSHOT_MAX_BYTES >> 20} MiB, "
                          "the most a standby takes (docs/fleet-reference.md, \"A standby "
                          "lead\")")
            continue
        if status != 200:
            errors.append(f"{url}: HTTP {status}")
            continue
        try:
            data = json.loads(body)
        except ValueError:
            errors.append(f"{url}: not JSON")
            continue
        if not valid_snapshot(data, fleet_id):
            errors.append(f"{url}: not a registry copy of this fleet")
            continue
        statefile.write_bytes(paths.snapshot, json.dumps(data).encode(), 0o600)
        roster.adopt(paths, state, data["leads"], data["lead_list"])
        copy.state, copy.from_url = "ok", url
        copy.taken_at = str(data.get("taken_at") or protocol.now_rfc3339())
        copy.nodes = len(data["registry"]["nodes"])
        copy.last_error, copy.failures = None, 0
        return
    copy.state = "failing"
    copy.last_error = "; ".join(errors) or "no other lead in the list"
    copy.failures += 1


def copy_loop(paths: LeadPaths, state: roster.LeadState, fleet_id: str, ca: pki.CA,
              copy: CopyState, own_urls: tuple[str, ...], stop: threading.Event,
              transport: Transport | None = None, every: float = SNAPSHOT_SECONDS) -> None:
    """In a standby's serving process: the registry copy, every ``every``
    seconds, the first at once. Never raises."""
    transport = transport or HttpsTransport(max_body=SNAPSHOT_MAX_BYTES)
    said = None
    while True:
        try:
            # A retired lead asks too (refused until `fleet lead standby`
            # makes it a standby again on the active lead).
            if (state.role in ("standby", "retired") and state.superseded is None
                    and state.removed is None):
                copy_once(paths, state, fleet_id, ca, transport, copy, own_urls)
                if copy.state != said:
                    said = copy.state
                    (log.info if copy.state == "ok" else log.warning)(
                        "registry copy: %s%s", copy.state,
                        f" ({copy.last_error})" if copy.last_error else
                        f", {copy.nodes} node(s) from {copy.from_url}")
        except Exception as err:  # the copy must never stop the lead
            copy.state, copy.last_error = "failing", f"internal ({type(err).__name__})"
            log.warning("registry copy failed (%s)", type(err).__name__)
        if stop.wait(every):
            return


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None, *, stdin=None, stdout=None, stderr=None,
         transport: Transport | None = None, paths: LeadPaths | None = None,
         sleep: Callable[[float], None] = time.sleep) -> int:
    argv = sys.argv[1:] if argv is None else argv
    stdin, stdout, stderr = stdin or sys.stdin, stdout or sys.stdout, stderr or sys.stderr
    if not argv or argv[0] != "join":
        print("usage: python -m fleet.standby join [--name NAME] [--wait SECONDS]",
              file=stderr)
        return 2
    args = argv[1:]
    cfg = settings.load()
    name = cfg.node_name
    wait = float(JOIN_WAIT_DEFAULT)
    try:
        if "--name" in args:
            name = args[args.index("--name") + 1]
        if "--wait" in args:
            value = args[args.index("--wait") + 1]
            if not (value.isascii() and value.isdigit()) or not 10 <= int(value) <= 86400:
                raise ValueError
            wait = float(value)
    except (IndexError, ValueError):
        print("--name NAME, --wait SECONDS (10 to 86400)", file=stderr)
        return 2
    paths = paths or lead_paths()

    def say(text: str) -> None:
        print(text, file=stderr, flush=True)

    try:
        text = stdin.readline(8192).strip()
        try:
            js = protocol.LeadJoinString.parse(text)
        except protocol.ValidationError:
            raise StandbyFailed("bad_join_string",
                                "That is not a lead join string (spfleetlead1_...). Copy it "
                                "again from 'smoking-pi fleet lead token' on the active "
                                "lead.", exit_code=2) from None
        finally:
            text = ""
        remove_leftovers(paths)
        result = join(js, cfg, paths, transport or HttpsTransport(), name, wait, say,
                      sleep=sleep)
    except StandbyFailed as err:
        print(err.message, file=stderr)
        print(json.dumps({"joined": False, "code": err.code}), file=stdout)
        return err.exit_code
    except Exception as err:  # never a traceback that could quote a value
        error_id = protocol.new_error_id()
        print(f"The lead join failed unexpectedly ({type(err).__name__}, error id "
              f"{error_id}). Nothing was kept.", file=stderr)
        print(json.dumps({"joined": False, "code": "internal"}), file=stdout)
        return 1
    print(json.dumps(result), file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
