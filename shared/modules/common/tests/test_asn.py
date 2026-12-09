"""classify(): KNOWN, then the Linnaeus-derived roles, then the AS name."""

from common import asn


def test_known_wins_over_the_roles_file():
    # Linnaeus labels Netflix's AS an entertainment enterprise and Akamai a
    # cloud and a CDN; KNOWN says what answers a measurement from them.
    assert asn.classify(2906, "AS-SSI", "1.2.3.4", []) == ("Netflix", asn.CACHE)
    assert asn.classify(20940, "AKAMAI-ASN1", "x", []) == ("Akamai", asn.CDN)


def test_the_roles_file_names_the_rest():
    assert asn.classify(3449, "AS3449 - Universidad Nacional de Buenos Aires, AR", "x",
                        []) == ("University of Buenos Aires", asn.ACADEMIC)
    assert asn.classify(7922, "COMCAST-7922", "x", [])[1] == asn.ACCESS
    assert asn.classify(3356, "LEVEL3", "x", [])[1] == asn.TRANSIT


def test_an_as_in_neither_is_its_own_operator():
    assert asn.classify(64500, "EXAMPLE-NET - Example Hosting, US", "x",
                        []) == ("EXAMPLE-NET", asn.OTHER)
    assert asn.classify(64501, "AS64501 - Universidad de Ejemplo, AR", "x",
                        []) == ("Universidad de Ejemplo", asn.ACADEMIC)
    assert asn.classify(None, "", "x", []) == (asn.UNKNOWN, asn.UNKNOWN)
    assert asn.classify(0, "", "x", []) == (asn.UNKNOWN, asn.UNKNOWN)


def test_amazon_is_decided_by_the_cname_chain_not_the_table():
    assert asn.classify(16509, "AMAZON-02", "d1.cloudfront.net", []) == (
        "Amazon CloudFront", asn.CDN)
    assert asn.classify(16509, "AMAZON-02", "api.example.com", []) == ("AWS", asn.CLOUD)


def test_the_roles_file_is_well_formed():
    table = asn.roles()
    assert len(table) > 500
    assert {kind for _, kind in table.values()} <= set(asn.KINDS)


def test_a_missing_or_broken_roles_file_is_an_empty_table(tmp_path):
    assert asn.roles(tmp_path / "absent.csv") == {}
    bad = tmp_path / "roles.csv"
    bad.write_text("# header\nasn,operator,kind\nnot-a-number,X,cdn\n64500,Y,made_up\n"
                   "64501,,transit\n")
    assert asn.roles(bad) == {64501: ("AS64501", asn.TRANSIT)}


# --- the routing table (originet over RouteViews prefix-to-AS, PeeringDB IXPs) ---

import gzip
import ipaddress
import json
import random
import re
from pathlib import Path

import pytest

from common import asn as table_mod

SNAPSHOT = [
    "10.0.0.0\t8\t100",
    "10.1.0.0\t16\t200",        # inside 10/8: wins for its own addresses
    "10.1.2.0\t24\t300",        # inside 10.1/16
    "11.0.0.0\t24\t400_401",    # multi-origin: originet reports the first
]


class FakeTable:
    """What the code uses of an originet table, over ``lines`` (a pfx2as
    file's): the longest prefix wins, a prefix listed twice keeps its last
    line, the first AS of a multi-origin field."""

    def __init__(self, lines=SNAPSHOT, prefixes=1_200_000,
                 file="routeviews-rv2-20261021-0800.pfx2as.gz", lie=False):
        self.routes = {}
        for line in lines:
            net, length, origins = line.split("\t")
            self.routes[ipaddress.ip_network(f"{net}/{length}")] = int(re.split("[_,]", origins)[0])
        self.len_v4 = prefixes
        self.lie = lie
        self.snapshots = [{"family": "ipv4", "file": file}]

    def lookup(self, ip):
        address = ipaddress.ip_address(ip.strip())
        found = [n for n in self.routes if n.version == address.version and address in n]
        if not found:
            return None
        best = max(found, key=lambda n: n.prefixlen)
        return type("M", (), {"asn": self.routes[best] + self.lie, "prefix": str(best)})()


