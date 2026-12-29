# Upgrading

On a package install, one line upgrades everything:

```bash
sudo apt update && sudo apt upgrade && sudo smoking-pi upgrade
```

From a clone, check out the release tag, then run `smoking-pi upgrade`.

Most image bumps are routine: a new `python:3.14-slim` or Grafana patch
changes what runs, not what is stored. Three components own data that a new
version migrates: PostgreSQL, InfluxDB, and the DNS observer's AdGuard Home.
No CI job has an existing volume to start against, so a green check on such
a bump proves nothing. Dependabot leaves them alone
(`.github/dependabot.yml`), and they are bumped by hand with the procedures
below.

## With the command

`sudo smoking-pi backup` saves the database dump, every volume, the env file
and the config into one directory. `sudo smoking-pi restore DIR` puts them
back. On a new card with only the package installed, it restores the
backup's edition and records it. Both are described in
[Packaging](packaging.md#the-command).

`sudo smoking-pi upgrade` does the rest, in this order:

1. It pulls the release's images, or builds them from a clone.
2. It replaces the DNS observer first, alone (see [AdGuard Home](#adguard-home)).
3. It recreates every container whose image or configuration changed.
4. It refreshes an installed OpenClaw skill.
5. It removes the images of other releases.
6. It runs `smoking-pi doctor --live`.

The OpenClaw skill is the answering guide, and an old copy fails silently:
the assistant keeps answering in the previous release's shape. When
`~/.openclaw/skills/smokeping-monitoring/SKILL.md` exists for the user who
ran `sudo` and differs from the release's, `upgrade` replaces it, reloads
the gateway, and says to start a new chat session. The old copy is kept as
`SKILL.md.bak`. If you tuned the skill in place, apply that to the new one,
because the next refresh overwrites the `.bak`. If the refresh fails,
`upgrade` still succeeds and prints the command to run:

```bash
sudo smoking-pi openclaw
```

The old images are removed only once every container of the new release
runs, and still runs ten seconds later. Until then they stay, so a failed
upgrade can go back. The doctor's `disk-free` check warns when the disk
under Docker runs low ([Instrumentation doctor](doctor.md#disk-free)).

One command changes the containers at a time. A second `upgrade`, `up` or
`config set` prints *Another smoking-pi command is changing this stack;
waiting for it to finish.* and runs after it. A `docker compose up` typed by
hand is not under that lock. Two Compose runs that recreate the same
containers at once fail with `Conflict. The container name
"/<id>_pro-influxdb-1" is already in use`. After every `up`, the command
renames such a container back to its own name.

### The upgrade's window in the measurements

Recreating the containers stops the Pi's own measurements for a minute or
two. In the data that looks like loss on every destination at once, the ISP
gateway included. So on Pro with InfluxDB, `upgrade` records its start and
end in the edition's bucket (`smokeping`), as measurement `upgrade`:

| Point | Written | Tags |
| --- | --- | --- |
| Start | After the pull, before the first container changes | `phase=start`, `from_version`, `to_version` |
| End | Once InfluxDB takes writes again | `phase=end`, `from_version`, `to_version`, `result=ok` |
| End | When the upgrade fails or is interrupted | `phase=end`, `from_version`, `to_version`, `result=failed` |

Each point has the field `value=1`. `from_version` is `dev` for a clone's own
build. A pull that fails changed no container and records nothing. When
InfluxDB does not take a point, `upgrade` says so in one line and goes on,
and that window has no start or no end.

The *Upgrades* annotation on **Overview** and **Connectivity & Quality**
shades each window, labeled like `Upgrade 2.43.0 → 2.44.0 (95 s)`. Hover the
region for the label. An upgrade with no end yet is not drawn. The inference
module leaves these windows out of its analysis.

![The Upgrades region on Connectivity & Quality: a 7-second same-version upgrade on a staging Pi, between the two dotted lines](img/upgrade-window.png)

Basic, Standard and the ClickHouse backend record nothing.

## PostgreSQL

PostgreSQL holds the configuration: every target, probe and category. The
YAML files are only import and export. Losing the volume loses every target
definition.

A major version bump breaks two things:

1. The data directory is version-locked. PostgreSQL 18 pointed at a
   PostgreSQL 15 directory exits at once:

    ```text
    FATAL:  database files are incompatible with server
    DETAIL: The data directory was initialized by PostgreSQL version 15,
            which is not compatible with this version 18.6.
    ```

    That failure is loud and damages nothing.

2. PostgreSQL 18 moved its default `PGDATA` from `/var/lib/postgresql/data`
   to `/var/lib/postgresql/18/docker`. The compose files mount the volume at
   the old path. The entrypoint finds no cluster where it now looks, reports
   *"Database is uninitialized"*, and initializes a new empty cluster. The
   real data stays orphaned in the volume.

!!! danger "A PostgreSQL major can empty the target list silently"
    The second failure comes up healthy. config-manager then fills the empty
    database with its seed targets, and your own targets disappear with no
    error. Assume this failure, not the first one.

### Procedure

Nobody has run this procedure on a real major upgrade yet. Try it on a copy of
the backup first if you can. It is for a clone, where you build the image
yourself.

Run the `docker compose` commands as root from the edition directory,
`editions/<edition>`.

1. Back up. The dump in the backup is the way back.

    ```bash
    sudo smoking-pi backup /mnt/usb/before-pg-major
    ```

    Check that `postgres.sql` in that directory is not empty.

2. Count the targets, to compare afterwards:

    ```bash
    docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tc "SELECT count(*) FROM targets"'
    ```

3. Stop the stack, remove the old volume, and start the new major alone on
   an empty one. The volume is `pro_postgres-data` on Pro and
   `smokeping-standard-postgres-data` on Standard. Remove it only after the
   dump is verified.

    ```bash
    sudo smoking-pi down
    docker volume rm pro_postgres-data
    # bump the FROM in shared/modules/postgres/Dockerfile, then:
    docker compose build postgres && docker compose up -d postgres
    docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d postgres' < /mnt/usb/before-pg-major/postgres.sql
    sudo smoking-pi up
    ```

    `pg_upgrade` with both binaries present also works. The dump and restore
    is slower and much harder to get wrong, and this database is small.

4. Count the targets again with the command from step 2. The number must
   match. A healthy container proves nothing here.

If `PGDATA` moved again, also change the volume's mount point in
`editions/*/docker-compose.yml` to the new default rather than relying on
it.

## InfluxDB

InfluxDB migrates its volume on minor releases too: 2.9 hashed every stored
token on its first start, one way. Dependabot leaves both its majors and its
minors alone. Before a bump, run `sudo smoking-pi backup`: the volume's
tarball is the only way back. Afterwards, `sudo smoking-pi doctor --live`
must pass, and the dashboards must show history from before the bump.

## InfluxDB query limits

Pro starts InfluxDB with limits, so that one wide Flux query cannot take a
4 GB Raspberry Pi past its memory. Standard and Basic run no InfluxDB.

| Setting | Default | What it limits |
| --- | --- | --- |
| `INFLUXD_QUERY_MEMORY_BYTES` | 32 MiB | Memory one query may hold |
| `INFLUXD_QUERY_MAX_MEMORY_BYTES` | 64 MiB | Memory all running queries may hold together |
| `INFLUXD_QUERY_CONCURRENCY` | 4 | Queries that run at once; the others wait |
| `INFLUXD_QUERY_QUEUE_SIZE` | 1024 | Queries that may wait; one more is refused |
| `INFLUXD_GOMEMLIMIT` | 768 MiB | influxd's soft Go memory limit; it collects harder near it and refuses nothing |

`smoking-pi upgrade` recreates InfluxDB with them.
`sudo smoking-pi doctor --live` shows the values the running InfluxDB has
(`influxdb-query-limits`).

A query over a range too large for the limits is refused instead of run. A
Grafana panel shows
`memory allocation limit reached: limit 33554432 bytes, …`. An assistant
answers *"InfluxDB refused this query: the range is too
large for this machine's query limits. Narrow it"*. Narrow the time range,
or ask about one target. `queue length exceeded` (*"InfluxDB is busy"*)
means more than 1024 queries were waiting. Ask again in a minute.

The limits count what Flux holds, not the storage engine's reads, its cache,
compactions or the series index. On a 4 GB Pi the process grew about ten
times what Flux counted. So the limits make a runaway query much less likely
to take the host down, not impossible. `GOMEMLIMIT` covers part of the rest.
There is no Docker memory limit on the container: Raspberry Pi OS boots with
the memory cgroup disabled, where Docker ignores it, and where it applies it
kills influxd and the writes in flight.

On a host with memory to spare, such as a Raspberry Pi 5 with 8 GB or a
fleet lead, raise the limits. Raise the total first, because a per-query
limit above the total is capped by it. For example, on 8 GB:

```bash
sudo smoking-pi config set INFLUXD_QUERY_MAX_MEMORY_BYTES 268435456
sudo smoking-pi config set INFLUXD_QUERY_MEMORY_BYTES 134217728
sudo smoking-pi config set INFLUXD_GOMEMLIMIT 2147483648
```

Values are bytes. Each command recreates InfluxDB, which takes a few seconds
without queries. The exporters keep their points and write them when it is
back. `0` removes a memory limit. The concurrency stays between 1 and 16.
No value that `config set` accepts stops InfluxDB from starting. A
hand-edited env file is not checked.

## Grafana

Grafana migrates its own database on the first start of a new version, and
there is no downgrade. Once a new major has migrated `grafana-data`, going
back needs that volume restored. The dashboards are provisioned from files,
so they are not at risk. Only Grafana's own state is.

Run `sudo smoking-pi backup` first. Then bump
`shared/modules/grafana/Dockerfile`, rebuild, and check
`smoking-pi logs grafana` for `migrations completed`.

### What the data sources can do

Anyone who logs in to Grafana can send any query to a data source, a Viewer
included. Up to v2.71.1 the data sources used the databases' own accounts, so
a Viewer could change or delete what they hold. Each data source now has a
credential that can only read:

| Data source | Credential | What it reads |
| --- | --- | --- |
| InfluxDB | A read token, kept in the `grafana-data` volume | Every bucket |
| PostgreSQL | The role `grafana_reader` | The table `targets` |
| ClickHouse | The user `grafana_reader` | The `smokeping` database |

The Grafana container makes these credentials each time it starts.
`sudo smoking-pi upgrade` is enough. No measurement changes and there is
nothing to set.

This change needs the new Grafana image. In a clone, Grafana reads the data
source files from the checkout, and the old image cannot make their
credentials. After a `git pull`, run `sudo smoking-pi upgrade`, which builds
or pulls the images. `sudo smoking-pi restart` never changes the image.
`sudo smoking-pi up` gets a new one only when this machine has no image of that
version yet, so it does not rebuild a clone that is not on a release tag. With
the old image, every panel is empty once Grafana starts again.

If a database is down, Grafana starts without that credential and tries again
until the database answers. It never uses the account that writes.
`sudo smoking-pi doctor --live` checks the result
(`grafana-data-sources-read-only`).

Some things of your own may stop working after the upgrade:

- A dashboard or an alert rule that reads another PostgreSQL table gets
  `permission denied`. Grant the role that table. PostgreSQL keeps the grant:

    ```bash
    sudo docker exec "$(sudo docker ps -q --filter label=com.docker.compose.service=postgres)" psql -U smokeping smokeping_targets -c 'GRANT SELECT ON target_categories TO grafana_reader'
    ```

- Grafana uses 5 PostgreSQL connections, and more queries at the same time wait
  for a free one. Just after a data source reload it can use up to 10 for a
  moment, because the old connections close when their queries end. So
  `grafana_reader` can hold 10.
- A person or a tool that logs in to PostgreSQL as `grafana_reader` is
  disconnected each time Grafana starts. If the role cannot be set up, that
  happens again at each retry. Give them an account of their own.
- A right of your own on ClickHouse's `grafana_reader` goes away. Each start of
  Grafana replaces that user, with `SELECT` on the `smokeping` database and
  nothing else. For more, add a data source in Grafana with a ClickHouse user of
  your own.
- A Flux query in Grafana that writes with `to()` is refused. Run it with a
  token of your own.
- A Flux query or an InfluxDB task that makes an HTTP request to a private
  address is refused, because InfluxDB now runs with
  `INFLUXD_HARDENING_ENABLED`. The address can be this host, a container or
  another machine on the LAN. Replication to a fleet lead is not affected.
- A PostgreSQL account of your own that is not a superuser can no longer create
  temporary tables, large objects or tables in the `public` schema. Grant it
  what it needs.

!!! warning "A Grafana user can still send data to the Internet"
    Flux has `http.post()`, and a read-only token does not turn it off. A person
    who logs in to Grafana can have InfluxDB send what they can read to a public
    address. InfluxDB has no setting that stops it. Give a Grafana login only to
    people who may see all the measurements.

## AdGuard Home

**An upgrade pauses the house's DNS.** Every release replaces the
`dns-observer` container. While it restarts, nothing answers on port 53, from
a few seconds to about half a minute. A router that forwards DNS only to the
Pi leaves the house without DNS for that long. `upgrade` replaces the
observer first and alone, so it does not also wait for every other
container. A secondary DNS on the router keeps the house online
([DNS observer, step 4](dns-observer.md#4-decide-on-a-secondary)).

AdGuard Home migrates its config file, `AdGuardHome.yaml` in the
`dns-observer-conf` volume, one way, by moving its `schema_version`
forward. Patch releases move it too. An older AdGuard Home refuses a newer
schema:

```text
[error] failed to parse configuration file err="unknown current schema version 35"
```

The supervisor then restarts it, backing off, for as long as the file stays.
If the router sends the house's DNS to the Pi, every client is without DNS
until the file is put back. The query log and statistics, in the
`dns-observer-work` volume, are not migrated: v0.107.80 and v1.0.0 read each
other's.

### The copy the supervisor keeps

Before AdGuard Home migrates an older file, the supervisor copies it as
`AdGuardHome.yaml.schema-<N>` next to it, and logs it:

```text
AdGuard Home's config is at schema 34, which AdGuard Home v1.0.0 migrates to 35; the file as it is now is kept as /opt/adguardhome/conf/AdGuardHome.yaml.schema-34
```

If the copy cannot be written, on a full or read-only volume, the log says
`could not keep AdGuard Home's schema-34 config` and AdGuard starts anyway.
Going back then means renumbering the file, below. `smoking-pi backup` also
copies the volume.

### Going back to an AdGuard Home before 1.0

Smoking Pi releases before v2.58.0 run AdGuard Home v0.107.80, which needs
a schema-34 file. Put the copy back before you go back, with the newer
release's command. An older release's command has no `config-restore`.

```bash
smoking-pi dns config-restore        # the schema now, and the copies kept
smoking-pi dns config-restore 34     # stops the observer, puts the copy back
```

It asks first, then stops the observer, keeps the live file as
`AdGuardHome.yaml.schema-35`, and puts the copy back. If the copy fails, the
observer is still stopped and `smoking-pi up` starts it again.

!!! danger "DNS is down until the older release starts the observer"
    If the router forwards DNS to the Pi, point it at its secondary first.
    Then install the older release. Its `smoking-pi upgrade` starts the
    observer on the restored file. In between, nothing may start this
    release's stack. Do not reboot, because the systemd unit runs `up`. An
    enabled [watchdog](watchdog.md) reboots on a Wi-Fi hang, so run
    `smoking-pi watchdog disable` first. Do not run `smoking-pi up`,
    `upgrade` or `enable`. Any of them starts AdGuard Home v1.0.0, which
    migrates the file to 35 again. It keeps a new `schema-34` copy, so
    you can repeat the restore.

Settings changed in AdGuard's own UI since the upgrade are lost on the way
back. To give up going back, put the schema-35 file back and start the stack:

```bash
smoking-pi dns config-restore 35 --yes && smoking-pi up
```

If the older release already runs and its AdGuard logs `unknown current
schema version 35`, its command has no `config-restore`. Do by hand what the
command does, with the observer's own image (no pull while DNS is down) and
the project's exact volume:

```bash
vol=$(docker volume ls -q --filter label=com.docker.compose.volume=dns-observer-conf)
img=$(docker inspect -f '{{.Config.Image}}' "$(docker ps -aq --filter label=com.docker.compose.service=dns-observer | head -1)")
docker run --rm --entrypoint sh -v "$vol":/c "$img" -c \
  'cp -p /c/AdGuardHome.yaml.schema-34 /c/AdGuardHome.yaml'
smoking-pi restart dns-observer
```

With no copy, renumber the current file instead. That keeps settings changed
in the UI. The two schemas differ by nothing else, because the observer never
runs AdGuard with `--no-etc-hosts`:

```bash
docker run --rm --entrypoint sh -v "$vol":/c "$img" -c \
  "sed -i 's/^schema_version: 35\$/schema_version: 34/' /c/AdGuardHome.yaml"
smoking-pi restart dns-observer
```

Either way, `smoking-pi dns status` should say the server answers.

### Bumping it

Find the schema the new version writes: `LastSchemaVersion` in
`internal/configmigrate/configmigrate.go` at its tag. Set `ADGUARD_VERSION`
and `SCHEMA_VERSION` in `shared/modules/dns-observer/adguard.py` together
with the `FROM`. A test fails when they disagree. Before it reaches a Pi,
start the new image on a copy of an existing conf and work volume, and
check:

- AdGuard starts, and the merged file stays the same across a second restart.
- `/control/querylog` and `/control/stats` answer.
- The previous image starts again after the copy is put back.

## Clones older than v2.12

Two changes after v2.11.0 affect a clone that pulls past them:

- `editions/<edition>/config-manager/{config,output}` are no longer tracked,
  so `git pull` deletes the YAML files and the generated `Targets` and
  `Probes` from the host. Nothing is lost, because PostgreSQL holds every
  target. Run `smoking-pi upgrade`: config-manager seeds the YAML again and
  regenerates `Targets` and `Probes` from the database. Edits that lived only
  in the YAML are gone.
- Every built image is renamed from `pro-<service>` to
  `ghcr.io/estcarisimo/smoking-pi/<service>:dev`, so the next `up` rebuilds
  every image and recreates every container once. Nothing in the volumes
  changes.

## Settings retired or renamed

An upgrade never rewrites the env file. A retired setting keeps working for
the release that retires it, mapped onto what replaced it, and the alerter
or the command says so once. `smoking-pi alerts status` shows the settings
in effect, mapped ones included.

| Retired | Since | Now | To set it the new way |
| --- | --- | --- | --- |
| `DIGEST_ENABLED`, `DIGEST_AT` | v2.51.0 | Turn the [weekly summary](alerting.md#the-weekly-summary) on, Mondays at `DIGEST_AT` | `smoking-pi alerts --weekly mon 08:00`, or `--no-weekly` |
| `DIGEST_WINDOW_HOURS`, `DIGEST_MAX_LATENESS`, `DIGEST_SILENT`, `DIGEST_HISTORY_MAX` | v2.51.0 | Ignored | Nothing |
| `ALERT_COOLDOWN` | v2.51.0 | Ignored: [one episode, one message](alerting.md#one-episode-one-message) | Nothing |
| `VERDICT_MIN_TARGETS`, `VERDICT_IMPAIRED_LOSS_PCT`, `VERDICT_STALE_DOWN_HOURS` | v2.51.0 | Ignored: the per-alert verdict is gone | Nothing |
| `ALERT_CHARTS`, `CHART_HOURS` | v2.51.0 | Ignored: an episode's opening message carries its one chart | Nothing |
| `REPORT_INTERVAL`, `AI_REPORTS_PER_DAY`, `AI_MAX_INPUT_CHARS` | v2.52.0 | Ignored: the `ai-insights` report and container are gone | `smoking-pi openclaw` sets up the agent ([OpenClaw](openclaw-integration.md)) |
| `REPORT_DELIVERY_INTERVAL`, `REPORT_MAX_CHARS` | v2.52.0 | Ignored | Nothing |

`DIGEST_ENABLED=true` turns the weekly summary on only while `WEEKLY_ENABLED`
is unset, and `WEEKLY_AT` wins over `DIGEST_AT` once set. `DIGEST_TZ` is not
retired: it is the zone of every message, the weekly schedule and quiet
hours (`smoking-pi alerts --digest-tz ZONE`). `ANTHROPIC_API_KEY` and
`AI_MODEL` are not retired either: the web admin's assistant chat reads them.

## Fleet

In a [fleet](fleet.md), upgrade the lead and the probes one at a time, each
with `smoking-pi upgrade`, in any order. An older probe and a newer lead
speak the highest protocol version both know
([Compatibility rules](fleet-reference.md#compatibility-rules)). While the
lead upgrades, each probe keeps its data queued on its own disk and sends it
when the lead answers again. A probe that upgrades has the same short window
in its measurements as a Pi on its own
([above](#the-upgrades-window-in-the-measurements)), and its queue survives
on its InfluxDB volume.

An upgrade never changes a Pi's place in a fleet. Its node id
(`FLEET_NODE_ID`) is in the env file, and its key and certificate are in the
`fleet-agent-state` volume. `smoking-pi backup` and `restore` carry both, so a
probe restored onto a new card keeps its place. Restoring the same backup
onto a second machine while the first still runs does not work: the lead
sees two copies of one probe and refuses both
([Two installations, one node id](fleet.md#two-installations-one-node-id)).

## Verifying any upgrade

```bash
sudo smoking-pi doctor --live
```

`upgrade` runs it at the end. Its `deployed-code-current` check compares the
sha256 of every deployed `.py` file with the release's, which catches a
build that failed while `up` kept serving the old image.

## Uninstalling

From a package, there are two levels, and neither touches the measurements:

- `sudo apt remove smoking-pi` stops the unit and removes the code
  (`/opt/smoking-pi`) and the command. The Docker volumes, `/etc/smoking-pi`
  (env file and config), `/var/lib/smoking-pi` and the conffile stay.
  Reinstalling the package puts you back where you were.
- `sudo apt purge smoking-pi` also removes the conffile
  (`/etc/default/smoking-pi`) and the two directories the stack regenerates
  on its next start (`/etc/smoking-pi/config`, `/var/lib/smoking-pi/output`).
  It keeps the Docker volumes and `/etc/smoking-pi/env`, and says so. The
  env file holds the credentials the volumes are locked with: **deleting it
  alone frees no space and makes the data unreadable.**

To delete the measurements, decide it explicitly, with the command still
installed: `sudo smoking-pi purge` removes the volumes after you type the
project name, and `sudo smoking-pi purge --config` also removes the env file
and directories. Then run `apt purge`. From a clone the same commands apply
without `sudo`, and there is nothing to `apt remove`.
