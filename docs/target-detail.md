# One target, every layer

The **Target Detail** dashboard answers "show me everything about this one
destination". Pick a target from the dropdown, and one page shows what
Smoking Pi measures for it, layer by layer:

| Layer | Measurement | What it tells you |
| --- | --- | --- |
| ICMP | `latency` | The network path, with no application in the way |
| TCP handshake | `tcp_latency` | SYN / SYN-ACK to port 443: the transport floor under HTTP |
| HTTP/1.1, HTTP/2, HTTP/3 | `http_latency` | A HEAD request over each version, and how often one failed |
| DNS | `dns_latency` | A query answered by this target, when the target is a resolver |

Open it from the Overview's *Where to look next* list, or click a target
name on another dashboard. The **Target detail** link at the top of
Individual Pings and HTTP by Version carries the target you are looking
at. The dashboard reads InfluxDB, so the ClickHouse backend does not have
it yet.

## The first row

**Time since the last measurement** is the age of the newest point in the
selected range. It is green within 11 minutes (two steps at the default
5-minute step), orange within a day and red beyond. A red tile means every
number beside it is history, however recent the range looks.

**Is it measured now?** reads "measured in the last 24 h" when the target
wrote a point in that time. Otherwise it says when the target stopped. A
retired Netflix appliance name, such as `Ocean_Reef_…_5`, points to the
live `Netflix_<slot>_<site>` target with the same slot number: "retired
name: its slot is measured as `Netflix_5_ATL`". Click the text to open it.
Any other name reads "nothing measured since", which means the target was
removed or its probe stopped. The target dropdown offers only names measured in the
last 24 hours, so a retired name opens only from a link or a bookmark.

**Monitor deaf in range** is how many minutes in the range this Pi's own
radio heard nothing. It says "none" on a wired Pi. The loss tiles include
those minutes, so subtract them before you blame the destination. On a
range of months it is the slowest tile, because it reads every Wi-Fi
sample. The gray *Monitor deaf* annotation can span longer than the tile's
minutes, because an inference period around a short hang covers clean
hours beside it.

**Service** shows the target's service name with its categories over it,
from the [service taxonomy](taxonomy.md). "unknown (no rule yet)" means no
rule labels the target. **Delivered by** shows the operator of the network
the host answers from, with its kind ("CDN", "embedded cache"). "network
not identified" means the host has no IPv4 answer yet. When the
[LACeS anycast census](anycast.md) lists the host's addresses, the kind is
followed by "anycast (LACeS census)", or by "some addresses anycast (LACeS
census)" when it lists only some. Both read "no label
yet" until the exporter writes a label.

## Layer tiles and charts

The tiles give each layer's median and loss over the range. A layer with
no probe, or no data in the range, says **not measured**. A tile's median
is the median of SmokePing's per-cycle medians, so it can differ slightly
from the chart's line.

On each latency chart, the line is the median and the band the 10th to
90th percentile of every ping in the point's window. HTTP draws one median
line per version instead. A window is one 5-minute cycle on a short range
and several on a long one: at 30 days, about eight. The percentiles pool
every ping in the window rather than average each cycle's percentiles, so
the slow pings a long range is opened to find stay visible.

![Target Detail at 30 days on a staging Pi: the band before (an average of
each cycle's percentiles) and after (the percentiles of every ping in the
window)](img/target-detail-percentiles-30d.png)

Resolvers are targets of their own. `Google` has ICMP, TCP and HTTP but no
DNS layer, so its DNS charts say "no DNS data for this target in this
range". Google's resolver is the **GoogleDNS** target.

The collapsed **Path (experimental)** row shows the traceroute to the
target, when the path meter is on. See
[The path to each destination](path.md).

## Jitter, as Jitterbug sees it

Under the ICMP latency chart, **jitter, as Jitterbug sees it** draws the
signal that [Jitterbug](inference.md#persistent-congestion-jitterbug)'s
KS test compares: `rtt[i+1] − rtt[i]` between consecutive stored pings. The
line is the mean of the absolute value in each point's window. The band is
the 10th to 90th percentile of the signed samples. The window is at least
15 minutes, Jitterbug's bin.

It is not the jitter between pings in the order they were sent. SmokePing
stores each cycle's pings sorted, and Jitterbug reads them as `ping1,
ping10, ping2 … ping9`, then the next cycle. So the chart rises with the
spread of the pings inside each cycle. A congested path whose median looks
like a flat plateau can still spread its pings over tens of milliseconds,
and that spread shows here.

The chart is computed from the stored pings, so it works with the
inference service off, over any range the database keeps. It never feeds
an alert. Internet Topology's *Path evolution* draws the same chart for
the destination it follows.

![Target Detail: latency, loss and jitter stacked for one destination over
two days](img/target-detail-jitter.png)

![Target Detail over eleven days: three humps that show in latency, loss
and jitter together](img/target-detail-jitter-11d.png)

## What the inference module marks on the charts

With the [inference module](inference.md) on (`smoking-pi enable
inference`, experimental), the charts carry its periods as shaded
annotations. Hover one for its numbers. Each has a toggle at the top of the
dashboard.

- **Persistent congestion (Jitterbug, experimental)**, orange: the minimum
  RTT rose and stayed. The text gives the jump, Jitterbug's `confidence`,
  the `coverage` and the KS test's p-value. "coverage 0.67" means a third
  of the span had no data, from a hang or a reboot. On a CDN destination it
  adds *edge change likely (CDN destination)* ([CDN and anycast
  destinations](inference.md#anycast-destinations)), unless the triage
  measured a queue in that period. On a target that the
  [LACeS anycast census](anycast.md) lists, the text also says so, CDN or
  not. That sentence is context. Census anycast does not mean that the
  floor moved between levels.
- **Loss degradation (experimental)**, red: this target's loss rose for a
  while. A burst, one 15-minute bin that carried all the loss, is shaded
  over that bin only.
- **Monitor deaf (experimental)**, gray: a period whose loss fell mostly
  while this Pi's radio heard nothing.
- **Whole connection loss (experimental)**, dark red: a period found on
  every destination's loss together. It is the house's period, so it
  appears on every target's page. A target's own degradation inside it is
  part of something larger. The **Connectivity & Quality** link at the top
  opens the same range there, where the *Whole connection* table says who
  lost.

## How targets pair across probes

Each probe writes its own target name. The dashboard pairs them by the
name without its probe suffix, ignoring case:

- `Google` (ICMP), `Google_tcp443` (TCP), and `Google_h1`, `Google_h2`,
  `Google_h3` (HTTP) are all **Google**.
- The DNS wizard's `W_<service>_icmp`, `_tcp`, `_h1`, `_h2` and `_h3` are
  all **W_&lt;service&gt;**.

A link can carry any of these names, such as `Google_h2` or `google`. The
pairing has limits:

- A target added under a different base name on another probe (`goog` for
  ICMP and `Google_h2` for HTTP) shows as two entries. Give related targets
  the same base name.
- An IPv6 twin has its own name (`Google6`), so it is its own entry.
- Two targets with the same name in one measurement, in two categories or
  differing only in case, are drawn together and their bands mix. Keep
  names unique.
- The DNS wizard's targets have no DNS layer, so their DNS tile always says
  "not measured". The DNS Wizard dashboard covers their DNS.