class Loader:
    """originet's ``Table.from_caida``, faked: writes the snapshot into the
    cache and loads it. ``calls`` lists each call's ``offline``."""

    def __init__(self, online=True, cached=True, prefixes=1_200_000, lines=SNAPSHOT,
                 lie_offline=False):
        self.online, self.cached, self.prefixes, self.lines = online, cached, prefixes, lines
        self.lie_offline, self.calls = lie_offline, []

    @property
    def online_checks(self):
        return self.calls.count(False)

    def __call__(self, cache_dir, offline, ipv6=False):
        self.calls.append(offline)
        if offline and not self.cached or not offline and not self.online:
            raise OSError("no snapshot")
        table = FakeTable(self.lines, self.prefixes, lie=offline and self.lie_offline)
        where = Path(cache_dir) / "routeviews-prefix2as" / "2026" / "10"
        where.mkdir(parents=True, exist_ok=True)
        snap = where / table.snapshots[0]["file"]
        if not snap.exists():
            snap.write_bytes(gzip.compress("\n".join(self.lines).encode() + b"\n"))
        return table


IXS = "\n".join([
    "# CAIDA IXP dataset",
    json.dumps({"ix_id": 1, "name": "Wide IX", "city": "Dallas",
                "prefixes": {"ipv4": ["198.32.0.0/16"], "ipv6": ["2001:db8:1::/64"]}}),
    json.dumps({"ix_id": 2, "name": "Inner IX", "prefixes": {"ipv4": ["198.32.10.0/24"]}}),
    json.dumps({"ix_id": 3, "name": "", "prefixes": {"ipv4": ["192.0.2.0/24"]}}),
])
MEMBERS = "\n".join([
    json.dumps({"asn": 64500, "ipv4": ["198.32.10.5"], "ipv6": ["2001:db8:1::5"], "ix_id": 2}),
    json.dumps({"asn": "x", "ipv4": ["198.32.10.6"], "ix_id": 2}),
    json.dumps({"asn": 64501, "ipv4": ["198.32.10.7"], "ix_id": 2}),     # listed twice:
    json.dumps({"asn": 64502, "ipv4": ["198.32.10.7"], "ix_id": 2}),     # names neither
])
AS2ORG = "\n".join(json.dumps(o) for o in [
    {"type": "Organization", "organizationId": "EX-1", "name": "Example, Inc.", "country": "US"},
    {"type": "ASN", "asn": "300", "name": "EXAMPLE-NET", "organizationId": "EX-1"},
    {"type": "ASN", "asn": "64500", "name": "MEMBER", "organizationId": "NONE"},
    {"type": "ASN", "asn": "64510", "name": "", "organizationId": "EX-1"},
    {"type": "ASN", "asn": "64511", "name": "", "organizationId": "NONE"},
])


class _Net:
    """CAIDA's IXP dataset and AS2Org, faked; ``months`` lists the IXP months
    published (YYYYMM)."""

    def __init__(self, fail=False, months=("202610",)):
        self.fail, self.months, self.asked = fail, months, []

    def __call__(self, url):
        self.asked.append(url)
        if self.fail:
            raise OSError("offline")
        if url.endswith("/as-organizations/"):
            return b'<a href="20260901.as-org2info.jsonl.gz">x</a> 20261001.as-org2info.jsonl.gz'
        if url.endswith(".as-org2info.jsonl.gz"):
            return gzip.compress(AS2ORG.encode())
        for month in self.months:
            if url.endswith(f"ixs_{month}.jsonl"):
                return IXS.encode()
            if url.endswith(f"ix-asns_{month}.jsonl"):
                return MEMBERS.encode()
        raise OSError("404")


@pytest.fixture(autouse=True)
def _few_names(monkeypatch):
    monkeypatch.setattr(table_mod, "NAMES_MIN", 1)


def test_originet_answers_by_the_longest_prefix(tmp_path):
    originet = pytest.importorskip("originet")
    snap = tmp_path / "routeviews-rv2-20261021-0800.pfx2as.gz"
    snap.write_bytes(gzip.compress("\n".join(SNAPSHOT).encode() + b"\n"))
    table = originet.Table.from_files(ipv4=str(snap))
    asns = table.lookup_asns(["10.0.0.1", "10.1.0.1", "10.1.2.3", "11.0.0.9", "12.0.0.1"])
    assert asns == [100, 200, 300, 400, None]


