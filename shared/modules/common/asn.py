"""Who announces an address: shared by every module that asks (the
exporter's service labels, inference's operator tags, pathmeter's hops, the
DNS wizard, the resolver and public-address checks).

- :func:`resolve`: a host's first IPv4 address and its CNAME chain (DNS);
- :func:`origin`: an address's origin AS and its name, looked up locally in
  the process's routing table (:func:`use_table`);
- :func:`classify`: the operator and its kind from :data:`KNOWN`, a table of
  well-known networks, then from :func:`roles`, the AS roles derived from
  Linnaeus's hand-labeled ASes (``data/asn_roles.csv``). An AS in neither
  is its own operator, of kind ``other``.

The routing table is originet over CAIDA's daily RouteViews prefix-to-AS
snapshot, CAIDA's IXP dataset and CAIDA's AS2Org names, downloaded by the Pi
and looked up locally; nothing is asked per address. The callers cache what
they learn (``operators.py`` per target, pathmeter's ``owners.py`` per hop).
Needs dnspython for :func:`resolve` and originet for the table, both
imported on first use, so importing this module needs nothing.
"""

from __future__ import annotations

import csv
import ipaddress
import json
import re
import struct
import sys
from array import array
from collections.abc import Mapping
from functools import cache
from pathlib import Path

CDN = "cdn"                  # multi-tenant CDN
CONTENT = "content_network"  # a content provider's own network
CACHE = "embedded_cache"     # caches placed near the access network (Netflix OCA)
CLOUD = "cloud_origin"       # cloud, hosting, or the service's own servers
ACADEMIC = "academic"
ACCESS = "access"            # an access network: home, mobile or satellite ISP
TRANSIT = "transit"          # a transit carrier
DNS_INFRA = "dns_infrastructure"  # root, TLD or authoritative DNS operator
LOCAL = "local"              # an address on the local network (the gateway)
OTHER = "other"
UNKNOWN = "unknown"
KINDS = (CDN, CONTENT, CACHE, CLOUD, ACADEMIC, ACCESS, TRANSIT, DNS_INFRA, LOCAL,
         OTHER, UNKNOWN)

ROLES_FILE = Path(__file__).resolve().parent / "data" / "asn_roles.csv"

# ASN -> (operator, kind). Only networks whose kind is not in doubt; the
# rest are their own operator, of kind "other".
KNOWN: dict[int, tuple[str, str]] = {
    54113: ("Fastly", CDN), 13335: ("Cloudflare", CDN), 20940: ("Akamai", CDN),
    16625: ("Akamai", CDN), 36183: ("Akamai", CDN), 21342: ("Akamai", CDN),
    19551: ("Imperva", CDN), 15133: ("Edgio", CDN), 60068: ("CDN77", CDN),
    15169: ("Google", CONTENT), 36040: ("Google", CONTENT), 32934: ("Meta", CONTENT),
    714: ("Apple", CONTENT), 6185: ("Apple", CONTENT), 8075: ("Microsoft", CONTENT),
    8068: ("Microsoft", CONTENT), 2906: ("Netflix", CACHE), 40027: ("Netflix", CACHE),
    396982: ("Google Cloud", CLOUD), 14618: ("AWS", CLOUD), 8987: ("AWS", CLOUD),
    24940: ("Hetzner", CLOUD), 16276: ("OVH", CLOUD), 14061: ("DigitalOcean", CLOUD),
    63949: ("Akamai Cloud (Linode)", CLOUD), 20473: ("Vultr", CLOUD),
    37963: ("Alibaba", CLOUD), 45102: ("Alibaba", CLOUD), 31898: ("Oracle", CLOUD),
    1909: ("CAIDA", ACADEMIC), 11537: ("Internet2", ACADEMIC),
}
AMAZON = 16509  # CloudFront and EC2 share it: the CNAME chain decides
CLOUDFRONT_HINTS = ("cloudfront", "frontier.amazon")


@cache
def roles(path: Path = ROLES_FILE) -> dict[int, tuple[str, str]]:
    """ASN -> (operator, kind) from the vendored roles file; empty when the
    file is missing (an image that did not copy ``data/``) or unreadable.
    Lines starting with ``#`` are the file's provenance header."""
    table: dict[int, tuple[str, str]] = {}
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            rows = csv.DictReader(line for line in fh if not line.startswith("#"))
            for row in rows:
                try:
                    asn = int(row["asn"])
                except (KeyError, TypeError, ValueError):
                    continue
                if row.get("kind") in KINDS:
                    table[asn] = (row.get("operator") or f"AS{asn}", row["kind"])
    except OSError:
        return {}
    return table


def _resolver(nameservers: list[str] | None = None):
    """A dnspython resolver: the host's (``/etc/resolv.conf``), or one that
    asks exactly ``nameservers`` and reads nothing from the host."""
    import dns.resolver

    if nameservers:
        r = dns.resolver.Resolver(configure=False)
        r.nameservers = list(nameservers)
        # each server its own try: an unreachable first one must not use up
        # the whole lifetime before the second is asked
        r.timeout = 1.5
        r.lifetime = 1.5 * len(r.nameservers) + 0.5
    else:
        r = dns.resolver.Resolver()
        r.lifetime = 3.0
    return r


def blocked(address: str) -> bool:
    """True for the answer a filtering resolver gives a name it blocks:
    ``0.0.0.0`` or ``::`` (AdGuard Home, Pi-hole). It is not an address
    anything was measured at, so it is no answer at all."""
    try:
        return ipaddress.ip_address(address).is_unspecified
    except ValueError:
        return False


def resolve(host: str, resolver=None) -> tuple[str, list[str]] | None:
    """(first IPv4 address, CNAME chain) of ``host``; an address is its own
    answer. None when it does not resolve, or only to a blocked answer
    (:func:`blocked`)."""
    try:
        ipaddress.ip_address(host)
        return host, []
    except ValueError:
        pass
    try:
        answer = (resolver or _resolver()).resolve(host, "A")
    except Exception:  # noqa: BLE001 -- dnspython raises many kinds; all mean "no answer"
        return None
    chain = [str(item.target).rstrip(".") for rrset in answer.response.answer
             for item in rrset if rrset.rdtype == 5]  # CNAME
    found = [str(item) for item in answer if not blocked(str(item))]
    return (found[0], chain) if found else None


