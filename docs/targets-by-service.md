# Targets by service

The **Targets by service** dashboard (Targets folder) answers "what does
this Pi measure?". It counts the targets of each service category and each
kind of delivery network, and lists the services. It reads the labels
described in [Service taxonomy](taxonomy.md). Open it from the Overview's
*Where to look next* list or the header of Connectivity & Quality.

It has three panels:

- **Targets per service category**: one bar per category of the
  [vocabulary](taxonomy.md#the-vocabulary), zero included. A target with
  two categories counts in both, so the bars add up to more than the
  targets. YouTube, for example, is video and social.
- **Targets per delivery kind**: one bar per
  [kind of network](taxonomy.md#delivery) the targets answer from, such as
  CDN or embedded cache. Each target has one kind.
- **Services**: one row per service, with its categories, operator, kind
  and number of targets, most first. A service delivered by two networks
  has a row for each.

The panels count each active target's last label. Active means a probe
wrote for it in the last 24 hours, so a removed or renamed target is not
counted. The time range does not change the panels. Each probe counts as a
target: a website the DNS wizard probes by ICMP, TCP and three HTTP
versions counts five times. A target the exporter has not labeled yet is
not counted.

*Unknown* in the categories means no rule labels the target yet.
`sudo smoking-pi taxonomy unknown` lists those targets. *Unknown* in the
kinds means the host had no IPv4 answer, or the AS lookup has not answered
yet. Neither is a broken target.

The dashboard needs InfluxDB. ClickHouse mode has no service labels yet
([ClickHouse](clickhouse.md)), and the panels say "no labels yet".
