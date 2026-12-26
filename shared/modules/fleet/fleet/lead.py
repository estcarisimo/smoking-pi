"""The lead (profile ``fleet-lead``): ``python -m fleet.lead``.

With a fleet initialized here (``smoking-pi fleet init``) and lead URLs
set, it serves the protocol over HTTPS (:mod:`fleet.service`, served by
:mod:`fleet.server`). Otherwise it says why not, writes its status and
idles, as before: no port, no network call.

States: ``no_fleet`` (nothing initialized: idle), ``state_corrupt``
(fleet.json unreadable: idle, and `fleet init` will not create a fleet over
it), ``ca_broken`` (the CA or the registry is missing or inconsistent:
idle), ``no_urls`` (FLEET_LEAD_URLS empty: nodes could not be told where
the lead is, and the server certificate would name nothing: idle),
``serving``.

The store (:mod:`fleet.store`) is part of a serving lead, never a reason
not to serve: a lead whose InfluxDB is down, unset, or ClickHouse enrolls
and heartbeats nodes as before, answers ``store: null``, and says why in
its status (``lead.store``).
"""

from __future__ import annotations

import dataclasses

import logging
import os
import sqlite3
import sys
import threading
import time

from . import differences, pki, protocol, roster, runner, settings, statefile, status
from . import store as store_mod
from .directory import Directory
from .layout import LeadPaths, lead_paths
from .protocol import valid_uuid
from .registry import (REGISTRY_PROBLEMS, Registry, RegistryError, RegistryMissing,
                       RegistryUnreadable, keeps_history)

log = logging.getLogger("fleet")

STATES = ("no_fleet", "state_corrupt", "ca_broken", "no_urls", "serving")

#: How often the serving lead checks its server certificate (it re-issues
#: it SERVER_RENEW_DAYS before expiry, or when FLEET_LEAD_URLS changed).
SERVER_CERT_CHECK_SECONDS = 3600


def read_fleet(paths: LeadPaths) -> dict | str:
    """fleet.json as a dict, statefile.ABSENT, or statefile.CORRUPT (also
    when it lacks a valid fleet_id)."""
    read = statefile.read_object(paths.fleet)
    if read == statefile.ABSENT:
        return read
    if read == statefile.CORRUPT or not valid_uuid(str(read.get("fleet_id", ""))):
        return statefile.CORRUPT
    return read


def open_state(paths: LeadPaths) -> tuple[pki.CA | None, Registry | None, str | None]:
    """(CA, registry, None) when both load, else (None, None, a literal
    sentence). The sentence is chosen by the exception's type from the
    modules' tables, never built from the exception object."""
    try:
        ca = pki.load(paths)
    except pki.CAMissing:
        return None, None, pki.CA_PROBLEMS[pki.CAMissing]
    except pki.CANotChained:
        return None, None, pki.CA_PROBLEMS[pki.CANotChained]
    except pki.CAKeyMismatch:
        return None, None, pki.CA_PROBLEMS[pki.CAKeyMismatch]
    except pki.CAError:
        return None, None, pki.CA_PROBLEMS[pki.RootKeyBroken]
    registry = Registry(paths.registry)
    try:
        registry.check()
        # Schema 1 (before the store) gains the store's tables in place.
        registry.migrate()
    except RegistryMissing:
        return None, None, REGISTRY_PROBLEMS[RegistryMissing]
    except (RegistryError, sqlite3.DatabaseError):
        return None, None, REGISTRY_PROBLEMS[RegistryUnreadable]
    return ca, registry, None


def make_store(cfg: settings.Settings, ca: pki.CA, registry: Registry,
               env: dict | None = None) -> store_mod.Store:
    """The store of this lead, from the environment (the stack's InfluxDB
    settings, FLEET_STORE_*). The lead's own node id is set when it also
    measures (FLEET_LEAD_MODE=node): its data is its local bucket. Its own
    node id is passed in every mode: never given a store here."""
    scfg = store_mod.load_config(env)
    return store_mod.Store(
        scfg, registry, root_pem=pki.cert_pem(ca.root),
        url=store_mod.store_url(cfg.lead_urls[0]) if cfg.lead_urls else "",
        lead_node_id=cfg.node_id if cfg.lead_mode == "node" and cfg.has_identity else None,
        own_node_id=cfg.node_id if cfg.has_identity else None)


