# Detection reliability

Three detectors turn measurements into findings. *Downtime* says that a
target, or everything, is down. *Microcuts* are brief losses at the ISP
gateway. The *diagnosis* says what each loss episode was. This page gives what
each one counts, and the evidence from the reference Pi behind each threshold.

The evidence comes from the reference Pi, a Pro edition measuring across a
Wi-Fi uplink, between 2026-08-21 and 2026-10-04. Times are UTC. Each
definition lives once in `shared/modules/common/`, so the alerter
([Alerting](alerting.md)) and the assistants' MCP tools
([MCP server](mcp-server.md)) count the same way.

## Downtime

### Evidence

Over 30 days the `latency` loss points were 94,992 at zero, 3,828 at exactly
one lost ping of ten, 237 at 15 to 30 %, 80 at 35 to 99 %, and 27,260 at
100 %. Every total-loss point belonged to one of three events, and none of
them was a target being down:

| When | What the measurements show | What it was |
|---|---|---|
| 08-22 to 08-30 | 9 hostname targets at 100 %, every IP target clean | The monitor's own DNS: a frozen `resolv.conf` |
| 09-02, 21 hours | Every target at 100 %, the gateway too | This Pi's uplink |
| 09-20, 3 h 20 min | Every target at 100 %, the radio associated, 0 packets received | This Pi's Wi-Fi radio hung |
| 09-19, 3 minutes | Six gateway windows at 100 %, every target one bad cycle | One brief cut of the link |
| Every day | 60 to 317 points at one lost ping, spread over every target | The Wi-Fi hop's background |

In 30 days there was no real single-target outage. The only other per-target
runs at 100 % were `Google6`, which has no IPv6 route to answer over. The old
detector reported each event once per target, about 110 notifications for the
09-20 hang, and counted the one-ping background as loss.

### How downtime is read

- Nearly every target at 100 % for three cycles is one signal, named by what
  still answers. It is `uplink_down` when the ISP gateway is lost too, and
  `internet_down` when the gateway answers. It is `monitor_dns` when the
  gateway and the resolvers queried by address answer while the named sites
  are lost, which is the 08-22 signature.
- Nearly every target lossy in the same cycle, then fine, is one `outage`.
- While any of these is active, no per-target `target_down` or `high_loss` is
  raised.
- `high_loss` needs two lossy cycles, so one bad cycle averaged over the
  threshold is nothing.