def addresses(host: str, resolver=None) -> list[str]:
    """Every IPv4 address ``host`` resolves to, in the answer's order; an
    address is its own answer. Empty when it does not resolve; a blocked
    answer (:func:`blocked`) is left out."""
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    try:
        answer = (resolver or _resolver()).resolve(host, "A")
    except Exception:  # noqa: BLE001 -- dnspython raises many kinds; all mean "no answer"
        return []
    return [str(item) for item in answer if not blocked(str(item))]


def origin(ip: str, resolver=None) -> tuple[int, str] | None:
    """(origin ASN, AS name) of an IP address, from the process's routing
    table (:func:`use_table`: originet over CAIDA's RouteViews snapshot, the
    exchange members of CAIDA's IXP dataset, the names of CAIDA's AS2Org),
    looked up locally. None without a loaded table and its names, or with
    no route: a lookup is never asked of anyone else, and an owner looked up
    before the names are loaded is not an answer (callers cache an answer
    for a week, and :func:`classify` reads the name). An AS that AS2Org
    does not name answers with an empty name: :func:`classify` then falls
    back to its number. ``resolver`` is unused and kept for the callers'
    signature."""
    if _TABLE is None or not _TABLE.ready or not _TABLE.names:
        return None
    try:
        asn = _TABLE.lookup(ip)
    except ValueError:
        return None
    return (asn, as_name(asn)) if asn else None


def as_name(asn: int, resolver=None) -> str:
    """An AS's name, as ``HANDLE - Organization, CC``, from CAIDA's AS2Org
    in the process's routing table; empty when unknown or not loaded."""
    if _TABLE is None or not _TABLE.names:
        return ""
    return _TABLE.names.get(int(asn), "")


# ───────────────────── the routing table, local ─────────────────────
#
# originet (github.com/estcarisimo/originet, formerly map-ip-to-asn): CAIDA's
# daily RouteViews prefix-to-AS snapshot in a Rust longest-prefix-match table,
# with Python bindings. It reads CAIDA's index, downloads the newest snapshot
# into its cache (about 4 MB) and loads it (1.1 million IPv4 prefixes, two
# seconds on a Pi's half core), in the child that builds the index below; a
# lookup is the most specific announced prefix, nothing rate-limited. A prefix several
# networks announce reports the first of them, as originet does. Exchange-point
# LANs are rarely announced, so the routers' replies from them have no origin:
# CAIDA's IXP dataset (monthly; PeeringDB, PCH and Hurricane Electric merged)
# names the exchange and the member AS behind each address. AS names come from
# CAIDA's AS2Org (monthly). All are downloaded by the Pi for its own use and
# never shipped in an image or the repository; CAIDA asks for a citation of
# its datasets. originet is imported only by the child that builds the index.

IXPS_ROOT = "https://publicdata.caida.org/datasets/ixps/"
IXP_REFRESH = 7 * 86400     # CAIDA's IXP dataset is monthly; checked weekly
AS2ORG_ROOT = "https://publicdata.caida.org/datasets/as-organizations/"
NAMES_REFRESH = 7 * 86400   # AS2Org is monthly; checked weekly
NAMES_MIN = 50_000          # fewer named ASes is a broken file
TABLE_REFRESH = 86400       # seconds between checks for a newer snapshot
TABLE_MIN_PREFIXES = 500_000  # a snapshot with fewer is broken, not the Internet
SNAPSHOTS_KEPT = 2          # originet's cache keeps every day; this prunes it
FETCH_TIMEOUT = 60
# What the hand-rolled table this replaced left in the same directory.
_LEGACY = ("pfx2as.gz", "pfx2as.name", "pfx2as.ranges", "pfx2as.gz.tmp", "pfx2as.ranges.tmp")

_TABLE = None


def use_table(directory, ipv6: bool = False) -> RoutingTable:
    """Use a routing table kept in ``directory`` for :func:`origin` in this
    process (loaded and refreshed by :meth:`RoutingTable.refresh`); with
    ``ipv6``, IPv6 addresses too."""
    global _TABLE
    if _TABLE is None or _TABLE.directory != Path(directory):
        _TABLE = RoutingTable(Path(directory), ipv6=ipv6)
    return _TABLE


def _fetch(url: str) -> bytes:
    from urllib.request import Request, urlopen

    request = Request(url, headers={"User-Agent": "smoking-pi (routing table)"})
    with urlopen(request, timeout=FETCH_TIMEOUT) as response:  # fixed https URLs only
        return response.read()


def _originet(cache_dir: Path, offline: bool, ipv6: bool = False):
    """The newest snapshot(s) as an originet table: IPv4, and IPv6 for a
    caller that sees IPv6 addresses (the DNS observer's answers)."""
    from originet import Table

    return Table.from_caida(cache_dir=str(cache_dir), ipv6=ipv6, offline=offline)


def as2org_names(lines) -> dict[int, str]:
    """ASN -> ``HANDLE - Organization, CC`` from CAIDA's AS2Org JSON lines
    (one object per AS or organization). The shape is the one
    :func:`classify` reads: the handle before " - " names the operator, the
    organization's words tell an academic network. An organization with no
    country ends without ", CC", so a reader that cuts the country at the
    last comma also cuts a comma of its name ("Fastly, Inc." -> "Fastly");
    rare (AS2Org gives nearly every organization a country). An AS with
    neither a handle nor an organization has no name: it is left out (so
    :func:`as_name` is empty) rather than named by its own number, which
    every reader then printed twice ("AS64511 AS64511")."""
    import json

    orgs: dict[str, tuple[str, str]] = {}
    ases: list[tuple[int, str, str]] = []
    for line in lines:
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if o.get("type") == "Organization":
            orgs[o.get("organizationId", "")] = (o.get("name") or "", o.get("country") or "")
        elif o.get("type") == "ASN" and str(o.get("asn", "")).isdigit():
            ases.append((int(o["asn"]), o.get("name") or "", o.get("organizationId") or ""))
    out = {}
    for asn, handle, org_id in ases:
        org, country = orgs.get(org_id, ("", ""))
        if not handle and not org:
            continue
        name = handle or f"AS{asn}"
        if org:
            name += f" - {org}" + (f", {country}" if country else "")
        out[asn] = name
    return out