def lead_facts(paths: LeadPaths, ca: pki.CA | None, registry: Registry | None,
               store: store_mod.Store | None = None,
               lead_state: roster.LeadState | None = None, copy=None) -> dict:
    """The non-secret facts `fleet status` shows about this lead."""
    out: dict = {}
    if copy is not None and (lead_state is None
                             or lead_state.role in ("standby", "retired")):
        # A standby's copy of the active lead's registry (fleet/standby.py).
        out["copy"] = copy.facts()
    if lead_state is not None and registry is not None and lead_state.serving:
        try:
            done = {r["lead_id"]: r.get("snapshot_at") for r in registry.lead_requests()
                    if r["state"] == "done"}
        except Exception:  # a locked registry must not stop the status
            done = {}
        out["standbys"] = [
            {**roster.lead_about(e),
             "copied_at": pki.rfc3339(_utc(done[e["lead_id"]]))
             if done.get(e["lead_id"]) else None}
            for e in lead_state.roster if e["role"] == "standby"]
    if store is not None:
        out["store"] = store.facts()
        if (lead_state is not None and not lead_state.serving
                and lead_state.role != "retired" and store.configured):
            # Only a serving lead asks its store (housekeeping; a retired one
            # too, to delete the write tokens it closed): a standby never
            # does, so the store's own "not asked yet" would read as a fault.
            if lead_state.superseded:
                why = ("this lead was replaced (a probe reported a newer lead list from "
                       "another lead): it serves no probe and asks no store")
            elif lead_state.role == "standby":
                why = ("a standby serves no probe and asks no store; once promoted (fleet "
                       "lead promote) it keeps the probes' data in this Pi's InfluxDB")
            else:
                why = (f"this lead's role is {lead_state.role}: it serves no probe and asks "
                       "no store")
            out["store"].update(state="not_used", detail=why)
    if lead_state is not None:
        out.update(lead_state.facts())
        reader = settings.history_reader()
        out["history_reader"] = (None if reader is None else
                                 reader_facts(reader, lead_state.roster, time.time()))
        if registry is not None:
            try:
                # Probes that hold a newer lead list than this lead's: the
                # doctor warns (docs/fleet.md, "The doctor's Fleet warnings").
                nodes = [n for n in registry.nodes() if n.get("state") == "active"]
                out["nodes_ahead"] = sum(
                    1 for n in nodes
                    if (n.get("lead_epoch") or 0) > lead_state.endpoints.epoch)
                # Probes that hold another lead's list at this lead's very
                # epoch (service._beside): one a retired lead published
                # moves the epoch at its next heartbeat; any other stays.
                out["nodes_other_list"] = sum(
                    1 for n in nodes
                    if (n.get("lead_epoch") or 0) == lead_state.endpoints.epoch
                    and roster.reported_lead(n) not in (None, lead_state.lead_id))
                if lead_state.serving:
                    # Only this lead can alert for them (settings.lead_alerts).
                    out["alerts_for_probes"] = settings.lead_alerts()
                    out["probes_with_no_store"] = sorted(
                        n["node_name"] for n in nodes if keeps_history(n) is False)
            except Exception:  # a locked registry must not stop the status
                out["nodes_ahead"] = out["nodes_other_list"] = None
            if lead_state.role == "active":
                # What leads that stepped down to this one had that it does
                # not: shown, never applied (fleet/differences.py).
                try:
                    out["differences"] = differences.pending(paths, registry)
                except Exception:  # a locked registry must not stop the status
                    out["differences"] = None
            if ca is not None:
                # Whether a certificate the old lead issued may still be
                # adopted here, until when, or why not (service._adopt).
                from .service import adoption_facts
                try:
                    out["adoption"] = adoption_facts(lead_state, registry,
                                                     pki.fingerprint(ca.intermediate),
                                                     time.time())
                except Exception:  # a locked registry must not stop the status
                    out["adoption"] = None
            if lead_state.unplanned:
                # Revocations a returning old lead reported, not applied:
                # still active here (the operator runs fleet revoke).
                try:
                    old_listed = any(e["lead_id"] == lead_state.unplanned.get("from_lead_id")
                                     for e in lead_state.roster)
                    out["revocations_pending"] = [
                        a for a in lead_state.unplanned.get("revocations_pending") or []
                        if old_listed and isinstance(a, dict)
                        and (registry.node(str(a.get("node_id"))) or {}).get("state")
                        == "active"]
                    out["revocations_not_listed"] = int(
                        lead_state.unplanned.get("revocations_not_listed") or 0)
                except Exception:  # a locked registry must not stop the status
                    out["revocations_pending"] = None
                # Probes taken in after the unplanned promotion (their
                # certificate came from the old lead after the copy).
                try:
                    adopted = registry.adopted()
                    names = {n["node_id"]: n.get("node_name") for n in registry.nodes()}
                    out["adopted"] = [{"node_id": k, "node_name": names.get(k)}
                                      for k in sorted(adopted)]
                except Exception:  # a locked registry must not stop the status
                    out["adopted"] = None
    if ca is not None:
        out.update(root_sha256=ca.root_sha256, root_key_online=paths.root_key.exists(),
                   intermediate_not_after=pki.rfc3339(pki.not_after(ca.intermediate)))
    try:
        out["server_not_after"] = pki.rfc3339(pki.not_after(
            pki.load_cert(paths.server_cert.read_bytes())))
    except (OSError, ValueError):
        pass
    if registry is not None:
        try:
            out["nodes"] = registry.counts()
        except Exception:  # a locked or damaged registry must not stop the status
            out["nodes"] = None
    return out


