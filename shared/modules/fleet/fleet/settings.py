"""Fleet settings from the environment (editions/pro/.env.template, ## Fleet).

Every problem is a literal reason string: a setting's value never reaches a
log through here, only its name.
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from common.spool import DEFAULT_PATH as DEFAULT_SPOOL_PATH
from common.spool import sink as measurement_sink

from .protocol import Secret, parse_time, valid_https_url, valid_name

#: Lead modes v1 implements. The protocol carries the mode as an open token,
#: so `elected` (a later PR) needs no protocol change, only this list.
LEAD_MODES = ("dedicated", "node")
DEFAULT_LEAD_MODE = "node"
DEFAULT_SITE_NAME = "default"
#: The port the lead listens on inside its container; the host side is
#: FLEET_LEAD_PORT (docker-compose.yml publishes one on the other).
LEAD_LISTEN_PORT = 8443

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", re.ASCII)


def valid_node_id(value: str) -> bool:
    """A random (version 4) UUID, lowercase: what `smoking-pi` generates."""
    return bool(_UUID.fullmatch(value))


def default_node_name(node_id: str) -> str:
    """The name a node has until FLEET_NODE_NAME says otherwise. The command
    applies the same rule (cli/lib/fleet.sh)."""
    return f"node-{node_id[:8]}" if node_id else "node"


@dataclass(frozen=True)
class Settings:
    node_id: str
    node_name: str
    site_name: str
    lead_urls: tuple[str, ...]
    lead_mode: str
    problems: tuple[str, ...] = field(default=())

    @property
    def has_identity(self) -> bool:
        return valid_node_id(self.node_id)


def load(env: dict[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    problems: list[str] = []

    node_id = (env.get("FLEET_NODE_ID") or "").strip().lower()
    if not node_id:
        problems.append("FLEET_NODE_ID is empty: run 'smoking-pi fleet status' on the host once")
    elif not valid_node_id(node_id):
        problems.append("FLEET_NODE_ID is not a version 4 UUID")
        node_id = ""

    # Names are taken in NFC (protocol.valid_name): an editor that wrote "é"
    # decomposed is not a different, invalid name.
    node_name = (unicodedata.normalize("NFC", env.get("FLEET_NODE_NAME") or "").strip()
                 or default_node_name(node_id))
    if not valid_name(node_name):
        problems.append("FLEET_NODE_NAME: 1 to 64 letters, digits (any script), spaces "
                        "and . _ - ' ( )")
        node_name = default_node_name(node_id)

    site_name = (unicodedata.normalize("NFC", env.get("FLEET_SITE_NAME") or "").strip()
                 or DEFAULT_SITE_NAME)
    if not valid_name(site_name):
        problems.append("FLEET_SITE_NAME: 1 to 64 letters, digits (any script), spaces "
                        "and . _ - ' ( )")
        site_name = DEFAULT_SITE_NAME

    urls: list[str] = []
    bad_url = False
    for item in (env.get("FLEET_LEAD_URLS") or "").split(","):
        item = item.strip()
        if not item:
            continue
        if valid_https_url(item):
            if item not in urls:
                urls.append(item)
        else:
            bad_url = True
    if bad_url:
        problems.append("FLEET_LEAD_URLS: every item must be an https:// URL without "
                        "credentials, query or fragment")
    if len(urls) > 16:
        problems.append("FLEET_LEAD_URLS: at most 16")
        urls = urls[:16]

    mode = (env.get("FLEET_LEAD_MODE") or "").strip() or DEFAULT_LEAD_MODE
    if mode not in LEAD_MODES:
        problems.append("FLEET_LEAD_MODE: one of " + ", ".join(LEAD_MODES))
        mode = DEFAULT_LEAD_MODE

    return Settings(node_id, node_name, site_name, tuple(urls), mode, tuple(problems))


def lead_alerts(env: dict[str, str] | None = None) -> bool:
    """Whether this lead alerts for the probes of its fleet that keep no
    store (``HeartbeatResponse.lead_alerts``).

    Such a probe runs no InfluxDB, so no alerter of its own; this lead's
    alerter judges its points instead (alerter/fleet_nodes.py). A probe is
    told in every heartbeat, so it can see before it gives up alerting
    locally whether anyone alerts for it at all.

    Three settings of this host decide it, each fixed while the container
    runs (a change recreates it): the alerter runs only with the ``alerts``
    profile, and not at all on a dedicated lead (SMOKING_PI_ROLE=lead:
    docker-compose.role-lead.yml leaves the alerter out whatever the
    profiles say); and a probe's points reach the alerter only through this
    lead's store, which a ClickHouse install does not have (fleet/store.py,
    state ``off``)."""
    env = os.environ if env is None else env
    role = (env.get("SMOKING_PI_ROLE") or "").strip().lower()
    profiles = {p.strip() for p in (env.get("COMPOSE_PROFILES") or "").split(",")}
    backend = (env.get("TSDB_TYPE") or "").strip().lower() or "influxdb"
    return role != "lead" and "alerts" in profiles and backend == "influxdb"


#: How long a lead may read another's history once it was named, in days.
HISTORY_READER_DAYS = 7
_HISTORY_READER = re.compile(rf"({_UUID.pattern}):([0-9a-f]{{64}}),(\S+)", re.ASCII)


@dataclass(frozen=True)
class HistoryReader:
    """The one lead that may read the history this lead holds of every
    probe, as this host's operator named it (`fleet lead share-history`): by
    its id and by the SHA-256 of its own key. The key counts: a lead that was
    removed from the fleet can still sign a certificate for any id, but it
    cannot sign a handshake with a key it does not have."""

    lead_id: str
    key_sha256: str
    since: int

    @property
    def until(self) -> int:
        return self.since + HISTORY_READER_DAYS * 86400

    def refusal(self, lead_id: str, key_sha256: str, now: float) -> str | None:
        """Why the lead with this id and key may not read now; None: it may."""
        if lead_id != self.lead_id:
            return "another lead was named"
        if key_sha256 != self.key_sha256:
            return "its key is not the one that was named with it"
        if not self.since <= now < self.until:
            return f"now is outside the {HISTORY_READER_DAYS} days it was named for"
        return None


def history_reader(env: dict[str, str] | None = None) -> HistoryReader | None:
    """FLEET_LEAD_SHARE_HISTORY, ``LEAD_ID:KEY_SHA256,SINCE``. Anything else
    names nobody."""
    env = os.environ if env is None else env
    found = _HISTORY_READER.fullmatch((env.get("FLEET_LEAD_SHARE_HISTORY") or "").strip())
    if found is None:
        return None
    try:
        return HistoryReader(found[1], found[2], int(parse_time(found[3]).timestamp()))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# The data plane (docs/fleet-reference.md, "Data: what a node sends")
# ---------------------------------------------------------------------------

#: The replication queue when the lead's store descriptor names no size
#: (the lead sends its FLEET_STORE_QUEUE_MB): 256 MiB, about two weeks of
#: a Pi's measurements at today's write shape (one write per target, ~18
#: MiB a day of queue), longer once the exporters batch. The queue lives in
#: the node's InfluxDB volume and grows only while the store is unreachable.
DEFAULT_QUEUE_MB = 256
#: The node's ceiling on the history seed's pace when FLEET_SEED_KIBPS is
#: empty, in KiB/s (the lead asks for its own rate; the lower one wins):
#: half a megabit, so two months of history (~0.3-0.4 GiB) take under two
#: hours and never crowd out the uplink.
DEFAULT_SEED_KIBPS = 64
#: The port the forwarder listens on inside the fleet-agent container, on
#: the compose network only (nothing publishes it).
FORWARDER_PORT = 8186
DEFAULT_INFLUX_URL = "http://influxdb:8086"


@dataclass(frozen=True)
class DataSettings:
    """What the node's data plane needs: its own InfluxDB (URL, org, bucket,
    the admin token it is set up with) and the two limits. ``capable`` is
    False on a node that does not run InfluxDB (ClickHouse-only): v1 has no
    data plane there, and says so."""

    capable: bool
    influx_url: str
    org: str
    bucket: str
    token: Any  # protocol.Secret
    queue_bytes: int
    seed_bytes_per_second: int
    why_not: str | None = None
    problems: tuple[str, ...] = field(default=())
    #: Where the spool is, whatever the sink: the file exists only once a
    #: writer has created it. On a probe with no store it is what the
    #: exporters write and the agent ships (fleet/shipper.py) instead of
    #: setting up a replication; on a host that keeps a store again it is
    #: where rows from such a stint are left over, which the agent ships
    #: all the same (``python -m fleet.deadletters`` reads it either way).
    spool_path: str = DEFAULT_SPOOL_PATH
    #: True on a probe with no store (``MEASUREMENT_SINK=spool``): the
    #: InfluxDB fields are then empty and there is no replication.
    no_store: bool = False

    @property
    def spool(self) -> bool:
        """Whether this host's measurements go to the spool, not InfluxDB."""
        return self.no_store