def _nested(items, emit) -> None:
    """Non-overlapping ranges from (start, end, value) items sorted by start,
    then widest first: inside a range, a narrower one wins for its own
    addresses. ``emit(start, end, value)`` receives them in order."""
    stack: list[tuple[int, int, object]] = []
    cursor = 0
    for start, end, value in items:
        while stack and stack[-1][1] < start:
            s, e, v = stack.pop()
            if max(cursor, s) <= e:
                emit(max(cursor, s), e, v)
            cursor = max(cursor, e + 1)
        if stack and max(cursor, stack[-1][0]) <= start - 1:
            emit(max(cursor, stack[-1][0]), start - 1, stack[-1][2])
        cursor = max(cursor, start)
        stack.append((start, end, value))
    while stack:
        s, e, v = stack.pop()
        if max(cursor, s) <= e:
            emit(max(cursor, s), e, v)
        cursor = max(cursor, e + 1)


def _ip_int(text: str) -> int | None:
    try:
        return int(ipaddress.ip_address(text))
    except ValueError:
        return None


def ixp_data(ixs_lines, members_lines, ipv6: bool = False) -> dict:
    """From CAIDA's IXP dataset (``ixs_YYYYMM.jsonl``, ``ix-asns_YYYYMM.jsonl``):
    ``ranges``, [start, end, "Name (City)"] per exchange LAN prefix, flattened
    and sorted; ``members``, address -> the member AS that uses it there."""
    import json

    def rows(lines):
        for line in lines:
            if line.startswith("#") or not line.strip():
                continue
            try:
                yield json.loads(line)
            except ValueError:
                continue

    families = ("ipv4", "ipv6") if ipv6 else ("ipv4",)
    out = []
    for ix in rows(ixs_lines):
        name = str(ix.get("name") or "").strip()
        if not name:
            continue
        label = f"{name} ({ix['city']})" if ix.get("city") else name
        for family in families:
            for prefix in (ix.get("prefixes") or {}).get(family) or []:
                try:
                    net = ipaddress.ip_network(prefix, strict=False)
                except ValueError:
                    continue
                out.append((int(net.network_address), int(net.broadcast_address), label))
    # Flattened: two exchanges' prefixes may nest, and a bisection needs
    # disjoint ranges.
    flat: list[list] = []
    _nested(sorted(out, key=lambda r: (r[0], -r[1])),
            lambda s, e, v: flat.append([s, e, v]))
    claims: dict[str, set[int]] = {}
    for m in rows(members_lines):
        if not str(m.get("asn", "")).isdigit():
            continue
        for family in families:
            for addr in m.get(family) or []:
                if _ip_int(addr) is not None:
                    claims.setdefault(str(ipaddress.ip_address(addr)), set()).add(int(m["asn"]))
    # An address listed under several ASes (siblings, route servers: about
    # 2 400 of 151 000 in October 2026) names none of them: its hop keeps
    # the announced prefix's origin rather than whichever came last.
    members = {addr: next(iter(asns)) for addr, asns in claims.items() if len(asns) == 1}
    return {"ranges": flat, "members": members}


def prune_snapshots(cache_dir: Path, keep: int = SNAPSHOTS_KEPT) -> int:
    """Delete all but the ``keep`` newest snapshots in originet's cache (it
    keeps every day, about 4 MB each); returns how many went. IPv4 only, as
    the table is loaded: the names (routeviews-rv2-YYYYMMDD-HHMM) then sort
    by date across months and years."""
    files = sorted(Path(cache_dir).glob("routeviews-prefix2as/*/*/*.pfx2as.gz"),
                   key=lambda p: p.name)
    gone = 0
    for old in files[:-keep] if keep > 0 else files:
        try:
            old.unlink()
            gone += 1
        except OSError:
            pass
    return gone


# ── the index: what a process maps instead of loading the table ──
#
# Loaded into Python, the table cost every process that asked about 150 MB
# (originet's two families about 90, the IXP members and the AS names as
# dicts about 55), for the two or ten addresses an exporter asks about every
# fifteen minutes. The index holds the same answers in one file, sorted and
# fixed-width, and a lookup is a binary search over a read-only mapping of
# it: the pages a lookup touches are the only ones resident, and the kernel
# can drop them again. It is built in a child process (``python asn.py
# refresh DIR``), which downloads what is due, loads originet, writes the
# index, checks it against originet and exits, so the memory that takes is
# given back. Built per directory, like the downloads it is built from.

INDEX = "routes.idx"
INDEX_FORMAT = 1           # bump when the build changes: every index is rebuilt
_MAGIC = b"SPROUTES"
_GAP = 255                  # the prefix length of a range no prefix covers
BUILD_TIMEOUT = 1800        # seconds; a Pi waits for another service's build
VERIFY_SAMPLE = 3000        # addresses the index must answer as originet does
_ORIGINS = re.compile(r"\d+(?:[_,]\d+)*")


def _u32s(values) -> bytes:
    """Unsigned 32-bit integers, big-endian."""
    out = array("I", values)
    if out.itemsize != 4:  # pragma: no cover -- every Linux the stack runs on
        out = array("L", values)
    if sys.byteorder == "little":
        out.byteswap()
    return out.tobytes()


def _strings(values) -> tuple[bytes, bytes]:
    """A string table: offsets (one more than the strings) and UTF-8."""
    offsets, blob = [0], bytearray()
    for value in values:
        blob += value.encode()
        offsets.append(len(blob))
    return _u32s(offsets), bytes(blob)