def test_refresh_loads_once_a_day_and_keeps_the_table_offline(tmp_path):
    clock = [1_792_700_000.0]  # October 2026: an IXP month is published
    loader = Loader()
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(), clock=lambda: clock[0], loader=loader)
    assert t.refresh() and t.lookup("10.1.2.3") == 300 and t.ixp("198.32.10.5") == "Inner IX"
    assert t.names[300] == "EXAMPLE-NET - Example, Inc., US" and t.names[64500] == "MEMBER"
    assert t.snapshot.endswith("20261021-0800.pfx2as.gz")
    assert t.refresh() and loader.online_checks == 1               # not again within the day
    clock[0] += table_mod.TABLE_REFRESH
    loader.online = False
    assert t.refresh() and t.lookup("10.1.2.3") == 300             # kept, network down
    assert loader.online_checks == 2 and loader.calls[-1] is False  # the cache not reread


def test_a_restart_without_network_uses_the_cached_snapshot(tmp_path):
    loader = Loader(online=False)
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(fail=True), clock=lambda: 0, loader=loader)
    assert t.refresh() and loader.calls[:2] == [False, True] and t.lookup("10.1.2.3") == 300


def test_nothing_anywhere_means_no_table(tmp_path):
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(fail=True), clock=lambda: 0,
                               loader=Loader(online=False, cached=False))
    assert not t.refresh() and t.lookup("10.1.2.3") is None


def test_a_snapshot_too_small_is_refused(tmp_path):
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(), clock=lambda: 0,
                               loader=Loader(prefixes=10))
    assert not t.refresh()


def test_a_loader_that_breaks_never_stops_the_caller(tmp_path):
    def broken(cache_dir, offline):
        raise RuntimeError("panic in the extension")
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(fail=True), clock=lambda: 0, loader=broken)
    assert t.refresh() is False


def test_the_hand_rolled_tables_files_are_removed(tmp_path):
    for name in ("pfx2as.gz", "pfx2as.name", "pfx2as.ranges"):
        (tmp_path / name).write_bytes(b"x")
    table_mod.RoutingTable(tmp_path, fetch=_Net(), clock=lambda: 0, loader=Loader()).refresh()
    assert not list(tmp_path.glob("pfx2as.*"))


def test_old_snapshots_are_pruned(tmp_path):
    for day in ("20261019-1200", "20261020-1000", "20261021-0800"):
        d = tmp_path / "routeviews-prefix2as" / "2026" / "10"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"routeviews-rv2-{day}.pfx2as.gz").write_bytes(b"x")
    (tmp_path / "routeviews-prefix2as" / "pfx2as-creation.log").write_text("index")
    assert table_mod.prune_snapshots(tmp_path, keep=2) == 1
    left = sorted(p.name for p in tmp_path.rglob("*.pfx2as.gz"))
    assert left == ["routeviews-rv2-20261020-1000.pfx2as.gz", "routeviews-rv2-20261021-0800.pfx2as.gz"]
    assert (tmp_path / "routeviews-prefix2as" / "pfx2as-creation.log").exists()


def test_the_ixp_dataset_names_exchanges_cities_and_members(tmp_path):
    data = table_mod.ixp_data(IXS.splitlines(), MEMBERS.splitlines())
    table_mod.write_index(tmp_path / "routes.idx", [], data, {}, {"routes": False})
    t = table_mod.Index(tmp_path / "routes.idx")
    t.ixp_member = t.member
    assert t.ixp("198.32.200.1") == "Wide IX (Dallas)" and t.ixp("198.32.10.5") == "Inner IX"
    assert t.ixp("198.32.11.0") == "Wide IX (Dallas)" and t.ixp("198.33.0.1") is None
    assert t.ixp("192.0.2.1") is None and t.ixp("2001:db8:1::5") is None   # v4 only here
    assert t.ixp_member("198.32.10.5") == 64500 and t.ixp_member("198.32.10.6") is None
    v6 = table_mod.ixp_data(IXS.splitlines(), MEMBERS.splitlines(), ipv6=True)
    assert "2001:db8:1::5" in v6["members"]


def test_an_address_on_an_exchange_lan_is_its_members(tmp_path):
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(), clock=lambda: 1_792_700_000,
                               loader=Loader())
    assert t.refresh() and t.lookup("198.32.10.5") == 64500


