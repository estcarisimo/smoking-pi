"""AdGuard Home: the configuration we own, and the query log we read.

AdGuard Home rewrites its own YAML (the web UI saves there), so the file is
merged, not replaced: on every start the keys below are set from the
environment, and everything else is left as the file has it. Keys that are
the *user's* once seeded (filters, protection) are written only when the
file is new -- someone who turns blocking on in the UI keeps it.
"""

from __future__ import annotations

import contextlib
import logging
import os
from typing import Any

import bcrypt
import httpx
import yaml

from config import Config

log = logging.getLogger("dns-observer")

# The AdGuard Home the Dockerfile pins, and the config schema it writes.
# They change together: a test fails when the Dockerfile's FROM names
# another version, so a bump cannot arrive as a one-line PR.
#
# SCHEMA_VERSION is written only into a file that declares none (a new
# one): without it AdGuard runs every migration from schema 0 over our
# current-shape keys and fails to parse the result (tried: "cannot
# construct !!seq into string"). A file that declares one keeps it, and
# AdGuard migrates it on start -- relabeling it would skip migrations that
# do real work (30-34 add cache_enabled, the optimistic-cache TTLs,
# ignored_enabled, the DoH routes).
#
# The schema only moves forward. v1.0.0 writes 35 (its release notes say it
# keeps "the same configuration schema as v0.107.x"; its source says 35, a
# renumbering for this file), and v0.107.80 refuses to start on that file:
# "unknown current schema version 35". So a file found at an older schema
# is kept beside it (write_config) as the way back: docs/upgrades.md.
ADGUARD_VERSION = "v1.0.0"
SCHEMA_VERSION = 35


def schema_of(doc: dict[str, Any] | None) -> int:
    """The schema_version a parsed AdGuard file declares (0 when it has none,
    or when the file is not a mapping at all)."""
    if not isinstance(doc, dict):
        return 0
    try:
        return int(doc.get("schema_version", 0) or 0)
    except (TypeError, ValueError):
        return 0


def keep_copy(path: str, raw: bytes, schema: int) -> str | None:
    """Write ``raw`` to ``<path>.schema-<schema>``: tmp, fsync, rename, so a
    power cut leaves the previous copy or the whole new one, never half a
    file. None when it could not be written (logged): the copy is the way
    back, not a condition for answering DNS, so a full or read-only volume
    must not keep AdGuard from starting."""
    keep = f"{path}.schema-{schema}"
    tmp = f"{keep}.tmp"
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, keep)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        log.warning(
            "could not keep AdGuard Home's schema-%s config as %s (%s); AdGuard "
            "starts anyway and migrates it, and going back to an older AdGuard "
            "Home then means renumbering the file by hand (docs/upgrades.md)",
            schema, keep, exc,
        )
        return None
    return keep


def _password_hash(cfg: Config, current: list[dict]) -> str:
    """Reuse the stored hash when it still matches, so the file is stable."""
    for user in current or []:
        if user.get("name") == cfg.admin_user:
            stored = str(user.get("password", ""))
            try:
                if stored and bcrypt.checkpw(cfg.admin_password.encode(), stored.encode()):
                    return stored
            except ValueError:
                pass
    return bcrypt.hashpw(cfg.admin_password.encode(), bcrypt.gensalt()).decode()