- A point is a loss event only when it lost 1.5 pings' worth
  ([Probe cadence](alerting.md#probe-cadence)). One lost ping is background.
  `get_loss_events` returns those points as `background_points`, folds each
  target's consecutive points into `episodes`, and reports `widespread` runs
  with a `cause`.
- A radio that is associated and receiving nothing makes the monitor blind,
  and its episode is the monitor's, never the network's
  ([One episode, one message](alerting.md#one-episode-one-message)). The
  doctor's `monitor-radio` check reports it over the last day.

Why the radio hangs, and how to turn off Wi-Fi power save, are in
[When the radio hangs](wifi.md#when-the-radio-hangs). Each event above is a
test in `alerter/tests/` and `mcp-server/tests/` that replays that night's
rows.

## Microcuts

### Evidence

The `cpe_latency` probe sends 5 pings a second for 10 s, one window every
30 s. Over 14 days the windows were:

| Window loss | Windows |
|---|---|
| 0 % | 594 |
| 1 to 10 % | 24,260 |
| 11 to 30 % | 12,733 |
| 31 to 50 % | 249 |
| 51 to 99 % | 17 |
| 100 % | 417, all in the 09-20 hang |

The gateway's ICMP rate limit is a floor. Each day the 90th percentile of
window loss sat at 14 to 22 %, and 98 % of all windows showed some loss.
Above 50 %, outside the hang, the 14 days held 17 isolated windows at 52 to
78 % and one real cut: six windows in a row at 100 % on 09-19, 00:42 to 00:45.
A detector that counts any loss, or lists the worst windows of a quiet day,
reports this floor as "strong microcuts".

### What a cut is

`common/microcuts.py` holds the one definition that every consumer reads:

- A *cut window* is above `MICROCUT_LOSS_PCT` (50 %).
- A *cut* is a run of cut windows with at most one missing window between
  them (`GAP_S`, 70 s). It lasts from its first window to its last, plus one
  window.
- A cut is *confirmed* with two or more windows or one window at 100 %.
  Otherwise it is *possible*: five seconds of nothing is real, but one such
  window on a rate-limited gateway is not a pattern.
- The *floor* is the window loss p50 and p90. Loss of 31 to 50 % is the
  floor's tail, and 30 % or less is the floor. Neither is a microcut.
- `microcut_burst` alerts on any confirmed cut, or on `MICROCUT_BURST_N` (3)
  possible cuts in an hour.

`get_microcut_stats` returns the `cuts`, each with `start`, `seconds`,
`windows`, `max_loss_pct`, `total`, `confirmed` and a link. It also returns
per-target counts (`windows`, `cut_windows`, `confirmed_cuts`,
`possible_cuts`), the floor (`p50_loss_pct`, `p90_loss_pct`), and the five
worst cut windows (`worst_windows`). When there
is no cut, its `note` states the floor and says that it is rate limiting, not
a fault. The web admin's chat calls the same code.

### When the monitor is deaf

The CPE probe measures through this Pi's own uplink. When the radio hangs, the
CPE windows read 100 % for a link the Pi cannot hear, and they fold into one
long "confirmed cut".

From 27 July to 3 October there were 14 confirmed cuts. Six of them have
Wi-Fi evidence, which exists from 19 September. In five of the six, the radio was
associated with a flat `rx_packets` counter, or not associated at all, for
70 s to 3 h 25 min. The sixth kept receiving at 4 packets a second, so it
stays the link's. A real cut beyond the radio leaves the LAN talking, through
the router's DNS, ARP and multicast. A flat counter is therefore the radio,
not the line.

`common.microcuts.attribute` marks a cut `origin: "this_host"`, with `deaf`
set to `received nothing` or `not associated`, when deaf samples cover all of
it. A sample counts only while its interface holds the default route, so a
spare radio, or the Wi-Fi after Ethernet took the route, proves nothing. One
missed sample is allowed. A wired host or a missing `wifi_link` is no
evidence, so every cut stays the link's. Every consumer takes the deaf spans
out of the cuts, the counts and `microcut_burst`, and reports them apart as
`deaf` and `deaf_note`.

The possible cuts stay as they are. Of the 78 in that record, 28 coincide with
Internet loss above 20 %, so they are not all floor.

### On the dashboards

The Overview's *ISP gateway cut windows* stat splits the windows above 50 %
into the link's and this Pi's radio's, by the same deaf evidence. It splits
per window, while `get_microcut_stats` splits per cut, so the two can differ by
a few windows.

![ISP gateway cut windows: 33 the link, 2050 this Pi's radio](img/overview-cut-windows.png)

On the *CPE Microcut Detection* dashboard, the loss panels and the *Current
Loss %* tiles are green below 30 %, orange from 30 %, and red above 50 %. The
30 % line sits above the floor's p90, and 50 % is a cut window. The loss panel,
*ICMP the gateway did not answer – loss per 10 s window (%)*, names its lines
*cut window (> 50 %)* and *watch (≥ 30 %)*. It draws the gateway's floor over
the last 24 hours as a band from p50 to p90, and bars inside the band are the
floor.

![CPE loss per 10 s window with the 24 h floor band and the named cut and watch lines](img/cpe-loss-floor.png)

### Open questions

1. `GAP_S` assumes the 30 s cadence. If `CPE_PROBE_IDLE` changes, `GAP_S` must
   follow by hand.
2. A wired host has no deaf test. Nothing measures an Ethernet link that
   stops receiving.

## Diagnosis: what each episode was

The question an assistant is asked is wider than either detector: *what
happened last night, and was it me?* `diagnose_loss(hours)` answers it once,
deterministically, in `common/diagnosis.py`. The incident history and the
alerter's diagnosis of the last hours run the same code. The alerter's own
episodes use `classify_episode` from the same module, with five coarser
classes ([One episode, one message](alerting.md#one-episode-one-message)).

An *incident* is a run of probe cycles in which some target lost two or more
pings, across every target at once. A confirmed microcut or deaf span with no
such run around it is also an incident. The ISP's first hop as a target
(`CPE_IPv4`, category `cpe`) is not a destination. Its ping loss is the
rate-limit floor, and the 10 s CPE probe is the first-hop evidence. Each
incident gets one class:

| Class | Details | What it means |
| --- | --- | --- |
| `probe_miss` | | One point on one target, nothing else moved |
| `local_wifi` | `deaf`, `disassociated`, `carrier`, `weak_signal` | This Pi's own Wi-Fi |
| `local_link` | `outage`, `cuts`, `degraded`, `microcut` | The line between the house and the ISP |
| `monitor` | `names` | This Pi's own DNS: named sites lost, resolvers by address fine |
| `destination` | `dns`, `ipv6` | One or two destinations, their peers fine |
| `upstream` | `spread` | Beyond the line, with a normal first hop |
| `unclear` | | None fits. The first hop's and the Wi-Fi's state are listed anyway |

- `local_wifi` needs deaf or disassociated samples over at least half the
  incident, or a carrier drop in an incident of three cycles or fewer. For
  `weak_signal`, it needs a minute of samples under `WIFI_WEAK_DBM` (−75 dBm)
  with a first-hop cut or broad loss. A shorter fault inside a longer incident
  is listed in `against`.
- `local_link` is total loss while the radio still received, first-hop cuts
  with two or more destinations, or the first hop's loss 10 points over its
  usual level along with everything else.
- `upstream` is most destinations at once, or `spread`: low-grade loss on
  most paths, never most at once. The CPE probe sends 5 packets a second over
  the same Wi-Fi and the same line as every other probe. Loss on most paths
  with the first hop at its usual floor therefore did not happen on the air or
  the line.

*Confidence* is `high` when two or more signals support the class and none
contradicts it, `medium` with one, and `low` when something contradicts it.
Each contradicting line is in `against`. A class that needs evidence the Pi
does not have is never `high`: the first hop for `local_link` and `upstream`,
or `wifi_link` to tell a dead line from a dead Pi. `coverage` says what
existed. `spread` is capped at `medium`, and `unclear` is always `low`.

### Replayed on the reference and staging Pis

On the reference Pi, the week to 2026-10-04, with 18 or 19 destinations:

- The 10-01 radio hang came out `local_wifi`/`deaf`, `high`: 37 of 40 minutes
  deaf, 18 of 18 destinations lost.
- Five lone two-ping points are `probe_miss`. Three single-site losses are
  `destination`, `high`, one of them a site at 100 % for 230 minutes.
- A 35-minute night episode is `upstream`/`spread`, `medium`: 11 of 18
  destinations lost a ping or more, at most 38 % in one cycle, the first hop
  at its usual level, the Wi-Fi never weaker than −56 dBm.
- Five shorter night episodes are `unclear`, `low`: 3 to 6 destinations, at
  most 22 % in one cycle, the first hop and the Wi-Fi normal.
- On 27 and 28 September, while the Pi's SD card was failing, came two long
  `unclear` episodes and one `local_link`/`outage` at `low`, with 13 deaf
  minutes in `against`.

On the staging Pi over the same week, a 60-minute night episode came out
`upstream`/`spread`, `medium`, and a radio hang (55 of 60 minutes deaf) came
out `local_wifi`/`deaf`, `high`. Three deaf minutes inside a five-hour
incident stayed out of `local_wifi` and were listed in `against`.

### Open question

The night-time `unclear` episodes on the reference Pi recur. Whether they
come from this Pi, such as a nightly job, from the ISP, or from something else
is not measured.
