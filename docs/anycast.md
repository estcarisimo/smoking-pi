# The anycast label from the LACeS census

Smoking Pi says a target is anycast only when the LACeS anycast census
lists its addresses. LACeS is the University of Twente's daily census of
anycast prefixes on the Internet, the successor of MAnycast2. The Pro
exporter downloads the census once a week and looks up every address that
each target's host resolves to. It writes the result on `target_labels`,
beside the target's [delivery kind](taxonomy.md#delivery), and the
dashboards print it next to congestion periods and in the **Delivered by**
tile.

The label is context. It does not change which periods are detected,
stored, or marked, and it hides nothing.

## What the census measures

Every day, the census probes a responsive address in each /24 (IPv4) and
/48 (IPv6) prefix that its hitlists cover. It counts the sites that answer
by three methods. The published file lists each prefix in which at least one
method saw more than one site.

**AB, anycast-based.** LACeS sends probes from its own anycast
deployment and counts how many of its sites receive the replies. A unicast
address replies to the one site nearest to it. An anycast address replies
from several of its own sites, so the replies reach several LACeS sites.
AB is the number of LACeS sites that received replies. The method has
known false positives when fewer than 4 sites receive replies.

**GCD, latency-based.** Vantage points in CAIDA Ark and the TANGLED testbed
measure the round trip to the address. Each round trip bounds how far
away the answering server can be. When two of those disks do not
overlap, the speed of light rules out one server, so the address answers
from at least two places. GCD is the number of sites that the disks prove.
The method rarely reports anycast that is not there, but it misses
anycast whose sites are close together.

**CHAOS, label-based.** For DNS servers, LACeS reads the
`hostname.bind`, `id.server`, and NSID answers. Those labels often encode
a site name, and LACeS checks each site against the round trips. CHAOS
works only for DNS servers that publish such labels.

Each row also has `partial` (only part of the /24 is anycast, IPv4 only),
the AS that announces the prefix, and the geolocated sites.

## The label on each address

The census README recommends two filters. Smoking Pi uses them as they
are:

| Class | Filter | What it says |
| --- | --- | --- |
| `high` | `(AB > 3) or (GCD > 1) or (CHAOS > 1)` | High confidence: the census measured several sites. |
| `comprehensive` | `(AB > 1) or (GCD > 1) or (CHAOS > 1)`, and not `high` | Only AB saw 2 or 3 sites, the range where AB has false positives. |
| `absent` | Not in the census | The census did not detect anycast in this /24. |

A /24 that is `absent` is not proof of unicast. The census may have no
responsive address in that /24, and GCD misses regional anycast.

## The label on a target

A target can resolve to several addresses. The exporter labels the target
from every IPv4 address in the host's latest DNS answer, kept a day:

| `anycast` | Rule |
| --- | --- |
| `high` | Every address is in the census, each at `high`. |
| `comprehensive` | Every address is in the census, and at least one is `comprehensive` only. |
| `mixed` | Some of the addresses are in the census, and some are not. |
| `absent` | None of the addresses is in the census. |
| `unknown` | No census is loaded yet, or the host has no IPv4 address. |
| `off` | `ANYCAST_CENSUS` is off. |

The `target_labels` point carries these fields beside the existing
ones, which do not change:

| Field | Type | Meaning |
| --- | --- | --- |
| `anycast` | string | The target's class, from the table above. |
| `anycast_census` | string | The census date (`2026-12-21`), empty without a census. |
| `anycast_addresses` | integer | Addresses the host resolved to. |
| `anycast_listed` | integer | How many of those addresses the census lists. |
| `anycast_ab` | integer | The highest AB over the listed addresses. |
| `anycast_gcd` | integer | The highest GCD over the listed addresses. |
| `anycast_chaos` | integer | The highest CHAOS over the listed addresses. |
| `anycast_sites` | integer | The most geolocated sites over the listed addresses. |
| `anycast_partial` | boolean | Whether any listed /24 is only partly anycast. |

The exporter writes a new point when any field changes, including the
census date, so each target gets at least one point a week. A host whose
DNS answer rotates among many addresses, such as `www.amazon.com`, can
change class from one day to the next and get a point each time.

The dashboards read the target's latest label, not the label it had
when a period happened. A period from last month shows this week's
census note, and the note can change when DNS returns other addresses.

## Anycast is not the CDN mark