def test_the_ixp_dataset_of_last_month_when_this_one_is_not_out(tmp_path):
    net = _Net(months=("202609",))
    t = table_mod.RoutingTable(tmp_path, fetch=net, clock=lambda: 1_792_700_000,
                               loader=Loader())
    t.refresh()
    assert t.ixp("198.32.10.5") == "Inner IX" and (tmp_path / "ixp.source").read_text() == "202609"


def test_as2org_names_take_the_handle_and_the_organization():
    names = table_mod.as2org_names(AS2ORG.splitlines() + ["junk"])
    assert names == {300: "EXAMPLE-NET - Example, Inc., US", 64500: "MEMBER",
                     64510: "AS64510 - Example, Inc., US"}


def test_an_as_with_no_handle_and_no_organization_has_no_name():
    """Named by its own number, it read "AS64511 AS64511" on every chart."""
    assert 64511 not in table_mod.as2org_names(AS2ORG.splitlines())


def test_origin_comes_from_the_table_only(monkeypatch, tmp_path):
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(), clock=lambda: 0, loader=Loader())
    t.refresh()
    monkeypatch.setattr(table_mod, "_TABLE", t)
    assert table_mod.origin("10.1.2.3") == (300, "EXAMPLE-NET - Example, Inc., US")  # AS2Org
    assert table_mod.origin("64.1.1.1") is None                               # no route: none
    assert table_mod.origin("not an address") is None
    names, t.names = t.names, {}
    assert table_mod.origin("10.1.2.3") is None                     # no names yet: no answer
    t.names = names
    monkeypatch.setattr(table_mod, "_TABLE", None)
    assert table_mod.origin("10.1.2.3") is None                                # no table: none
    assert table_mod.as_name(300) == ""


def test_a_name_cached_as_the_number_itself_is_dropped_on_load(tmp_path):
    """The names file is rewritten only when AS2Org publishes a newer month:
    one written before the fix keeps "AS64511" for 64511 until then."""
    (tmp_path / "as2org.json").write_text(json.dumps(
        {"300": "EXAMPLE-NET - Example, Inc., US", "64511": "AS64511"}))
    (tmp_path / "as2org.source").write_text("20261001.as-org2info.jsonl.gz")
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(), clock=lambda: 0, loader=Loader())
    t.refresh()
    assert json.loads((tmp_path / "as2org.json").read_text())["64511"] == "AS64511"  # kept
    assert t.names[300] == "EXAMPLE-NET - Example, Inc., US" and 64511 not in t.names


def test_a_cached_table_loaded_offline_is_retried_online_next_time(tmp_path):
    clock = [0.0]
    loader = Loader(online=False)
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(fail=True), clock=lambda: clock[0],
                               loader=loader)
    assert t.refresh() and loader.calls[:2] == [False, True]
    clock[0] += 3600
    loader.online = True
    assert t.refresh() and loader.online_checks == 2                # not a day later
    clock[0] += 3600
    assert t.refresh() and loader.online_checks == 2                # now a day's wait


def test_a_members_port_on_an_announced_exchange_lan_is_the_members(tmp_path):
    snap = tmp_path / "announced.pfx2as"
    snap.write_text("198.32.10.0\t23\t18734\n")
    table_mod.write_index(tmp_path / "routes.idx", [("ipv4", snap)],
                          {"ranges": [], "members": {"198.32.10.5": 32098}}, {}, {"routes": True})
    t = table_mod.RoutingTable(tmp_path)
    t._open()
    assert t.lookup("198.32.10.5") == 32098 and t.lookup("198.32.10.9") == 18734


def test_an_address_two_ases_claim_names_neither():
    data = table_mod.ixp_data(IXS.splitlines(), MEMBERS.splitlines())
    assert "198.32.10.7" not in data["members"] and data["members"]["198.32.10.5"] == 64500


def test_a_month_whose_member_file_is_missing_falls_back_to_the_month_before(tmp_path):
    class HalfPublished(_Net):
        def __call__(self, url):
            if url.endswith("ix-asns_202610.jsonl"):
                self.asked.append(url)
                raise OSError("404")
            return super().__call__(url)

    net = HalfPublished(months=("202610", "202609"))
    t = table_mod.RoutingTable(tmp_path, fetch=net, clock=lambda: 1_792_700_000, loader=Loader())
    t.refresh()
    assert (tmp_path / "ixp.source").read_text() == "202609" and t.ixp("198.32.10.5")


