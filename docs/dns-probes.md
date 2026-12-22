# DNS resolver probes

These probes measure how long a public resolver takes to answer one query,
and how often it does not answer. SmokePing's `DNS` probe sends the query
with `dig` to the resolver's address and records the time to the answer.
This is the Pi asking a resolver directly. The house's own lookups are the
[DNS observer](dns-observer.md). Which resolver the house's queries reach
on the Internet is [Which resolver answers](public-resolver.md).

## What is measured

The install seeds three resolvers in the `dns_resolvers` category:

| Target | Resolver | Name looked up |
| --- | --- | --- |
| `GoogleDNS` | 8.8.8.8 | `google.com` |
| `CloudflareDNS` | 1.1.1.1 | `cloudflare.com` |
| `Quad9DNS` | 9.9.9.9 | `quad9.net` |

The probe sends **5 queries per target every 300 seconds**. Each query is
one sample, and a query with no answer counts as lost. The name looked up
is the target's `lookup`, and it stays the same from cycle to cycle. After
the first query the resolver usually answers from its cache, so the time is
mostly the path to the resolver, not a full recursive resolution.

The probe runs `/usr/local/bin/dig-usec`, a wrapper that runs `dig -u` and
reports the time with microsecond resolution. Plain `dig` reads a clock
that ticks every 4 ms on a Pi, so every sample would be a multiple of 4 ms.
DNS history from before the wrapper has those 4 ms steps, so medians move by
up to one step at that upgrade with no change in the network.
The Basic edition uses SmokePing's stock probe, which calls plain `dig`,
so its DNS samples keep the 4 ms steps. To roll back to a release older
than the wrapper, set the `DNS` probe's binary back to `/usr/bin/dig`
first.

To measure another resolver, add it in the web admin (**Targets** >
**Add**) with the probe **DNS**, the category **DNS Resolvers** and a name
to look up. On Pro, the **Your connection** card suggests the resolvers
your own network hands out ([Getting started](getting-started.md), step 6).

## Where the data lands

The RRDs are under `DNS_Resolvers/`, for example
`DNS_Resolvers/GoogleDNS.rrd`. In InfluxDB:

| | |
| --- | --- |
| measurement | `dns_latency` |
| tags | `target` (`GoogleDNS`), `category` = `dns`, `probe_type` = `dns` |
| `ping1` to `ping5`, `median` | resolution time in **seconds** |
| `loss` | lost queries as a **0 to 1 ratio** of `pings` |
| `pings`, `step` | queries per cycle (5) and the step in seconds (300) |
| `uptime` | SmokePing's own field, written only when the RRD holds a value |

Dashboards multiply the times by 1000 to show milliseconds. In ClickHouse,
the rows carry `measurement_type` = `dns_latency` and `category` = `dns`,
and loss is `packet_loss`, a percent from 0 to 100
([ClickHouse backend](clickhouse.md)). The `category` tag is `dns`, not the
database's `dns_resolvers`. Use `dns` in queries.

## Dashboards

- **DNS Resolvers – Side-by-Side (Resolution Time & Packet Loss)**, in the
  **DNS** folder, has one row per resolver. The left panel is the
  resolution time in milliseconds: the median, mean, percentiles, minimum
  and maximum of the five samples. Bars mark the 15-minute windows that
  lost queries. The right panel is the share of queries lost, so you read a
  lossy quarter hour next to the resolution time it came with. **Individual
  Pings – Latency & Loss**, in the **Targets** folder, has the same layout
  for every other target:

  ![Individual Pings: one row per target, latency on the left and loss on the right](img/individual-pings-rows.png)

- [Target Detail](target-detail.md) shows a resolver's DNS time next to the
  other layers measured for the same target.

## When the dashboards are empty

Start with step 5 of [Getting started](getting-started.md), which checks
that the stack is measuring. Then check these:

- **A resolver is missing from the dropdown.** It wrote no `dns_latency`
  point in the last 24 hours. The web admin's **Measurements** card, or
  `GET /measurements` on the config API, says whether it stopped or never
  started. A resolver added a moment ago waits
  for its first 300-second step.
- **SmokePing logs errors.** Run `smoking-pi logs smokeping`. The InfluxDB
  exporter runs in the same container and logs each cycle as
  `Cycle complete: N points exported`.
- **Data arrives, but every InfluxDB panel is empty.** Grafana's InfluxDB
  token no longer matches InfluxDB. Run `smoking-pi restart`. A restart of
  the whole stack checks the token and repairs it.
- **The time range is shorter than one step.** A range under 5 minutes can
  show nothing.

## Reading the numbers

Loss on one resolver only is that resolver or the path to it. Loss on all
three at once is the connection, and the ICMP targets show it too.
