# Connectivity and quality

The **Connectivity & Quality** dashboard answers "is the connection's
quality changing, and when?". It puts the selected range, seven days by
default, on one time axis, so a burst of loss, a step in latency and a
detected episode line up. Below that, it shows the last 30 days by hour of
day, where a daily pattern stands out.

![The Connectivity & Quality dashboard over seven days](img/connectivity-quality.png)

Open it from the Overview's *Where to look next* list or the *SmokePing
dashboards* list. It reads InfluxDB, so Pro with ClickHouse does not have
it.

The **Service category** variable at the top narrows the destinations to
one or more [service categories](taxonomy.md), such as video or gaming.
All, the default, counts every destination, labeled or not. The
whole-connection rows are not narrowed.

## At a glance

| Tile | What it counts |
| --- | --- |
| Mean loss, destinations | Share of pings lost across every destination |
| Probe cycles with loss on 2+ destinations | Share of 5-minute cycles in which two or more destinations lost packets |
| Loss degradation periods | Periods the inference module found, when it is on |
| Persistent congestion periods | Periods Jitterbug labeled congested, when it is on |

"Destinations" leaves out the ISP gateway, which rate-limits ICMP and has a
loss floor of its own. It also leaves out the DNS wizard's targets,
because many CDNs drop ICMP.

The second tile is usually the more telling one. One destination losing
packets is that destination's problem. Two or more losing in the same cycle
point at something they share: the house, the line or the ISP. With a
different [frequency](measurement-frequency.md), the share still compares
day to day, but it is no longer a count of probe rounds.

## On one time axis

- **ICMP loss by category (0–10 %).** The Overview's loss panel, zoomed to
  where everyday loss lives. A red dot on the top edge marks each window
  that ran off the scale, and the tooltip shows the real value. Several
  categories rising together is the link. One alone is its destinations.
  This chart keeps the ISP gateway's line: a band the gateway does not
  share is beyond the access link.
- **ICMP latency by category.** The median of the targets' medians, per
  kind of destination. The ISP gateway is left out, because its control
  plane answers ICMP with spikes that would flatten every other line. The
  Overview's *Toward the ISP* panel charts it.
- **Detected episodes, by target (experimental).** What the
  [inference module](inference.md) found. Red is loss degradation, orange
  is persistent congestion, and pale orange is a congestion period on a
  CDN destination, where an edge change is the likelier reading
  ([CDN and anycast destinations](inference.md#anycast-destinations)). A
  period on a CDN destination that the triage measured as a queue stays
  orange. A
  congestion period on a target that the
  [LACeS anycast census](anycast.md) lists gives the census class after
  its numbers, on either row. Purple is a
  loss burst: all of a degradation's loss fell in one 15-minute bin, so the
  bar covers that bin only
  ([Bursts](inference.md#bursts-one-bin-of-loss-read-as-hours)). Gray means
  most of the loss fell while this Pi's radio was deaf. The ISP gateway has
  a row too, so you can see whether the first hop moved. Hover a bar for
  the period's numbers, and click it for every layer of that target with
  the period shaded. These are detections, not confirmations: compare them
  with the two charts above. The panel is empty unless the module is on
  (`sudo smoking-pi enable inference`).
- **Loss incidents (diagnosed).** The dark red markers along the bottom are
  the alerter's diagnosed incidents ([alerting](alerting.md)), whatever
  they blamed. Hover one for the diagnosis in a sentence. Its link zooms
  this dashboard to the incident.

![Red dots mark windows above the 10 % scale; an incident's hover text ends in a link that zooms to it](img/connectivity-quality-events.png)

Under the timeline, three experimental tables say which other layers moved
with each period, who lost in each whole-connection period, and which path
segment the losing destinations share. The
[inference module](inference.md#which-other-layers-moved-vertical-triage)
page explains them.

## From an aggregate to a target

The rule is the same on every dashboard: **click a line to see its
category's targets, click a target to see every layer of it.**

- A **category line** in either chart opens the side-by-side dashboard for
  that category over the same range. Click the link in the tooltip. The ISP
  gateway's line opens the gateway's cut dashboard instead.
- **Targets behind the loss, most loss first** lists every destination
  that lost packets in the range: its share of pings lost, the cycles in
  which it lost at least one, and its worst cycle. Several targets of one
  category at the top is that category's problem. The same share on every
  target is the link. A target name opens
  [Target Detail](target-detail.md) or its individual pings.

  ![The targets behind the loss, with a target's two links open](img/connectivity-quality-targets.png)

The links keep the time range, so the burst you clicked on stays in view.

## When does it happen?

The four heatmaps cover the last 30 days, whatever the range picker says.
Each cell is one hour of one day in the dashboard's time zone. A band at
the same hour across the days is a daily pattern. A single bright cell is
one event.

![Loss and latency by day and hour of day, over 30 days](img/connectivity-quality-heatmaps.png)

- **Mean loss across destinations.** A single long cut lights a cell
  brightly. The color scale is compressed so that small everyday loss
  still shows.
- **Probe cycles with loss on 2+ destinations.** A cut counts once per
  cycle, however deep. A recurring evening band here is loss the
  destinations share.
- **ICMP median latency, share above the day's quietest hour.** Each hour
  as a share above the lowest hour of the same day, which is blank. The
  scale saturates at +50 %. Relative to each day's floor, a nightly rise
  shows even on a slow connection. A step between days does not show here;
  the latency chart above keeps it.
- **HTTP median latency, share above the day's quietest hour.** The same
  for the [HTTP probes](http-probes.md). HTTP time includes the servers'
  side, so a band here that the ICMP heatmap does not share is beyond the
  network.

A band while the [ISP gateway](cpe-last-mile.md)'s loss line stays flat is
beyond the access link. A band that comes with Wi-Fi drops on the
[Wi-Fi dashboard](wifi.md) is closer to home.

### Shading a window of your choice

Once a heatmap shows a band, type it in the **Selected window** box at the
top as `HH:MM-HH:MM`, in the dashboard's time zone, such as `20:00-23:00`.
A window that crosses midnight, such as `23:00-02:00`, works too. The
dashboard shades it on every day of the range, on each time-axis panel, as
the annotation *Your selected window (not a detected pattern)*. An empty
box, or anything that is not two clock times, shades nothing.

![A selected window shaded on every day of the range](img/connectivity-quality-window.png)

The shading is only what you typed. The dashboard does not detect
recurring windows.