def reader_facts(reader: settings.HistoryReader, leads: list[dict], now: float) -> dict:
    """The lead that may read this one's history, as a person is told of it:
    its id and key as named, and its name and role by this lead's list
    (none when it is not on it)."""
    entry = next((e for e in leads if e["lead_id"] == reader.lead_id),
                 {"lead_id": reader.lead_id})
    since, until = pki.rfc3339(_utc(reader.since)), pki.rfc3339(_utc(reader.until))
    who = roster.lead_described(entry)
    ended = now >= reader.until
    return dict(roster.lead_about(entry), role=entry.get("role"), key_sha256=reader.key_sha256,
                since=since, until=until, ended=ended,
                said=f"nobody may read it: the time of {who} ended {until}" if ended
                else f"{who} may read it since {since}, until {until}")


def _utc(ts):
    import datetime as dt
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc)


def describe(cfg: settings.Settings, paths=None) -> tuple[dict, str]:
    paths = paths or lead_paths()
    read = read_fleet(paths)
    fleet: dict = read if isinstance(read, dict) else {}
    problems = list(cfg.problems)
    ca = registry = None
    if read == statefile.CORRUPT:
        state = "state_corrupt"
        problems.append("fleet.json is unreadable, not a JSON object, or has no valid fleet_id")
        line = ("fleet lead: the fleet file is corrupt; nothing is served, and no fleet "
                "will be created over it. Idle.")
    elif read == statefile.ABSENT:
        state = "no_fleet"
        line = (f"fleet lead: no fleet initialized (mode {cfg.lead_mode}); nothing is "
                "served: 'smoking-pi fleet init' creates one. Idle.")
    else:
        ca, registry, problem = open_state(paths)
        if problem is None:
            try:
                roster.check(fleet)
            except roster.RosterError:
                problem = roster.ROSTER_PROBLEM
        if problem is not None:
            state = "ca_broken"
            problems.append("lead state: " + problem)
            line = (f"fleet lead: fleet {fleet['fleet_id']} is initialized here, but "
                    + problem + "; nothing is served. Idle.")
        else:
            cfg, own = own_settings(cfg, fleet)
            if own.problem:
                problems.append(own.problem)
            if not cfg.lead_urls:
                state = "no_urls"
                problems.append("FLEET_LEAD_URLS is empty: nodes need to know where the lead is")
                line = (f"fleet lead: fleet {fleet['fleet_id']} is initialized here, but "
                        "FLEET_LEAD_URLS is empty; nothing is served. Idle.")
            else:
                state = "serving"
                line = (f"fleet lead: serving fleet {fleet['fleet_id']} "
                        f"({fleet.get('name') or 'unnamed'}, mode {cfg.lead_mode}) on port "
                        f"{settings.LEAD_LISTEN_PORT} for {', '.join(cfg.lead_urls)}")
    report = status.snapshot(
        role="lead", state=state, lead_mode=cfg.lead_mode, node_id=cfg.node_id or None,
        node_name=cfg.node_name, fleet_id=fleet.get("fleet_id"),
        lead_urls=list(cfg.lead_urls), problems=problems,
        lead=dict(lead_facts(paths, ca, registry), fleet_name=fleet.get("name"))
        if fleet else None)
    return report, line