def test_a_failed_download_is_retried_an_hour_later_not_every_call(tmp_path):
    clock = [1_792_700_000.0]
    net = _Net(fail=True)
    t = table_mod.RoutingTable(tmp_path, fetch=net, clock=lambda: clock[0], loader=Loader())
    t.refresh()
    first = len(net.asked)
    t.refresh()
    assert len(net.asked) == first                                   # no new attempt
    clock[0] += 3600
    t.refresh()
    assert len(net.asked) > first


# --- the index: the same answers, mapped instead of loaded ---

def _synthetic_routes(rng, version, count):
    """pfx2as lines with what real snapshots have: nested prefixes, a prefix
    listed twice, multi-origin and AS-set fields, AS 0, host routes, and
    unannounced space between them."""
    bits = 32 if version == 4 else 128
    lines, nets = [], []
    for _ in range(count):
        if nets and rng.random() < 0.5:       # inside one already there
            parent = rng.choice(nets)
            if parent.prefixlen == bits:
                continue
            length = rng.randint(parent.prefixlen + 1, min(bits, parent.prefixlen + 12))
            net = ipaddress.ip_network(
                (int(parent.network_address) + rng.getrandbits(bits - parent.prefixlen)
                 & ~((1 << (bits - length)) - 1) & ((1 << bits) - 1), length))
        else:
            length = rng.choice([8, 12, 16, 20, 22, 24] if version == 4 else [19, 24, 32, 40, 48])
            base = rng.getrandbits(bits) if version == 4 else (1 << 125) | rng.getrandbits(125)
            net = ipaddress.ip_network((base >> (bits - length) << (bits - length), length))
        nets.append(net)
        origin = rng.choice([str(rng.randint(1, 400_000)), f"{rng.randint(1, 65000)}_{rng.randint(1, 65000)}",
                             f"{rng.randint(1, 65000)},{rng.randint(1, 65000)}", "0", "4294967295"])
        lines.append(f"{net.network_address}\t{net.prefixlen}\t{origin}")
    lines += [lines[3].rsplit("\t", 1)[0] + "\t64999", lines[7].rsplit("\t", 1)[0] + "\t65001_65002"]
    return lines, nets


def _old_ixp(ranges, ip):
    """How the loaded table answered ``ixp()`` before the index."""
    import bisect

    x = table_mod._ip_int(ip)
    if x is None:
        return None
    i = bisect.bisect_right(ranges, [x, float("inf")]) - 1
    return ranges[i][2] if i >= 0 and ranges[i][1] >= x else None


