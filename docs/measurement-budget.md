# Measurement budget

Every target costs packets on your uplink, load on the server at the other
end, and CPU on the Pi. The measurement budget reports what the configured
measurements cost against two ceilings, and refuses a change that would push
the cost past one ([Admission](#admission)). It never throttles, defers or
drops what is already measured.

## The command

```bash
sudo smoking-pi budget
```

It works on Standard and Pro. On the shipped seed it prints:

```
probe          class    targets  step pings  samples/h    MB/day
CurlHTTP3      Curl           3   300     3        108      46.7
CurlHTTP1      Curl           3   300     3        108      32.4
CurlHTTP2      Curl           3   300     3        108      32.4
FPing          FPing          6   300    10        720       2.9
DNS            DNS            3   300     5        180       1.3
TCPPing        TCPPing        3   300     5        180       0.9

21 targets: 1404 samples/h of 20000 (7.0%), ~117 MB/day of 1000 (11.7%).
Approximate: SmokePing measurements only, from the generated config.
```

The most expensive probe comes first, so what to cut is at the top.
`--json` prints the same report as JSON. The API is `GET /budget` on
config-manager, which needs its token.

## On the dashboard

The web admin's dashboard shows the same report in the *Measurement budget*
card: how much of each ceiling is used, the headroom left, and every probe.
The bar turns yellow at 75% of a ceiling and red over it. The *Bandwidth
Usage* card and the Probes page take their figures from the same report.

![The Measurement budget card on the shipped seed](img/budget-card.png)

These figures are the configured cost of what SmokePing runs, not metered
traffic. For metered traffic, see [Measured traffic](#measured-traffic).

## In Grafana

On Pro with InfluxDB, the Overview dashboard has a *Measurement budget* row.
It stacks MB/day and samples per hour per probe, with the ceiling as a
dashed line. A step in the stack means the targets or the cadence changed,
for example after a DNS wizard adoption.

![The Measurement budget row after a DNS wizard adoption](img/budget-overview.png)

The series are `measurement_budget` (totals and ceilings) and
`measurement_budget_probe` (tags `probe` and `probe_class`), written every
five minutes. ClickHouse installs have no Overview dashboard and get only
the web admin card.

## What it counts

The budget reads what SmokePing runs, from the same files SmokePing loads:
the generated `Targets` and `Probes`, the CPE targets, and the `Database`
defaults. A probe's samples per hour are `targets × pings × 3600 / step`.
Disabled targets and IPv6 targets removed by [IPv6 gating](ipv6-gating.md)
cost nothing and are not counted.

Each sample has a measured cost in bytes, both directions, IP headers
included:

| Class | Bytes per sample | One sample on the wire |
| --- | --- | --- |
| `FPing` | 168 | An echo request and its reply |
| `FPing6` | 208 | The same over IPv6 |
| `DNS` | 300 | One lookup |
| `TCPPing` | 200 | SYN, SYN/ACK and the kernel's RST |
| `Curl`, HTTP/1.1 and HTTP/2 | 12,500 | One HEAD over TLS 1.3, with the certificate chain |
| `Curl`, HTTP/3 | 18,000 | The same HEAD over QUIC |

Nearly all of the seed's bandwidth is TLS handshakes. An HTTP sample costs
70 to 110 times an ICMP one. A probe of a class with no measured cost, such
as one you added yourself, is counted in samples and listed as unpriced, so
the MB/day figure is low.

When the [path meter](path.md) is on, it adds a `Traceroute` row of class
`Path`. Its rate is measured, not configured. It is the probes the path
meter sent per hour over the last day, at 110 bytes each. Its `targets` are
the addresses it traced, and they are not added to the targets total. The
row disappears when the path meter has not finished a cycle in three
intervals.

Traces during a loss episode ([path meter](path.md#during-a-loss-episode))
are reserved as an `EpisodeTraces` row at their worst case:
`PATHMETER_EPISODE_TRACES_PER_HOUR` times the cost of one round of traces.
The row is there whether an episode is under way or not, so admission keeps
room for them. Set the cap to 0 and the row goes at the next hourly cycle.

## The ceilings

| Setting | Default |
| --- | --- |
| `MEASUREMENT_BUDGET_MB_PER_DAY` | 1000, about 30 GB a month |
| `MEASUREMENT_BUDGET_SAMPLES_PER_HOUR` | 20000 |

Set them with `sudo smoking-pi config set MEASUREMENT_BUDGET_MB_PER_DAY 500`.
An empty, malformed or non-positive value falls back to the default, so a
typo does not switch the check off.

Over either ceiling, the report says what brings it back: fewer targets,
fewer pings, or a longer step ([Measurement frequency](measurement-frequency.md)).
The seed uses 12% of the bandwidth ceiling. A DNS wizard adoption of 60
services over HTTP/1.1, 2 and 3 alone is about 2.2 GB a day, which is over
budget.

## Measured traffic

Everything above is an estimate. Pro also runs a meter. Every five minutes,
it reads the kernel's byte counters (`/proc/net/dev`) for the interface the
default route leaves through, and keeps the last 24 hours. It shows in
three places:

- `smoking-pi budget` adds a line such as
  `Measured on wlan0: ~1450 MB/day (1200 MB in, 250 MB out over the last 24.0 h)`.
- The dashboard's budget card shows it as a bar against the same ceiling.
- Grafana's Overview draws it as the solid line on *Traffic against the
  budget (MB/day)*. The series is `uplink_traffic` (tag `interface`; fields
  `rx_bytes`, `tx_bytes`, `seconds`, `mb_per_day`).

![The budget card with the measured line: about 410 MB/day estimated, about 813 MB/day measured on wlan0](img/budget-card-measured.png)

The meter counts everything on that interface, not only the measurements.
The gap between the estimate and the meter is what the Pi spends on other
things:

- the microcut detector's pings to the CPE (see
  [What it does not count yet](#what-it-does-not-count-yet));
- LAN traffic on the same link, such as you opening Grafana, or the DNS
  observer answering the house;
- image pulls on an upgrade, and `apt`;
- anything else on the host, such as an assistant, a tunnel, or a VPN's
  encapsulated traffic.

`mb_per_day` scales the hours covered to a day. Under an hour of data, the
figure is shown with a gray bar and no percentage, because one image pull in
the first minutes would read as many times the budget. A meter that stopped
writing for 15 minutes is shown as stale.

When a VPN such as a Tailscale exit node owns the default route, the meter
counts the tunnel interface, so the figure is the traffic inside the tunnel.
An interval is dropped, not guessed, when a counter went backwards after a
reboot, the uplink changed interface, or the exporter stopped for more than
15 minutes. A counter that wrapped at 2^32 is corrected instead
([32-bit counters](#32-bit-counters)). Basic and Standard have no meter.

## By service

Pro also counts the same uplink per service. The `netmeter` container keeps
nftables counters for each container:

- **Host-network services** (SmokePing and its exporters, the DNS observer,
  the alerter, the MCP server, mdns) are counted by the cgroup of the socket.
  Replies count for the same service.
- **Bridged containers** (Grafana, the web admin, InfluxDB, PostgreSQL,
  config-manager) are counted by their address.
- **host** is everything else on the uplink, such as `apt`, an assistant,
  sshd, or Docker pulling an image.
- **other_containers** is traffic of containers this stack does not name,
  such as a tunnel started by hand with `docker run`.

`smoking-pi budget` lists them after the measured line, most traffic first.
The budget card has a *Measured by service* table, and Grafana's Overview
has *Measured traffic by service (MB/day)*. The series is `service_traffic`
(tags `service`, and `kind` as `host_network`, `bridge` or `rest`; fields
`rx_bytes`, `tx_bytes`, `seconds`, `mb_per_day`). The per-service total reads a few percent under the uplink
meter's, because the interface also counts link-layer overhead.

On a test Pi, the estimate priced per HTTP version came within 1% of what
the meter counted for SmokePing and the microcut detector.

**What it changes on the host.** The netmeter adds one table,
`inet smoking_pi_meter`, with counters and a conntrack mark and nothing
else. No rule drops, accepts, rejects or rewrites a packet, so your
firewall still decides what it decided before. Stopping the container
removes the table. `NETMETER=off` loads nothing. To look at the table, run
`sudo nft list table inet smoking_pi_meter`.

The container runs with `CAP_NET_ADMIN` and no other capability, on the
host network and in the host's cgroup namespace, on a read-only filesystem.
It asks config-manager which container is which (`GET /meter/containers`)
instead of holding the Docker socket.

Limits:

- The uplink must be a physical interface, such as `wlan0` or `eth0`. For a
  bridge, a bond, a VLAN or PPPoE, name it in `NETMETER_INTERFACES`.
  Otherwise the meter says so in its status and counts nothing.
- A VPN's encrypted packets on the uplink count as `host`, not as the
  service whose traffic they carry.
- Inbound multicast, such as mDNS questions to the mdns service, counts as
  `host`.
- The meter uses conntrack mark bits 24 to 30, and they stay on open
  connections even after the table is removed. A firewall that copies the
  whole conntrack mark into the packet mark without a mask would see them.
  Docker and Tailscale do not. If yours does, set `NETMETER=off`.

## Bandwidth

The Overview's *Bandwidth in use by service (bit/s)* shows how fast each
service uses the uplink, stacked, with the whole Pi as a dashed line.
*Bandwidth now*, beside it, is the uplink's last five-minute interval,
download and upload apart. Units are decimal (1 Mb/s = 10^6 bits per
second), as ISPs quote a link's speed.

Every point is an average over at least five minutes. A burst of a few
seconds, such as an image pull, is spread over its interval, so the chart
shows the load the Pi puts on the link, not its peak. A window with less
than a minute counted is left out.

![Bandwidth in use by service over a day on a test Pi: the services stacked near the floor, the whole-Pi uplink as a dashed line with two bursts to ~4.5 and ~6.7 Mb/s, and Bandwidth now at 41.6 kb/s down and 239.6 kb/s up](img/traffic-bandwidth.png)

## Traffic accounting

Pro also keeps a ledger of what the Pi sent and received per day, so you
can compare it with the periods a data plan is billed in:

```bash
sudo smoking-pi traffic
```

```text
Traffic on wlan0 (local time, America/Chicago), measured since 2026-09-30, Internet only since 2026-10-01.

                received       sent      total  covered   Internet  covered
today             450 MB     150 MB     600 MB     100%     520 MB     100%
yesterday         900 MB     300 MB    1.20 GB     100%    1.05 GB     100%
this week        1.75 GB     550 MB    2.30 GB      44%    1.57 GB      33%
this month       1.35 GB     450 MB    1.80 GB     100%    1.57 GB     100%
last month        400 MB     100 MB     500 MB       2%          -        -
last 30 days     1.75 GB     550 MB    2.30 GB       7%    1.57 GB       5%

received/sent/total: everything on the interface, the local network included.
Internet: the same without traffic to and from the local network (what a data plan counts).
covered: how much of the period each meter was running; nothing is extrapolated.

This month by service:
  smokeping             1.43 GB  (1.05 GB in, 380 MB out)
  host                   215 MB  (200 MB in, 15 MB out)
  grafana                 12 MB  (10 MB in, 2.0 MB out)
  dns-observer           5.5 MB  (3.0 MB in, 2.5 MB out)
```

How to read it:

- **total** is everything on the uplink interface, from the uplink meter.
  **Internet** is the netmeter's count without traffic whose other end is
  on the local network. That is what an ISP's data cap sees. Local means
  private (`10/8`, `172.16/12`, `192.168/16`, `fc00::/7`), link-local
  (`169.254/16`, `fe80::/10`), multicast, broadcast, and unspecified
  (`0/8`, `::`). Carrier-grade NAT space (`100.64/10`) and a LAN numbered
  from public space count as Internet.
- **covered** says how much of the period each meter was running. The
  figures are what was counted, never extrapolated. At 90% covered, the real
  figure is about a tenth higher. A reboot loses one five-minute interval.
- **Days, weeks and months** follow the stack's `TZ`. Weeks run Monday to
  Sunday. An interval that straddles midnight counts for the day it ends in.
- **Internet can exceed total.** The two come from different meters. In a
  period the netmeter covered more, or on a host with a second physical
  interface in use, the Internet figure can be higher. Compare them at equal
  coverage. Setting `NETMETER_INTERFACES` to the uplink alone makes both
  count the same interface.

The ledger keeps 400 days, and services per month for 25 months. It lives
in the meters' state files, `uplink_traffic.json` in the `smokeping-config`
volume and `state.json` in `netmeter-state`, so it works with ClickHouse as
well as InfluxDB. `smoking-pi backup` copies both volumes. Each meter keeps
the previous copy of its file as `.bak`. If it finds its file damaged, it
sets the file aside as `.corrupt` and goes on from the copy. `--json` prints the report, and the API is
`GET /traffic` on config-manager. With InfluxDB, the netmeter also writes
`internet_traffic` (fields `rx_bytes`, `tx_bytes`, `seconds`, `mb_per_day`).

The web admin's dashboard shows the same figures in a **Traffic** card,
below the budget card. A period measured for less than 99% of its time shows
its coverage in amber.

![The Traffic card: this month's total, sent and received, the Internet-only part, a row per period with how much of it was measured, and this month by service](img/traffic-card.png)

Grafana's Overview has a *Traffic* row (InfluxDB only): received and sent
per day over 30 days with the Internet part as a line, this month and last
month, and each service per month over the last 12. It says nothing about
coverage, so a gap is only a shorter bar. Its days follow the dashboard's
time zone, your browser's by default, while the card and the command follow
the Pi's `TZ`. Near midnight the two can split a day differently.

![The Overview's Traffic row on a test Pi: daily bars for two days, this month's total, no traffic counted last month, and one month of traffic by service](img/traffic-grafana.png)

Basic and Standard have no meters. With ClickHouse, the command and the card
work, but the Grafana row does not.

### 32-bit counters

Some network drivers expose 32-bit byte counters, which wrap at 2^32 bytes
(4.29 GB). A busy uplink passes that in a few minutes. The interface total
then reads short, even below the Internet figure, while nothing looks wrong.

The uplink meter corrects one wrap per interval. It treats a counter that
went backwards as one wrap only when the link, the boot and the interface
are unchanged, and the bytes fit what the link could carry. Otherwise it
drops the interval.

A second wrap in the same interval leaves no trace. So once the meter has
seen a wrap, it marks the totals as a lower bound:

- `smoking-pi traffic` prints them with `>=`, and the Traffic card with `≥`;
- the `uplink_traffic` series carries a `lower_bound` field;
- `smoking-pi doctor --live` warns ([`uplink-counters`](doctor.md#uplink-counters)).

A reading above 2^32 proves the counters are 64-bit and clears the mark.
Days counted before the first wrap stay as counted. The netmeter's counters
are 64-bit, so its Internet and per-service figures are whole.

## What it does not count yet

The estimate leaves out measurements outside SmokePing. The meter sees
them:

- **The CPE microcut detector** (Pro, InfluxDB): 50 pings to the ISP's first
  hop every 30 seconds, about 24 MB a day over IPv4 and 30 MB over IPv6. It
  is the largest single source of packets on the Pi. The netmeter counts it
  under `smokeping`.
- **Resolver identity and the public address** (Pro, InfluxDB): a few DNS
  lookups every 15 minutes, under 1 MB a day.
- **The DNS observer's canary**: one lookup through the router every five
  minutes.
- **On-demand checks**: the DNS wizard's layer check, `smoking-pi dns test`,
  and the Netflix OCA refresh.

## Admission

A change that adds cost is priced before it is saved:

- adding a target, or turning one on;
- moving a target to a costlier probe;
- a shorter step or more pings on a probe, priced for each active target;
- a DNS wizard adoption, net of the layers it deactivates in the same run.

If the totals after the change would cross either ceiling, the change is
refused and nothing is saved. The web admin, the assistants and the CLI
show the reason. The API answers `409` with `reason: over_budget`,
`requested`, `now`, `after`, `ceiling`, `headroom` and a `message`.

- To add it anyway, repeat with force: `?force=1` on the API, or
  `smoking-pi dns adopt --force`.
- To make room, raise a ceiling or cut something
  ([Measurement frequency](measurement-frequency.md)).

`smoking-pi dns adopt --dry-run` says whether an adoption fits before
anything is tried.

Admission is a guardrail, not a lock. Two changes sent at the same moment
can each fit on their own and cross a ceiling together.

These are never refused:

- a change that lowers the cost, even with the budget already over;
- a target added turned off;
- any change when the budget cannot be computed, for example before the
  first generated files exist.

These are not admitted at all: `PUT /config/targets`, which replaces the
whole file, the first-run seed, the nightly Netflix OCA refresh, and
turning on the path meter.
