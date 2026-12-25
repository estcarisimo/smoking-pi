"""Whether an address is anycast, as the LACeS anycast census measured it.

LACeS (University of Twente; Hendriks et al., IMC 2025,
doi:10.1145/3730567.3764484; github.com/ut-dacs/anycast-census) publishes a
daily list of the /24 (IPv4) and /48 (IPv6, /40 to /46 for aliased space)
prefixes it detected as anycast, with the number of sites each of its three
methods saw: ``AB`` (anycast-based: how many of its own anycast sites got
the replies), ``GCD`` (latency-based: sites that the speed of light forces
apart), ``CHAOS`` (DNS labels). docs/anycast.md says what each one means.

- :func:`confidence`: the README's two filters, ``high`` and
  ``comprehensive``;
- :class:`Census`: the census file, downloaded at run time into a state
  directory, refreshed weekly, kept when a download fails, and looked up
  locally;
- :func:`label`: a target's label from the addresses it resolves to.

The data is CC BY-NC-SA 4.0: it is downloaded by the Pi for its own use and
never committed or shipped in an image. Only the CSV gzip export is read,
with the standard library: no pyarrow.
"""

from __future__ import annotations

import csv
import datetime
import gzip
import io
import ipaddress
import json
import logging
import os
import re
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import NamedTuple
from urllib.request import Request, urlopen

log = logging.getLogger("common.anycast")

HIGH = "high"                    # (AB > 3) or (GCD > 1) or (CHAOS > 1)
COMPREHENSIVE = "comprehensive"  # (AB > 1) only: the comprehensive filter, not the high one
MIXED = "mixed"                  # a target: some of its addresses in the census, not all
ABSENT = "absent"                # not in the census
UNKNOWN = "unknown"              # no census file yet, or no address to look up
OFF = "off"                      # ANYCAST_CENSUS turned off
LISTED = (HIGH, COMPREHENSIVE)

DEFAULT_URL = "https://manycast.net/api/v1/export/"
REFRESH = 7 * 86400   # the census is daily; its hitlists are rebuilt weekly
RETRY = 3600          # a failed download is tried again an hour later
FETCH_TIMEOUT = 120
MIN_ROWS = {4: 10_000, 6: 1_000}  # fewer is a broken file, not the Internet
_DATE = re.compile(r"IPv[46]-(\d{4}-\d{2}-\d{2})\.")


class Prefix(NamedTuple):
    """One census row: the prefix and what each method saw."""

    prefix: str
    ab: int
    gcd: int
    chaos: int
    partial: bool   # only part of the /24 is anycast (IPv4 only)
    sites: int      # geolocated sites (the ``locations`` column)
    asn: str        # announcing AS(es), MOAS joined by ``_``

    @property
    def confidence(self) -> str:
        return confidence(self.ab, self.gcd, self.chaos)


def confidence(ab: int, gcd: int, chaos: int) -> str:
    """The census README's filters: high confidence ``(AB > 3) or (GCD > 1)
    or (CHAOS > 1)``; comprehensive ``(AB > 1) or (GCD > 1) or (CHAOS > 1)``,
    which adds only ``AB`` of 2 or 3, the method's known false positives.
    A row below both is :data:`ABSENT` (the census publishes none)."""
    if ab > 3 or gcd > 1 or chaos > 1:
        return HIGH
    if ab > 1:
        return COMPREHENSIVE
    return ABSENT


def enabled(env=os.environ) -> bool:
    """ANYCAST_CENSUS: on unless it says off, in any of the usual spellings."""
    return (env.get("ANYCAST_CENSUS") or "").strip().lower() not in ("0", "false", "off", "no")


def _fetch(url: str) -> tuple[bytes, Mapping[str, str]]:
    """The body and the response's headers."""
    request = Request(url, headers={"User-Agent": "smoking-pi (anycast census)"})
    with urlopen(request, timeout=FETCH_TIMEOUT) as response:  # a fixed or configured https URL
        return response.read(), response.headers


def census_date(headers: Mapping[str, str], now: float) -> str:
    """The census date of a download: the file name manycast.net gives it
    (``IPv4-2026-12-21.csv.gz`` for ``IPv4-latest.csv.gz``), else the
    day of its ``Last-Modified`` (a mirror that serves a plain file), else
    the day it was downloaded."""
    found = _DATE.search(headers.get("Content-Disposition") or "")
    if found:
        return found.group(1)
    try:
        return parsedate_to_datetime(headers.get("Last-Modified") or "").date().isoformat()
    except (TypeError, ValueError):
        return datetime.datetime.fromtimestamp(now, datetime.UTC).date().isoformat()


def parse(data: bytes, version: int) -> dict[str, list]:
    """prefix -> [AB, GCD, CHAOS, partial, sites, ASN] from the CSV gzip
    export. Raises ValueError on a file that is not the census."""
    old = csv.field_size_limit()
    csv.field_size_limit(1 << 26)  # a row's locations reach megabytes
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as raw:
            rows = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8", errors="replace"))
            missing = {"prefix", "AB", "GCD", "CHAOS", "ASN", "locations"} - set(
                rows.fieldnames or ())
            if missing:
                raise ValueError(f"not the census: no {sorted(missing)} column")
            out = {}
            for row in rows:
                network = ipaddress.ip_network(row["prefix"])
                if network.version != version:
                    raise ValueError("census of the other family")
                out[str(network)] = [int(row["AB"] or 0), int(row["GCD"] or 0),
                                     int(row["CHAOS"] or 0),
                                     (row.get("partial") or "").strip() == "True",
                                     # One "id" per site: counting them is as
                                     # exact as parsing and 30 times faster.
                                     (row["locations"] or "").count('"id":'),
                                     row["ASN"] or ""]
    except (OSError, EOFError, KeyError, TypeError, AttributeError, csv.Error) as exc:
        raise ValueError(f"unreadable census: {type(exc).__name__}") from exc
    finally:
        csv.field_size_limit(old)
    if len(out) < MIN_ROWS[version]:
        raise ValueError(f"census too small: {len(out)} prefixes")
    return out