def test_the_index_answers_exactly_as_originet_and_the_loaded_table(tmp_path, monkeypatch):
    """The proof that the index changes no answer: a few thousand addresses,
    IPv4 and IPv6, on prefix edges, exchange LANs and members' ports, and in
    unannounced space, against originet itself and the dict and bisection
    the loaded table used for the exchanges."""
    originet = pytest.importorskip("originet")
    monkeypatch.setattr(table_mod, "TABLE_MIN_PREFIXES", 1)
    rng = random.Random(2026)
    v4, nets4 = _synthetic_routes(rng, 4, 1500)
    v6, nets6 = _synthetic_routes(rng, 6, 700)
    cache = tmp_path / "originet" / "routeviews-prefix2as" / "2026" / "12"
    cache.mkdir(parents=True)
    (cache / "routeviews-rv2-20261207-1200.pfx2as.gz").write_bytes(
        gzip.compress(("# a comment\n\n" + "\n".join(v4) + "\n").encode()))
    (cache / "routeviews-rv6-20261207-1200.pfx2as.gz").write_bytes(
        gzip.compress(("\n".join(v6) + "\n").encode()))
    four, six = (cache / "routeviews-rv2-20261207-1200.pfx2as.gz",
                 cache / "routeviews-rv6-20261207-1200.pfx2as.gz")

    def loader(cache_dir, offline, ipv6=False):
        return originet.Table.from_files(ipv4=str(four), ipv6=str(six) if ipv6 else None)

    ixs = [json.dumps({"ix_id": i, "name": f"IX {i}", "city": "Town",
                       "prefixes": {"ipv4": [str(n)], "ipv6": [str(m)]}})
           for i, (n, m) in enumerate(zip(rng.sample([n for n in nets4 if n.prefixlen >= 20], 30),
                                          rng.sample([n for n in nets6 if n.prefixlen >= 40], 30)))]
    data = table_mod.ixp_data(ixs, [], ipv6=True)
    members = {}
    for start, end, _ in data["ranges"][:40]:
        for x in {start, (start + end) // 2, end}:
            members[str(ipaddress.ip_address(x) if x < 2**32 else ipaddress.IPv6Address(x))] = \
                rng.randint(1, 400_000)
    data["members"] = members
    (tmp_path / "ixp.json").write_text(json.dumps(data))
    names = {rng.randint(1, 400_000): f"NET-{i} - Network {i}, US" for i in range(500)}
    (tmp_path / "as2org.json").write_text(json.dumps(names))
    for name in ("ixp.source", "as2org.source"):
        (tmp_path / name).write_text("fresh")

    t = table_mod.RoutingTable(tmp_path, fetch=_Net(fail=True), clock=lambda: 1e10,
                               loader=loader, ipv6=True)
    t._stale = lambda path, ttl=0: False     # the IXP and names files are current
    assert t.refresh() and t.ready
    reference = loader(None, True, ipv6=True)

    addresses = [str(ipaddress.IPv4Address(rng.getrandbits(32))) for _ in range(800)]
    addresses += [str(ipaddress.IPv6Address(rng.getrandbits(128))) for _ in range(200)]
    addresses += [str(ipaddress.IPv6Address((1 << 125) | rng.getrandbits(125))) for _ in range(200)]
    for net in rng.sample(nets4, 300) + rng.sample(nets6, 200):
        for x in (int(net.network_address) - 1, int(net.network_address),
                  int(net.broadcast_address), int(net.broadcast_address) + 1):
            if 0 <= x < 2 ** net.max_prefixlen:
                addresses.append(str(type(net.network_address)(x)))
    for start, end, _ in data["ranges"]:
        for x in (start - 1, start, end, end + 1):
            addresses.append(str(ipaddress.IPv4Address(x) if x < 2**32 else ipaddress.IPv6Address(x)))
    addresses += list(members)
    addresses += ["0.0.0.0", "255.255.255.255", "::", "::1", "::ffff:" + addresses[0],
                  "::" + addresses[1], " " + addresses[2] + "\n", addresses[3] + "/32",
                  addresses[4] + "/24", "fe80::1%eth0", "010.1.1.1", "nonsense", ""]
    assert len(addresses) > 3000

    def answer(f, ip):
        try:
            return f(ip)
        except ValueError:
            return ValueError

    def old_lookup(ip):
        try:
            member = members.get(str(ipaddress.ip_address(ip)))
        except ValueError:
            member = None
        found = reference.lookup(ip)
        return member or (found.asn if found else None)

    seen = set()
    for ip in addresses:
        want = answer(reference.lookup, ip)
        want = want if want in (None, ValueError) else (want.asn, want.prefix)
        assert answer(t.route, ip) == want, ip
        assert answer(t.lookup, ip) == answer(old_lookup, ip), ip
        assert t.ixp(ip) == _old_ixp(data["ranges"], ip), ip
        assert t.ixp_member(ip) == answer(lambda a: members.get(str(ipaddress.ip_address(a))), ip) \
            if answer(ipaddress.ip_address, ip) is not ValueError else t.ixp_member(ip) is None, ip
        if isinstance(want, tuple):
            seen.add(want[0])
    assert len(seen) > 500 and dict(t.names) == names
    for number in list(names) + list(seen) + [0, 2**32, -1, "15169"]:
        assert t.names.get(number, "") == names.get(number, ""), number


def test_an_old_host_s_files_build_the_index_without_downloading_them_again(tmp_path):
    """The upgrade: originet's cache, ixp.json and as2org.json from before,
    no index. The first refresh builds it from them; CAIDA's IXP and AS2Org
    files are not fetched again before they are due."""
    clock = 1_792_700_000.0
    loader = Loader()
    loader(tmp_path / "originet", False)
    data = table_mod.ixp_data(IXS.splitlines(), MEMBERS.splitlines())
    (tmp_path / "ixp.json").write_text(json.dumps(data))
    (tmp_path / "as2org.json").write_text(json.dumps({"300": "OLD-NAME - Kept, US"}))
    (tmp_path / "ixp.source").write_text("202610")
    (tmp_path / "as2org.source").write_text("20261001.as-org2info.jsonl.gz")
    net = _Net()
    t = table_mod.RoutingTable(tmp_path, fetch=net, clock=lambda: clock, loader=loader)
    assert not (tmp_path / "routes.idx").exists()
    assert t.refresh() and (tmp_path / "routes.idx").exists()
    assert net.asked == []
    assert t.lookup("198.32.10.5") == 64500 and t.ixp("198.32.10.5") == "Inner IX"
    assert table_mod.origin.__module__ and t.names[300] == "OLD-NAME - Kept, US"


def test_the_index_is_rebuilt_only_when_what_it_is_built_from_changes(tmp_path):
    clock = [1_792_700_000.0]
    loader = Loader()
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(), clock=lambda: clock[0], loader=loader)
    assert t.refresh()
    built = (tmp_path / "routes.idx").stat().st_mtime_ns
    clock[0] += table_mod.TABLE_REFRESH                   # a day: checked, the same snapshot
    assert t.refresh() and loader.online_checks == 2
    assert (tmp_path / "routes.idx").stat().st_mtime_ns == built
    clock[0] += table_mod.IXP_REFRESH                     # a new month of IXPs
    data = json.loads((tmp_path / "ixp.json").read_text())
    data["members"]["198.32.10.9"] = 64999
    (tmp_path / "ixp.json").write_text(json.dumps(data))
    assert t.refresh() and t.lookup("198.32.10.9") == 64999


