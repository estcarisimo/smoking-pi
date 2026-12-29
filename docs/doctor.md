# Instrumentation doctor

The doctor checks the instrumentation, not the network. It catches a
measurement or a panel that looks fine and charts nothing: a target at 0%
loss that nothing measures, or an empty panel that looks like a quiet night.
Each check compares what one stage produces with what the next stage
expects, from the configuration through SmokePing, the exporters and the
database to the Grafana panel.

## Run it

```bash
smoking-pi doctor                 # static checks: the files in the tree
sudo smoking-pi doctor --live     # also the running host
smoking-pi doctor --json          # machine-readable output
smoking-pi doctor --verbose       # findings on passing checks too
```

The exit code is 1 when any check fails. Warnings do not fail. CI runs the
static checks on every PR, and `smoking-pi upgrade` runs `--live` at its
end. The live checks read the env file, so they need `sudo` on a package
install.

```text
[ok  ] dashboards-parse              17 dashboards parse
[ok  ] one-default-datasource        exactly one of 4 datasources is default
[ok  ] panel-measurements-written    90 measurement predicates match …
[warn] public-address                1 problem
          - enp1s0 carries the default route and holds the public address …

9 ok, 1 warn, 0 fail, 0 skipped
```

## Static checks

The static checks read the repository: dashboards, provisioning, compose
files, templates and module source. A finding is a bug in the tree, so the
fix is a change to the file the finding names.