class Census:
    """The census of one address family, kept in ``directory``
    (``census-ipv4.json``) and looked up locally. :meth:`refresh` downloads
    a new copy when the one there is a week old; a download that fails
    keeps the copy there is and is tried again an hour later."""

    def __init__(self, directory, version: int = 4, url: str | None = None,
                 on: bool = True, fetch=_fetch, clock=time.time) -> None:
        self.directory = Path(directory)
        self.version = version
        self.on = on
        self.url = (url or DEFAULT_URL).rstrip("/") + f"/IPv{version}-latest.csv.gz"
        self._fetch, self._clock = fetch, clock
        self.path = self.directory / f"census-ipv{version}.json"
        self.date = ""         # the census date of the copy in use
        self.fetched = 0.0     # when that copy was downloaded
        self._prefixes: dict[str, list] = {}
        self._lengths: list[int] = []
        self._stamp = None
        self._failed_at = float("-inf")

    @property
    def ready(self) -> bool:
        return bool(self._prefixes)

    def _load(self) -> None:
        """Read the copy there is when it changed (or was never read)."""
        try:
            st = self.path.stat()
        except OSError:
            return
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        if stamp == self._stamp:
            return
        try:
            body = json.loads(self.path.read_text())
            prefixes = body["prefixes"]
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("unreadable anycast census %s", self.path, exc_info=True)
            return
        self._prefixes, self._stamp = prefixes, stamp
        self.date, self.fetched = str(body.get("date") or ""), float(body.get("fetched") or 0)
        self._lengths = sorted({int(p.rsplit("/", 1)[1]) for p in prefixes}, reverse=True)

    def _download(self) -> None:
        data, headers = self._fetch(self.url)
        prefixes = parse(data, self.version)
        now = self._clock()
        date = census_date(headers, now)
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"date": date, "fetched": now, "source": self.url,
                                   "prefixes": prefixes}, separators=(",", ":")))
        os.replace(tmp, self.path)
        log.info("anycast census %s: %d prefixes", date, len(prefixes))

    def due(self) -> bool:
        if not self.on or self._clock() - self._failed_at < RETRY:
            return False
        return not self.ready or self._clock() - self.fetched >= REFRESH

    def refresh(self) -> bool:
        """Download the census when due; never raises. Whether a census is
        loaded afterwards (never, when turned off)."""
        if not self.on:
            return False
        self._load()
        if self.due():
            try:
                self._download()
            except Exception:  # noqa: BLE001 -- the copy there is stays; the label is context
                self._failed_at = self._clock()
                log.warning("could not download the anycast census; keeping the copy there is",
                            exc_info=True)
            self._load()
        return self.ready

    def lookup(self, ip: str) -> Prefix | None:
        """The census row whose prefix holds ``ip``, or None (not in the
        census, another family, not an address, or no census loaded)."""
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            return None
        if address.version != self.version:
            return None
        for length in self._lengths:
            key = str(ipaddress.ip_network((address, length), strict=False))
            row = self._prefixes.get(key)
            if row is not None:
                return Prefix(key, *row)
        return None


class Label(NamedTuple):
    """A target's anycast label, as written on ``target_labels``."""

    anycast: str      # high, comprehensive, mixed, absent, unknown or off
    census: str       # the census date, "" without one
    addresses: int    # addresses the target resolved to
    listed: int       # of those, how many are in the census
    ab: int           # the most sites each method saw, over the listed addresses
    gcd: int
    chaos: int
    sites: int
    partial: bool     # any listed /24 only partly anycast


def label(addresses, census: Census | None) -> Label:
    """A target's label from every address it resolves to.

    - ``high``: every address is in the census, each at high confidence;
    - ``comprehensive``: every address is in the census, at least one only
      by the comprehensive filter;
    - ``mixed``: some addresses are in the census, not all;
    - ``absent``: none is;
    - ``unknown``: no census loaded, or no address to look up;
    - ``off``: ANYCAST_CENSUS is off."""
    addresses = list(dict.fromkeys(a for a in addresses if a))
    if census is None or not census.on:
        return Label(OFF, "", len(addresses), 0, 0, 0, 0, 0, False)
    if not census.ready or not addresses:
        return Label(UNKNOWN, census.date, len(addresses), 0, 0, 0, 0, 0, False)
    rows = [row for row in (census.lookup(a) for a in addresses)
            if row is not None and row.confidence in LISTED]
    if not rows:
        anycast = ABSENT
    elif len(rows) < len(addresses):
        anycast = MIXED
    elif all(row.confidence == HIGH for row in rows):
        anycast = HIGH
    else:
        anycast = COMPREHENSIVE
    return Label(anycast, census.date, len(addresses), len(rows),
                 max((r.ab for r in rows), default=0), max((r.gcd for r in rows), default=0),
                 max((r.chaos for r in rows), default=0),
                 max((r.sites for r in rows), default=0), any(r.partial for r in rows))