def test_an_index_that_disagrees_with_originet_is_never_used(tmp_path):
    loader = Loader()
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(), clock=lambda: 0, loader=loader)
    assert t.refresh() and t.lookup("10.1.2.3") == 300
    good = (tmp_path / "routes.idx").read_bytes()
    loader.lines = [*SNAPSHOT, "12.0.0.0\t8\t500"]       # a new snapshot...
    loader.lie_offline = True                             # ...that originet reads otherwise
    (next((tmp_path / "originet").rglob("*.pfx2as.gz"))).unlink()
    t.checked_at = -table_mod.TABLE_REFRESH
    t.refresh()
    assert (tmp_path / "routes.idx").read_bytes() == good and t.lookup("12.0.0.1") is None
    assert not (tmp_path / "routes.idx.tmp").exists()


def test_a_malformed_snapshot_fails_the_build_as_it_fails_originet(tmp_path):
    bad = tmp_path / "bad.pfx2as"
    for line in ("10.0.0.0\t33\t5", "10.0.0.0 8 5", "10.0.0.0\t8\tabc", "10.0.0.0\t8\t4294967296",
                 "2001:db8::\t32\t5"):
        bad.write_text(line + "\n")
        with pytest.raises(ValueError):
            list(table_mod.pfx2as_prefixes(bad, 4))
    bad.write_text("# comment\n\n10.0.0.5\t8\t 7_8\n")
    assert list(table_mod.pfx2as_prefixes(bad, 4)) == [(10 << 24, 8, 7)]


def test_the_real_table_is_refreshed_in_a_child_process(tmp_path, monkeypatch):
    """With CAIDA and originet for real, the downloads and the build run in
    a child (its memory is returned when it exits), never in the caller."""
    import subprocess

    seen = []

    def run(command, **kwargs):
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, stdout='log\n{"reached": true, "failed": ["ixp"]}\n')

    monkeypatch.setattr(subprocess, "run", run)
    t = table_mod.RoutingTable(tmp_path / "routing" / "public_ip", clock=lambda: 5000.0, ipv6=True)
    assert t._isolated and not t.refresh()
    command = seen[0]
    assert command[1] == "-I" and command[2].endswith("asn.py") and command[3] == "refresh"
    assert command[4:] == [str(tmp_path / "routing" / "public_ip"), "--ipv6", "--table",
                           "--ixp", "--names"]
    assert t._reached and t.checked_at == 5000.0 and "ixp" in t._failed_at


def test_the_child_really_runs_as_a_script(tmp_path):
    """``python -I asn.py refresh DIR`` with nothing due: no download, the
    index built from the files there are, one JSON line out."""
    import subprocess
    import sys

    (tmp_path / "public_ip").mkdir()
    (tmp_path / "public_ip" / "as2org.json").write_text(json.dumps({"300": "EXAMPLE-NET"}))
    done = subprocess.run([sys.executable, "-I", table_mod.__file__, "refresh",
                           str(tmp_path / "public_ip")], capture_output=True, text=True,
                          timeout=120, check=False)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1])["built"] is True
    index = table_mod.Index(tmp_path / "public_ip" / "routes.idx")
    assert index.names[300] == "EXAMPLE-NET" and not index.routes


