# Diagnostics dashboard

The **Diagnostics** dashboard (Grafana folder *Advanced*) is for the person
who maintains a Smoking Pi. Open it when another dashboard looks wrong. It
answers whether every collector is still writing, which target series
stopped, and whether the copy in InfluxDB has a gap. Open it from the
Overview's *Where to look next* list. Its default range is the last 24
hours. The ClickHouse backend has no version of it.

## Is every collector writing?

Three tiles show the age of each collector's newest point.

- **SmokePing probes, by layer**: ICMP, DNS, TCP, HTTP and the ISP
  gateway. Orange means older than two steps plus a minute, red older than
  half an hour. All layers aging together means the exporter or InfluxDB
  stopped, not the probes.
- **Host collectors**: the Wi-Fi sampler, the uplink byte meter, the
  public-address and resolver-identity collectors, and the uplink
  heartbeat, each against its own cadence.
- **Services**: the inference module's passes, the
  [budget](measurement-budget.md) report, the DNS wizard's hourly snapshot
  and the house's DNS timing.

"Two steps plus a minute" is the rule the web admin's *Measurements* card
applies per target: one missed step is a slow probe round, two is a
problem. The ISP gateway's high-frequency probe writes about once a minute
and has its own thresholds.

## Series that stopped

**Silent targets** lists every target that wrote in the last 24 hours and
has been silent longer than two steps plus a minute, longest silence
first. Click a target for every layer it is measured on. `0` silent is the
normal reading. A target you just removed, paused or renamed reads silent
for up to 24 hours, until its last point ages out of the window.

**Points written per 15 minutes, by layer** should be a flat line per
layer. A dip that every layer shares is a gap in the InfluxDB copy: the
database was down, the card was full, or the exporter restarted. A dip in
one layer is that probe.

## The services, about themselves

- **Inference passes**: seconds and failures per hourly pass of the
  [inference module](inference.md).
- **What the watchdog did**: driver reloads, reboots and SmokePing restarts
  the [watchdog](watchdog.md) recorded. Empty is the healthy reading.
  `smoking-pi watchdog status` shows the full log, including the enable
  and disable marks and anything before v2.32.0, which the panel lacks.
- **Loss incidents the alerter diagnosed**: one row per closed incident,
  with its class, summary, length, confidence and the targets affected.
- **Measurement budget report**: whether the budget exporter priced every
  probe, how many it could not, and whether the estimate is over the
  ceiling.

## What it cannot show

The dashboard reads InfluxDB, so it knows only the collectors that write
there. A text panel at the bottom says why a panel can be blank on a given
Pi and where the rest of the health lives.

- A target that was configured but **never** measured has no series to go
  silent. The web admin's *Measurements* card and the
  [doctor](doctor.md)'s `targets-measured` and `silent-series` checks
  compare against the configured targets.
- The DNS observer, the mDNS responder and the alerter keep no heartbeat
  in the database. Their state is in `smoking-pi dns status`,
  `smoking-pi status` and the web admin's cards. The alerter's dead-man
  check-in lives off the host on purpose ([alerting](alerting.md)).
