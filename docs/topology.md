# Internet Topology (experimental)

!!! warning "Experimental"
    A view over what the [path meter](path.md) already records: no new
    probes, nothing in the alert path, and it may change or go away without
    a deprecation period. Pro with InfluxDB, and only with the path meter
    on (`smoking-pi enable pathmeter`).

This dashboard puts every destination's path side by side. It answers two
questions: how does this house reach the Internet, and which networks do
the measured destinations have in common. A route that changes is a fact to
read, not something to be paged about.

Open **Internet Topology (experimental)** in the Grafana folder *Advanced*.
Its default range is the last 7 days, because routes change over days.

On a [Fleet](fleet.md) lead, this dashboard is the lead's own. A probe's
topology is **Fleet – Node internet topology**, in the folder *Fleet*
([One probe's own views](fleet.md#one-probes-own-views-on-the-lead)). It
works only for a probe whose own path meter is on.

Only the hourly traces count. The extra traces taken [during a loss
episode](path.md#during-a-loss-episode) are left out, so an evening of loss
weighs no more than any other hour.

## Filters

- **Destinations**: the destinations traced in the range, by base name
  (`Google`, not `Google_h2`). All by default.
- **AS**: keep only the destinations whose path crossed this network at any
  hop in the range.
- **Path evolution of**: the destination the last row follows. A click on a
  destination in the tables above picks it.

## AS Map

![AS Map: the destinations grouped by their network, the networks on the paths with how many destinations cross each, and every destination's AS path](img/topology-as-map.png)

- **Destinations by their network**: which destinations share a network,
  from the same labels as [Targets by service](targets-by-service.md). On
  the reference house, six Netflix names are all in Netflix's own network,
  and five sites are all served by Fastly.
- **Networks on the paths**: every network a trace crossed, with how many
  destinations' paths cross it **on the way** and how many are **in it**.
  The house's provider comes first, because every path crosses it. The
  transit networks after it are the infrastructure some destinations share.
- **Each destination**: its own network next to the networks its last trace
  crossed before it. *Ends in it* says whether the trace's last answering
  network is the destination's. `no` is usually a CDN address announced by
  its host network, an exchange point, or two lookups that disagree. `not
  reached` is a destination that did not answer the trace.

The destination's network says who answers. The networks on the way say who
carries the traffic there. They are different questions, so they are kept
in separate columns.

## AS dispersion by hop

![AS dispersion: stacked bars per hop distance colored by network, with no answer and private addresses in gray, and the count of different networks per hop](img/topology-dispersion.png)

Each bar is one distance from the house, with hop 1 the home router. Its
segments count how often, over every trace in the range, that hop answered
from each network. Read it from the left:

- One color filling a bar is a stretch every path shares, such as the
  provider.
- Several colors stacked are where the paths part.
- **No answer** (dark gray) is a hop that did not reply. Many routers do
  not answer traceroute, or rate-limit it.
- **Private address** (light gray) is a hop with an address no network
  announces, such as the home router or the provider's `10.x` routers.
- **Public, no AS** (beige) is a public address no network announces, most
  often an exchange point's LAN.

The second chart counts how many different networks answered at each
distance. One means a shared stretch; more means the paths part there.

## Path evolution

![Path evolution: the path changes per destination, one destination's AS path, hop sequence and address per trace, and its RTT and loss on the same time axis](img/topology-evolution.png)

- **Path changes per destination**: the *confirmed* columns count only what
  two traces in a row agreed on. *AS paths seen* and *hop sequences seen*
  count single traces. More sequences than confirmed changes is usually a
  load balancer, not a new route. A name that resolves to many addresses,
  such as Google or Amazon, changes address almost every hour. That is DNS,
  not the route.
- **Path per trace**: one bar per trace for the picked destination. Its AS
  path, hop sequence and address are numbered in the order they first
  appeared (`#1`, `#2`…), each with its own color. The last row marks only
  the confirmed changes.
- **RTT** and **loss** of the same destination's ICMP probe, on the same
  time axis, with the *Path changed (experimental)* annotation. A latency
  step that lines up with a confirmed change is worth reading together.
- **Jitter, as Jitterbug sees it**: the same destination's jitter as the
  congestion detector reads it
  ([what it is, and what it is not](target-detail.md#jitter-as-jitterbug-sees-it)).

![Path evolution of one destination: RTT, loss and jitter on one time axis](img/topology-jitter.png)

## What it cannot say

- **A hop's network is an inference.** It is the network that announces the
  address's prefix, or the member using an exchange port
  ([Where the networks come from](path.md#where-the-networks-come-from)).
  A router can answer from an address its neighbor owns, and an MPLS tunnel
  can hide hops. Neither the AS path nor the counts prove which networks
  forwarded the traffic.
- **One vantage point, one direction.** The traces follow one flow from
  this house to each destination. The way back, the other equal-cost paths,
  and the networks no trace crosses are not seen.
- **Nothing about how networks relate.** Two destinations behind the same
  transit network share it. Nothing here says anything about the business
  relationships between networks.
- **A network's name is a registry's.** A destination's own network shows
  its operator from the targets' labels (`Google`). Any other network shows
  the CAIDA AS2Org organization for its number
  (`AS6939 Hurricane Electric LLC`), which is not always the brand people
  know. Hops traced before the path meter recorded names show the number
  alone.
- **A silent hop is the router's choice.** A hop that does not answer, or
  answers slowly, says nothing about the traffic going through it.

## In InfluxDB

The dashboard writes nothing. It reads `path_trace` and `path_hop` from the
path meter ([In InfluxDB](path.md#in-influxdb)), and `target_labels` from
the exporter ([service taxonomy](taxonomy.md)).