The [congestion mark](inference.md#anycast-destinations) "edge change
likely (CDN destination)" comes from the delivery kind `cdn`, not from
the census. A CDN can move a target to another edge by routing, which is
anycast, or by DNS, which is not. Smoking Pi keeps the two statements
apart:

| Target | Kind `cdn` | Census | The congestion period reads |
| --- | --- | --- | --- |
| `uba_ar` (Imperva) | yes | `high` | Edge change likely (CDN destination), and the census lists it as anycast. |
| `Amazon` (CloudFront) | yes | `mixed` | Edge change likely (CDN destination), and the census lists some of its addresses. |
| `CloudflareDNS` (1.1.1.1) | no | `high` | Persistent congestion, and the census lists it as anycast. |
| `Facebook` | no | `absent` | Persistent congestion. |

The two `cdn` rows have one exception. A period that the triage measured
as a queue (`tri_shape` is `queue`) reads as persistent congestion, without
the mark. The census sentence stays.

Census anycast does not predict a floor that moves between levels. On the
reference Pi, six targets are `high` and have a measured floor: `uba_ar`,
`Apple`, `NYT`, `SpotifyWebPlayer`, `UdeSA`, and `cloudflare`. Only
`uba_ar` hops between floor levels, checked on 2026-12-21. `Amazon` hops
too, but DNS hands out 22 addresses for `www.amazon.com`, and the hop is
the address changing, which is not anycast. To learn what a period's floor
did, read the floor itself. The vertical triage's floor shape
(`tri_shape`) measures whether the floor queued, hopped between levels, or
rose and stayed ([vertical
triage](inference.md#which-other-layers-moved-vertical-triage)). The
latency panels on [Target Detail](target-detail.md) show the levels.

## What the label cannot tell you

- Which site answered a given ping. The census counts sites from its own
  vantage points, not from your Pi.
- Whether the answering site changed during a period.
- Whether a `comprehensive` prefix is anycast. AB with 2 or 3 sites has
  false positives.
- Whether an `absent` target is unicast.
- Anything about IPv6 targets. The Pi has no global IPv6, and the exporter
  looks up IPv4 addresses only.

## Download, refresh, and offline hosts

The SmokePing container downloads `IPv4-latest.csv.gz` from
`https://manycast.net/api/v1/export/` (about 5 MB) and stores a compact
index in `<SMOKEPING_CONFIG_DIR>/routing/anycast/census-ipv4.json` in the
state volume. It records the census date from the file name that the
server sends. Lookups are local, so no address leaves the Pi.

- The exporter checks every five minutes and downloads a new copy when the
  one in use is a week old. The census changes daily, and its hitlists are
  rebuilt weekly.
- A download that fails, or a file that does not parse, keeps the copy in
  use. The exporter tries again an hour later.
- With no copy yet, every target is `unknown` until the first download
  succeeds.

Two settings in the **Anycast census** section control the download:

```bash
smoking-pi config set ANYCAST_CENSUS false
```

`ANYCAST_CENSUS=false` stops the download on a host with no outbound
access. Every target then reads `off`.

```bash
smoking-pi config set ANYCAST_CENSUS_URL https://mirror.example/census/
```

`ANYCAST_CENSUS_URL` points to a mirror that serves the same
`IPv4-latest.csv.gz`. The exporter dates each copy from the file name in
the `Content-Disposition` header, as manycast.net sends it. Without that
header it uses the day of `Last-Modified`, and without either, the day of
the download. A mirror that sends neither header hides its age from the
doctor.

The doctor's [`targets-labeled`](doctor.md#targets-labeled) check warns
when no target has a census behind its label, and when the census in use
is more than 14 days old.

## License and citation

The census data is licensed
[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) by
the University of Twente. Its `ASN` and `backing_prefix` columns derive
from CAIDA's RouteViews prefix-to-AS data, and its `locations` from
GeoNames ([ATTRIBUTION.md](https://github.com/ut-dacs/anycast-census/blob/main/ATTRIBUTION.md)).
Each Pi downloads the census for its own use. Smoking Pi never commits it
to this repository and never bakes it into an image. If you publish
results that use the label, cite the census:

> Remi Hendriks, Matthew Luckie, Mattijs Jonker, Raffaele Sommese, and
> Roland van Rijswijk-Deij. 2025. LACeS: An Open, Fast, Responsible and
> Efficient Longitudinal Anycast Census System. In *Proceedings of the
> 2025 ACM Internet Measurement Conference (IMC '25)*, 445–461.
> [doi:10.1145/3730567.3764484](https://doi.org/10.1145/3730567.3764484)

The census, its methods, and its tools are at
[github.com/ut-dacs/anycast-census](https://github.com/ut-dacs/anycast-census)
and [manycast.net](https://manycast.net).
