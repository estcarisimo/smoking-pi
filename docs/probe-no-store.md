# A probe with no store

A **probe with no store** is a [fleet](fleet.md) probe that runs no
database. It measures as before, and every point goes to its lead through
a *spool*, a small file that holds each point until the lead has stored
it. The lead keeps the history, draws the charts and alerts for it.

```bash
smoking-pi role probe --no-store
```

Use it for a probe whose own copy nobody reads, such as a Pi at a
relative's house watched from the lead's Grafana. A standalone Pi and a
lead keep their store.

## What it saves, and what it costs

Measured on a Raspberry Pi light probe:

| Removed | Memory | Also |
|---|---|---|
| InfluxDB | 231 MiB | 2.9% of a core, 269 MB a day written |
| The alerter | 52 MiB | 0.1% of a core |

That is about 280 MiB on top of what a [light probe](fleet.md#a-light-probe)
saves. SmokePing, the web admin, the traffic meter and the path meter keep
running. The spool takes about 13 MB a day while the lead is away, and
nothing once the lead has everything.

It costs:

- **No history on the probe.** Its own charts and the web admin's
  assistant have nothing to read. They link to the probe's view on the
  lead once you set the lead's address with
  `smoking-pi links --lead-grafana URL`.
- **No alerts of its own.** Its lead alerts for it, if that lead alerts for
  its probes ([Who alerts](#who-alerts)).
- **The lead holds the only copy.** Back up the lead. If the lead role
  moves, the history does not follow by itself
  ([When the lead role moves](#when-the-lead-role-moves)).

## Switching to it

```bash
smoking-pi role probe --no-store
```

It sets `MEASUREMENT_SINK=spool`. It refuses, and changes nothing:

- on a lead or a standby lead;
- on ClickHouse;
- unless the host is an enrolled probe whose data reaches its lead
  (`smoking-pi fleet status`);
- while this host's alerts are on and its lead does not alert for its
  probes. `--without-alerts` goes on anyway, with nothing alerting for
  this host.

Measuring pauses while the command waits until everything already measured
is on the lead. Then InfluxDB and the alerter are removed, with their
volumes kept, and measuring starts again into the spool. It takes about
half a minute. It waits at most 600 seconds (`--wait SECONDS`). If not
everything has arrived by then, or you press Ctrl-C, measuring starts again
and nothing changes. The pause is recorded like an upgrade window, so the
lead's alerter and charts read it as a pause, not as loss.

## Coming back

```bash
smoking-pi role probe --store     # a light probe with its store again
smoking-pi role all               # and Grafana, the MCP server and inference too
```

Measuring pauses again until the spool is empty on the lead. Then InfluxDB
runs again over its kept volume, and the alerts come back on. The local
InfluxDB has nothing for the period with no store, because those points are
on the lead only. The host's own charts show a gap there, not loss.

### A lead that is gone

The way back waits for the lead. If the lead is gone for good, or down
longer than you can wait:

```bash
smoking-pi role probe --store --leave-unsent
```

It reports how many bytes were not sent, and deletes none of them. The
fleet agent keeps sending that leftover once a lead takes it, until the
spool is empty. `fleet status` and the doctor show the leftover while it
lasts.

## Who alerts

A probe with no store has no alerter. It tells its lead so in every
heartbeat, and a lead whose alerter runs alerts for it as for itself. The
lead's messages start with `📍 Probe <name · site>`, and their links open
the probe's views on the lead
([Alerting](alerting.md#a-fleets-lead-alerts-for-probes-that-cannot)).

`fleet status` on the probe shows `lead alerts: yes`, `no`, or
`not known yet`. A dedicated lead, a lead with its alerts off, and a lead
too old to say all answer `no`. Check that line before you rely on the
lead.

`fleet status` on the lead names the probes that nothing alerts for:

```text
  NO ALERTS:  nothing alerts for Cabin: a probe with no store runs no alerter, and alerts are off on this lead: smoking-pi enable alerts (docs/probe-no-store.md, "Who alerts")
```

A [dedicated lead](fleet.md#a-dedicated-lead) runs no alerter, and
`enable alerts` is refused there. Under one, only a probe that keeps its store
can have alerts. `smoking-pi role probe --store` turns them on again if
`--no-store` had turned them off. Otherwise run `sudo smoking-pi enable alerts`
on the probe too.

Two rules decide what the lead says about a probe:

- **15 minutes behind: not judged.** Points arrive behind the spool, in
  seconds normally, and hours late after an outage. A probe whose newest
  point on the lead is more than 15 minutes old is not judged, because an
  empty window there is shipping, not loss.
- **30 minutes silent: told.** A probe with no new points for 30 minutes
  gets one alert, "no measurements since …". It is told again once its
  points are current.

After a failover, a lead alerts for a probe only from its own fleet
directory, written in the last 150 seconds. A standby never alerts for a
probe, and two leads never both do.

## Traces during a loss episode

With the path meter on (`smoking-pi enable pathmeter`), a host with its own
database traces its destinations
[while a shared loss episode lasts](path.md#during-a-loss-episode). A probe
with no store has no measurements to find the episode in, so its lead finds
it and tells the probe.

The lead's alerter checks the probe's measurements once a minute. While
loss covers most of the probe's destinations, the lead's answer to the
probe's next heartbeat says when the episode began. The probe's path meter
then starts a round, and another every 5 minutes while the episode lasts.
With the lead's alerter stopped, nobody tells the probe.

The probe decides the rest. It traces its own targets only, under its own
cap, `PATHMETER_EPISODE_TRACES_PER_HOUR` (60 traces in any hour by default,
`0` turns the rounds off). No lead can raise the cap, name a destination or
ask for a round sooner. Because the lead names no destination, all of the
probe's destinations take turns. A probe more than 15 minutes behind is not
judged, so it is not traced either. When heartbeats stop getting through,
the rounds go on for at most 10 minutes. The traces show in **Target
Detail**'s Path row on the lead.

`fleet status` on the probe shows `episode traces: yes` when the lead tells
it of loss episodes. It shows `no` when the lead alerts for no probe or is
too old to say. With `no`, or with no such line, the probe makes its hourly
traces only.

## When the lead is away

The spool keeps every point. It sends the oldest first, and forgets a point
only once the lead has stored it. The spool is capped at 1 GiB, about 80
days of an unreachable lead, and never takes the disk below 512 MiB. Past
either limit, new points are refused, and the doctor's `spool-health` check
says so.

## When the lead role moves

A probe with no store has no history to copy when
[the lead role moves](fleet.md#moving-the-lead). What it measured before
the move is only on the old lead. What it measures from then on, and what
still waited in the spool, goes to the new lead.

`smoking-pi fleet lead promote` names these probes and asks you to accept
it before it changes anything. `smoking-pi fleet lead copy-history` on the
new lead then
[brings the history over](fleet.md#bringing-the-history-over). Until it is
done, keep the old lead's InfluxDB and its disk.
[Probes with no store](fleet.md#probes-with-no-store) says what the new
lead shows, and what moving back does.

After you come back to a store, the weeks without one are still only on the
lead that led then. If the role moves later, nothing names those weeks, but
`fleet lead copy-history` brings them over as well. If this probe becomes the
lead itself, the command puts them in the probe's own InfluxDB. The charts of a
lead that measures show them. A dedicated lead keeps them and does not show them
([This Pi's own weeks](fleet.md#this-pis-own-weeks)).

## Dead letters

The lead's InfluxDB can refuse a line for its content, such as a field of
another type than the one stored, a malformed line, or a line too large.
The spool keeps each refused line apart, counted, never deleted and never
sent again by itself.

```bash
smoking-pi fleet dead-letters
```

```text
Held apart, never deleted: 15 lines (1.5 KiB) the lead refused as content. The lead lacks them; nothing sends them again by itself.
  2026-01-31T05:00:00Z  12 lines (1.3 KiB)  HTTP 400: the lead could not read them (malformed, or a field of another type); held since 2026-01-31T05:07:00Z
  2026-01-31T06:00:00Z  3 lines (200 bytes)  HTTP 422: the lead's store refused their content; held since 2026-01-31T06:02:00Z; refused 2 times
To send them again: smoking-pi fleet dead-letters --requeue --all (or --hour HOUR).
```

Once the cause is gone, such as after a lead upgrade or a fixed field type,
send them again, all of them or by hour:

```bash
smoking-pi fleet dead-letters --requeue --all
smoking-pi fleet dead-letters --requeue --hour 2026-01-31T05:00:00Z
```

A line the lead refuses again goes back among the dead letters, with its
refusal count one higher.

## Checking it

`smoking-pi doctor --live` on such a probe skips the checks that read the
local InfluxDB (`silent-series`, `targets-in-tsdb`, `monitor-radio`,
`influxdb-query-limits`) as absent by design. It adds:

- `spool-health`: how much waits, the age of the oldest unsent point,
  writes refused for room, dead letters, and a leftover being sent;
- `spool-shared`: SmokePing, the traffic meter, the path meter and the
  fleet agent all see the same spool file;
- `pathmeter-targets`: the path meter has destinations, read from
  SmokePing's Targets file.

`smoking-pi fleet status` shows how much waits in the spool and since when,
the lead's last answer, dead letters, and the `lead alerts:` and
`episode traces:` lines.
