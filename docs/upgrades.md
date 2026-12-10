# Upgrading the stateful images

Most base-image bumps here are safe and Dependabot can be trusted with them:
a new `python:3.14-slim` or `grafana-oss` patch changes what runs, not what is
stored, and a green CI build is real evidence.

Two images are different, because they own volumes: **postgres** and
**influxdb**. For those, a major bump is a data migration wearing a version
string (and for InfluxDB a minor can be one too: 2.9 hashed every stored
token on first start, one-way), and **CI cannot validate it** — the Docker build matrix does not build
the postgres image at all, and no CI job has an existing volume to start
against. A green check on such a PR means nothing was tested. Dependabot is
configured to leave these alone (`.github/dependabot.yml`); do them by hand,
deliberately, using the procedures below. The DNS observer's AdGuard Home
is a third, smaller case: its config file migrates one way on any release
([AdGuard Home](#adguard-home)).

## With the command

`smoking-pi backup` does the dump and the volume tarballs below in one go
(with the stack stopped for a minute), `smoking-pi restore DIR` puts them
back (on a new card with only the package installed, it restores the edition
the backup was taken from and records it), and `smoking-pi upgrade` pulls or rebuilds, recreates what changed
and runs the doctor — [Packaging](packaging.md#the-command). The procedures
below are what those commands do, for when you need one step of them.

`upgrade` also brings an installed OpenClaw skill up to the new release.
The skill is the answering guide, which changes in most releases, and an
old copy fails silently: the assistant keeps answering in the previous
release's shape. When `~/.openclaw/skills/smokeping-monitoring/SKILL.md`
exists for the user who ran `sudo` (or for you, from a clone) and differs
from the release's, `upgrade` replaces it, reloads the gateway and says to
start a new chat session. The copy it replaced is kept as `SKILL.md.bak`,
which matters if you tuned the skill in place (its `description:`): apply
that to the new one, because the next refresh overwrites the `.bak`.
A skill that was never installed stays that way, and a current one is left
alone, so the gateway is not restarted for nothing. If the refresh fails,
`upgrade` still succeeds and prints the command that does it:

```bash
sudo smoking-pi openclaw
```

`upgrade` also removes the images of the releases this host no longer
runs. Every upgrade pulls (or builds) a new image for every service it runs, and
until this change every previous set stayed on disk: on 2026-10-16 the
reference Pi's upgrade pulled onto a card that already held every release's
images since 2.13.8 (513 images, 92 GB of 117), and the card filled.
PostgreSQL crash-looped on `postmaster.pid`, Grafana's SQLite reported the
disk full, and InfluxDB refused every WAL write until its container was
restarted, even after space was freed, sixteen minutes of measurements
lost. Now, once the new release's containers are all running, and still
running ten seconds later, `upgrade`
removes each `ghcr.io/estcarisimo/smoking-pi/*` image whose tag is not the
version it just brought up, one `docker image rm` at a time, and says how
many it removed and up to how much space (their sizes added; layers the
new images share stay). It never runs `docker image
prune`, which would take cloudflared and whatever else the daemon holds;
it never removes an image a container (running or stopped) still
references; and while any container of the stack is not running at
either look it removes nothing, so a failed upgrade keeps the previous release's images
to go back to. The doctor's `disk-free` check (`smoking-pi doctor --live`)
warns when the filesystem under Docker's data root is under 10 % or 5 GB
free (fails under 2 % or 1 GB), and names old image tags when it sees them.

### The upgrade's window in the measurements

Recreating the containers takes the Pi's own measurements down with it for
a minute or two, and that showed up in the data as a cut on every
destination at once, the ISP gateway included: 4–6 % loss everywhere on
the reference Pi's 2026-10-15 upgrade, 66 % on 2026-10-18. Nothing said
an upgrade had happened, so it read as network trouble. `upgrade` now
writes its own start and end into the edition's InfluxDB bucket
(`smokeping`), measurement `upgrade`:

| | When | Tags | Field |
| --- | --- | --- | --- |
| start | after the pull (or build), before the first container changes | `phase=start`, `from_version`, `to_version` | `value=1` (float) |
| end | once InfluxDB takes writes again after `up` | `phase=end`, `from_version`, `to_version`, `result=ok` | `value=1` |
| end | when the upgrade fails or is interrupted after the start | `phase=end`, …, `result=failed` | `value=1` |

`from_version` is the tag of the image InfluxDB ran before (`dev` for a
clone's own build), `to_version` the release being brought up. A pull that
fails touched no container and records nothing. The end point is stamped
when the stack is back and retried for up to a minute (by the clock)
while a recreated InfluxDB starts. Recording never stops an upgrade: when InfluxDB does not
take a point, `upgrade` says so in one line and goes on, and that window
has no start or no end.

The *Upgrades* annotation on **Overview** and **Connectivity & Quality**
shades each window, labeled `Upgrade 2.43.0 → 2.44.0 (95 s)` (`, failed`
when it was). The inference module reads the same points
and leaves each window out of its shared passes.

![The Upgrades region on Connectivity & Quality: a 7-second same-version upgrade on a staging Pi, between the two dotted lines](img/upgrade-window.png)

Hover the region for its label. An in-progress upgrade (a start with no end
yet) is not drawn until its end arrives.

Only Pro with InfluxDB records them. Basic and Standard have no time-series
database, and the ClickHouse backend has no table for events like this one
(the exporter writes only `latency`), so there `upgrade` records nothing and
says nothing about it.

One command changes the containers at a time. A second `upgrade`, `up` or
`config set` started meanwhile says *Another smoking-pi command is changing
this stack; waiting for it to finish* and runs after it. Two Compose runs
recreating the same containers at once fail with `Conflict. The container
name "/<id>_pro-influxdb-1" is already in use`, or leave containers running
under that temporary `<id>_` name. A `docker compose up` typed by hand is
not under the lock, so after every `up` the command renames such a
container back, removes a copy that never started, and, if `up` failed
while one was in flight, waits for the other run and tries once more.

## PostgreSQL

PostgreSQL is this project's **config source of truth** — the YAML files are
import/export only. Losing the volume means losing every target definition.

Two independent things break on a major bump, and the second is worse:

1. **The data directory is version-locked.** Pointed at a PG15 directory, PG18
   exits immediately:

   ```
   FATAL:  database files are incompatible with server
   DETAIL: The data directory was initialized by PostgreSQL version 15,
           which is not compatible with this version 18.6.
   ```

   Loud, and safe — nothing is damaged.

2. **PG18 moved its default `PGDATA`**, from `/var/lib/postgresql/data` to
   `/var/lib/postgresql/18/docker`. Our compose mounts the volume at the old
   path, so the entrypoint does not find a cluster where it now looks, reports
   *"Database is uninitialized"*, and — given a password — would **initialize a
   brand new empty cluster**, leaving the real data orphaned in the volume.

   This one **fails open**: the container comes up healthy, config-manager
   bootstraps into an empty database, and the symptom is every target quietly
   disappearing rather than an error. Assume this mode, not the first.

### Procedure

Dump before touching anything. The dump is the rollback.

```bash
cd editions/pro
docker compose exec postgres pg_dumpall -U "$POSTGRES_USER" \
  > ~/pg-backup-$(date +%F).sql
```

Then either restore into a fresh volume of the new major:

```bash
docker compose down postgres
docker volume rm pro_postgres-data          # only after the dump is verified
# bump the FROM in shared/modules/postgres/Dockerfile, then:
docker compose build postgres && docker compose up -d postgres
docker compose exec -T postgres psql -U "$POSTGRES_USER" < ~/pg-backup-YYYY-MM-DD.sql
```

or run `pg_upgrade` with both binaries present. The dump/restore path is
slower and much harder to get wrong; this database is small.

Afterwards, confirm the data actually arrived — a healthy container proves
nothing here:

```bash
curl -s -H "Authorization: Bearer $CONFIG_API_TOKEN" \
  http://127.0.0.1:5000/targets | jq '.total'
```

If `PGDATA` moved again, also update the volume's mount point in
`editions/*/docker-compose.yml` to match the new default rather than relying
on it.

## InfluxDB query limits

**What changed.** Until this release InfluxDB ran every Flux query with no
memory limit, alone or together, and up to 1024 at once. On a 4 GB
Raspberry Pi one wide query (a day of every series, counted per hour) took
the host past what it had left, and the hardware watchdog reset it. Pro now
starts InfluxDB with limits (Standard and Basic run no InfluxDB):

| Setting | Default | What it limits |
| --- | --- | --- |
| `INFLUXD_QUERY_MEMORY_BYTES` | 32 MiB | Memory one query's Flux engine may hold |
| `INFLUXD_QUERY_MAX_MEMORY_BYTES` | 64 MiB | Memory all running queries may hold together |
| `INFLUXD_QUERY_CONCURRENCY` | 4 | Queries that run at once; the others wait |
| `INFLUXD_QUERY_QUEUE_SIZE` | 1024 | Queries that may wait; one more is refused |
| `INFLUXD_GOMEMLIMIT` | 768 MiB | influxd's soft Go memory limit (`GOMEMLIMIT`): it collects harder near it, refuses nothing |

`smoking-pi upgrade` recreates InfluxDB with them; nothing else to do.
`smoking-pi doctor --live` says which values the running InfluxDB has
(`influxdb-query-limits`).

**The error you may now see.** A query over a range too large for the
limits is refused instead of running: a Grafana panel shows
`memory allocation limit reached: limit 33554432 bytes, …`, an assistant
(MCP or the web admin's chat) answers *"InfluxDB refused this query: the
range is too large for this machine's query limits. Narrow it"*. Narrow
the time range, or ask about one target. `queue length exceeded` (*"InfluxDB
is busy"*) means more than 1024 queries were waiting: ask again in a
minute.

**What they do not cover.** The limits count what Flux itself holds, not
the storage engine's reads, its cache, compactions or the series index, and
Flux undercounts: a local measurement on InfluxDB 2.9.1 saw the process
grow 8 to 30 times what Flux counted for the same query, and a 4 GB Pi
saw 10 times (60 MiB counted, 600 MiB grown, for a week of the query that
counted targets per step before this release rewrote it). They make a
runaway query far less likely to take the host down; they do not make it
impossible. `GOMEMLIMIT` is the part aimed at the rest. A Docker memory
limit on the container is deliberately not set: Raspberry Pi OS boots with
the memory cgroup disabled, where Docker ignores the limit, and where it is
enforced it kills influxd (and the writes in flight) instead of refusing
one query.

**Raising them** is reasonable on a host with the memory to spare: a
Raspberry Pi 5 with 8 GB, or a server that leads a fleet (its views read
every node's bucket). Raise the total first: a per-query limit above the
total is accepted but capped by it. For example, on 8 GB:

```bash
smoking-pi config set INFLUXD_QUERY_MAX_MEMORY_BYTES 268435456
```

```bash
smoking-pi config set INFLUXD_QUERY_MEMORY_BYTES 134217728
```

```bash
smoking-pi config set INFLUXD_GOMEMLIMIT 2147483648
```

Each recreates InfluxDB (a few seconds without queries; the exporters keep
their points and write them when it is back). Values are bytes. `0` removes
a memory limit, which is what every release before this one did; the
concurrency stays between 1 and 16, and no value `config set` accepts
stops InfluxDB from starting (the doctor's `influxdb-query-limits` proves
that from the template's bounds; a hand-edited env file is not covered).

## Grafana

Grafana migrates its own database on first boot of a new version, and
**there is no downgrade**. Once 13.x has migrated `grafana-data`, going back
to 12.x needs a volume restore.

It is otherwise low-risk: 13.0.2 boots clean on this stack (verified against a
fresh volume — healthy, migrations completed, no plugin errors with
`GF_INSTALL_PLUGINS` empty). The dashboards are provisioned from files, so
they are not at risk; only Grafana's own state is.

```bash
docker run --rm -v pro_grafana-data:/from -v "$PWD":/to alpine \
  tar czf /to/grafana-data-$(date +%F).tgz -C /from .
```

Then bump `shared/modules/grafana/Dockerfile`, rebuild, and check
`docker compose logs grafana` for `migrations completed` before assuming it
worked.

## AdGuard Home

**An upgrade pauses the house's DNS.** Every release
replaces the `dns-observer` container, because its image tag is the
version. While it is replaced nothing answers on port 53, so a router that
forwards only to the Pi leaves the house without DNS for that long; a
router with a secondary DNS sends the house there meanwhile ([DNS
observer, step 4](dns-observer.md#4-decide-on-a-secondary)). `upgrade`
replaces it first and on its own, then the rest. Measured on the staging
Pi with a query every 100 ms from another host, that is 6.5 to 36 s
without DNS (four runs, two under 10 s). It used to be replaced inside the
stack's single `compose up`, which starts no new container before every
old one has stopped, and containers that ignore SIGTERM are killed only at
Docker's 10 s: 30 and 33 s on the reference Pi, 51 s on staging.

The DNS observer's AdGuard Home owns a config file
(`AdGuardHome.yaml`, in the `dns-observer-conf` volume) that it migrates
**one way**, by a `schema_version` it moves forward. Its query log and
statistics (the `dns-observer-work` volume) are not migrated: AdGuard
Home v0.107.80 and v1.0.0 read each other's.

The schema moves on more than majors. It went from 29 to 34 across
v0.107.60–v0.107.75, all patch releases, and from 34 to 35 in v1.0.0,
whose release notes say v1.0 "keeps the same configuration schema as
v0.107.x" (its migration to 35 only renumbers the file, unless AdGuard was
run with `--no-etc-hosts`, which the observer never does). An older
AdGuard Home refuses a newer schema:

```
[error] failed to parse configuration file err="unknown current schema version 35"
```

and the supervisor restarts it, backing off, for as long as the file
stays. If the router sends the house's DNS to the Pi, every client is
without DNS until the file is put back. That is why Dependabot leaves
`adguard/adguardhome` alone (`.github/dependabot.yml`), and why a test
fails when the `FROM` in `shared/modules/dns-observer/Dockerfile` names a
version other than `adguard.ADGUARD_VERSION`.

### The copy the supervisor keeps

The supervisor never moves the schema itself: it merges its keys into the
file and leaves `schema_version` as the file has it, and AdGuard runs its
own migrations on start (`config_migrator: upgrade yaml from=34 to=35`).
Only a file that declares no schema (a new one) gets the current number.
Before that start, when the file is at an older schema than the pinned
AdGuard writes, the supervisor copies it as it is to
`AdGuardHome.yaml.schema-<N>` next to it (written to a temporary file,
synced, then renamed, so a power cut never leaves half a copy). The
upgrade to v1.0.0 leaves `AdGuardHome.yaml.schema-34`, and the log says so:

```
AdGuard Home's config is at schema 34, which AdGuard Home v1.0.0 migrates to 35; the file as it is now is kept as /opt/adguardhome/conf/AdGuardHome.yaml.schema-34
```

If the copy cannot be written (a full or read-only volume), the log says
`could not keep AdGuard Home's schema-34 config` and AdGuard starts
anyway: DNS for the house matters more than the way back. Going back then
means renumbering the file, below. `smoking-pi backup` also copies the
volume, as it copies every volume of the stack.

### Going back to an AdGuard Home before 1.0

A release older than this one runs v0.107.80, which needs a schema-34
file. Put the copy back **before** going back, with this release's
command (an older release's has no `config-restore`):

```bash
smoking-pi dns config-restore        # the schema now, and the copies kept
smoking-pi dns config-restore 34     # stops the observer, puts the copy back
```

It asks first, then stops the observer. It keeps the live file under its
own schema (`AdGuardHome.yaml.schema-35`) and puts the copy back through
a temporary file and a rename, so the live file is always either the old
one or the whole restored one. It refuses a missing or empty copy. If the
copy fails, it says so; the observer is still stopped and `smoking-pi up`
starts it again.

**DNS is down from here until the older release starts the observer.**
If the router forwards DNS to the Pi, point it at its secondary first, as
for `dns disable`. Install the older release next; its `smoking-pi
upgrade` starts the observer on the restored file. In between, nothing
may start this release's stack: no reboot (the systemd unit runs `up`; an
enabled [watchdog](watchdog.md) reboots on a Wi-Fi hang, so
`smoking-pi watchdog disable` first), and no `smoking-pi up`, `upgrade`
or `enable`. Any of those starts AdGuard Home v1.0.0, which migrates the
restored file to 35 again (and keeps a fresh `.schema-34` copy, so you
can repeat the restore). Settings changed in AdGuard's own UI since the
upgrade are lost on the way back.

To give up going back, put the schema-35 file back and start the stack
as it was:

```bash
smoking-pi dns config-restore 35 --yes && smoking-pi up
```

**Interim, when the older release is already running** (its AdGuard
logs `unknown current schema version 35` and restarts): its command has
no `config-restore`, so do by hand what it does, with the observer's own
image (no pull while DNS is down) and the project's exact volume (a
label filter, not a name match):

```bash
vol=$(docker volume ls -q --filter label=com.docker.compose.volume=dns-observer-conf)
img=$(docker inspect -f '{{.Config.Image}}' "$(docker ps -aq --filter label=com.docker.compose.service=dns-observer | head -1)")
docker run --rm --entrypoint sh -v "$vol":/c "$img" -c \
  'cp -p /c/AdGuardHome.yaml.schema-34 /c/AdGuardHome.yaml'
smoking-pi restart dns-observer
```

With no copy, renumber the current file instead (keeps settings changed
in the UI). For 35 → 34 the two schemas differ by nothing else, unless
AdGuard was run with `--no-etc-hosts`, which the observer never does:

```bash
docker run --rm --entrypoint sh -v "$vol":/c "$img" -c \
  "sed -i 's/^schema_version: 35\$/schema_version: 34/' /c/AdGuardHome.yaml"
smoking-pi restart dns-observer
```

Either way, `smoking-pi dns status` should say the server answers, and
the query log still holds what v1.0.0 wrote.

### Bumping it

Find the schema the new version writes (`LastSchemaVersion` in
`internal/configmigrate/configmigrate.go` at its tag), set
`ADGUARD_VERSION` and `SCHEMA_VERSION` in
`shared/modules/dns-observer/adguard.py` with the `FROM`, and start the
new image on a copy of an existing conf and work volume before it reaches
a Pi: does AdGuard start, does the merged file stay the same across a
second restart, do `/control/querylog` and `/control/stats` answer, and
does the previous image start again after the copy is put back.

## Pulling past v2.11

Since the relocatable-state change (after v2.11.0, `docs/packaging.md`),
`editions/<edition>/config-manager/{config,output}` are no longer tracked.
The commit that untracked them *deletes* them from any working tree that
still has them tracked — so on a host running the stack, `git pull` past
that commit removes `targets.yaml`, `probes.yaml`, `sources.yaml`, `Targets`
and `Probes` from the host directories the containers have mounted. This
happened on the reference Pi.

Nothing is lost: PostgreSQL is the source of truth and SmokePing keeps its
loaded configuration until it is told to reload. Rebuild and recreate
config-manager (the same commit changed its image, and a plain `up -d`
does nothing when neither the image nor the resolved service config
changed):

```bash
cd editions/pro && docker compose build config-manager && docker compose up -d config-manager
```

On start it re-seeds the three YAML files from its `templates/` (the
mechanism that has always recovered a missing file), runs the idempotent
migration (marker present: only a probe or category the database has never
seen would be added — none, on a current deployment) and regenerates
`Targets` and `Probes` from the database. The startup path writes the
files but does **not** signal SmokePing; that only happens on an API-driven
change. It does not matter here — the regenerated files equal what
SmokePing already has loaded — unless the database changed in between, in
which case reload it:

```bash
docker compose exec smokeping killall -HUP smokeping
```

Check with `python -m doctor --repo-root . --live`. Any local edits that
lived only in the YAML (not in the database) are gone; the YAML is
import/export, and the database has had every target since Sprint 3
(v2.1.0).

From then on the directories are ignored by git and `git pull` leaves them
alone.

## Pulling past the published-images change

After [Published images](packaging.md#published-images) (after v2.11.0),
every built service names its image `ghcr.io/estcarisimo/smoking-pi/<service>:dev`
instead of `pro-<service>`. On a development host the next
`docker compose up -d` therefore recreates every container and, unless the
old images are re-tagged first, rebuilds all nine — the loop in that
section keeps the existing images. Either way the stack restarts once;
nothing in the volumes changes.

## Settings retired or renamed

An upgrade never rewrites the env file, so a setting that is retired keeps
working for the release it is retired in, mapped onto what replaced it, and
the alerter or the command says so once.

| Retired | Since | Read as | To set it the new way |
|---|---|---|---|
| `DIGEST_ENABLED`, `DIGEST_AT` (the daily digest) | v2.51.0 | `DIGEST_ENABLED=true` with no `WEEKLY_ENABLED`: the [weekly summary](alerting.md#the-weekly-summary) is on, on Mondays at `DIGEST_AT` (`WEEKLY_AT` wins once set). The alerter logs one line at start. `DIGEST_WINDOW_HOURS`, `DIGEST_MAX_LATENESS`, `DIGEST_SILENT` and `DIGEST_HISTORY_MAX` are ignored | `smoking-pi alerts --weekly mon 08:00`, or `--no-weekly` |
| `ALERT_COOLDOWN` | v2.51.0 | Ignored: an episode is said once and its end once, with no re-notification ([One episode, one message](alerting.md#one-episode-one-message)) | nothing to set |
| `VERDICT_MIN_TARGETS`, `VERDICT_IMPAIRED_LOSS_PCT`, `VERDICT_STALE_DOWN_HOURS` | v2.51.0 | Ignored: the per-alert verdict is retired; an episode's cause comes from the shared diagnosis | nothing to set |
| `ALERT_CHARTS`, `CHART_HOURS` | v2.51.0 | Ignored: the opening message of a material episode always carries its one chart, nothing else does, and the daily digest that had one is gone | nothing to set |
| `REPORT_INTERVAL`, `AI_REPORTS_PER_DAY`, `AI_MAX_INPUT_CHARS` | v2.52.0 | Ignored: the `ai-insights` daily report and its container are retired (the upgrade removes the container and its image); the OpenClaw agent's heartbeat and weekly say what is new ([OpenClaw integration](openclaw-integration.md)) | nothing to set; `smoking-pi openclaw` sets up the agent |
| `REPORT_DELIVERY_INTERVAL`, `REPORT_MAX_CHARS` | v2.52.0 | Ignored: the alerter no longer relays the report that set them | nothing to set |

`DIGEST_TZ` is not retired: it stays the zone of every message, the weekly
summary's schedule and quiet hours (`smoking-pi alerts --digest-tz ZONE`).
`ANTHROPIC_API_KEY` and `AI_MODEL` are not retired either: the web admin's
assistant chat reads them.
`smoking-pi alerts status` shows which settings are in effect, mapped ones
included.

## Fleet

In a [fleet](fleet.md), upgrade the lead and the probes one at a time, each
with `smoking-pi upgrade`, in any order. Every Fleet request says which
protocol versions it speaks and the lead answers in the highest one both
speak, so an older probe and a newer lead keep working together
([Compatibility rules](fleet-reference.md#compatibility-rules)). While the
lead is being upgraded, each probe keeps its data queued on its own disk
and sends it once the lead answers again. A probe being upgraded has the
same short window in its measurements as a Pi on its own
([above](#the-upgrades-window-in-the-measurements)); its replication queue
is on its InfluxDB volume, so nothing queued for the lead is lost.

An upgrade never changes a Pi's place in a fleet: its node id
(`FLEET_NODE_ID`) is in the env file, which upgrades never rewrite, and its
key and certificate are in the `fleet-agent-state` volume, which upgrades
keep. `smoking-pi backup` and `restore` carry both, so a probe restored
onto a new card keeps its place. Restoring the same backup onto a second
machine while the first still runs does not: the lead sees two copies of
one probe and refuses both
([Two installations, one node id](fleet.md#two-installations-one-node-id)).

## Verifying any upgrade

`doctor --live` is the check that the thing you built is the thing that is
running — it compares the sha256 of every deployed `.py` against the
repository, which is how a masked build failure gets caught rather than
silently serving a three-week-old image:

```bash
PYTHONPATH=shared/modules/doctor python -m doctor --repo-root . --live
```

## Uninstalling

From a package, two levels, and neither touches the measurements:

- `sudo apt remove smoking-pi` stops the unit and removes the code
  (`/opt/smoking-pi`) and the command. Everything else stays: the Docker
  volumes, `/etc/smoking-pi` (env file, config), `/var/lib/smoking-pi`, the
  conffile. Reinstalling the package puts you back where you were.
- `sudo apt purge smoking-pi` also removes the conffile
  (`/etc/default/smoking-pi`) and the two directories the stack
  regenerates on the next start (`/etc/smoking-pi/config`,
  `/var/lib/smoking-pi/output`). It keeps the Docker volumes **and**
  `/etc/smoking-pi/env`, and says so: the env file holds the credentials
  the volumes are locked with, so removing it alone would not free space,
  it would make a year of data unreadable.

To delete the measurements, decide it explicitly, with the command still
installed: `sudo smoking-pi purge` (the volumes, after typing the project
name) or `sudo smoking-pi purge --config` (the env file and directories
too), then `apt purge`. From a clone the same commands apply, without
`sudo` (`smoking-pi purge`), and there is nothing to `apt remove`.