def _query_address(ip: str):
    """An address as originet reads one: surrounding blanks ignored, a host
    length (``/32``, ``/128``) allowed, an IPv4-mapped IPv6 address is the
    IPv4 one; a zone or any other length is not an address (ValueError)."""
    text, slash, length = str(ip).strip().partition("/")
    if "%" in text:
        raise ValueError(f"not an address: {ip!r}")
    address = ipaddress.ip_address(text)
    if slash and length != ("32" if address.version == 4 else "128"):
        raise ValueError(f"not an address: {ip!r}")
    if address.version == 6 and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def pfx2as_prefixes(path: Path, version: int):
    """(network, length, origin AS) per line of a RouteViews prefix-to-AS
    file (plain or gzip), read as originet reads it: blank and ``#`` lines
    skipped, host bits cleared, the first AS of a multi-origin or AS-set
    field. A malformed line raises ValueError, as it fails originet's load."""
    import gzip

    bits = 32 if version == 4 else 128
    with open(path, "rb") as probe:
        packed = probe.read(2) == b"\x1f\x8b"
    opener = gzip.open if packed else open
    with opener(path, "rt", encoding="utf-8") as fh:
        for number, line in enumerate(fh, 1):
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            fields = text.split("\t")
            if len(fields) != 3:
                raise ValueError(f"{path}: line {number}: not prefix<TAB>length<TAB>origins")
            address = ipaddress.ip_address(fields[0].strip())
            length = int(fields[1].strip())
            origins = fields[2].strip()
            if address.version != version or not 0 <= length <= bits \
                    or not _ORIGINS.fullmatch(origins):
                raise ValueError(f"{path}: line {number}: malformed")
            asns = [int(a) for a in re.split(r"[_,]", origins)]
            if max(asns) > 0xFFFFFFFF:
                raise ValueError(f"{path}: line {number}: AS number out of range")
            host = bits - length
            yield int(address) >> host << host, length, asns[0]


def _route_sections(path: Path, version: int) -> tuple[bytes, bytes, bytes]:
    """One family's routes as disjoint ranges covering the whole space, in
    order: each range's first address, its origin AS and the length of the
    prefix it came from (``_GAP`` where nothing is announced). The longest
    prefix wins, as in originet; a prefix listed twice keeps its last line."""
    bits = 32 if version == 4 else 128
    width = bits // 8
    asns = array("I")
    keys = []
    for network, length, asn in pfx2as_prefixes(path, version):
        # One integer per prefix, so a million sort cheaply: start, then
        # widest first, then the line.
        keys.append((((network << 8) | length) << 32) | len(asns))
        asns.append(asn)
    keys.sort()

    def prefixes():
        last = len(keys) - 1
        for i, key in enumerate(keys):
            if i < last and keys[i + 1] >> 32 == key >> 32:
                continue  # a later line for the same prefix wins
            network, length = key >> 40, (key >> 32) & 0xFF
            yield (network, network + (1 << (bits - length)) - 1,
                   (asns[key & 0xFFFFFFFF], length))

    starts, origins, lengths = bytearray(), array("I"), bytearray()
    state = {"cursor": 0, "last": None}

    def put(start: int, value: tuple[int, int]) -> None:
        # Two neighbors with the same AS and prefix length merge: the
        # prefix is the address cut at that length either way.
        if value != state["last"]:
            starts.extend(start.to_bytes(width, "big"))
            origins.append(value[0])
            lengths.append(value[1])
            state["last"] = value

    def emit(start: int, end: int, value: tuple[int, int]) -> None:
        if start > state["cursor"]:
            put(state["cursor"], (0, _GAP))
        put(start, value)
        state["cursor"] = end + 1

    _nested(prefixes(), emit)
    if state["cursor"] < 1 << bits:
        put(state["cursor"], (0, _GAP))
    return bytes(starts), _u32s(origins), bytes(lengths)


def _ixp_sections(data) -> dict[str, bytes]:
    """The exchange LANs and their members from ``ixp.json`` (what
    :func:`ixp_data` wrote): nothing from a file of another shape."""
    if not isinstance(data, dict):
        return {}
    ranges, members = data.get("ranges") or [], data.get("members") or {}
    labels: dict[str, int] = {}
    starts, ends, which = bytearray(), bytearray(), []
    for start, end, label in ranges:
        starts += int(start).to_bytes(16, "big")
        ends += int(end).to_bytes(16, "big")
        which.append(labels.setdefault(str(label), len(labels)))
    out = {"ixp.start": bytes(starts), "ixp.end": bytes(ends), "ixp.label": _u32s(which)}
    out["labels.off"], out["labels.blob"] = _strings(labels)
    by_family: dict[int, list[tuple[bytes, int]]] = {4: [], 6: []}
    for text, asn in members.items():
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            continue
        if str(address) == text:  # what a lookup's own text would match
            by_family[address.version].append((address.packed, int(asn)))
    for version, rows in by_family.items():
        rows.sort()
        out[f"m{version}.keys"] = b"".join(key for key, _ in rows)
        out[f"m{version}.asn"] = _u32s(asn for _, asn in rows)
    return out


def _name_sections(names: dict[int, str]) -> dict[str, bytes]:
    ordered = sorted(names.items())
    out = {"names.keys": _u32s(asn for asn, _ in ordered)}
    out["names.off"], out["names.blob"] = _strings(name for _, name in ordered)
    return out


def write_index(path: Path, snapshots, ixp, names: dict[int, str], head: dict) -> None:
    """Write the index for ``snapshots`` ((family, pfx2as file) pairs, none
    for a table without routes), the IXP data and the AS names, to
    ``path``. Not atomic: the caller writes a temporary file and moves it."""
    sections: dict[str, bytes] = {}
    for family, file in snapshots:
        version = 4 if family == "ipv4" else 6
        keys, origins, lengths = _route_sections(Path(file), version)
        sections.update({f"r{version}.keys": keys, f"r{version}.asn": origins,
                         f"r{version}.plen": lengths})
    sections.update(_ixp_sections(ixp))
    sections.update(_name_sections(names))
    table, offset = {}, 0
    for name, data in sections.items():
        table[name] = [offset, len(data)]
        offset += len(data)
    raw = json.dumps(dict(head, format=INDEX_FORMAT, sections=table),
                     separators=(",", ":")).encode()
    with open(path, "wb") as fh:
        fh.write(_MAGIC + struct.pack(">I", len(raw)) + raw)
        for data in sections.values():
            fh.write(data)