def test_an_index_with_routes_is_never_replaced_by_one_without(tmp_path):
    loader = Loader()
    t = table_mod.RoutingTable(tmp_path, fetch=_Net(), clock=lambda: 1_792_700_000.0,
                               loader=loader)
    assert t.refresh()
    for snap in (tmp_path / "originet").rglob("*.pfx2as.gz"):
        snap.unlink()
    loader.online = False
    (tmp_path / "as2org.json").write_text(json.dumps({"300": "RENAMED"}))
    out = table_mod.refresh_files(tmp_path, table=True, fetch=_Net(fail=True), loader=loader)
    assert not out["built"] and table_mod.read_head(tmp_path / "routes.idx")["routes"]


def test_a_child_that_crashes_retries_the_due_downloads_an_hour_later(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda command, **kw: subprocess.CompletedProcess(
        command, -9, stdout=""))
    t = table_mod.RoutingTable(tmp_path, clock=lambda: 100.0)
    t.refresh()
    assert t._failed_at == {"ixp": 100.0, "as2org": 100.0}


def test_a_child_that_fails_keeps_the_caller_running(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda command, **kw: subprocess.CompletedProcess(
        command, 1, stdout=""))
    t = table_mod.RoutingTable(tmp_path, clock=lambda: 0.0)
    assert t.refresh() is False and not t._reached


def test_the_child_runs_one_refresh_under_the_lock_and_prints_it(tmp_path, monkeypatch, capsys):
    calls = []

    def refresh_files(directory, **kwargs):
        calls.append((directory, kwargs, (tmp_path / ".routing-build.lock").exists()))
        return {"reached": True, "failed": [], "built": True}

    monkeypatch.setattr(table_mod, "refresh_files", refresh_files)
    assert table_mod.main(["refresh", str(tmp_path / "public_ip"), "--ipv6", "--names"]) == 0
    assert calls == [(tmp_path / "public_ip",
                      {"ipv6": True, "table": False, "ixp": False, "names": True}, True)]
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["built"] is True


def test_names_read_like_the_dict_they_were(tmp_path):
    names = {300: "EXAMPLE-NET - Example, Inc., US", 7: "SEVEN", 4294967295: "LAST"}
    table_mod.write_index(tmp_path / "routes.idx", [], None, names, {"routes": False})
    index = table_mod.Index(tmp_path / "routes.idx")
    assert dict(index.names) == names and len(index.names) == 3 and list(index.names) == [7, 300, 4294967295]
    assert index.names.get(8, "") == "" and index.names.get("300", "") == "" and 7 in index.names
    assert index.names.get(-1) is None and index.names.get(2**40) is None
    assert not index.routes and index.route("10.0.0.1") is None and not index.has_ixp


def test_an_index_of_another_format_is_not_read(tmp_path):
    (tmp_path / "routes.idx").write_bytes(b"garbage")
    t = table_mod.RoutingTable(tmp_path)
    t._open()
    assert t._index is None and table_mod.read_head(tmp_path / "routes.idx") is None


class _Answer(list):
    """dnspython's answer, as far as resolve() and addresses() read it."""
    response = type("Resp", (), {"answer": []})()


class _Resolver:
    def __init__(self, ips):
        self.ips = ips

    def resolve(self, host, rdtype):
        return _Answer(self.ips)


def test_a_filtering_resolver_s_blocked_answer_is_not_an_address():
    # AdGuard Home and Pi-hole answer a blocked name with 0.0.0.0 (or ::):
    # nothing was ever measured there, so it is no answer
    assert asn.resolve("sentry.io", _Resolver(["0.0.0.0"])) is None
    assert asn.addresses("sentry.io", _Resolver(["0.0.0.0"])) == []
    assert asn.resolve("x.example", _Resolver(["0.0.0.0", "198.51.100.7"])) == ("198.51.100.7", [])
    assert asn.addresses("x.example", _Resolver(["198.51.100.7", "0.0.0.0"])) == ["198.51.100.7"]
    assert asn.blocked("::") and asn.blocked("0.0.0.0") and not asn.blocked("10.0.0.1")
