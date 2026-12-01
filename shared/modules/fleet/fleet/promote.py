"""``python -m fleet.promote``: this standby (or a retired lead moving back)
takes the fleet's lead role from the active lead (docs/fleet.md, "Moving
the lead"; docs/fleet-reference.md, "Moving the lead role").

Run by ``smoking-pi fleet lead promote`` in the fleet image, in the
``fleet-lead`` volume, with this lead's service stopped (so the two never
write fleet.json or the registry at once).

1. This lead's fleet.json says what it is: already ``active`` (done: the
   command only finishes its own steps), ``standby`` or ``retired`` (go
   on), anything else (refused).
2. ``POST /fleet/lead/handover`` to the active lead, over mTLS with this
   lead's client certificate. The active lead retires in one write and
   answers the final registry copy with the new lead list (epoch N+1,
   ``current`` = this lead). Sent again, the same request gets the same
   answer: a lost answer, or a crash anywhere below, is mended by running
   this again.
3. The copy is checked (this fleet, this lead active in its roster, a
   higher epoch) and imported into this lead's registry (nodes, sites,
   certificates and revocations, instances; a new store id; a seed hint
   per probe: copy from when it joined, minus FLEET_STORE_SEED_DAYS).
4. fleet.json is written last, in one atomic write: the roster and the
   list from the copy. From here this lead is the active one.

Output: sentences on stderr, one JSON object on stdout (no secret). Exit 0
promoted (or already), 1 refused or failed (the line says whether the old
lead already handed over).
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any, Callable

from . import pki, protocol, roster, settings, statefile
from . import store as store_mod
from .layout import LeadPaths, lead_paths
from .lead import open_state, read_fleet
from .standby import SNAPSHOT_MAX_BYTES, StandbyFailed, _valid_snapshot
from .transport import HttpsTransport, Tls, Transport, TransportError


def _answer(paths, fleet: dict, me: str, held: protocol.LeadEndpoints, transport: Transport,
            mine: set[str]) -> tuple[dict, str]:
    request = protocol.LeadHandoverRequest(
        protocol=protocol.PROTOCOL_MAX, protocol_min=protocol.PROTOCOL_MIN, lead_id=me,
        held_epoch=held.epoch)
    tls = Tls(root=paths.root_cert, chain=paths.lead_client, key=paths.lead_client,
              pins=tuple(held.lead_intermediates))
    body = protocol.encode_json(request).encode()
    order = [held.current] + [u for u in held.urls if u != held.current]
    tried: list[str] = []
    for url in order:
        if url.rstrip("/") in mine:
            continue
        try:
            status, data = transport.request("POST", url.rstrip("/") +
                                             protocol.LEAD_HANDOVER_PATH, body, tls)
        except TransportError as err:
            tried.append(f"{url}: {err.reason}")
            continue
        if status == 200 and len(data) <= SNAPSHOT_MAX_BYTES:
            try:
                return json.loads(data), url
            except ValueError:
                tried.append(f"{url}: not JSON")
                continue
        try:
            code = json.loads(data).get("code")
        except (ValueError, AttributeError):
            code = None
        if status == 503 and code == "unavailable":
            raise StandbyFailed(
                "busy",
                f"The lead at {url} was busy (its records were locked by another task) and "
                "could not finish the handover. It may already have retired: run "
                "'smoking-pi fleet lead promote' again (safe at every step); probes keep "
                "their data queued meanwhile.")
        if status == 401:
            raise StandbyFailed(
                "refused",
                f"{url} refused this lead: it is not a standby or retired lead of that "
                "lead's roster (removed?). Nothing changed.")
        tried.append(f"{url}: HTTP {status}" + (f" ({code})" if code else ""))
    raise StandbyFailed(
        "unreachable",
        "No lead handed over (" + "; ".join(tried or ["no other lead in the list"]) + "). "
        "Nothing changed: this Pi is still what it was. Is the active lead running and "
        "reachable from here? (Taking over from a lead that is gone is not built yet.)")


def promote(cfg: settings.Settings, paths: LeadPaths, transport: Transport,
            say: Callable[[str], None], now: Callable[[], float] = time.time) -> dict:
    fleet = read_fleet(paths)
    if not isinstance(fleet, dict):
        raise StandbyFailed("no_lead_state", "This Pi has no usable lead state: it is not a "
                            "standby of a fleet. Nothing changed.")
    me = str(fleet.get("lead_id", ""))
    try:
        leads = roster.roster_of(fleet) or []
        held = roster._held_list(fleet)
    except roster.RosterError:
        raise StandbyFailed("corrupt", "This Pi's fleet.json is unusable. Nothing "
                            "changed.") from None
    entry = next((e for e in leads if e["lead_id"] == me), None)
    if entry is None or held is None:
        raise StandbyFailed("not_standby", "This Pi is not in its fleet's roster. Nothing "
                            "changed.")
    if entry["role"] == "active" and not fleet.get("superseded"):
        return {"promoted": True, "already": True, "epoch": held.epoch,
                "urls": list(entry["urls"]), "lead_id": me}
    if entry["role"] not in ("standby", "retired") or fleet.get("superseded"):
        raise StandbyFailed("not_standby", f"This Pi's role is {entry['role']}: only a "
                            "standby, or a retired lead moving back, takes the role. Nothing "
                            "changed.")
    ca, registry, problem = open_state(paths)
    if problem is not None:
        raise StandbyFailed("ca_broken", f"This Pi's lead state is broken ({problem}). "
                            "Nothing changed.")
    pki.ensure_lead_client(paths, ca, me)
    mine = {u.rstrip("/") for u in entry["urls"]}
    data, url = _answer(paths, fleet, me, held, transport, mine)
    say(f"The lead at {url} handed over: it is retired now, and serves no probe until this "
        "Pi finishes. If anything below fails, run 'smoking-pi fleet lead promote' again.")
    try:
        new_list = protocol.decode(protocol.LeadEndpoints, data.get("lead_list"))
        new_roster = roster.roster_of({"leads": data.get("leads")}) or []
    except (protocol.ValidationError, roster.RosterError):
        raise StandbyFailed("bad_answer", "The handover's answer is not usable. The old lead "
                            "has retired: run 'smoking-pi fleet lead promote' again.") from None
    mine_now = next((e for e in new_roster if e["lead_id"] == me), None)
    if (not _valid_snapshot(data, str(fleet["fleet_id"])) or mine_now is None
            or mine_now["role"] != "active" or new_list.lead_id != me
            or new_list.epoch <= held.epoch or "handover" not in data):
        raise StandbyFailed("bad_answer", "The handover's answer does not make this Pi the "
                            "lead. The old lead may have retired: run 'smoking-pi fleet lead "
                            "promote' again.")
    seed_days = store_mod.load_config().seed_days
    count = registry.import_snapshot(data["registry"], seed_days, int(now()),
                                     skip=cfg.node_id or None)
    old_id = str(data["handover"].get("from_lead_id") or "")
    old = next((e for e in new_roster if e["lead_id"] == old_id), {})
    out = dict(fleet, leads=new_roster, lead_list=protocol.encode(new_list),
               promoted_at=protocol.now_rfc3339(), handover_from=old_id or None)
    for gone in ("superseded", "retired_at"):
        out.pop(gone, None)
    # The commit point: one atomic write. Before it this lead is what it was
    # (and running this again finishes the job); after it, the active lead.
    statefile.write_bytes(paths.fleet, (json.dumps(out, indent=1) + "\n").encode(), 0o644)
    registry.mirror_epoch(new_list.epoch, tuple(mine_now["urls"]), new_list.lead_mode)
    return {"promoted": True, "already": False, "epoch": new_list.epoch, "lead_id": me,
            "urls": list(mine_now["urls"]), "nodes": count,
            "old_lead": {"lead_id": old_id, "name": old.get("name"),
                         "urls": list(old.get("urls") or [])}}


def main(argv: list[str] | None = None, *, stdout=None, stderr=None,
         transport: Transport | None = None, paths: LeadPaths | None = None) -> int:
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr

    def say(text: str) -> None:
        print(text, file=stderr, flush=True)

    try:
        result: dict[str, Any] = promote(
            settings.load(), paths or lead_paths(),
            transport or HttpsTransport(max_body=SNAPSHOT_MAX_BYTES), say)
    except StandbyFailed as err:
        print(err.message, file=stderr)
        print(json.dumps({"promoted": False, "code": err.code}), file=stdout)
        return 1
    except Exception as err:  # never a traceback that could quote a value
        error_id = protocol.new_error_id()
        print(f"Promoting failed unexpectedly ({type(err).__name__}, error id {error_id}). "
              "Run 'smoking-pi fleet lead promote' again: every step can be repeated.",
              file=stderr)
        print(json.dumps({"promoted": False, "code": "internal"}), file=stdout)
        return 1
    print(json.dumps(result), file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