| Check | Finds |
| --- | --- |
| `dashboards-parse` | Dashboard JSON that does not parse |
| `provisioning-yaml-parses` | Provisioning YAML that does not parse |
| `dashboard-uids-unique` | Two dashboards with one uid in a tree, or a dashboard with no uid |
| `one-default-datasource` | More than one datasource marked `isDefault`, which stops Grafana from starting |
| `datasource-uids-resolve` | A panel that names a datasource uid nothing declares |
| `datasource-plugins-installed` | A datasource whose plugin the Grafana image does not install |
| `dashboards-are-scanned` | Dashboard JSON in a directory no provider loads |
| `panel-measurements-written` | A panel that filters on a measurement no exporter writes |
| `panel-tags-written` | A tag filter that can never match; on ClickHouse, a value the exporter never writes |
| `text-stats-name-their-field` | A stat panel that shows text with empty `reduceOptions.fields`, so it shows "No data" |
| `overrides-match-a-series` | A `byName` override on a series name the query never produces |
| `links-name-provisioned-dashboards` | A dashboard uid in `common/links.py` or the web admin that no dashboard has |
| `alerter-env-defaults-match` | A compose default for an alerter setting that differs from the module's `DEFAULT_` constant |
| `dashboard-definitions-match` | A dashboard number that differs from `common/` (`EVENT_LOST_PINGS`, `MICROCUT_LOSS_PCT`, `WIFI_WEAK_DBM`) |
| `alerter-env-declared` | Warns: a setting the alerter reads that compose, `.env.template` and `docs/alerting.md` all omit |
| `mcp-tools-documented` | An MCP tool missing from the tool table in `docs/mcp-server.md`, or a row for a removed tool |
| `settings-schema` | An `.env.template` key outside a `## Section`, or an invalid `#:` type line |
| `influxdb-query-limits` | InfluxDB without its [query limits](upgrades.md#influxdb-query-limits), or limits that compose, template and schema disagree on |
| `service-taxonomy` | An invalid `templates/taxonomy.yaml`, or a seed target that no rule labels ([Service taxonomy](taxonomy.md)) |

### How the panel checks find what the exporters write

`panel-measurements-written` and `panel-tags-written` do not compare against
a list. They read the exporter source with Python's `ast` and collect the
string literals passed to `Point(...)` and `.tag(...)`. They follow one level
of helper, such as `measurement_for()` in `rrd2influx.py`. They check panel
queries and template-variable queries, panels in collapsed rows included.

A `pivot()` turns the values it selected into columns. After it, `r.loss`
reads a field the query selected, not a tag, so the check exempts the
columns each pivot made. `text-stats-name-their-field` reads only the
`keep()` of the query's final statement. A `_value` taken from a stored
field such as `r._field == "ip"` still counts as text.

ClickHouse queries are SQL, so the check compares values instead. Every
`category` or `measurement_type` literal that a query over `smokeping.*`
compares must be one that `category_for()` or `measurement_type_for()` in
`rrd2clickhouse.py` can return. PostgreSQL variables on those dashboards use
the database's vocabulary (`dns_resolvers`) and are skipped. A valid value
on the wrong dashboard is not caught.

## Live checks

`sudo smoking-pi doctor --live` adds checks against the running host. They
share one shape: the broken thing keeps looking healthy, so nothing else
goes red.

| Runs on | Checks |
| --- | --- |
| Every edition | `deployed-code-current`, `container-dns-fresh`, `targets-measured`, `uplink-interface`, `public-address`, `avahi-host-name`, `disk-free` |
| Standard and Pro | `config-manager-database`, `targets-labeled` |
| Pro with InfluxDB | `influxdb-query-limits`, `silent-series`, `targets-in-tsdb`, `monitor-radio` |
| Pro, either backend | `uplink-counters`, `dashboard-queries-run`, `grafana-data-sources-read-only`, `grafana-access-login`, and `listen-address` when it is set |
| Pro, in a fleet | `fleet-*`, `spool-*`, `pathmeter-targets` and `light-probe`, each on the role its entry names |

A check that does not apply skips and says why. Without Docker the Docker
checks skip, so `--live` is safe to run anywhere. On a dedicated lead or a
light probe, the checks for what that role does not run skip as "absent by
design". The checks that read the time-series database read InfluxDB only,
so on ClickHouse they skip rather than pass. The ClickHouse tree of
`dashboard-queries-run` is covered by its tests, not yet by a ClickHouse
host.

### `deployed-code-current`

Compares the sha256 of every deployed `.py` file with the tree: the module's
own source, the shared `common` package, and `/exporters` in the SmokePing
container. It checks each running container whose image copies source in.
A mismatch means the container runs an old image, usually because a build
failed and `up` reused the previous image. A stale container starts and
serves requests, so nothing else shows it.

The finding names the command that rebuilds the service. On a package
install, `sudo smoking-pi upgrade` pulls the release's images again. A
container that is not running is not drift. A container the check cannot
read is reported as "cannot verify".

### `container-dns-fresh`

Compares each running container's `/etc/resolv.conf` nameservers with the
host's. Docker writes that file when it creates the container. A container
created while a VPN was up keeps the VPN's resolver after the VPN is gone.
Then every hostname target reads 100% loss while raw-IP targets look fine.

It warns rather than fails, because a resolver pinned with compose `dns:` is
legitimate. Docker's embedded resolver `127.0.0.11` and other loopback
resolvers are ignored. The finding names the command that recreates the
container.

### `config-manager-database`

Checks that config-manager reaches the database it is configured with. If
the connection fails, the API falls back to YAML mode without a word, and
the database's targets stop being what SmokePing measures. The check opens a
connection inside the config-manager container with the app's own code and
`DATABASE_URL`, with a 5 s timeout.

It fails when the URL is set and the connection fails, and names the error
type. It passes when no database is configured.

### `targets-measured`

Checks that every configured target has recent SmokePing data. It asks
config-manager's `/measurements`, which is also the web admin's
**Measurements** card. On Basic, or with config-manager stopped, it reads
SmokePing's `Targets`, `Probes` and RRD files itself.

It fails when no target has data, when SmokePing's container exists but is
not running, or when some targets never got data or stopped getting it. It
names those targets. A target within two steps of its own start, or of
SmokePing's, is pending, not missing. It warns when it cannot tell: no
answer from config-manager, no generated `Targets` yet, or no targets at
all.

When no target has data, run `sudo smoking-pi restart smokeping`. For one
target, read `smoking-pi logs smokeping`.

### `targets-labeled`

Counts active targets whose service is `unknown` in the
[service taxonomy](taxonomy.md). Unknown is allowed, so it only warns, and
lists the first 12. `smoking-pi taxonomy set` gives a target its label.
On Pro with InfluxDB it also warns in two cases:

- It names the active targets whose delivery kind is `unknown`.
- No target's [anycast label](anycast.md) has a LACeS census behind it, or
  the newest census in use is more than 14 days old. The first case means
  the first download has not run or manycast.net is not reachable. With
  `ANYCAST_CENSUS=false` it does not warn.

### `silent-series`

Finds every series that answered nothing for a whole day: at least 200
rounds in the last day, every ping lost. It covers ICMP, DNS, HTTP and TCP,
from InfluxDB. A host that does not serve a probe's layer charts 100% loss
forever, which reads as an outage that never ends. Bare `amazon.com`, which
drops ping, is one. Only targets in the `Targets` file SmokePing loads count,
including the files it `@include`s, so a target removed an hour ago is not
named.

It warns, and names configured targets and the DNS wizard's layers apart.
For the wizard's layers, `sudo smoking-pi dns adopt` deactivates them and
keeps their history. For a configured target, check that the host answers
that probe, or measure its `www.` host instead.

It also warns when InfluxDB holds no latency point from the last day at all:
the exporter is not writing. The web admin's **Measurements** card reads the
RRD files, so it still says *Measuring* then.

### `uplink-interface`

Names the interface the default route uses, which every measurement
crosses, and its kind:

```text
[ok  ] uplink-interface              measuring over wlan0 (wireless, IPv4)
```

- Wireless: the [Wi-Fi uplink stats](wifi.md) apply, and the verdict can say
  "it's your Wi-Fi, not the ISP".
- Wired: there are no Wi-Fi statistics, by design. An empty Wi-Fi dashboard
  is expected.
- Virtual: a warning. The default route is on a Docker bridge, a VPN,
  Tailscale or WireGuard. The latency figures describe that path, and the
  Wi-Fi verdict is off.

With Ethernet and Wi-Fi both connected, the line also names the standby:

```text
[ok  ] uplink-interface              measuring over eth0 (wired, IPv4); wlan0 also has a default route, at a higher metric, and takes over if eth0 goes down
```

If the first interface drops, every series moves to the standby. The
dashboards mark that moment as "Uplink changed".
[Choosing the interface](wifi.md#choosing-the-interface) says how to pick
which one carries the measurements.

The check reads `/proc/net/route`, or `/proc/net/ipv6_route` on an IPv6-only
host, and takes the lowest metric. An on-link default route with no gateway,
which `wg-quick` and PPP write, counts as a default route.

### `public-address`

Warns when the interface that carries the IPv4 default route holds a public
address. At home the router's NAT keeps the published ports inside the
house. On a host with a public address, such as a server at a hosting
provider, the ports are open to the Internet, each behind only its own
login. On Pro they are 3000 (Grafana), 8080 (the web admin), 8086 (InfluxDB)
and, on a fleet lead, 8443. On Basic and Standard they are the web pages.

On Pro, publish the ports on the host's tailnet address only:

```bash
sudo smoking-pi fleet lead listen tailscale
```

The check then passes ([A lead outside your home](fleet.md#a-lead-outside-your-home)).
It also passes after `fleet lead listen public`, which leaves only the fleet
lead's published port on the public address, and it says so. On a host that
measures, it adds that SmokePing's page on port 80 stays on every address.
Every port bound to a public address on purpose still warns.

Otherwise, allow only your own addresses. A ufw or firewalld rule alone does
not do it: Docker puts its rules for published ports ahead of them. Use the
provider's firewall or security group, or the host's `DOCKER-USER` chain,
which Docker reads before its own rules. For example, to allow only
`198.51.100.0/24` on the public interface `enp1s0`:

```bash
sudo iptables -I DOCKER-USER -i enp1s0 ! -s 198.51.100.0/24 -p tcp -m multiport --dports 3000,8080,8086 -j DROP
```

Persist the rule with your distribution's iptables or nftables service. A
fleet probe that reaches its lead over a private overlay network needs none
of these ports from the Internet. A lead's port 8443 is built for probes,
but on a public address it also tells anyone that a Smoking Pi lead runs
there.

Neither the check nor the install changes anything. A Pro `smoking-pi
install` prints the same warning once, at its end. `smoking-pi install
--listen tailscale` chooses the address before any port is published. Private (RFC 1918),
carrier-grade NAT (`100.64.0.0/10`), link-local and loopback addresses are
not public. IPv6 is not checked, because a global IPv6 address behind a
home router's firewall is normal.

### `listen-address`

On Pro with `SMOKING_PI_LISTEN_ADDRESS` set (`smoking-pi fleet lead
listen`), checks that the published ports listen on that address and only
there, and the fleet lead's port on `FLEET_LEAD_LISTEN_ADDRESS` when that is
set. It fails when:

- the host does not hold one of those addresses now. Usually Tailscale is logged out or
  stopped (`tailscale ip -4`). Once it is back, run
  `sudo smoking-pi up`.
- a container that publishes ports is bound to another address, or to none.
  It was created before the setting, or Docker restored it at boot before
  the address existed. `sudo smoking-pi up` recreates it.
- the fleet lead is not published on its address, or nothing answers there.
- the fleet lead's port also answers on the uplink's own address, through a
  forwarding rule or a proxy of your own.

```text
[ok  ] listen-address                 fleet-lead, grafana, influxdb listen on 100.64.0.7 only; the fleet lead answers on 100.64.0.7:8443
```

### `uplink-counters`

On Pro, warns when the uplink meter has seen the interface's byte counter
wrap at 2^32. Some NIC drivers expose 32-bit counters. The meter corrects
one wrap per five-minute interval, so with more, `smoking-pi traffic` and the
Overview's traffic panels show a lower bound. The netmeter's Internet figure
stays whole ([32-bit counters](measurement-budget.md#32-bit-counters)).

### `avahi-host-name`

Warns when the host's Avahi answers for `<hostname>-2.local` instead of
`<hostname>.local`. After a name conflict Avahi renames itself and keeps the
new name until it restarts, so the plain name resolves nowhere. A name set
on purpose in `avahi-daemon.conf` is reported, not judged.

```bash
sudo systemctl restart avahi-daemon
```

That holds until the next conflict. `smoking-pi.local` from the mdns service
still works ([The Pi's name on the network](mdns.md)).

### `disk-free`

Checks the free space on the filesystem under Docker's data root. It warns
under 10% or 5 GB free, and fails under 2% or 1 GB. A full card stops
PostgreSQL, Grafana and InfluxDB, and InfluxDB refuses writes until its
container is restarted.

When images of other releases are on disk, the finding lists their tags.
`sudo smoking-pi upgrade` removes them
([Upgrades](upgrades.md#with-the-command)). `docker system df -v` shows
what else takes space ([Maintenance](maintenance.md)).

### `grafana-access-login`

Compares the Grafana that runs with the settings of
[`smoking-pi tunnel sso`](cloudflare-tunnel-setup.md#4-sign-in-once). It fails
when Grafana takes Cloudflare Access's tokens and the tunnel is off or no audience
tag is set, and when it does not take them and should. When it should take them, the
check compares every `GF_AUTH_JWT_` variable of the container with
`docker-compose.access-login.yml`: the team's keys, the issuer, the audience tag,
the role, the user name and the rest. `sudo smoking-pi up` recreates Grafana from the
settings. The check skips when no audience tag is set and Grafana takes no tokens.

### `influxdb-query-limits`

Reads the limits the running influxd has, and `GOMEMLIMIT` from its
container:

```text
[ok  ] influxdb-query-limits              per query 32 MiB, all queries 64 MiB, 4 at once, 1024 queued, GOMEMLIMIT 768 MiB
```

It fails when influxd runs with no limits because its container predates
them. `sudo smoking-pi up` recreates it. It warns when a memory limit is `0`
(no limit) or `GOMEMLIMIT` is missing. It runs on a dedicated lead too,
which holds every node's data. The limits are explained in
[Upgrades](upgrades.md#influxdb-query-limits).

### `targets-in-tsdb`

Checks that every target with fresh RRD files also has recent points in
InfluxDB. Without it, a target whose points never reach InfluxDB passes
`targets-measured` and `silent-series` while no dashboard, alert or answer
sees it. A point counts as recent when it is within three of the target's
steps plus ten minutes, and the window is at least 30 minutes.

```text
[FAIL] targets-in-tsdb                 1 problem
          - 1 target(s) SmokePing measures have no point in InfluxDB in the last 30 min, so no dashboard, alert or answer sees them: Netflix_1
```

Within that time after SmokePing or InfluxDB starts, a finding is only a
warning. A target added a minute ago may show as absent until the
exporter's next cycle, so run the doctor again. If it persists, read
`smoking-pi logs smokeping`, where the exporter logs.

### `monitor-radio`

Checks whether the radio that carries the default route heard anything
throughout the last day. A Wi-Fi radio can hang with the link up and
associated. It hears nothing, every probe times out, and the charts draw a
network outage that is this host's own. A sample counts as deaf when the
received-packet counter did not move, or the radio lost its association. The
check reports runs of deaf samples at least one SmokePing step long.

```text
[warn] monitor-radio                   1 problem
          - wlan0 heard nothing for 331 min in the last day (1 span(s), longest 331 min from 2026-10-12 15:15 UTC): the measurements in those minutes describe this host, not the network
```

It fails when the newest sample is deaf and the default route has not moved
to another interface. It warns on deaf runs in the last day, and when the
Wi-Fi collector's newest sample is over five minutes old. When the watchdog
is off, the warning names `sudo smoking-pi watchdog enable`
([Watchdog](watchdog.md), [When the radio hangs](wifi.md#when-the-radio-hangs)).

### `dashboard-queries-run`

Opens every provisioned dashboard the way a browser would, read-only,
through Grafana's API on `127.0.0.1:3000` with the admin password from the
env file. It resolves each template variable as Grafana does on open, then
runs every panel and annotation query over the dashboard's default time
range. Each query gets 10 seconds and the whole check gets two minutes.

It fails on:

- a query that errors, with Grafana's message. A query that InfluxDB's
  query limits refused says so ([Upgrades](upgrades.md#influxdb-query-limits)).
- a variable whose query errors or offers no value, which leaves every panel
  that uses it empty.
- a `/d/<uid>` link to a dashboard this Grafana does not have.
- a dashboard of the repository's tree that Grafana does not provision. On a
  fleet lead that includes the Fleet folder ([Seeing the fleet](fleet.md#seeing-the-fleet)).

It warns on a query with no answer in time, on running out of the two
minutes, and with the panels that returned no rows. Many panels are empty by
design, so they are listed, not failed:

```text
[warn] dashboard-queries-run  11 provisioned dashboards, 254 queries in 39 s; 2 empty panel(s)
          - DNS Wizard: 2 panel(s) returned no rows in now-7d to now (often by design: no IPv6, no change in range, a target without that layer): 'Top-10 churn', 'Top services by presence'
```

A dashboard whose data cannot exist on this host is "not applicable here",
not failed. That covers Wi-Fi Link on a host with no wireless interface and
no `wifi_link` history, and the dashboards of a module whose profile is off
(`pathmeter`, `inference`). In the Fleet folder, a node picker with nothing
to offer yet, or a node that sent nothing for 15 minutes, is one warning
([The doctor's Fleet warnings](fleet.md#the-doctors-fleet-warnings)).

It checks one value per variable, the one the dashboard opens with, so a
query that fails only for another value is not caught. Dashboards a person
created are not run. The check needs the env file, so run it with `sudo`.

### `grafana-data-sources-read-only`

Anyone who logs in to Grafana can send any query to a data source, a Viewer
included. This check asks each provisioned data source, through Grafana,
whether its credential can write. It asks PostgreSQL and ClickHouse what the
user may do. It sends InfluxDB a write of no rows, which a read-only token
refuses and which stores nothing if the token can write.

It fails on:

- a credential that can write. `sudo smoking-pi upgrade` brings the Grafana
  image that makes a read-only one. If somebody granted `grafana_reader` a write
  in PostgreSQL, revoke that grant.
- a credential that does not work. The panels of that data source are empty.
  `sudo smoking-pi restart grafana` sets it up again. A person who can log in to
  Grafana can change the password or the settings of the PostgreSQL role, and
  can leave a query open that locks it. The restart ends the role's sessions
  and takes back what it changed. The same person can do it again, so take
  their Grafana login away first. If that is not enough,
  `sudo smoking-pi logs grafana` says why. If the log never names read-only
  credentials, the image is older than the data source files. Run
  `sudo smoking-pi upgrade`.

One case leaves no line in Grafana's log. If PostgreSQL is paused or frozen
while the container sets up the role, that step waits until PostgreSQL runs
again. The other data sources do not wait for it. If the log has no line that
says `postgres:`, run `sudo smoking-pi restart postgres`.

A data source that a person added in Grafana is not checked. It has the
credential that person gave it. [Upgrades](upgrades.md#what-the-data-sources-can-do)
says what each credential allows. The check needs the env file, so run it with
`sudo`.

### `fleet-lead-credential`

On a [fleet](fleet.md) lead with InfluxDB, warns when the lead service still
runs on InfluxDB's operator token. The command falls back to that token when
giving the lead its own credential failed, so that the store never stops.
Whoever took over that container would administer InfluxDB.

```bash
sudo smoking-pi fleet lead credential
```

That gives the lead its own credential, or says why it cannot
([Who holds which credential](fleet-reference.md#who-holds-which-credential)).

### `fleet-lead-role`

On a [fleet](fleet.md) lead, checks that this lead is still the fleet's
current one. It fails when a probe proved that another lead published a
newer list of lead addresses, or when the lead is missing from its own
roster. The lead then refuses every probe and collects no data, but keeps
running.

It warns when:

- probes hold a newer lead list than this lead's. The lead was restored from
  an older backup or replaced. `sudo smoking-pi fleet lead catch-up` brings
  a restored lead above them.
- a probe claimed a list too far ahead for the lead to act on, for a day
  after it happened.
- a probe reports in while nothing new has arrived from it for 30 minutes,
  or reports hours missing from the lead's copy.
- the lead's signing certificate has less than 90 days left.
- on a standby lead, its copy of the active lead's registry is more than an
  hour old, or the active lead refuses it. When the active lead has not
  answered for over an hour and six copies in a row failed, the warning
  names `fleet lead promote --old-lead-gone`
  ([When the lead is lost](fleet.md#when-the-lead-is-lost)).
- after a promotion, until the old lead has said it stepped down.

A retired lead says so and passes ([Moving the lead](fleet.md#moving-the-lead)).
A lead of v2.58.0 or older reports no role, and the check skips. What to do
for each result is in
[The doctor's Fleet warnings](fleet.md#the-doctors-fleet-warnings).

### `fleet-probe-sending`

On a fleet probe, warns when queued data has not moved for ten minutes. The
line gives InfluxDB's last answer and says whether the lead does not answer
or answers while the queue does not move. This node's own data is complete, and
the lead's copy is behind ([A probe sends nothing](fleet.md#a-probe-sends-nothing)).

### `fleet-probe-verified`

On a fleet probe, checks that the lead's copy of its data is complete. The
probe counts each hour of its data, the lead counts the same hours, and an
hour the lead lacks is sent again. The check warns when an hour has been
missing on the lead for more than a day, or when three repairs did not fill
it ([Verifying the lead's copy](fleet.md#verifying-the-leads-copy)).

### `fleet-probe-renewal`

On a fleet probe, checks that its certificate is renewed in time. A probe's
certificate lasts 90 days. The agent renews it from 30 days before it
expires (`renew_after`), and retries every 15 minutes while that fails. The
probe measures and sends as usual until the certificate expires. After that
it sends nothing until it joins again.

It warns when it is more than a day past `renew_after` and the certificate
is still the old one. It fails when fewer than 7 days are left, or the
certificate has expired. The line names the last failed attempt and its
error id:

```bash
smoking-pi logs fleet-agent | grep <error id>
smoking-pi fleet status
```

`fleet status` says whether a lead answers this node. On the lead,
`smoking-pi logs fleet-lead` has the other side.

### `fleet-node-certificates`

On the active fleet lead, warns for every active probe whose certificate has
fewer than 14 days left. A probe renews 30 days before expiry, so such a
probe has failed to renew for over two weeks. `smoking-pi fleet nodes` shows
each probe's CERTIFICATE UNTIL, and `fleet-probe-renewal` on that probe says
why.

### `spool-health`

On a host whose fleet agent reports a measurement spool. On
[a probe with no store](fleet.md#a-probe-with-no-store), the spool is the
only copy of a measurement until the lead takes it.

```text
[ok  ] spool-health       9000 bytes (120 line(s) in 3 row(s)) waiting for the lead, the oldest point from 2026-12-06T05:44:40Z
```

- Warns when the oldest measurement waiting is older than 30 minutes. The
  lead does not judge a node whose newest point is older than 15 minutes, so
  nothing alerts for this host while that lasts. `fleet-probe-sending` says
  whether the spool moves.
- Fails when the spool refused writes in the last day: it is at its size
  limit or its disk is short. Make room (`disk-free`), and check that the
  lead takes the spool (`smoking-pi fleet status`). `rrd2influx` exports its
  window again once there is room. Other writers' cycles are lost.
- Fails when a probe that keeps no database cannot read its spool.
- Warns on dead letters: rows the lead's InfluxDB refused as invalid, kept
  aside and never sent again. `smoking-pi fleet dead-letters` shows them,
  and `--requeue` sends them again once the cause is fixed.

A host that stores its own measurements again, with rows left from an
earlier no-store period, gets a day before it warns.

### `spool-shared`

On a probe with no store, checks that every writer (`smokeping`,
`netmeter`, `pathmeter`) and `fleet-agent` open the same spool file, by
device and inode. It fails when they do not. A writer whose `/spool` is not
the shared volume writes into its own container: every write succeeds, and
the lead never sees those points. The finding names the odd service, or the
volume a service is missing. It warns for a service it could not ask.

```text
[ok  ] spool-shared       smokeping, netmeter, pathmeter, fleet-agent all open /spool/measurements.db (dir 42:17, file 42:23)
```

### `pathmeter-targets`

On a probe with no store that runs the path meter. With no database, the
meter reads SmokePing's `Targets` from the `smokeping-config` volume at
`/config`. The check warns when the meter found no destination there: the
file is not mounted, or lacks the generated target list. Then no path is
traced and the node's Path row on the lead stays empty. Read
`smoking-pi logs pathmeter`. The volume and the output directory belong at
`/config` in `editions/pro/docker-compose.role-probe-no-store.yml`.

### `light-probe`

On a light probe, which has no Grafana, says where its dashboards are: the
lead's Fleet – Node overview for this node
([A light probe](fleet.md#a-light-probe)). It warns when:

- a Grafana container runs on the probe. `smoking-pi up` removes it.
- the fleet agent is not running. Run `smoking-pi up`, then
  `smoking-pi fleet status`.
- the probe has not reached its lead for six hours. Its measurements are
  kept and queued, so nothing is lost, but nothing shows them.
  `smoking-pi fleet status` says why.

Without the lead's Grafana address, the line asks for
`smoking-pi links --lead-grafana URL`.

## What the doctor does not check

- Whether every active database row reached the generated `Targets`. It
  checks only that the database is the source.
- Whether a tag value such as `category == "topsites"` occurs in InfluxDB.
  The static checks compare names, and ClickHouse values, against the
  exporter source.
- A measurement that is written but never charted.
- Loss outside its declared range: a 0–1 ratio for `latency` and
  `dns_latency`, 0–100 percent for `cpe_latency`.
