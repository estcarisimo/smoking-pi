# Measurement frequency

Every probe measures its targets on a fixed cycle. The **step** is the
number of seconds between measurements. The **pings** are the packets,
queries or fetches in one measurement. The shipped probes use a 300 s step.
FPing and FPing6 send 10 pings, DNS and TCP send 5, and the HTTP probes
send 3.

Alerts and the assistant read each target's real cycle, so none of the
analysis assumes 300 s and 10 pings. See
[Probe cadence](alerting.md#probe-cadence).

## Changing a probe

Open **Probes** in the web admin (Pro). It lists each probe with its cycle,
its targets and an estimate of its traffic. **Change** opens a form:

- **How often**: every minute, every 2, 5, 10, 15 or 30 minutes, or every
  hour.
- **Pings per measurement**: 3 to 20. At least 3, so that a loss event,
  1.5 pings' worth or more, is not every single loss.

The form refuses a cycle that could outrun its step when every ping times
out:

- FPing sends to every target at once, with 1 s between packets to one
  target, so 20 pings take up to 20 s.
- DNS, TCP and HTTP give each ping up to its `timeout` (5 s, or 10 s for
  HTTP), one after another, 5 targets at a time (`forks`). For example,
  5 DNS queries to 12 resolvers can take 3 batches × 5 × 5 s = 75 s, which
  does not fit a 60 s step.

A change that would cross the measurement budget is refused too. See
[Admission](measurement-budget.md#admission).

The config API applies the same rules:

```bash
curl -X PUT -H "Authorization: Bearer $CONFIG_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"step_seconds": 60, "pings": 10}' \
  http://localhost:5000/probes/FPing
```

The answer says how many targets the probe has and which RRD files the
guard moved.

## Why a change needs care: SmokePing's RRD files

SmokePing keeps each target's recent history in an RRD file under `/data`
in the SmokePing container. The file is made for one step and one ping
count and cannot change either later. **A mismatch stops SmokePing**, and
every target stops being measured, not only the one whose file disagrees:

```text
Error: RRD parameter mismatch ('Wrong value of step: ... has 300, create string has 60').
You must delete /data/websites/Google.rrd or fix the configuration parameters.
```

Three things cause a mismatch:

- a probe's step or pings changes;
- a paused target is resumed after its probe changed;
- a deleted target is added again under the same name after its probe
  changed.

## The RRD guard

Before every reload, config-manager compares each RRD file with what the
new configuration needs. Every file whose step or ping count differs is
**moved, not deleted**, to:

```text
/data/.archive/<UTC time>/<section>/<target>.rrd
```

SmokePing then creates a fresh file and keeps measuring. The config-manager
log says what moved and why:

```text
Archived websites/Google.rrd (step 300, 10 pings) -> .archive/20260924T150000Z/websites/Google.rrd: the probe now wants step 60, 10 pings
```

The guard also runs when the SmokePing container starts, before SmokePing
loads. That covers an upgrade that changes a probe's cycle. The container
log marks those lines `[rrd-guard]`. A file the guard cannot read stays
where it is, and the log names it.

What a change means for history:

- **Grafana keeps everything.** It reads InfluxDB, not the RRD files, and
  every point there records the step and pings it was measured with.
- **SmokePing's own graphs start over** for the moved targets. The old file
  still opens with `rrdtool`:

    ```bash
    sudo docker exec pro-smokeping-1 rrdtool info /data/.archive/<time>/websites/Google.rrd
    ```

- **About one measurement is missing at the change.** The cycle that was
  due when the file moved is never exported.
- **A faster step keeps less in SmokePing's graphs.** On a 60 s step, the
  finest archive covers about 17 hours instead of 3.5 days.
- **Switching back does not bring the old file back.** The guard moves the
  new cycle's file to a second stamp, and SmokePing starts again from
  empty. To see the old graphs, move the old file back. Then reload by
  saving anything in the web admin, or with `POST /generate` on the config
  API:

    ```bash
    sudo docker exec pro-smokeping-1 mv \
      /data/.archive/<first time>/DNS_Resolvers/GoogleDNS.rrd \
      /data/DNS_Resolvers/GoogleDNS.rrd
    ```

    The `mv` replaces the current file, so its SmokePing graphs are lost.
    What it measured stays in InfluxDB. If the old file does not match the
    probe's current cycle, the guard moves it away again on that reload.

- **Nothing prunes the archive.** Neither exporter reads it. Remove old
  stamps by hand when you no longer want them. To list them:

    ```bash
    sudo docker exec pro-smokeping-1 ls /data/.archive
    ```
