# A probe with no store

A probe in a [fleet](fleet.md) normally keeps a full copy of what it
measures: its own InfluxDB, and the lead's copy beside it. A **probe with
no store** keeps none. It measures exactly as before, and every point goes
to its lead through a *spool*, a small file that holds each point until
the lead has stored it. The lead keeps the history, draws the charts and
alerts for it.

```bash
smoking-pi role probe --no-store
```

It is for a probe whose own copy nobody reads: a Pi at a relative's house
or a branch office, watched from the lead's Grafana. It is not for a
standalone Pi or for the lead itself. Those keep their store, and are
refused.

## What it saves, and what it costs

Measured on a Raspberry Pi light probe (memory counted as what each
process holds, shared pages split, plus swap):

| Removed | Memory | Also |
|---|---|---|
| InfluxDB | 231 MiB | 2.9% of a core; 269 MB a day written by the process, and its compactions |
| The alerter | 52 MiB | 0.1% of a core |

That is about 280 MiB on top of what a [light probe](fleet.md#a-light-probe)
already saves. SmokePing, the web admin, the traffic meter and the path
meter keep running. The spool takes about 13 MB of line protocol a day
while the lead is away, and 0 once it has everything.

It costs:

- **No history on the probe.** Its own charts and the web admin's
  assistant have nothing to read. They say so, and link to the probe's
  view on the lead when the lead's address is set
  (`smoking-pi links --lead-grafana URL`).
- **No alerts of its own.** Its lead alerts for it, if that lead alerts
  for its probes (see [Who alerts](#who-alerts)).
- **The lead holds the only copy.** Back up the lead. If the lead role
  moves, the history stays on the old lead
  ([below](#when-the-lead-role-moves)).

## Switching to it

```bash
smoking-pi role probe --no-store
```

It is refused, and nothing changes:

- **On a lead or a standby lead.** A lead keeps the fleet's store.
- **On ClickHouse.** There is no spool or data plane to send with.
- **Unless the host is an enrolled probe whose data reaches its lead**
  (`smoking-pi fleet status`).
- **While this host's alerts are on and its lead does not say it alerts
  for its probes.** Nothing would alert for this host. Add
  `--without-alerts` to go anyway, knowing that.

What happens, in order:

1. Measuring pauses: SmokePing, the traffic meter, the path meter and the
   alerter stop.
2. The command waits until everything the host already measured is on the
   lead. That is the replication queue, emptied by the fleet agent.
3. Only then does it write the new mode and apply it. InfluxDB and the
   alerter are removed; their volumes are kept, with everything stored
   before.
4. Measuring starts again, now into the spool.

On a test fleet the switch took 22 to 30 seconds. It waits at most 600
seconds (`--wait SECONDS`). If not everything is there by then, or you
press Ctrl-C, measuring starts again and nothing changes.

The pause is recorded where an upgrade's window is: measurement `upgrade`,
tag `change=no_store`, written where the host's points go at that moment,
so it reaches the lead with them. The lead's alerter, the charts and
inference read it as a pause, not as loss. On a test fleet, three switches
under a lead that alerted produced no alert, and each showed as a pause of
about 20 seconds.

## Coming back

```bash
smoking-pi role probe --store     # a light probe with its store again
smoking-pi role all               # ...and Grafana, the MCP server and inference too
```

Measuring pauses again until the spool is empty on the lead. Then
InfluxDB runs again over its kept volume, and the alerts that no store
turned off come back on.

The local InfluxDB has nothing for the period with no store: those points
are on the lead only.

- **The lead's copy check** (the hour-by-hour count) reads that as the lead
  holding more than the probe, never as something to repair.
- **The host's own charts** show a gap between the two switches' marks, not
  loss.

### A lead that is gone

The way back waits for the lead. If the lead is gone for good, or down
longer than you can wait, go back without waiting:

```bash
smoking-pi role probe --store --leave-unsent
```

It reports how many bytes were not sent, and deletes none of them. The
fleet agent keeps sending that leftover spool once a lead takes it, beside
the replication, until the spool is empty. It then looks again every 5
minutes. `fleet status` and the doctor show the leftover while it lasts.

## Who alerts

A probe with no store has no alerter. Its fleet agent tells the lead so in
every heartbeat, and a lead whose alerter runs alerts for it as for
itself. The lead's messages start with `📍 Probe <name · site>`, and its
links open the probe's views on the lead. See
[Alerting](alerting.md#a-fleets-lead-alerts-for-probes-that-cannot).

Each lead tells its probes whether it alerts for them: `fleet status` shows
`lead alerts: yes`, `no`, or `not known yet`. A lead answers no when it is:

- a dedicated lead (no alerter);
- a lead with its alerts off;
- a lead too old to say.

Two rules decide what the lead says about a probe:

- **15 minutes behind: not judged.** Points arrive behind the spool:
  seconds normally, hours after an outage. A probe whose newest point on
  the lead is more than 15 minutes old is not judged, because an empty
  window there is shipping, not loss. Loss from hours ago that arrives
  later is in the charts, not in an alert.
- **30 minutes silent: told.** A probe with no new points for 30 minutes is
  the alert, once: "no measurements since …". It is told again once its
  points are current.

After a failover, a lead alerts for a probe only from its own fleet
directory, written in the last 150 seconds. A standby never alerts for a
probe, and two leads never both do.

## Traces during a loss episode

With the path meter on (`smoking-pi enable pathmeter`), a host with its own
database also traces its destinations [while a shared loss episode
lasts](path.md#during-a-loss-episode). It finds the episode in its own
measurements. A probe with no store has none to read, so its lead finds it
and tells the probe.

1. The lead's alerter applies the same rule to the probe's measurements,
   once a minute, while its own check finds loss on most of the probe's
   destinations. With the lead's alerter stopped, nobody tells the probe.
2. The lead's answer to the probe's next heartbeat says when the episode
   began. That is all it says.
3. The probe's path meter looks for that every minute and starts a round.
   A round every 5 minutes follows while the episode lasts.

The probe decides the rest. It traces its own targets only, under its own
cap (`PATHMETER_EPISODE_TRACES_PER_HOUR`, 60 traces in any hour by
default; 0 turns the rounds off). No lead can raise the cap, name a
destination or ask for a round sooner.

Two differences from a host with its own database:

- **When it starts.** The first round comes at most about 4 minutes after
  the measurements that show the episode reach the lead, against at most 5
  on a host with its own database. Measurements held up in the spool delay
  it, and a probe more than 15 minutes behind is not judged, so it is not
  traced either.
- **Which destinations go first.** The lead names none, so all of the
  probe's destinations take turns. A host with its own database traces the
  affected ones first.

When heartbeats stop getting through, the rounds go on for at most 10
minutes after the lead last told of the episode.

The traces are in the probe's views on the lead like any other: **Target
Detail**'s Path row shows them.

`smoking-pi fleet status` on the probe says which case it is in, under
`episode traces:` (shown once its lead has answered, when the path meter is
on):

| It says | Meaning |
|---|---|
| `yes` | The lead tells this probe of loss episodes |
| `no` | It does not: it alerts for no probe (see [Who alerts](#who-alerts)), or its release is too old to say. The probe makes its hourly traces only |

A probe whose own release is too old to listen shows no such line, and
also makes its hourly traces only.

## When the lead is away

The spool keeps every point. It sends the oldest first and forgets a point
only once the lead has stored it. On a test fleet with the lead stopped for
10 minutes, the spool grew to 185 lines and was empty 47 seconds after the
lead came back. Nothing was missing on the lead.

The spool is capped at 1 GiB, about 80 days of an unreachable lead, and
never takes the disk below 512 MiB. Past either limit, new points are
refused at the writer, and the doctor says so (`spool-health`).

## When the lead role moves

A probe sends each point once, to the lead of that moment, and keeps none.
So when [the lead role moves](fleet.md#moving-the-lead), a probe with no
store has no history to copy to the new lead:

- **What it measured before the move** stays on the old lead, and only
  there. Nothing deletes it. The old lead's Grafana still shows it.
- **What it measures from then on**, and what was waiting in the spool,
  goes to the new lead.

`smoking-pi fleet lead promote` names these probes before it changes
anything, and asks you to accept it. Afterwards the new lead says from
when it has each one, and `fleet status` on the probe counts the verified
copy from there, never from before. Keep the old lead's InfluxDB and its
disk. The details, and what moving back does: [Probes with no
store](fleet.md#probes-with-no-store).

**After coming back to a store**, the weeks without one are still only on
the lead that led then. If the role moves later, the probe copies the
history it has, and nothing names those weeks: note them yourself before
the move.

## Dead letters

The lead's InfluxDB can refuse a line as content: a field of another type
than the one stored, a malformed line, a line too large. The spool finds
which lines by sending the batch again in halves. It keeps each refused
line apart: counted, never deleted, never sent again by itself.

```bash
smoking-pi fleet dead-letters
```

```text
Held apart, never deleted: 15 lines (1.5 KiB) the lead refused as content. The lead lacks them; nothing sends them again by itself.
  2026-01-31T05:00:00Z  12 lines (1.3 KiB)  HTTP 400: the lead could not read them (malformed, or a field of another type); held since 2026-01-31T05:07:00Z
  2026-01-31T06:00:00Z  3 lines (200 bytes)  HTTP 422: the lead's store refused their content; held since 2026-01-31T06:02:00Z; refused 2 times
To send them again: smoking-pi fleet dead-letters --requeue --all (or --hour HOUR).
```

Once the cause is gone (the lead upgraded, a field's type fixed), put them
back in the sending order, all of them or by hour:

```bash
smoking-pi fleet dead-letters --requeue --all
smoking-pi fleet dead-letters --requeue --hour 2026-01-31T05:00:00Z
```

A line the lead refuses again goes back among the dead letters, its count
of refusals one higher. Nothing sends it again by itself.

## Checking it

`smoking-pi doctor --live` on such a probe:

- skips the checks that read the local InfluxDB (`silent-series`,
  `targets-in-tsdb`, `monitor-radio`, `influxdb-query-limits`), each as
  absent by design;
- `spool-health`: how much waits and how old the oldest unsent point is,
  writes refused for room, dead letters, a spool that cannot be read, a
  leftover being sent;
- `spool-shared`: SmokePing, the traffic meter, the path meter and the
  fleet agent all see the same spool file;
- `pathmeter-targets`: the path meter has destinations (with no store it
  reads them from SmokePing's Targets file).

`smoking-pi fleet status` shows the spool: how much waits, since when, the
lead's last answer, dead letters, and whether the lead alerts for this
probe and tells it of loss episodes.

## Limits

- **InfluxDB only.** A ClickHouse install has no spool.
- **Not on a lead or a standby.**
- **The probe's own history stays where it was.** Points stored locally
  before the switch stay in the kept volume. Points taken with no store
  are on the lead only.
- **A lead that does not alert for its probes alerts for none.** Check
  `lead alerts:` in `fleet status` before relying on it.
- **Measuring pauses for each switch**: seconds normally, at most `--wait`.