def _int_setting(env, name: str, default: int, low: int, high: int,
                 problems: list[str]) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    if not raw.isascii() or not raw.isdigit() or not low <= int(raw) <= high:
        problems.append(f"{name}: a whole number from {low} to {high}")
        return default
    return int(raw)


def load_data(env: dict[str, str] | None = None) -> DataSettings:
    env = os.environ if env is None else env
    problems: list[str] = []
    seed_kib = _int_setting(env, "FLEET_SEED_KIBPS", DEFAULT_SEED_KIBPS, 8, 1 << 20, problems)
    try:
        sink = measurement_sink(env)  # the exporters' own reading of it
    except ValueError:
        sink = None
    spool_path = env.get("SPOOL_PATH") or DEFAULT_SPOOL_PATH
    if sink == "spool":
        return DataSettings(capable=True, influx_url="", org="", bucket="", token=Secret(""),
                            queue_bytes=DEFAULT_QUEUE_MB << 20,
                            seed_bytes_per_second=seed_kib << 10, problems=tuple(problems),
                            spool_path=spool_path, no_store=True)
    if sink is None:
        # The exporters refuse it too (common.spool.sink): nothing is written.
        return DataSettings(capable=False, influx_url="", org="", bucket="", token=Secret(""),
                            queue_bytes=DEFAULT_QUEUE_MB << 20,
                            seed_bytes_per_second=seed_kib << 10,
                            why_not="MEASUREMENT_SINK is neither influxdb nor spool",
                            problems=tuple(problems), spool_path=spool_path)
    url = (env.get("INFLUX_URL") or "").strip() or DEFAULT_INFLUX_URL
    org = (env.get("INFLUX_ORG") or "").strip()
    bucket = (env.get("INFLUX_BUCKET") or "").strip()
    token = (env.get("INFLUX_TOKEN") or "").strip()
    profiles = {p.strip() for p in (env.get("COMPOSE_PROFILES") or "").split(",")}
    why_not = None
    if (env.get("TSDB_TYPE") or "influxdb").strip() != "influxdb" or "influxdb" not in profiles:
        why_not = ("this node stores its measurements in ClickHouse, not InfluxDB: there is "
                   "no data plane for it in this release")
    elif not (org and bucket and token):
        why_not = "INFLUX_ORG, INFLUX_BUCKET or INFLUX_TOKEN is empty"
    elif not re.fullmatch(r"https?://[A-Za-z0-9.:\[\]_-]+(/[A-Za-z0-9._/-]*)?", url, re.ASCII):
        why_not = "INFLUX_URL is not an http(s) URL"
    return DataSettings(capable=why_not is None, influx_url=url.rstrip("/"), org=org,
                        bucket=bucket, token=Secret(token), queue_bytes=DEFAULT_QUEUE_MB << 20,
                        seed_bytes_per_second=seed_kib << 10, why_not=why_not,
                        problems=tuple(problems), spool_path=spool_path)