def render(cfg: Config, existing: dict[str, Any] | None) -> dict[str, Any]:
    """The YAML AdGuard Home should start with."""
    new = not existing
    doc: dict[str, Any] = dict(existing or {})
    if not schema_of(doc):
        doc["schema_version"] = SCHEMA_VERSION

    http = dict(doc.get("http") or {})
    # The admin UI and API listen on loopback only: the supervisor reads the
    # query log there, and the names in it never face the LAN by default.
    http["address"] = cfg.admin_address
    doc["http"] = http
    doc["users"] = [
        {"name": cfg.admin_user, "password": _password_hash(cfg, doc.get("users", []))}
    ]

    dns = dict(doc.get("dns") or {})
    dns.update(
        {
            "bind_hosts": cfg.bind_hosts,
            "port": cfg.port,
            "upstream_dns": cfg.upstreams,
            "fallback_dns": cfg.fallback,
            "bootstrap_dns": cfg.bootstrap,
            # Every query arrives from the router's one address; AdGuard's
            # default of 20 queries/s per /24 would throttle the whole house.
            "ratelimit": 0,
            # The supervisor's self-test is an ANY query, which this makes
            # AdGuard answer locally (NOTIMP) without asking an upstream.
            "refuse_any": True,
            "allowed_clients": cfg.allow_clients,
            "anonymize_client_ip": cfg.anonymize_clients,
            # Fails over to the next upstream (then fallback_dns) in time for
            # the client's own retry; AdGuard's default is 10 s.
            "upstream_timeout": cfg.upstream_timeout,
            # Serve-stale: answer from an expired cache entry while the
            # upstreams are unreachable, instead of SERVFAIL.
            "cache_enabled": True,
            "cache_optimistic": True,
            # Reverse lookups of private addresses would go to the system
            # resolver -- the router -- which forwards them back here.
            "use_private_ptr_resolvers": False,
            "local_ptr_upstreams": [],
        }
    )
    doc["dns"] = dns

    for section in ("querylog", "statistics"):
        block = dict(doc.get(section) or {})
        block.update({"enabled": True, "interval": f"{cfg.retention_hours}h"})
        doc[section] = block

    clients = dict(doc.get("clients") or {})
    runtime = dict(clients.get("runtime_sources") or {})
    # Client names come from rDNS/ARP/whois; rDNS asks the router (loop) and
    # whois sends LAN client addresses nowhere useful. hosts is local.
    runtime.update({"rdns": False, "whois": False, "arp": True, "dhcp": False, "hosts": True})
    clients["runtime_sources"] = runtime
    doc["clients"] = clients

    if new:
        # The observer observes; it does not block. A user may turn
        # filtering on in the UI later and it is not undone on restart.
        doc["filters"] = []
        doc["whitelist_filters"] = []
        doc["user_rules"] = []
        filtering = dict(doc.get("filtering") or {})
        filtering.update({"protection_enabled": False, "filtering_enabled": False})
        doc["filtering"] = filtering
        doc["dhcp"] = {"enabled": False}
    return doc


def write_config(cfg: Config) -> bool:
    """Merge our keys into AdGuard's file; True when the file was new.

    A file at an older schema is first copied, byte for byte, to
    ``AdGuardHome.yaml.schema-<N>`` (keep_copy): once AdGuard has migrated
    it to SCHEMA_VERSION the previous AdGuard Home refuses it, and that copy
    is what lets the previous release start again. A copy that cannot be
    written is logged and skipped; the merge and the start go ahead."""
    existing: dict[str, Any] | None = None
    raw = b""
    try:
        with open(cfg.adguard_conf, "rb") as fh:
            raw = fh.read()
        existing = yaml.safe_load(raw) or None
    except FileNotFoundError:
        pass
    doc = render(cfg, existing)
    os.makedirs(os.path.dirname(cfg.adguard_conf), exist_ok=True)
    found = schema_of(existing)
    if existing is not None and found < SCHEMA_VERSION:
        keep = keep_copy(cfg.adguard_conf, raw, found)
        if keep:
            log.info("AdGuard Home's config is at schema %s, which AdGuard Home %s "
                     "migrates to %s; the file as it is now is kept as %s",
                     found, ADGUARD_VERSION, SCHEMA_VERSION, keep)
    tmp = f"{cfg.adguard_conf}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        yaml.safe_dump(doc, fh, sort_keys=False)
    os.replace(tmp, cfg.adguard_conf)
    return existing is None


class AdGuardAPI:
    """The two reads the supervisor needs, from AdGuard's loopback API."""

    def __init__(self, cfg: Config, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=cfg.admin_url,
            auth=(cfg.admin_user, cfg.admin_password),
            timeout=5.0,
        )

    async def querylog(self, *, search: str | None = None, limit: int = 100) -> list[dict]:
        params: dict[str, Any] = {"limit": limit}
        if search:
            params["search"] = search
        resp = await self._client.get("/control/querylog", params=params)
        resp.raise_for_status()
        doc = resp.json()
        if not isinstance(doc, dict):
            raise ValueError("the query log is not a JSON object")
        return doc.get("data") or []

    async def stats(self) -> dict:
        resp = await self._client.get("/control/stats")
        resp.raise_for_status()
        return resp.json()

    async def close(self) -> None:
        await self._client.aclose()
