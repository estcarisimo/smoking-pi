# Congestion and degradation detectors (experimental)

!!! warning "Experimental"
    These detectors are off by default, and no alert fires from them. They
    may change or go away without a deprecation period. Validate them
    against your own connection before you rely on them.

The `inference` service looks for two kinds of trouble on each selected
ICMP target, once an hour. Persistent congestion is a queue on the path that
stays built up. Loss degradation is a target that starts losing packets
and keeps losing them. One never feeds the other.

| | Persistent congestion | Loss degradation |
|---|---|---|
| Question | Did a queue on the path stay built up? | Did the target start losing packets, and keep losing them? |
| Signal | The minimum RTT, then the RTT distribution | Packet loss |
| Method | [Jitterbug](https://github.com/estcarisimo/jitterbug), as published | Bayesian change points on loss |
| Window | The last 14 days | The last 7 days |
| InfluxDB measurement | `persistent_congestion` | `loss_degradation` |
| Shade on Target Detail | Orange | Red |

Once per pass, the service also asks both questions for the whole
connection, and records which other layers moved with each period.

## Turning it on

The service needs the Pro edition with the InfluxDB backend.

```bash
sudo smoking-pi enable inference
```

The first pass starts two minutes after the container. Then open **Target
Detail** for a target. Its annotations shade the periods found, and
hovering one shows the numbers
([what each annotation says](target-detail.md#what-the-inference-module-marks-on-the-charts)).
[Connectivity & Quality](connectivity-quality.md) draws every target's
periods on one timeline, with the whole-connection results in tables under
it.

To print the last pass, per target, with the change points and periods
found and how long it took:

```bash
sudo docker exec "$(sudo docker ps -q --filter label=com.docker.compose.service=inference)" python status.py
```

Its `last_ok` is the time of the last pass without errors.
`smoking-pi logs inference` shows the service's log.

## Settings

All settings are optional, and an empty value means the default. Change
one with `sudo smoking-pi config set KEY VALUE`.

| Variable | Default | Meaning |
|---|---|---|
| `INFERENCE_INTERVAL` | `3600` | Seconds between passes |
| `INFERENCE_CONGESTION_DAYS` | `14` | Jitterbug's window, near the paper's 16 days |
| `INFERENCE_DEGRADATION_DAYS` | `7` | The loss window |
| `INFERENCE_SINCE` | none | `YYYY-MM-DD`: never read before this date |
| `INFERENCE_CATEGORIES` | `topsites,custom,cpe` | Which ICMP targets, by InfluxDB category tag |
| `INFERENCE_TARGETS` | none | Exactly these targets instead, comma-separated |
| `INFERENCE_DEGRADATION_MIN_MINUTES` | `30` | Shortest degradation |
| `INFERENCE_DEGRADATION_LOSS_PCT` | `2` | Lowest mean loss of a degradation |

Set `INFERENCE_SINCE` after you move the Pi or change provider, so the old
connection's history is not the new one's baseline. The default categories
leave out the DNS wizard's targets and the Netflix OCAs. The appliance
behind an OCA changes at the nightly refresh, and that change would read as
a change point.

## Persistent congestion: Jitterbug

The service runs [Jitterbug](https://github.com/estcarisimo/jitterbug)
(Carisimo et al., *Jitterbug: A New Framework for Jitter-Based Congestion
Inference*, PAM 2022) as its package `jitterbug-inference` publishes it,
with the `bcp` extra and the paper's configuration. Every other option
stays at its default.

1. Jitterbug bins the RTTs into 15-minute minimums.
2. Bayesian change-point detection (BCP) finds the change points of that
   minimum.
3. A period is a candidate when its minimum rose more than 0.5 ms over the
   previous one's. That rise is the latency jump. A period longer than 48
   hours needs a rise of more than 2 ms, so that a small level shift does
   not read as days of congestion.
4. A Kolmogorov-Smirnov (KS) test compares the jitter on either side. The
   jitter is `rtt[i+1] − rtt[i]` over the raw pings, not the minimums.
5. A period is congested when both say so.

The detector finds a floor that rises and stays risen. A path whose
minimum never moves gets no period, however jittery or lossy it is, and
that is a correct answer.

SmokePing stores each cycle's pings sorted, and Jitterbug reads them in
field order, `ping1, ping10, ping2 … ping9`. Its jitter therefore measures
how spread out each cycle's pings are, not the ping-to-ping variation.
Target Detail draws this signal
([Jitter, as Jitterbug sees it](target-detail.md#jitter-as-jitterbug-sees-it)).

### CDN and anycast destinations {#anycast-destinations}

Jitterbug assumes the path to a target stays put. A destination behind a
multi-tenant CDN breaks that assumption. Its address answers from
whichever edge the CDN picks, by routing (anycast) or by DNS. The edge can change while the name, the
address and the AS path stay the same. A farther edge raises the floor
exactly as a queue would, and Jitterbug reports congestion.

The seed target `uba_ar` is such a destination. `uba.ar` is fronted by
Imperva, the [LACeS anycast census](anycast.md) lists both of its
addresses as anycast, and its minimum RTT sits on three levels, 6 to 8, 15 to 21 and
30 to 40 ms, as the edge changes. On the reference Pi, every congestion
period Jitterbug reported on it was the edge changing.

So the dashboards mark a congestion period on a CDN destination instead of
dropping it. Target Detail adds *edge change likely (CDN
destination)* to the orange shade. Connectivity & Quality draws the period
pale orange on its own row and still counts it. The mark is a reading, not
a measurement. A period in which the triage measured a queue
(`tri_shape` is `queue`) is not marked, and reads as plain congestion.
Every other period on a CDN destination is marked, including one whose
shape is `undecided` and one written before the shape existed. The
exception has a limit. `queue` is tested first, so a period in which the
floor hopped and the spread also rose loses the mark. That can happen when
the far edge spreads the pings of a cycle more than the near edge does.
The stored `off_base_share` and `switch_ratio` of that period still show
the hopping.
Before you
call such a period congestion, look at the latency panels and the target's
[path](path.md). A floor that jumps between a few fixed levels is an edge
moving.

A target is marked when its delivery kind is `cdn`
([Service taxonomy, Delivery](taxonomy.md#delivery)), with nothing to set.
The dashboards read the kind when they draw, so the mark follows the
target's current kind, on older periods too.

The word anycast comes only from the LACeS census, never from the CDN list.
A congestion period on any target that the census lists gives the census
class after its numbers, on both dashboards. That covers anycast outside a
CDN, such as a public DNS resolver. Anycast alone does not mark a period:
on the reference Pi, 5 of the 6 targets that the census lists at high
confidence never hop between floor levels.
[The anycast label](anycast.md) has the rule for each combination.

The kind says that an edge change is likely on this destination. What the
floor did in one period is measured apart, as `tri_shape`
([How the floor moved](#how-the-floor-moved)). The kind decides which
periods get the pale orange row, with one exception: a period measured as
a queue does not get it.

## Loss degradation: change points on packet loss

Loss can come from the radio, a faulty line, an overloaded router or a
policer, not only from a full queue. So it has its own detector.

1. Each probe cycle's loss is averaged into 15-minute bins.
2. BCP runs on that series as Jitterbug runs it: a constant prior, a
   Student-t likelihood, and a change point where the probability exceeds
   0.25. It runs on the raw percentages. Jitterbug standardizes the minimum
   RTT before BCP, and loss is not standardized.
3. The bins between two change points form a segment. A segment is
   degraded when it lasts at least 30 minutes and its mean loss is at least
   2 %. Adjacent degraded segments are reported as one.

With 10 pings a cycle and 3 cycles a bin, one lost ping reads 3.3 % in its
bin. The 30-minute floor keeps it from being a degradation. Only bins with
data count toward the duration, so a gap in the measurements is never
degraded time.

### Bursts: one bin of loss read as hours

A segment's mean pools all its bins, and BCP cuts where the series
changes, not where the loss starts and stops. So one bin at 31 % among
clean bins can read as "3.5 h at 2.2 %", and a 15 % bin beside a clean one
as "30 min at 7.5 %". Both are real loss, and neither lasted more than 15
minutes. The duration is the segment's, not the problem's.

The detector keeps these periods and says how the loss was spread.
`lossy_bins` counts the bins with any loss. `peak_pct` is the worst bin's
mean loss, and `peak_start` is that bin's start. `burst` is 1 when exactly
one bin had loss.

Target Detail shades a burst over its one bin, as "15 min at 30.7 %
(inside a 3.5 h segment averaging 2.2 %)". Other degradations keep their
span and add the peak, such as "peak 9 % at 14:45 UTC", always in UTC.
Connectivity & Quality draws a burst purple over its bin. Periods written
before these fields existed have none.

## Reading a marked period

Compare the shading across targets to see where the loss is:

- On every destination and the ISP gateway, it is the local link or the
  Pi.
- On every destination but not the gateway, it is beyond the first hop.
- On one destination only, it is that destination.

A period can start one bin early, because a change point at bin *i* opens
the new segment at bin *i*. Two fields beside each period help you read
it, and neither feeds the detection.

The `class` of a degradation is `loss` or `monitor_deaf`. A radio hang
records 100 % loss on every destination, and BCP reads that loss as a
degradation everywhere. By the alerter's own test, a 15-minute bin is deaf when, for
half the bin or more, the uplink was not associated or its received-packet
counter did not move. A period is `monitor_deaf` when at least half of its
loss fell in deaf bins (`deaf_loss_share`). Both dashboards draw such
periods gray, and the degradation count leaves them out. A wired host
never has one.

The rule counts loss, not bins, because the watchdog ends a hang in 11 to
12 minutes and BCP may merge that one deaf bin with hours of clean ones.
So a long, mild real degradation merged with one deaf bin can be labeled
the monitor's. `deaf_share`, the share of deaf bins, and `mean_loss_pct`
show such a case. The deaf samples come from the alerter's query, capped
at 20,000 rows, about 55 hours of deaf time at the default 10 s cadence.
Past that cap, the service logs a warning and the newest deaf periods may
read as `loss`.

The `coverage` is the share of the period's bins with data. For
congestion, a bin has data when a ping was answered. For degradation, it
has data when a probe cycle ran. A period that spans a hang or a reboot
shows "coverage 0.4", or "data in 40 % of the span", instead of looking
solid.

## Shared degradation: the whole connection

Five destinations with a period each are not one shared period. Once per
pass, the service asks whether loss rose for the whole connection:

1. Every ICMP target's loss is binned into 15 minutes over the loss window,
   whatever `INFERENCE_CATEGORIES` says.
2. The monitor's bins are left out, with one bin of margin each side. They
   are the bins where the radio was deaf, `smoking-pi upgrade` was
   restarting the stack, or the ISP gateway lost too. The gateway rule is
   20 % loss on its own, or at least 3 % and half the destinations' loss
   for two bins running. An upgrade spans from its `upgrade` marker with
   `phase` `start` to the one with `end`, for at most 30 minutes.
3. Only steady targets vote. A steady target reported in at least half the
   window's bins and lost nothing in at least half of them. A target that
   lost everything for six hours running is out while it stays dead.
4. Lost over sent across the voters gives one series, in the bins where at
   least 60 % of the voters, and at least eight, reported.
5. The degradation detector runs on that series unchanged.

With fewer than eight steady targets, the service writes nothing and keeps
earlier periods.

Each period is then qualified by who runs the infrastructure behind the
targets that lost. Each target gets an operator and a kind from the same
lookup as the [delivery axis](taxonomy.md#delivery), such as a
multi-tenant CDN or a content provider's own network. Three names on one
CDN are one operator.

- `shared`: at least a third of the voting operators lost 1 % or more, and
  they are of at least two kinds.
- `dominated`: otherwise. `dominant` names the target that carried most of
  the loss.

In a replay of 52 days with 100 random sets of ten targets, this found the
strong evenings in 99 to 100 % of the sets and a false period in at most
2 %. What matters is how many kinds of infrastructure your targets reach,
not which targets they are.

Each period also says who lost. `by_operator` names the three operators
that lost most, and `by_kind` gives each kind's mean loss. `diverged` lists
up to five voters that lost at most a tenth of the pooled loss.
Connectivity & Quality draws the periods as *Whole connection* rows, dark
red when shared and pale when one destination carried it, with a table of
who lost.

### Operator lookups

Addresses come from DNS, a few queries per target, and owners from the
local routing table. Both are cached in the state volume: addresses for a
day, owners for a week, and a failure for an hour. A pass makes at most 64
new lookups of each kind. Until its lookups succeed, a target counts as no
operator, so a period may first read `dominated` and later `shared`.

The service resolves through SmokePing's resolvers, `SMOKEPING_DNS` and
`SMOKEPING_DNS_FALLBACK` (1.1.1.1 and 8.8.8.8 unless set), and through the
container's own only when those give no answer. So a tracker host that the
[DNS observer](dns-observer.md)'s blocklists answer with `0.0.0.0` still
gets the address SmokePing measures. A target still untagged after a pass
is counted in `status.json` as `shared.untagged_voters` and named in the
log.

## Shared path segments: a hypothesis of where

With the [path meter](path.md) on, each `shared` period also gets a
hypothesis of where a common cause would sit: a router, a network (AS) or
an exchange point that the destinations that lost cross and the clean ones
mostly do not. It is a hypothesis, never a finding. Nothing is probed for
it.

- A destination *lost* at 1 % or more over the period, and is *clean*
  under 0.5 %. One in between counts on neither side.
- Its path is its last hourly trace at or before the period's end, no older
  than three hours before its start. Rounds traced
  [during a loss episode](path.md#during-a-loss-episode) are left out,
  because they lose hops to the loss.
- The segments are every router a trace answered from, every AS on its AS
  path, and every exchange point a hop answered from. A private address is
  named by the public hop before it, such as `10.248.2.13 after 9.9.9.1`.
- A segment scores the share of lossy destinations that cross it, minus the
  share of clean ones that cross it or may cross it unseen where their
  trace went silent. A segment every destination crosses scores nothing.
  On a tie, the segment fewer destinations cross wins, then a network
  before an exchange before a router.
- `p_value` is the hypergeometric chance that as many destinations through
  the segment would have lost if losing had nothing to do with the path.

Both confidence levels need at least three lossy destinations crossing the
segment and three clean ones traced:

- `strong`: 80 % or more of the lossy ones cross it, 20 % or less of the
  clean ones do, 60 % of the destinations were traced, and the chance is
  under 1 %.
- `weak`: the two shares differ by at least one half, and the chance is
  under 5 %.
- `none`: nothing sets the lossy destinations apart. A loss everyone shared
  reads this way.

The chance is not corrected for how many segments were tried, so even
`strong` is a lead to check. Each result also says what each side shares.
The numbers in this example are made up:

> 9 lost, 20 did not (29 traced). The 9 that lost share hops 1–5 and
> AS19165 AS16591 AS6939; the 20 that did not share hops 1–5 and AS19165
> AS16591. Hypothesis (strong): AS6939 (HURRICANE…), crossed by 9 of 9
> that lost and 0 of 20 that did not.

Connectivity & Quality lists the hypotheses in a table under the
timeline. A `dominated` period gets none, because it is one destination's
and its own path is its hypothesis.

![Connectivity & Quality on a staging Pi, with an injected evening: the
Whole connection row in the episode timeline, then the who-lost and
path-segment tables with their first rows](img/inference-staging-injection.png)

## Shared persistent congestion: Jitterbug on an aggregate input

This asks whether a floor rose and stayed up across destinations, not on
one route. Jitterbug runs unchanged, once per pass, on one stream built
from the shared pass's voters:

1. Each voter's pings minus its own floor, the 5th percentile of its
   15-minute minimum RTT over the trailing 7 days. Destinations 2 ms and
   170 ms away then share a scale.
2. For each 5-minute cycle with at least eight voters answering, the ten
   deciles of those relative pings. Jitterbug reads them as the cycle's
   samples.
3. The values sit at the median voter floor, one constant per pass,
   `base_ms` in the status. Jitterbug accepts only positive RTTs, so a
   sample still not positive is dropped and counted as `dropped`.
4. The monitor's bins are left out, as in shared degradation.

### Where the stream sits (experimental)

The base does not change what BCP finds, because Jitterbug standardizes
the minimum RTT by its median and its noise first. The base decides only
how many samples fall at or below zero and are dropped. It is read off the
data, not tuned. The input is new and experimental, but the method is not.

Expect this result to stay empty on a connection whose trouble is loss. On
52 days of the reference Pi, it found nothing. The evenings of shared loss
raised the median relative floor by only 0.25 to 0.55 ms.

The stream is kept in the state volume as `aggregate.csv`, about 4,000
rows. Each pass adds the cycles since the last, with that pass's voters.
The first pass fills 7 days, and the stream reaches 14 a week later.
Deleting the volume starts it over. Connectivity & Quality draws the
result as a dark orange *Whole connection* row.

## Which other layers moved (vertical triage)

A detected period says that ICMP to one destination changed, not whether
anything else did. The triage asks every other layer whether it moved
during the period, and writes the answers on the period's own point. It
never changes the detection, the `confidence` or the `class`.

| Layer | What it reads | For a destination X |
| --- | --- | --- |
| ICMP | `latency`, from the pass's own pings | X itself, the reference |
| TCP | `tcp_latency` | `X_tcp443` or `X_tcp` |
| HTTP | `http_latency` | `X_h1`, `X_h2`, `X_h3` |
| DNS | `dns_latency` of the public resolvers, `dns_resolution` p50 of `upstreams` | Resolution in general |
| First hop | `cpe_latency` | The gateway with the most data |
| Wi-Fi | Deaf bins, `wifi_link` signal and tx rate | This Pi's radio |
| Path | `path_trace`: `changed`, `as_changed`, `as_path` | X's traces |
| Other destinations | Their ICMP | Whether it was only X |

Every layer is judged the same way:

- The window is the period's 15-minute bins, plus one bin each side for
  loss and deaf bins, and one hour each side for the path.
- The baseline is the 24 hours ending one bin before the start, without the
  destination's other periods and never before `INFERENCE_SINCE`.
- A layer *rose* when its median of 15-minute medians rose by at least
  max(p90 − p10 of the baseline's bin medians, 10 % of the baseline
  median).
- A layer *lost* when its mean loss rose by at least max(1 point, p90 − p10
  of the baseline's bin means). The spread absorbs the gateway's loss floor.
- A layer with data in under 75 % of the period's bins, or fewer than 8
  baseline bins, reads *no data*, never "did not".
- HTTP's versions, and DNS's resolvers with the house's resolution, move as
  one layer when half the probes with data did.
- Wi-Fi is *deaf* with any deaf bin in the window. It *moved* when the
  signal fell 6 dB or more, or the tx rate fell to half or less.
- The path *changed* when a trace in the hour around the period carries the
  path meter's `changed` or `as_changed`. One unconfirmed trace off the
  previous 24 hours' usual AS path is a `detour`. A gap of more than 3
  hours between traces reads *no traces*. Episode traces are left out.
- Other destinations are judged on their ICMP floor, or on their loss for a
  degradation. The gateway is not one of them.

A degradation asks each layer about loss first, and congestion asks about
a rise first. Each layer's field reads `up`, `flat`, `lost` or `nodata`.
The path's reads `unchanged`, `changed`, `detour` or `nodata`. The triage
also writes a sentence that names what moved, never a cause:

> ICMP, TCP and HTTP to Facebook rose together (median +10, +10 and
> +49 ms); DNS, first hop and Wi-Fi did not; no loss; the floor held one
> raised level; path unchanged; only Facebook rose.

Read that as trouble between the ISP and the destination, or at the
destination. A congestion period's sentence may say "ICMP's median did not
rise". That is no contradiction, because Jitterbug found the period on
the floor and the triage reads medians. Times in the sentence are in UTC.

Target Detail appends the sentence to the annotation, after *Layers:*.
Connectivity & Quality appends it to the *Detected episodes* tooltip, and
its table *Detected episodes: which other layers moved* gives each period a
colored column per layer and a *Floor* column for the shape.

![Target Detail: the congestion annotation ends with the layers that moved](img/inference-triage-annotation.png)

![Connectivity & Quality: one row per period, a colored column per layer and the sentence](img/inference-triage-table.png)

The rules come from five evenings of congestion toward one destination,
with nine quiet evenings as controls. They are not settled:

- DNS rose on one control evening alone, so the DNS layer has some false
  positives.
- The loss rules and the Wi-Fi thresholds never met real trouble in that
  read. Periods on anycast destinations and on the gateway were not tried.
- The hourly traces have no per-hop RTT, so the triage cannot say where
  past the first hop a queue was.
- The baseline is the previous 24 hours, not the same hour the day before.
- Neither the assistant nor the alerts read the triage.

### How the floor moved

A floor that rose and stayed risen is a queue only while the path stays
put. A CDN that answers from a farther edge raises it the same way, and so
does a route change. For a congestion period, the triage says which of
those the floor looks like. It never says why. A degradation has no shape.

For each probe cycle the triage reads the *floor*, the lowest ping, and the
*spread*, the cycle's median minus its floor. The *base level* is the
lowest level that holds 5 % of the baseline's floors. A floor is off the
base level when it sits above it by more than the tolerance, 0.5 ms or 2 %
of the level. The classes are tested in this order:

| `tri_shape` | The floor in the period | Reads like |
| --- | --- | --- |
| `queue` | The spread inside the cycles rose, by at least 0.5 ms | A filling queue. A change of edge does not spread the pings of one cycle. |
| `hop` | 10 % to 90 % of the cycles are off the base level, the floor switched often, and at least half of the clock hours hold both levels | An edge or a route that alternates |
| `sustained` | At least 90 % of the cycles are off the base level, with little switching | A route change, an edge that moved and stayed, or a queue that fills smoothly |
| `undecided` | Anything else, such as a floor that never left the base level | |
| `nodata` | Fewer than 75 % of the period's bins have cycles, or the baseline has fewer than 8 bins | |

The sentence carries the shape as its last clause before the path, such as
"the floor switched between levels from cycle to cycle (38 % of cycles off
the base level)" or "the spread within a cycle rose (+8 ms)".

The shape has limits:

- A queue that builds with no jitter reads `sustained`. The path, the
  breadth and the destination's kind tell it from a route change.
- A standing queue toward a destination whose floor hops anyway reads
  `undecided`.
- On a destination above 100 ms the tolerance is 2 ms or more, so a rise
  under about 3 ms reads `undecided`.

## What a pass corrects and what it keeps

Each pass rewrites what it finds well inside its window. A period found
again is rewritten, not duplicated, and a period no longer found
disappears. Near the window's start, the detectors lose what they found,
so nothing is deleted or written there:

- Congestion, per target and shared: the window's first 3 days.
- Degradation, per target and shared, and the path segments: the window's
  first 3 hours.

A period there keeps the record an earlier pass wrote, with that pass's end
and numbers. So a period leaves the window as it was last corrected and
stays in InfluxDB, and the dashboards' longer ranges show it. Periods that
left the window before v2.53.0 were deleted and are not restored.

A window pinned by `INFERENCE_SINCE`, or the aggregate stream while it is
younger than 14 days, corrects every period after its start until it
reaches full length and starts to slide.

A pass deletes the corrected part of the window and then writes. If the
write fails, that part shows no period until the next pass.

## In InfluxDB

Each period is one point, timestamped at its start, with `end` in epoch
seconds and `duration_s`. The per-target measurements are tagged `target`
and `category`, and the shared ones have no target tag.

- `persistent_congestion`: `confidence`, `jump_ms`, `ks_p`, `coverage`,
  and the triage fields.
- `loss_degradation`: `mean_loss_pct`, `coverage`, `class`, `deaf_share`,
  `deaf_loss_share`, `lossy_bins`, `peak_pct`, `peak_start`, `burst`, and
  the triage fields.
- The triage fields, all optional: `triage` (the sentence), `tri_tcp`,
  `tri_http`, `tri_dns`, `tri_hop`, `tri_wifi`, `tri_path`, `tri_others`
  (how many other destinations moved), `icmp_rise_ms`, `tcp_rise_ms`,
  `http_rise_ms`, `dns_rise_ms`, `hop_rise_ms` (each layer's median rise)
  and `tri_version` (the rules' version: 1 is the layers, 2 adds the
  shape). A congestion period also has `tri_shape`, `tri_spread` (`up`,
  `flat` or `nodata`) and the four numbers the shape read:
  `spread_rise_ms`, `off_base_share`, `switch_ratio` and `hours_mixed`.
- `shared_degradation`: `scope`, `mean_loss_pct`, `coverage`, `voters`,
  `operators`, `lossy_operator_share`, `kinds`, `dominant`,
  `dominant_share`, `by_operator`, `by_kind` and `diverged`.
- `shared_congestion`: `confidence`, `jump_ms`, `ks_p` and `coverage`.
- `shared_segment`: `confidence`, `segment`, `segment_kind` (`as`, `ixp`,
  `router` or `none`), `hypothesis`, `mean_loss_pct`, `affected`,
  `unaffected`, `mild`, `traced`, `untraced`, `coverage` (the traced
  share), `affected_through`, `unaffected_through`, `recall` and `spill`
  (the two shares), `p_value`, `common_hops`, `common_as`,
  `clean_common_hops`, `clean_common_as`, `path_changed` and
  `alternatives` (the next two segments).
- `inference_pass`, one point per pass: `seconds`, `targets`, `errors`,
  `congestion_periods`, `degradation_periods`, `shared_periods`,
  `shared_congestion_periods`, `triage_s` and `triage_errors`. A failed
  triage counts in `triage_errors`, never in `errors`.

The [Diagnostics dashboard](diagnostics.md) charts `inference_pass`.
`status.json` keeps only the last pass and the log does not survive an
upgrade, so this measurement is the record of what passes cost.

## Cost

The time of change-point detection grows with the square of the number of
bins, so the windows are bounded. Its memory use does not grow that way. On a laptop, one
target costs about 1 s for Jitterbug over 14 days and under half a second
for the loss. Expect
several times that on a Pi, every hour, per selected target. The service
runs at a lower CPU priority on at most one core, so the measurements come
first. Its image is larger than the others because the detectors need
PyTorch.

Besides InfluxDB, the service makes a few cached DNS lookups per target and
downloads CAIDA's routing table and AS names once a day. It sends no probe.
It caches closed 15-minute bins in its state volume, so an hourly pass
re-reads little of InfluxDB.

Measured on a staging Pi 4 with about 23 ICMP targets:

| Part of a pass | Hourly | First pass or full read |
| --- | --- | --- |
| Shared degradation | About 4 s | About 20 s, loading PyTorch |
| Shared congestion | About 7 s | About 30 s, at most ~390 MB |
| Triage, 7 destinations | 1.6 s | 5.7 s |

## Limits

- InfluxDB only. With `TSDB_TYPE=clickhouse`, the service stays idle and
  says so in its status.
- ICMP only. A DNS resolver under load answers more slowly without any
  queue on the path, so DNS response times are not this signal.
- Shared persistent congestion reads the aggregate input only. A queue on
  one route is the per-target detector's. A target that starts or stops
  voting changes the stream from then on, not backwards.
- Upgrades are left out of the shared passes only. A per-target
  degradation over an upgrade still reads `loss`.
- Path segments are a hypothesis. A segment crossed by every destination
  that lost may be where the loss was, or merely on the way to every busy
  destination. With hourly traces, a route that moved during the period
  may be read as it was before (`path_changed` counts those).
- No alert fires from these results. The alerter reads the shared periods
  as supporting evidence only. A recurring-loss pattern counts the days
  shared degradation also found, and the weekly summary reads the shared
  periods ([alerting](alerting.md)).

## Proving the shared path on staging

The shared detectors and the path meter's episode rounds write only when
the whole connection loses, and that can take weeks. This maintainer tool
proves that a real evening gets from the bins to the dashboards.

!!! danger "Staging Pi only"
    Never run it on a Pi whose history matters. The injected loss is
    indistinguishable from measured loss until cleanup deletes it.

```bash
shared/scripts/inject-shared-loss.sh --host stagingpi --keep
# ... screenshots of Connectivity & Quality ...
shared/scripts/inject-shared-loss.sh --host stagingpi --cleanup
```

Run it from a checkout of the version under test, or from
`/opt/smoking-pi/shared/scripts/` on a package install, with the
`inference` and `pathmeter` profiles on. It injects a three-hour loss
evening (`--hours`) into the bin cache and one cycle of widespread loss,
with the alerter stopped meanwhile. It checks the `shared_degradation`
period, the `shared_segment` hypothesis and the `trigger=episode` traces
against its plan, then removes them. `--csv FILE` takes the evening from
rows of `bin,target,loss`, the loss a ratio from 0 to 1. `--keep` deletes
only the injected cycle and leaves the evening and its outputs for
screenshots. `--cleanup` removes the rest later.

The script refuses unless the host's name contains `staging`, `--host`
repeats it exactly, and the Docker daemon is this host's own. So a
`DOCKER_HOST` or Docker context pointing at another Pi stops it. The
script runs `shared/modules/inference/inject.py` in the inference
container. `inject.py` refuses to run without `--staging` and a daemon
name containing `staging` in `INJECT_HOST`, and only the script passes
both.

The assistant's automations read the same data, so run the tool between
two runs of the hourly OpenClaw heartbeat and keep `--keep` short. The path
meter's ledger (`episodes.json`) keeps the test's rounds for a day, so
`smoking-pi budget` counts their probes until they roll off.
