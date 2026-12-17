# The path to each destination (experimental)

!!! warning "Experimental"
    The path meter is off by default, is not in the alert path, and may
    change or go away without a deprecation period. Its results show on the
    Target Detail dashboard; nothing pages anyone.

The latency measurements do not say which way the packets went. The
`pathmeter` service traces the path to every measured destination once an
hour, so that a latency step can be read next to the path it happened on.

```bash
smoking-pi enable pathmeter
```

It needs Pro with InfluxDB. It traces IPv4 only, like the rest of the
measurements on a Pi with no global IPv6 ([IPv6 gating](ipv6-gating.md)).

## What it does

Every `PATHMETER_INTERVAL` seconds (default 3600):

1. **What to trace.** Every target measured in the last two hours, by its
   base name: `Google`, `Google_tcp443` and `Google_h2` are one
   destination, as on [Target Detail](target-detail.md). Names are resolved
   every cycle. Names that resolve to the same address are traced once.
2. **How.** A Paris traceroute over ICMP, with
   [scamper](https://www.caida.org/catalog/software/scamper/). Every probe
   to one destination keeps the same flow identifier, every cycle, so a
   load balancer keeps them on one path. Plain `traceroute` and `mtr`
   change the identifier on every probe, and behind a load balancer they
   draw a path that does not exist. Each hop gets one probe and one second
   to answer. A trace gives up after five silent hops in a row. All the
   probes of a cycle share one pace, `PATHMETER_PPS` (default 5 per
   second). A cycle of 76 destinations takes about two minutes.
3. **The router never sees a burst.** The first hops are the same for every
   destination: the home router, then the access network. Each cycle traces
   four destinations from hop 1, the ones whose last full trace is the
   oldest. It traces every other destination from the first hop past the
   shared ones. The router and each shared hop therefore receive at most
   four probes a cycle, eight in the first cycles, however many
   destinations there are. Every destination is traced from hop 1 once
   every *destinations ÷ 4* cycles, 19 hours for 76. When a full trace
   shows that the access path moved, the shared hops move with it in the
   same cycle.
4. **What changed.** A path counts as changed when a hop that answered both
   times answered from another address, or the destination got nearer or
   further, in two traces in a row. A single different trace is only a
   candidate, so a load balancer is not a change. A change of AS path (see
   [Where the networks come from](#where-the-networks-come-from)) is
   flagged on its own. A name that resolves to a new address starts a new
   path, not a path change.

## During a loss episode

When every destination loses packets at once, the question is where:
inside the access network every path shares, or beyond it. While a shared
loss episode lasts, the path meter traces the destinations it hit every
five minutes.

- **What an episode is.** The alerter's widespread rule, as
  `get_loss_events` reports it: `WIDESPREAD_PCT` (80 %) of the targets
  reporting in a probe cycle had a loss event of at least
  `WIDESPREAD_LOSS_PCT` (30 %). The episode is under way while its last
  lossy cycle is at most three steps old. An episode read as this host's
  own uplink or its own DNS is not traced. On a
  [probe with no store](probe-no-store.md#traces-during-a-loss-episode),
  the fleet's lead applies the rule and tells the probe.
- **What a round traces.** The destinations with a loss event first, then
  the others, the one traced longest ago first. One trace per round starts
  at hop 1, so the home router gets at most twelve extra probes an hour.
  The others start past the shared hops. No name is resolved during an
  episode.
- **The cap.** At most `PATHMETER_EPISODE_TRACES_PER_HOUR` traces (default
  60, five a round) in any sixty minutes. A ledger in the service's state
  volume keeps the count across a restart. Destinations a round left out
  are counted as `capped`. Rounds never run beside the hourly cycle, so
  `PATHMETER_PPS` holds over both.

Round traces are tagged `trigger=episode` and never count toward path
changes. On Target Detail, a range that ends during an episode shows the
last round's trace as **Last trace in range**.

To read them, compare rounds. If the hop-1 trace goes silent inside the
shared hops and the paths beyond go silent too, the loss is in the access
network. If the shared hops keep answering and the paths go silent at
different places, the loss is beyond it. Routers rate-limit their replies,
so one silent hop is not evidence.

## Where it shows

On **Target Detail**, open the collapsed **Path (experimental)** row:

![Target Detail's Path row: the last trace to Cloudflare, hop by hop, each network's hops in its own color and the house's own hops blurred; no change in the range, and the destination thirteen hops away](img/path-row.png)

- **Last trace in range**: hop, address, name, AS and reply time of the
  last trace in the selected range. Pick an earlier range to see the path
  as it was then. Hops that did not answer are left out. Shared first hops
  of a destination traced past them show no reply time.

  Each row takes its network's color, so the hand-off from one network to
  the next stands out. The color is fixed per AS number, but two networks
  can share one, so read the AS column when two blocks of one color touch.
  Hops with no AS and private, CGNAT, loopback, link-local and ULA
  addresses are gray.

  ![Two last traces, dark and light theme: the house's private hops in gray, its access network in orange, the next network in green, then Cloudflare in purple and Facebook in red; the house's own hops blurred](img/path-hops.png)
- **Path changes**: when the AS path, the hops or the address changed in
  the range.
- **Hops to the destination**: how far away the destination answered, per
  trace.
- **Hop reply time, calm vs hot** and **hop reply time minus its calm
  median, per trace**: where on the path the end-to-end RTT rose.

The **Path changed (experimental)** annotation marks confirmed changes on
every panel of the dashboard.

### Where the RTT rose: calm vs hot

Each hourly trace is called hot or calm from the target's own ICMP median
at that time, against the range's median. It is hot at 1.5 times the median
and at least 20 ms above it. It is calm at no more than 10 % or 5 ms above
it, whichever is larger. Traces in between are left out. The range's median
is the calm level only while the target was congested for less than half
the range.

The table gives each hop's reply time when calm and when hot, and the
*step*: hot p50 minus calm p50. A hop *persists downstream* when its step is
at least half the end-to-end step and so is every later hop's. *Starts
here* marks the first such hop. A hop needs three hot and three calm traces
to be judged. The status history shows the same in time: one column per
trace, one row per hop, and the end-to-end RTT as the last row.

![Target Detail over a week with two congestion humps to a distant
destination: the table's step turns red at the first router of the transit
network that carries the long haul and stays red down to the destination,
and the status history shows both humps starting at that hop; every hop
blurred, so the picture names no network](img/path-hop-rtt.png)

Read these panels for where to look, not as a measurement of each router:

- A hop's reply time is its own slow path answering, rate-limited, over a
  return path that may differ from the forward one. A slow or silent hop
  says nothing about the traffic going through it.
- Only a step that persists at every later hop, through to the
  destination, locates where the RTT rose. Even then, it does not say in
  which direction.
- With one probe per hop an hour, a week holds a dozen hot traces at best.
- A route variant is a row of its own, and can turn the hops before it to
  *no*. Read the rows around it.

With the [inference module](inference.md#shared-path-segments-a-hypothesis-of-where)
also on, every loss period the whole connection shared gets a hypothesis of
where a common cause would sit. Connectivity & Quality lists it under *who
lost*. The [Internet Topology](topology.md) dashboard puts every
destination's path side by side.

## Where the networks come from

Each hop's network, its origin AS, is looked up on the Pi with
[originet](https://github.com/estcarisimo/originet), a longest-prefix-match
table over CAIDA's daily
[RouteViews prefix-to-AS](https://publicdata.caida.org/datasets/routing/routeviews-prefix2as/)
snapshot. No query leaves the Pi per address. A prefix that several
networks announce reports the first of them.

A router can answer from its port on an exchange point's LAN (an IXP).
That hop is named by the exchange, in the **exchange (IXP)** column, and its
network is the member that uses the port, not whoever announces the LAN.
Both come from CAIDA's monthly
[IXP dataset](https://publicdata.caida.org/datasets/ixps/). An address the
dataset lists under two networks keeps the network that announces the
exchange's prefix. A private hop has no network.

Each network's name, such as `HURRICANE - Hurricane Electric LLC, US`,
comes from CAIDA's monthly
[AS Organizations](https://publicdata.caida.org/datasets/as-organizations/)
dataset.

The Pi checks for a new routing snapshot daily and for new IXP and name
files weekly, and keeps them in the service's state volume with an index,
`routes.idx`, of about 20 MB. A failed download keeps what is loaded and is
retried an hour later. A snapshot with fewer than half a million prefixes
is refused. The other services that label addresses read the same index, so
a hop's network matches the service labels for the same address.

The data is CAIDA's
([RouteViews prefix-to-AS](https://www.caida.org/catalog/datasets/routeviews-prefix2as/),
[IXPs](https://www.caida.org/catalog/datasets/ixps/),
[AS Organizations](https://www.caida.org/catalog/datasets/as-organizations/)).
The Pi downloads it for its own use; it is not shipped in an image. Cite it
if you publish results from it.

## Router names

The path table shows each hop's reverse DNS name (PTR). Operators often put
a city or airport code in it, so a name is often the best hint of where a
router is. It is also only a name: operators let names go stale, and some
set none. A name is never used to
judge a path, and a renamed router is not a path change.

Only public addresses are looked up, through the Pi's resolver. A name is
asked again after a week, a missing name after a day, and a failed query
after an hour. A cycle asks at most 100 new names, eight at a time.

## What it costs

At the defaults, the reference house's 76 destinations take about 600
probes an hour and a few MB a day. The home router receives four of them an
hour. `smoking-pi budget` shows the path meter as a `Traceroute` row with
what its cycles sent in the last day, and counts it in the totals that
[admission](measurement-budget.md#admission) checks a change against.

The episode rounds are reserved at their worst case, as an `EpisodeTraces`
row: the hourly cap times the probes a round trace costs (13 until measured).
At the default cap that is about 780 probes an hour, counted whether an
episode is under way or not.

Admission does not refuse `smoking-pi enable pathmeter`. On a connection
close to a ceiling, check `smoking-pi budget` first.

The routing data costs about 17 MB on the first start, then about 4 MB a
day when CAIDA publishes a snapshot and 13 MB a month for the IXP and name
files. `smoking-pi budget` does not count it; the netmeter counts it under
`pathmeter`.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `PATHMETER_INTERVAL` | 3600 | Seconds between cycles; at least 600 |
| `PATHMETER_PPS` | 5 | Probes per second, every probe of a cycle together; at most 100 |
| `PATHMETER_EPISODE_TRACES_PER_HOUR` | 60 | Traces in any hour [during a loss episode](#during-a-loss-episode); 0 turns them off; at most 1200 |

`smoking-pi config set PATHMETER_INTERVAL 7200` changes one.

## In InfluxDB

Tagged `target` (the base name) and `category`, stamped at the cycle's
start:

- `path_trace`, one point per destination and cycle: `dst`, `hops`,
  `reached`, `path` (`addr|addr|*|…`, `*` a silent hop), `path_hash`,
  `as_path` (`64500 64501 15169`), `changed`, `as_changed`, `dst_changed`,
  `first_hop`.
- `path_hop`, one point per hop that answered, also tagged `ttl` (`01`,
  `02`…): `addr`, `ptr` when it has a name, `asn` when known, `as_name`
  (`HANDLE - Organization, CC`) when known, `ixp` on an exchange LAN, and
  `rtt_ms`.
- `pathmeter_pass`, one point per cycle: `traces`, `probes`, `seconds`,
  `failed`, `prefix_hops`, `full_traces`.

Episode rounds write the same three measurements tagged `trigger=episode`,
with `episode` (the episode's start, an ISO time) on `path_trace` and
`capped` on `pathmeter_pass`. Hourly points have no `trigger` tag. To leave
the rounds out: `filter(fn: (r) => not exists r.trigger)`.

Addresses are fields, not tags, so routers do not multiply series.

## Privileges

The container runs on the host network, so the first hop is the house's
router, not a Docker bridge. It drops every capability but four: `NET_RAW`
for the probes, and `SYS_CHROOT`, `SETUID` and `SETGID` for scamper's
privilege separation. Scamper parses replies as `nobody`, chrooted in an
empty directory.