def roster_hosts(lead_state: roster.LeadState | None, hosts: list[str]) -> list[str]:
    """The names a lead that does not serve puts in its server certificate:
    its own URLs as its roster has them (they change when the active lead
    changes them, `fleet lead addresses`, and this lead takes the roster at
    its next copy); ``hosts`` for the active lead (FLEET_LEAD_URLS, read at
    start) and for one without a roster entry."""
    if lead_state is None or lead_state.role == "active":
        return hosts
    me = next((e for e in lead_state.roster if e["lead_id"] == lead_state.lead_id), None)
    return pki.url_hosts(me["urls"]) if me and me["urls"] else hosts


def housekeeping(report: dict, paths: LeadPaths, ca: pki.CA, lead_id: str,
                 hosts: list[str], registry: Registry, stop: threading.Event,
                 tick: float = status.TICK_SECONDS,
                 store: store_mod.Store | None = None,
                 lead_state: roster.LeadState | None = None, copy=None) -> None:
    """Runs in the serving worker: the status file every tick (the
    healthcheck reads it), the server certificate every hour (at the next
    tick when a lead that does not serve took other addresses from its
    roster: roster_hosts), and the
    store's chores (asking InfluxDB again when it was away, deleting the
    write tokens of revoked or departed nodes and, hourly, any token a
    crash left untracked, the node buckets' retention once InfluxDB
    answers). The node directory has its own thread (directory_loop), so
    a slow InfluxDB never delays the status file. Never raises: a failed round is logged by type
    and retried."""
    report = dict(report, started=time.time(), protocol=protocol.PROTOCOL_MAX)
    last_cert_check = time.monotonic()
    retention_applied = False
    while True:
        try:
            # The store's chores are a serving lead's: a standby keeps no
            # node data (docs/fleet.md, "A second lead").
            if (store is not None and store.configured and lead_state is not None
                    and not lead_state.serving and lead_state.role == "retired"):
                # A retired lead still deletes the write tokens it closed
                # when it handed over (its buckets and data stay).
                if store.ready():
                    store.flush_deletions()
            elif (store is not None and store.configured
                    and (lead_state is None or lead_state.serving)):
                if store.ready():
                    if not retention_applied:
                        store.apply_retention()
                        retention_applied = store.state == "ready"
                    store.flush_deletions()
                    store.reconcile_tokens()
        except Exception as err:  # the store must never stop the status
            log.warning("store housekeeping failed (%s)", type(err).__name__)
        try:
            want = roster_hosts(lead_state, hosts)
            if (want != hosts
                    or time.monotonic() - last_cert_check >= SERVER_CERT_CHECK_SECONDS):
                last_cert_check = time.monotonic()
                if pki.ensure_server_cert(paths, ca, lead_id, want):
                    log.info("re-issued this lead's server certificate for %s",
                             ", ".join(want))
                # Only once it went through: a failed re-issue for new
                # addresses is tried again at the next tick, not in an hour.
                hosts = want
            status.write(dict(report, at=time.time(),
                              lead=dict(report.get("lead") or {},
                                        **lead_facts(paths, ca, registry, store,
                                                     lead_state, copy))),
                         paths.root)
        except Exception as err:  # keep serving; the healthcheck will tell
            log.warning("housekeeping failed (%s)", type(err).__name__)
        if stop.wait(tick):
            return