def read_head(path: Path) -> dict | None:
    """The header of the index at ``path``; None when there is none or it
    is not one this code reads."""
    try:
        with open(path, "rb") as fh:
            start = fh.read(12)
            if len(start) < 12 or start[:8] != _MAGIC:
                return None
            head = json.loads(fh.read(struct.unpack(">I", start[8:])[0]))
    except (OSError, ValueError):
        return None
    return head if isinstance(head, dict) and head.get("format") == INDEX_FORMAT else None


class Index:
    """A built index, mapped read-only: answers what the table answered,
    reading only the pages a lookup needs."""

    def __init__(self, path: Path) -> None:
        import mmap

        with open(path, "rb") as fh:
            self._mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        mm = self._mm
        if mm[:8] != _MAGIC:
            raise ValueError("not a routing index")
        (size,) = struct.unpack_from(">I", mm, 8)
        head = json.loads(mm[12:12 + size])
        if head.get("format") != INDEX_FORMAT:
            raise ValueError("routing index of another format")
        base = 12 + size
        self.head = head
        self._sections = {name: (base + off, length)
                          for name, (off, length) in head["sections"].items()}
        if base + sum(length for _, length in self._sections.values()) > len(mm):
            raise ValueError("routing index cut short")
        self.routes = "r4.keys" in self._sections
        self.snapshot = str(head.get("snapshot") or "")
        self.names = _Names(self)

    def _count(self, name: str, width: int) -> int:
        return self._sections[name][1] // width if name in self._sections else 0

    def _floor(self, name: str, width: int, key: bytes) -> int:
        """The last entry of a sorted fixed-width section at or below ``key``,
        -1 when ``key`` is below them all."""
        off, length = self._sections.get(name, (0, 0))
        mm, lo, hi = self._mm, 0, length // width
        while lo < hi:
            mid = (lo + hi) // 2
            at = off + mid * width
            if mm[at:at + width] <= key:
                lo = mid + 1
            else:
                hi = mid
        return lo - 1

    def _u32(self, name: str, i: int) -> int:
        return struct.unpack_from(">I", self._mm, self._sections[name][0] + 4 * i)[0]

    def _key(self, name: str, width: int, i: int) -> bytes:
        at = self._sections[name][0] + width * i
        return self._mm[at:at + width]

    def _string(self, table: str, i: int) -> str:
        start, end = self._u32(f"{table}.off", i), self._u32(f"{table}.off", i + 1)
        at = self._sections[f"{table}.blob"][0]
        return self._mm[at + start:at + end].decode()

    def route(self, ip: str) -> tuple[int, str] | None:
        """(origin AS, prefix) of the longest announced prefix covering
        ``ip``, as originet's ``lookup`` gives them; ValueError when ``ip``
        is not an address."""
        address = _query_address(ip)
        version = address.version
        name, width = f"r{version}.keys", 4 if version == 4 else 16
        i = self._floor(name, width, address.packed)
        if i < 0:
            return None
        length = self._mm[self._sections[f"r{version}.plen"][0] + i]
        if length == _GAP:
            return None
        network = (ipaddress.IPv4Network if version == 4 else ipaddress.IPv6Network)(
            (address, length), strict=False)
        return self._u32(f"r{version}.asn", i), str(network)

    @property
    def has_ixp(self) -> bool:
        return self._count("ixp.start", 16) > 0

    def ixp(self, ip: str) -> str | None:
        x = _ip_int(ip)
        if x is None or not self.has_ixp:
            return None
        i = self._floor("ixp.start", 16, x.to_bytes(16, "big"))
        if i < 0 or int.from_bytes(self._key("ixp.end", 16, i), "big") < x:
            return None
        return self._string("labels", self._u32("ixp.label", i))

    def member(self, ip: str) -> int | None:
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            return None
        if getattr(address, "scope_id", None):
            return None  # never the text of a listed address
        version, width = address.version, 4 if address.version == 4 else 16
        i = self._floor(f"m{version}.keys", width, address.packed)
        if i < 0 or self._key(f"m{version}.keys", width, i) != address.packed:
            return None
        return self._u32(f"m{version}.asn", i)


class _Names(Mapping):
    """ASN -> AS name, read from the index (what ``names`` was as a dict)."""

    def __init__(self, index: Index) -> None:
        self._index = index

    def __getitem__(self, asn) -> str:
        if not isinstance(asn, int) or not 0 <= asn <= 0xFFFFFFFF:
            raise KeyError(asn)
        index = self._index
        key = asn.to_bytes(4, "big")
        i = index._floor("names.keys", 4, key)
        if i < 0 or index._key("names.keys", 4, i) != key:
            raise KeyError(asn)
        return index._string("names", i)

    def __len__(self) -> int:
        return self._index._count("names.keys", 4)

    def __iter__(self):
        for i in range(len(self)):
            yield int.from_bytes(self._index._key("names.keys", 4, i), "big")


def _inputs(directory: Path, snapshots, ipv6: bool) -> dict:
    """What an index was built from: a different answer means rebuild."""
    def stamp(path: Path):
        try:
            st = path.stat()
        except OSError:
            return None
        return [st.st_size, st.st_mtime_ns]

    return {"ipv6": ipv6,
            "snapshots": [[family, str(Path(file).relative_to(directory)
                                       if Path(file).is_relative_to(directory) else file),
                           stamp(Path(file))] for family, file in snapshots],
            "ixp": stamp(directory / "ixp.json"),
            "names": stamp(directory / "as2org.json")}