#: How often the directory thread looks whether something is due.
DIRECTORY_TICK_SECONDS = 5


def directory_loop(directory: Directory, store: store_mod.Store, stop: threading.Event,
                   tick: float = DIRECTORY_TICK_SECONDS,
                   serving=lambda: True, episodes=None) -> None:
    """The node directory the lead's Grafana reads (fleet/directory.py),
    on its own thread: its first round runs as the lead starts (creating
    the ``fleet`` bucket), then whatever is due. It stops writing once this
    lead no longer serves (it handed the role over: its views stay as they
    were at the move). ``episodes`` (fleet/episodes.py) reads its rows from
    the same bucket, on the same thread. Never raises."""
    while True:
        try:
            if serving() and store.configured and store.check() == "ready":
                directory.tick()
                if episodes is not None:
                    episodes.tick()
        except Exception as err:  # the directory must never stop the lead
            log.warning("node directory failed (%s)", type(err).__name__)
        if stop.wait(tick):
            return


def own_settings(cfg: settings.Settings,
                 fleet_file: dict) -> tuple[settings.Settings, roster.OwnLeadUrls]:
    """``cfg`` with FLEET_LEAD_URLS as this lead takes it (roster.own_lead_urls):
    the one value every reader on a lead uses: its roster entry, certificate,
    service, store URL, step-down check and copy loop, and the admin commands
    (join strings, catch-up)."""
    own = roster.own_lead_urls(fleet_file, str(fleet_file.get("lead_id", "")),
                               tuple(cfg.lead_urls))
    if own.urls != tuple(cfg.lead_urls):
        cfg = dataclasses.replace(cfg, lead_urls=own.urls)
    return cfg, own


def build(cfg: settings.Settings, paths: LeadPaths):
    """The WSGI service for a ``serving`` lead, and what housekeeping needs."""
    from .service import Fleet, LeadService

    fleet_file = read_fleet(paths)
    assert isinstance(fleet_file, dict)
    ca, registry, problem = open_state(paths)
    if problem is not None:
        raise RuntimeError("build() is only called for a serving lead")
    fleet = Fleet(fleet_id=fleet_file["fleet_id"], lead_id=str(fleet_file.get("lead_id", "")),
                  name=str(fleet_file.get("name") or ""))
    # FLEET_LEAD_URLS is this lead's own addresses: one the roster gives to
    # another lead is never taken (v2.66.0's `fleet join --self` wrote the
    # whole lead list there). Said at every start until the setting is fixed.
    # From here on cfg.lead_urls is the effective value, and service.lead_urls
    # carries it to the workers (start_workers).
    cfg, own = own_settings(cfg, fleet_file)
    if own.problem:
        log.warning(own.problem)
    lead_state = roster.ensure(paths, fleet_file, registry, fleet.lead_id,
                               tuple(cfg.lead_urls), cfg.lead_mode,
                               pki.fingerprint(ca.intermediate))
    # A lead that does not serve names its own roster URLs: on a Pi that is
    # also a probe, FLEET_LEAD_URLS may hold the active lead's (fleet join).
    now_file = read_fleet(paths)
    now_file = now_file if isinstance(now_file, dict) else fleet_file
    mine = (None if lead_state.role == "active"
            else roster.own_urls(now_file, fleet.lead_id))
    hosts = pki.url_hosts(mine or cfg.lead_urls)
    if pki.ensure_server_cert(paths, ca, fleet.lead_id, hosts):
        log.info("issued this lead's server certificate for %s", ", ".join(hosts))
    if lead_state.role == "retired":
        # Idempotent: a lead stopped between its retirement and closing its
        # stores (or marking its registry) finishes both here.
        closed = registry.close_all_stores()
        registry.retire_and_snapshot()
        if closed:
            log.warning("retired: %d probe store(s) closed at start", closed)
    if not lead_state.serving:
        log.warning("this lead does not serve probes (%s): it answers where the lead is, "
                    "and nothing else", "superseded" if lead_state.superseded
                    else f"its role in the roster is {lead_state.role}")
    store = make_store(cfg, ca, registry)
    promoted = now_file.get("promoted_at") if lead_state.serving else None
    if isinstance(promoted, str):
        try:
            store.active_since = protocol.parse_time(promoted).timestamp()
        except ValueError:
            pass
    for problem in store.cfg.problems:
        log.warning("store setting ignored: %s", problem)
    log.info("store: %s (%s)", store.state, store.detail)
    service = LeadService(fleet, ca, registry, lead_state, cfg.lead_urls, paths=paths,
                          store=store)
    return service, ca, registry, fleet, hosts