def verify_index(index: Index, table, sample: int = VERIFY_SAMPLE, seed: int = 0) -> str | None:
    """None when the index answers ``sample`` addresses exactly as the
    originet ``table`` does (every family it holds: each sampled range's
    first and last address and random ones), else the first that differs."""
    import random

    rng = random.Random(seed)
    families = [v for v in (4, 6) if f"r{v}.keys" in index._sections]
    for version in families:
        width, bits = (4, 32) if version == 4 else (16, 128)
        count = index._count(f"r{version}.keys", width)
        share = max(1, sample // len(families))
        addresses = []
        for _ in range(share // 3):
            i = rng.randrange(count)
            start = int.from_bytes(index._key(f"r{version}.keys", width, i), "big")
            end = (int.from_bytes(index._key(f"r{version}.keys", width, i + 1), "big") - 1
                   if i + 1 < count else (1 << bits) - 1)
            addresses += [start, end]
        addresses += [rng.getrandbits(bits) for _ in range(share - len(addresses))]
        make = ipaddress.IPv4Address if version == 4 else ipaddress.IPv6Address
        for x in addresses:
            ip = str(make(x))
            found = table.lookup(ip)
            want = (found.asn, found.prefix) if found else None
            if index.route(ip) != want:
                return f"{ip}: index {index.route(ip)}, originet {want}"
    return None


class _Downloads:
    """The downloads, in the process that builds the index."""

    def __init__(self, directory: Path, fetch=_fetch, clock=None, loader=_originet,
                 ipv6: bool = False) -> None:
        import time

        self.directory = Path(directory)
        self._fetch = fetch
        self._clock = clock or time.time
        self._load = loader
        self._ipv6 = ipv6

    @property
    def cache_dir(self) -> Path:
        return self.directory / "originet"

    def ixp(self) -> None:
        """The newest month of CAIDA's IXP dataset, when it is not the one
        there is (this month's, else up to three months back)."""
        import datetime

        path = self.directory / "ixp.json"
        source = self.directory / "ixp.source"
        today = datetime.datetime.fromtimestamp(self._clock(), datetime.UTC).date()
        year, month = today.year, today.month
        for _ in range(4):
            stamp = f"{year:04d}{month:02d}"
            base = f"{IXPS_ROOT}{year:04d}/{month:02d}/"
            if path.exists() and source.exists() and source.read_text().strip() == stamp:
                source.touch()
                return
            try:
                ixs = self._fetch(f"{base}ixs_{stamp}.jsonl").decode(errors="replace")
                members = self._fetch(f"{base}ix-asns_{stamp}.jsonl").decode(errors="replace")
            except Exception:  # noqa: BLE001 -- not (fully) published: the month before
                year, month = (year, month - 1) if month > 1 else (year - 1, 12)
                continue
            data = ixp_data(ixs.splitlines(), members.splitlines(), self._ipv6)
            if not data["ranges"]:
                raise ValueError("no IXP prefix")
            tmp = self.directory / "ixp.json.tmp"
            tmp.write_text(json.dumps(data, separators=(",", ":")))
            tmp.replace(path)
            source.write_text(stamp)
            return
        raise ValueError("no IXP dataset in the last four months")

    def names(self) -> None:
        """The newest AS2Org file, when it is not the one there is."""
        import gzip
        import io

        path = self.directory / "as2org.json"
        listing = self._fetch(AS2ORG_ROOT).decode(errors="replace")
        files = sorted(set(re.findall(r"\b(\d{8}\.as-org2info\.jsonl\.gz)\b", listing)))
        if not files:
            raise ValueError("no AS2Org file listed")
        source = self.directory / "as2org.source"
        if path.exists() and source.exists() and source.read_text().strip() == files[-1]:
            source.touch()  # nothing newer
            return
        data = self._fetch(AS2ORG_ROOT + files[-1])
        # Line by line: decompressed it is about 30 MB.
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as raw:
            names = as2org_names(line.decode(errors="replace") for line in raw)
        if len(names) < NAMES_MIN:
            raise ValueError("AS2Org file too small")
        tmp = self.directory / "as2org.json.tmp"
        tmp.write_text(json.dumps(names, separators=(",", ":")))
        tmp.replace(path)
        source.write_text(files[-1])

    def table(self, offline: bool):
        """originet's newest snapshot(s), loaded (which downloads a newer one
        when online)."""
        return self._load(self.cache_dir, offline, self._ipv6)

    def snapshot_files(self, table) -> list[tuple[str, str]]:
        """(family, cached file) of each snapshot ``table`` was loaded from
        (originet's ``location`` is the URL; the cache keeps the name)."""
        out = []
        for snapshot in table.snapshots or []:
            name = str(snapshot.get("file") or "")
            found = sorted(self.cache_dir.rglob(name)) if name else []
            if not found:
                raise FileNotFoundError(f"snapshot {name!r} is not in {self.cache_dir}")
            out.append((str(snapshot.get("family") or "ipv4"), str(found[0])))
        return out


def _read_names(path: Path) -> dict[int, str]:
    # A file written before as2org_names stopped naming an AS by its own
    # number stays until AS2Org publishes a newer one (monthly): such a
    # name is dropped as it is read.
    try:
        return {int(k): str(v) for k, v in json.loads(path.read_text()).items()
                if v != f"AS{k}"}
    except (OSError, ValueError, AttributeError):
        return {}


def _read_ixp(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def refresh_files(directory, ipv6: bool = False, table: bool = True, ixp: bool = False,
                  names: bool = False, fetch=_fetch, clock=None, loader=_originet) -> dict:
    """Download what is due (``table``: check for a newer snapshot; ``ixp``,
    ``names``: those datasets) and rebuild the index when what it is built
    from changed. ``reached``: whether CAIDA answered the table check;
    ``failed``: the downloads that failed. Never raises for a download."""
    import logging

    log = logging.getLogger("common.asn")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    downloads = _Downloads(directory, fetch=fetch, clock=clock, loader=loader, ipv6=ipv6)
    out: dict = {"reached": False, "failed": [], "built": False}
    index = directory / INDEX
    old = read_head(index)
    snapshots = None   # (family, file) of the snapshot the index should hold
    if table:
        loaded = None
        try:
            loaded = downloads.table(offline=False)
            out["reached"] = True
        except Exception:  # noqa: BLE001 -- offline, CAIDA down: what is cached will do
            log.warning("could not fetch a routing snapshot; trying the cached one",
                        exc_info=True)
            if not (old and old.get("routes")):
                try:
                    loaded = downloads.table(offline=True)
                except Exception:  # noqa: BLE001 -- nothing cached either
                    log.warning("no routing table yet; AS lookups answer nothing",
                                exc_info=True)
        if loaded is not None:
            if loaded.len_v4 < TABLE_MIN_PREFIXES:
                log.warning("routing snapshot of %d prefixes refused", loaded.len_v4)
            else:
                try:
                    snapshots = downloads.snapshot_files(loaded)
                    prune_snapshots(downloads.cache_dir)
                except Exception:  # noqa: BLE001 -- as if it had not loaded
                    log.warning("the loaded snapshot is not in the cache", exc_info=True)
                    snapshots = None
        del loaded  # the index is built without it, then checked against a fresh one
    for what, due, step in (("ixp", ixp, downloads.ixp), ("as2org", names, downloads.names)):
        if due:
            try:
                step()
            except Exception:  # noqa: BLE001 -- the previous file stays
                out["failed"].append(what)
                log.warning("could not refresh %s; keeping the one there is", what,
                            exc_info=True)
    if snapshots is None:
        # The index's own snapshot, when its file is still there.
        kept = [(f, str(directory / p)) for f, p, _ in (old or {}).get("inputs", {})
                .get("snapshots", [])] if old and old.get("routes") else []
        snapshots = kept if all(Path(p).exists() for _, p in kept) else []
    if old and old.get("routes") and not snapshots:
        # The index's snapshot is gone and none replaces it: an index
        # without routes would end the lookups that work now.
        log.warning("the routing index's snapshot is gone; keeping the index")
        return out
    inputs = _inputs(directory, snapshots, ipv6)
    if old and old.get("inputs") == inputs:
        return out
    tmp = directory / (INDEX + ".tmp")
    head = {"ipv6": ipv6, "routes": bool(snapshots), "inputs": inputs,
            "snapshot": Path(snapshots[0][1]).name if snapshots else ""}
    try:
        write_index(tmp, snapshots, _read_ixp(directory / "ixp.json"),
                    _read_names(directory / "as2org.json"), head)
        if snapshots:
            check = downloads.table(offline=True)
            if sorted(downloads.snapshot_files(check)) != sorted(snapshots):
                raise ValueError("the cached snapshot changed while the index was built")
            wrong = verify_index(Index(tmp), check)
            del check
            if wrong:
                raise ValueError(f"index disagrees with originet at {wrong}")
        tmp.replace(index)
        out["built"] = True
    except Exception:  # noqa: BLE001 -- the index there is stays
        log.warning("could not build the routing index; keeping the one there is",
                    exc_info=True)
        tmp.unlink(missing_ok=True)
    return out


class _Lock:
    """One build at a time among the services sharing a routing directory's
    parent (the smokeping container's exporters): each build briefly holds
    a whole table."""

    def __init__(self, directory: Path) -> None:
        self.path = Path(directory).parent / ".routing-build.lock"

    def __enter__(self):
        import fcntl

        self._fh = open(self.path, "a")
        fcntl.flock(self._fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc) -> None:
        self._fh.close()


def _in_child(directory: Path, ipv6: bool, table: bool, ixp: bool, names: bool) -> dict:
    """:func:`refresh_files` in a child process, so the memory a build takes
    is returned to the system when it exits."""
    import subprocess

    command = [sys.executable, "-I", str(Path(__file__).resolve()), "refresh",
               str(directory)]
    command += [flag for flag, on in (("--ipv6", ipv6), ("--table", table), ("--ixp", ixp),
                                      ("--names", names)) if on]
    done = subprocess.run(command, stdout=subprocess.PIPE, text=True, check=False,
                          timeout=BUILD_TIMEOUT)
    lines = done.stdout.strip().splitlines()
    if done.returncode != 0 or not lines:
        raise RuntimeError(f"routing refresh exited with {done.returncode}")
    return json.loads(lines[-1])


class RoutingTable:
    """originet's prefix-to-AS table, the IXP LANs and the AS names, kept in
    ``directory`` (``originet/`` for its cache, ``ixp.json``,
    ``as2org.json``) and answered from the index built from them
    (``routes.idx``), checked once a day. A download that fails keeps the
    index there is. With the real network and loader, the downloads and the
    build run in a child process; a test's fakes run here."""

    def __init__(self, directory: Path, fetch=_fetch, clock=None, loader=_originet,
                 ipv6: bool = False) -> None:
        import time

        self.directory = Path(directory)
        self._fetch = fetch
        self._clock = clock or time.time
        self._load = loader
        self._ipv6 = ipv6
        self._isolated = fetch is _fetch and loader is _originet
        self._index: Index | None = None
        self._stamp = None
        self.names: Mapping[int, str] = {}
        # When each download last failed: retried an hour later, not every call.
        self._failed_at: dict[str, float] = {}
        self.checked_at = 0.0
        self.snapshot = ""
        self._cleaned = False
        self._reached = False

    @property
    def ready(self) -> bool:
        return self._index is not None and self._index.routes

    @property
    def _ixp(self) -> bool:
        """Whether the index knows any exchange LAN."""
        return self._index is not None and self._index.has_ixp

    @property
    def cache_dir(self) -> Path:
        return self.directory / "originet"

    def _due(self, what: str) -> bool:
        """A download that failed is tried again an hour later, not on every
        call (the wizard calls once per pass)."""
        return self._clock() - self._failed_at.get(what, float("-inf")) >= 3600

    def _stale(self, path: Path, ttl: float = TABLE_REFRESH) -> bool:
        try:
            return self._clock() - path.stat().st_mtime >= ttl
        except OSError:
            return True

    def _run(self, table: bool, ixp: bool, names: bool) -> dict:
        if not self._isolated:
            return refresh_files(self.directory, self._ipv6, table, ixp, names,
                                 fetch=self._fetch, clock=self._clock, loader=self._load)
        return _in_child(self.directory, self._ipv6, table, ixp, names)

    def _open(self) -> None:
        """Map the index when it is new (built by this call or another)."""
        import logging

        path = self.directory / INDEX
        try:
            st = path.stat()
        except OSError:
            return
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        if stamp == self._stamp:
            return
        try:
            index = Index(path)
        except (OSError, ValueError, KeyError):
            logging.getLogger("common.asn").warning("unreadable routing index %s", path,
                                                    exc_info=True)
            return
        self._index, self._stamp = index, stamp
        self.names, self.snapshot = index.names, index.snapshot

    def refresh(self) -> bool:
        """Check for a newer snapshot once a day, refresh the IXPs and the AS
        names when a week old; never raises. Whether a table is ready
        afterwards."""
        import logging

        log = logging.getLogger("common.asn")
        try:
            if not self._cleaned:
                self.directory.mkdir(parents=True, exist_ok=True)
                for name in _LEGACY:
                    (self.directory / name).unlink(missing_ok=True)
                self._cleaned = True
            self._open()  # an index built before this process started
            # Once a day once CAIDA was reached; every cycle while the table
            # in use is only the cached one (or none).
            table = (not self.ready or not self._reached
                     or self._clock() - self.checked_at >= TABLE_REFRESH)
            ixp = ((not (self.directory / "ixp.json").exists()
                    or self._stale(self.directory / "ixp.source", IXP_REFRESH))
                   and self._due("ixp"))
            names = ((not (self.directory / "as2org.json").exists()
                      or self._stale(self.directory / "as2org.source", NAMES_REFRESH))
                     and self._due("as2org"))
            if table or ixp or names:
                try:
                    out = self._run(table, ixp, names)
                except Exception:  # noqa: BLE001 -- the index there is stays
                    log.warning("routing refresh failed", exc_info=True)
                    # Retried in an hour like a failed download, not every cycle.
                    out = {"reached": False,
                           "failed": [w for w, due in (("ixp", ixp), ("as2org", names)) if due]}
                if table:
                    self._reached = bool(out.get("reached"))
                    if self._reached:
                        self.checked_at = self._clock()
                for what in out.get("failed", ()):
                    self._failed_at[what] = self._clock()
            self._open()
        except Exception:  # noqa: BLE001 -- a table is an aid, never a reason to stop
            log.warning("routing table refresh failed", exc_info=True)
        return self.ready

    def route(self, ip: str) -> tuple[int, str] | None:
        """(origin AS, prefix) of the longest announced prefix covering
        ``ip``, as originet answers (IPv6 only when loaded with it)."""
        return self._index.route(ip) if self.ready else None

    def lookup(self, ip: str) -> int | None:
        """The origin AS of the longest announced prefix covering ``ip``
        (IPv6 only when the table was loaded with it)."""
        if not self.ready:
            return None
        # An address on an exchange LAN is a member's port: the router that
        # answers is the member's, whoever announces the LAN (reference Pi:
        # 206.223.118.40 is Transtelco's port on Equinix Dallas, AS32098, in
        # a /23 that AS18734 announces). CAIDA's IXP dataset names it.
        member = self.ixp_member(ip)
        if member:
            return member
        found = self._index.route(ip)
        return found[0] if found else None

    def ixp(self, ip: str) -> str | None:
        """The exchange point whose LAN ``ip`` is on ("Name (City)")."""
        return self._index.ixp(ip) if self._index is not None else None

    def ixp_member(self, ip: str) -> int | None:
        """The AS that uses ``ip`` on an exchange LAN (CAIDA's ix-asns)."""
        return self._index.member(ip) if self._index is not None else None


def ixp(ip: str) -> str | None:
    """The exchange point ``ip`` is on, when this process uses a table."""
    if _TABLE is None or not _TABLE._ixp:
        return None
    try:
        return _TABLE.ixp(ip)
    except ValueError:
        return None


def main(argv: list[str] | None = None) -> int:
    """``asn.py refresh DIR [--ipv6] [--table] [--ixp] [--names]``: what
    :class:`RoutingTable` runs in a child process. Prints the outcome as
    one JSON line."""
    import argparse
    import logging
    import os

    parser = argparse.ArgumentParser(prog="asn.py")
    parser.add_argument("command", choices=["refresh"])
    parser.add_argument("directory", type=Path)
    for flag in ("--ipv6", "--table", "--ixp", "--names"):
        parser.add_argument(flag, action="store_true")
    args = parser.parse_args(argv)
    # A fixed level: an environment read here would be a setting of every
    # service that imports this module, declared by none of them.
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args.directory.mkdir(parents=True, exist_ok=True)
    with _Lock(args.directory):
        out = refresh_files(args.directory, ipv6=args.ipv6, table=args.table,
                            ixp=args.ixp, names=args.names)
    print(json.dumps(out), flush=True)
    return 0


def classify(asn: int | None, as_name: str, host: str, chain: list[str]) -> tuple[str, str]:
    """(operator, kind) from the origin AS, with the CNAME chain for Amazon.
    :data:`KNOWN` wins over :func:`roles`; the AS name's words are the last
    resort for universities."""
    if not asn:
        return UNKNOWN, UNKNOWN
    if asn == AMAZON:
        names = " ".join([host, *chain]).lower()
        if any(h in names for h in CLOUDFRONT_HINTS):
            return "Amazon CloudFront", CDN
        return "AWS", CLOUD
    if asn in KNOWN:
        return KNOWN[asn]
    if asn in (table := roles()):
        return table[asn]
    if any(w in as_name.lower() for w in ("univers", "college", "school", "research", "academ")):
        return as_name.split(" - ")[-1].split(",")[0].strip() or f"AS{asn}", ACADEMIC
    return (as_name.split(" - ")[0].strip() or f"AS{asn}"), OTHER


if __name__ == "__main__":
    sys.exit(main())