def start_workers(service, paths: LeadPaths, cfg: settings.Settings, fleet, ca: pki.CA,
                  registry: Registry, hosts: list[str], report: dict,
                  thread=threading.Thread) -> list[str]:
    """The serving worker's threads; their names. The registry copy's loop
    runs on every lead and acts only while its role is standby or retired:
    a lead that steps down while it runs (fleet/stepdown.py), or that the
    active lead makes a standby again (`fleet lead standby`), copies from
    then on without a restart. The step-down check runs on an active lead,
    the node directory on a serving one."""
    from . import standby, stepdown
    from .admin import node_views

    # The lead's own addresses as build() took them (own_settings), never the
    # raw setting: the step-down check and the copy loop skip these as "itself".
    if tuple(cfg.lead_urls) != tuple(service.lead_urls):
        cfg = dataclasses.replace(cfg, lead_urls=tuple(service.lead_urls))
    started = []

    def run(name, target, args, kwargs=None):
        thread(target=target, name=name, daemon=True, args=args, kwargs=kwargs or {}).start()
        started.append(name)

    store = service.store
    copy = standby.CopyState()
    run("fleet-standby-copy", standby.copy_loop,
        (paths, service.lead, fleet.fleet_id, ca, copy, tuple(cfg.lead_urls),
         threading.Event()))
    run("fleet-housekeeping", housekeeping,
        (report, paths, ca, fleet.lead_id, hosts, registry, threading.Event()),
        {"store": store, "lead_state": service.lead, "copy": copy})
    if service.lead.role == "active" or roster.notice_pending(service.lead):
        # It asks the other leads who leads, at start and every minute: a
        # lead that comes back after another took the role without it steps
        # down by itself (fleet/stepdown.py); so does one a probe already
        # superseded. A lead that stepped down and has no answer to its
        # notice yet sends it again (stepdown.retry_notice).
        run("fleet-stepdown", stepdown.check_loop,
            (paths, service.lead, ca, registry, threading.Event()),
            {"own_urls": tuple(cfg.lead_urls), "store": store})
    if service.lead.serving:
        # The node directory the Fleet views read: a serving lead's only.
        directory = Directory(store, views=lambda: node_views(
            registry, cfg, store, serving=service.lead.serving))
        if service.lead_alerts:
            from .episodes import Episodes
            service.episodes = Episodes(store, directory.influx)
        run("fleet-directory", directory_loop, (directory, store, threading.Event()),
            {"serving": lambda: service.lead.serving, "episodes": service.episodes})
        # Verifying the probes' copies (fleet/audit.py): beside it, on its own.
        from .audit import Auditor, audit_loop
        run("fleet-reconcile", audit_loop, (Auditor(store, registry), store, threading.Event()),
            {"serving": lambda: service.lead.serving})
    return started


def main() -> int:
    runner.configure_logging()
    os.umask(0o077)
    cfg = settings.load()
    paths = lead_paths()
    report, line = describe(cfg, paths)
    # A dedicated lead may have no node id of its own: not a problem here.
    problems = tuple(p for p in cfg.problems if not p.startswith("FLEET_NODE_ID"))
    if report["state"] != "serving":
        runner.run(report, line, problems=problems)
        return 0
    from . import server

    for problem in problems:
        log.warning("setting ignored: %s", problem)
    service, ca, registry, fleet, hosts = build(cfg, paths)
    log.info("%s (lead list epoch %d)", line, service.endpoints.epoch)

    def worker_started(_worker) -> None:
        start_workers(service, paths, cfg, fleet, ca, registry, hosts, report)

    server.serve(service, paths, worker_started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
