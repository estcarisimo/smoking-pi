# Instrumentation doctor

Verifies the **instrumentation**, not the network. SmokePing will happily tell
you a target is at 0% loss when nothing is measuring it, and Grafana will
happily render an empty panel that looks like a quiet night. This tool catches
the case where a newly added measurement or panel *looks* fine and silently
charts nothing.

Every check compares what one stage of the pipeline produces against what the
next stage expects:

```
exporter source → dashboard query → datasource → provisioning → Grafana
      config (DB) → generated Targets → SmokePing → RRD → exporter → TSDB → panel
```

Source: `shared/modules/doctor/`.

## Running it

```bash
# From a checkout — auto-detects the repo root
PYTHONPATH=shared/modules/doctor python -m doctor

# Explicit root, machine-readable, or with findings on passing checks too
PYTHONPATH=shared/modules/doctor python -m doctor --repo-root . --json
PYTHONPATH=shared/modules/doctor python -m doctor --verbose
```

Exit code is 1 if any check **fails**; warnings do not fail the build. The
`Grafana dashboards & provisioning` CI job runs the static checks on every PR.

```
instrumentation doctor — static checks against /home/smokingpi/smoking-pi

[ok  ] dashboards-parse              17 dashboards parse
[ok  ] provisioning-yaml-parses      4 provisioning files parse
[ok  ] dashboard-uids-unique         17 uids unique per tree
[ok  ] one-default-datasource        exactly one of 4 datasources is default
[ok  ] datasource-uids-resolve       45 references resolve
[ok  ] datasource-plugins-installed  4 datasources have a usable plugin
[ok  ] dashboards-are-scanned        17 dashboards sit under a scanned path
[ok  ] panel-measurements-written    90 measurement predicates match …
[ok  ] panel-tags-written            98 tag references match …
[ok  ] text-stats-name-their-field   7 text stats name the field they show

9 ok, 0 warn, 0 fail, 0 skipped
```

## The static checks

Each one exists because the corresponding failure actually happened here.

| Check | Catches | Real incident |
|---|---|---|
| `dashboards-parse` | Unparseable dashboard JSON | — |
| `provisioning-yaml-parses` | Unparseable provisioning YAML | — |
| `dashboard-uids-unique` | Two dashboards sharing a UID in one tree; a dashboard with no UID at all (provisioning assigns a random one, breaking every deep link on reprovision) | — |
| `one-default-datasource` | Two datasources claiming `isDefault` | **v2.5.0**: ClickHouse was set default, InfluxDB mode provisions both files from a read-only mount, and Grafana refused to start at all |
| `datasource-uids-resolve` | A panel pointing at a datasource uid nothing declares | Eight dashboards referenced `clickhouse-alt`, which never existed |
| `datasource-plugins-installed` | A datasource whose plugin the image does not install — it provisions fine and then cannot answer a query | ClickHouse before the plugin was baked in |
| `dashboards-are-scanned` | Dashboard JSON in a directory no provider walks | The entire ClickHouse dashboard set, on disk and never loaded |
| `panel-measurements-written` | `r._measurement == "X"` where no exporter writes `X` | — |
| `panel-tags-written` | `r.measurement_type` and friends — a filter that can never match; on the ClickHouse dashboards, a `category` / `measurement_type` value the ClickHouse exporter never writes | DNS panels filtered on `measurement_type='latency'` / `category='DNS_Resolvers'`, where the exporter writes `dns_latency` / `dns`; the panels were fixed in v2.5.0; four ClickHouse `$target` variables kept the raw names, unnoticed, until the check read SQL too |
| `text-stats-name-their-field` | A stat panel whose query answers with text (a tag kept, or `_value` built from a tag or a string) and whose `reduceOptions.fields` is empty: Grafana reduces numeric fields only, so the panel shows its "no value" text over data that is there | The Overview's whole first row ("unknown", "not collected yet") and the Wi-Fi dashboard's SSID and BSSID ("No data"), v2.14.0–v2.15.6. Recognized from the query alone: a string *field* shown as-is (`r._field == "owner"`) looks like any number and is not caught |
| `overrides-match-a-series` | A field override matched `byName` on a `yield(name:)` value the query does not otherwise produce: Grafana names a Flux series by its field and tags, so the override never applies and the panel draws with the wrong unit, axis or scale. Panels that set `displayName` are skipped | The CPE microcuts' TX failures drawn in dBm on the signal's axis, and six Wi-Fi Link overrides (noise/SNR units, channel busy's 0–100 % scale, link quality's axis) |
| `links-name-provisioned-dashboards` | A dashboard uid named in `common/links.py` (the deep links in every alert and assistant answer) or the web admin's category map that no dashboard in the InfluxDB tree carries: the link opens Grafana's "not found" page | The alerts' `graph` still pointed at the SmokePing Latency twins retired after the 2026-10-15 audit, and the Overview's index linked one of them |
| `dashboard-definitions-match` | A dashboard literal that restates a shared definition with another number than `common/`: the loss-event bar (1.5 pings' worth, `EVENT_LOST_PINGS`), the cut-window bar and its drawn line (`MICROCUT_LOSS_PCT`), the weak Wi-Fi step of a signal panel (`WIFI_WEAK_DBM`). A dashboard cannot import Python, so a value retuned in `common/` would leave the panel saying the old thing while every alert and answer says the new one | — (added with the evidence-consistency audit, 2026-10-18: every literal matched, nothing checked it) |
| `influxdb-query-limits` | An edition that runs InfluxDB without its query limits, a compose default that differs from the template's, a limit the template does not declare, or a schema bound that would let `smoking-pi config set` write values influxd refuses to start with (concurrency x the initial reservation above the total) ([Upgrades](upgrades.md#influxdb-query-limits)) | **2026-12-08**: one wide Flux query on a 4 GB Pi, with no limit, until the watchdog reset the host |
| `service-taxonomy` | `templates/taxonomy.yaml` that does not validate (a rule category outside the vocabulary, a match with two keys, a missing `source`), or a seed target in `templates/targets.yaml` no rule labels ([Service taxonomy](taxonomy.md)) | — (added with the taxonomy, 2026-10-22) |

### Where the vocabulary comes from

`panel-measurements-written` and `panel-tags-written` do **not** compare against
a hand-maintained list. They read the exporter source with `ast` and collect
what it actually writes — the string literals passed to `Point(...)` and
`.tag(...)`. A copied list is exactly the kind of thing that drifts silently,
which is the bug class this tool exists for.

`rrd2influx.py` writes its measurement indirectly (`measurement =
measurement_for(...)`, then `Point(measurement)`), so the extractor resolves one
level of indirection through the helper's string-literal returns. Without that
it sees only `cpe_latency` and reports every ping panel as broken — which it
did, on the first run, before the resolution was added.

Panel queries **and** template-variable queries are both checked, including
panels nested inside collapsed rows. The `DNS_Resolvers` mistake lived in a
variable query, not a panel.

A `pivot()` turns values into columns, so `r.loss` after
`pivot(columnKey: ["_field"])` reads a field the query selected, not a tag.
A query that joins streams (the Overview's gateway cut windows, split by the
radio's deaf samples) can pivot more than once. Each pivot exempts the
columns it made from there on: the values selected with `r.<key> == "x"` or
named with `set(key: "<key>", value: "x")` before it. For
`text-stats-name-their-field`, only the final statement's `keep()` counts
(a statement starts on a line outside every bracket that does not continue
a `|>` pipe); a `keep()` that shapes an assigned stream for a join says
nothing about the answer. `_value: r.<column>` after a pivot reads as a
number only when the query named that column itself with `set()`; a stored
field picked with `r._field == "ip"` may be a string, so it still counts
as text.

ClickHouse queries are SQL, and a column name there is always valid, so the
check compares *values* instead: every `category` / `measurement_type`
literal a query over `smokeping.*` compares with `=`, `!=`, `<>` or `IN`
must be one the exporter's `category_for()` / `measurement_type_for()` can
return, read from `rrd2clickhouse.py` the same way (literal returns, and every
value of a `CATEGORY_MAP.get(..., "unknown")` table). PostgreSQL variables on
those dashboards speak the database's vocabulary (`dns_resolvers`) and are
skipped. A valid value on the wrong dashboard is not caught.

## Live checks (`--live`)

```bash
python -m doctor --live
```

These checks need the running host. Each exists because the failure happened
here, and they share a shape worth naming: **the broken thing keeps looking
healthy**, so nothing goes red and nobody looks.

### `deployed-code-current`

Compares the sha256 of every deployed `.py` — the module's own source and the
shared `common` package — against the repository, for each running container
built from an image that copies source in.

This is commit `dde5e36` ("the flap fix never reached the deployed
container"), and it recurred: an image failed to build, the failure was
masked by a shell pipeline's exit code, `docker compose up -d` recreated the
container from the three-week-old image, and every surface reported success
while the fix sat only on disk. A stale container starts, logs cleanly and
serves requests; there is no symptom to notice.

A container that is *not running* is not drift — a profile switched off is a
deployment choice. A container it cannot read is reported as "cannot verify",
never as drift: claiming a difference it did not measure would be the same
class of bug.

### `container-dns-fresh`

Compares each running container's `/etc/resolv.conf` nameservers against the
host's. Docker writes that file **once, at container creation**, so a
container created while a VPN was up keeps that VPN's resolver forever — and
it dies silently when the VPN goes away.

That cost nine of eighteen targets for ten days: every hostname target read
100% loss, every raw-IP target was fine, and "100% loss" is indistinguishable
from "the target is down". It reports a warning rather than a failure, since
a resolver pinned deliberately via compose `dns:` is legitimate.

Loopback resolvers are ignored. `127.0.0.11` is Docker's own embedded DNS,
present on every container attached to a user-defined network, and it
forwards to whatever the daemon currently resolves with — so it is fresh by
construction. The first real run of this check flagged all six healthy
containers before that exclusion existed, which is how a check gets ignored.

### `config-manager-database`

The config-manager uses the database it is configured with. From v2.13.0 to
v2.13.6 it did not. SQLAlchemy 2.1 changed the driver a bare
`postgresql://` URL selects to psycopg (v3), which the image does not
carry. Every connection failed with `No module named 'psycopg'`, and the
API fell back to YAML mode without a word. The database's targets stopped
being what SmokePing measured: on the reference Pi, five of its own targets
went unmeasured for a day and a half. The API answered, the Targets file
was written, and graphs kept coming.

Inside the config-manager container, with the app's own code and
`DATABASE_URL`, the check opens a connection with a 5 s timeout:

- **fail** when the URL is set but the connection fails, naming the error
  type;
- **ok** when it connects, or when no database is configured;
- **warn** when the probe itself did not answer;
- **skip** without Docker or without the container.

### `targets-measured`

Every configured target has SmokePing data, and recent data. A clean
install once came up with every container healthy and every other check
green while SmokePing measured the image's sample Targets: 22 of 22
configured targets had no RRD file at all
([#303](https://github.com/estcarisimo/smoking-pi/issues/303)). InfluxDB
held points and the dashboards were new, so nothing here looked wrong.

The check asks config-manager's `/measurements`, the same answer as the web
admin's **Measurements** card: the configured targets against the RRD
files SmokePing writes. It runs inside the config-manager container, so its
API token never reaches the command line.

Basic has no config-manager. There the check reads the same files from the
SmokePing container (`Targets`, `Probes` and the RRD files' times) and
classifies them with config-manager's own rules, so both editions give the
same answer. The only difference is that Basic times a target's first step
from SmokePing's start, because Basic changes targets by restarting
SmokePing. Standard and Pro take the same path when config-manager is
stopped, and then a target added since SmokePing started may read as
missing rather than pending.

- **fail** when no configured target has data (the hint is
  `sudo smoking-pi restart smokeping`), naming the targets that never got
  data, or naming those that stopped getting it;
- **ok** when every target is measured. A target within two steps of its own
  start, or of SmokePing's, is *pending* there, not missing, so a stack that
  has just started does not fail; the summary counts those;
- **warn** when config-manager does not answer, cannot tell (no
  generated Targets file yet), or lists no target at all: "all 0 targets
  measured" would be the silence this check exists to end. On Basic, the
  same applies when SmokePing's files cannot be read;
- **fail** too when SmokePing's container exists but is not running;
- **skip** without Docker, or without any SmokePing container.

### `targets-labeled`

How many active targets resolve to `unknown` in the
[service taxonomy](taxonomy.md): no rule and no override says what
service they are. Unknown is allowed (a target you added may name a
service the vocabulary has no rule for), so this only warns.

- **warn** listing them (the first 12), each a `smoking-pi taxonomy set`
  away from a label;
- **warn** (Pro, InfluxDB) naming the active targets whose delivery kind
  is `unknown`;
- **warn** (Pro, InfluxDB) when no target's [anycast label](anycast.md)
  has a LACeS census behind it (the first download has not run, or
  manycast.net is not reachable), or when the newest census in use is more
  than 14 days old. A census turned off with `ANYCAST_CENSUS=false` gives
  no warning;
- **ok** when every active target has one;
- **skip** without Docker, without config-manager (Basic), or when its
  image predates the taxonomy.

### `silent-series`

Every series that answered nothing for a whole day: at least 200 rounds
measured (a target added this morning is new, not silent), and every one
lost every ping. Covers ICMP, DNS, HTTP and TCP, from InfluxDB. A host that
does not serve a probe's layer charts a flat 100% loss forever: an outage
that never ends, on a dashboard and to the assistant. The Standard and Pro
seed shipped one, bare `amazon.com`, which drops ping, and the DNS wizard
had adopted 72 such layers on the reference Pi before anything said so.

Only targets SmokePing still measures count: the check reads the Targets
file the SmokePing container loads, plus the files it `@include`s (the CPE
gateway's CPE_Targets), and drops a series whose target is in none of them. A target deactivated an hour ago keeps a day of dead points in the
window, and naming it would advise the command that just removed it. If the
file cannot be read, every silent series is reported, as before.

- **warn**, naming configured targets and the DNS wizard's layers apart.
  For the wizard's, `sudo smoking-pi dns adopt` deactivates them (history
  kept). For a configured target, check that the host answers that probe;
- **warn** when InfluxDB holds no latency point from the last day at all:
  the exporter is not writing. Nothing is silent then because nothing was
  written, which this check used to report as "every series answered". The
  web admin's Measurements card reads SmokePing's RRD files, so it still
  says *Measuring*;
- **ok** when every series answered;
- **skip** without Docker or without InfluxDB (ClickHouse mode).

### `uplink-interface`

Names the interface every measurement actually crosses, and says what kind it
is:

```
[ok  ] uplink-interface              measuring over wlan0 (wireless, IPv4)
```

Nothing said this before, and the omission cost a year: the reference Pi has
`eth0` with no carrier and its default route on `wlan0`, so every latency
figure recorded since the stack went up had crossed a Wi-Fi hop nobody was
measuring. Three states are worth a line rather than silence:

- **wireless** — the Wi-Fi collector applies, its dashboards have data, and
  the verdict can say *"it's your Wi-Fi, not the ISP"* ([Wi-Fi uplink
  stats](wifi.md)).
- **wired** — there are no Wi-Fi statistics, deliberately. Without this line
  an empty Wi-Fi dashboard is indistinguishable from a broken collector.
- **virtual** — a warning. The default route is on a Docker bridge, a VPN
  tunnel, Tailscale or WireGuard, so the latency figures describe *that* path,
  and the Wi-Fi verdict is off (it requires the wireless interface to carry
  the default route) with nothing anywhere saying why. This is the failure the
  check is for; the other two are context.

With Ethernet and Wi-Fi both connected the line also names the standby, still
`ok`, because both up is normal:

```
[ok  ] uplink-interface              measuring over eth0 (wired, IPv4); wlan0 also has a default route, at a higher metric, and takes over if eth0 goes down
```

The day the first one drops, every series moves to the standby. The dashboards
mark that moment ("Uplink changed", from `host_uplink`), and [Choosing the
interface](wifi.md#choosing-the-interface) says how to pick which one carries
the measurements.

It reads `/proc/net/route`, falling back to `/proc/net/ipv6_route` on a
v6-only host, and compares **metrics** rather than trusting the file's order:
with Ethernet and Wi-Fi both up there are two default routes and only the
lowest metric carries traffic. The kernel does emit them metric-ascending —
verified by adding the high-metric route first in a throwaway namespace and
reading the file back — but nothing documents that, and naming the wrong one
would report the wrong uplink on exactly the host this check exists for. In
`/proc/net/ipv6_route`, `::/0` also appears twice on `lo` as an unreachable
route, so the flags decide, not the destination — and `RTF_UP` alone, not
`RTF_UP | RTF_GATEWAY`. A default route installed **on-link, with no
gateway** — which is what `wg-quick` writes, and what a PPP peer route looks
like — is a real default route: observed on a real kernel, `ip -6 route add
default dev wg0` produces flags `0x00000001`. Requiring a gateway dropped it
and turned *"your uplink is a tunnel"*, the most useful thing this check can
say, into *"no default route on this host"*. The rows that must be excluded
do not set `RTF_UP` at all (`lo`'s are `0x00200200`), so nothing is lost.
IPv4 has the same shape: `ip route add unreachable default` is listed in
`/proc/net/route` with the interface name literally `*` and `RTF_REJECT`
set, and reporting `*` as the interface being measured would be worse than
reporting nothing.

### `public-address`

Whether the interface that carries the IPv4 default route holds a
**public** address. At home the router's NAT keeps the published ports in
the house. On a host whose uplink holds a public address (a server at a
hosting provider, a network without NAT) nothing stands in front of
them, and they are open to the Internet. Each port is behind only its own
login, if it has one. The ports are 3000 (Grafana), 8080 (the web admin)
and 8086 (InfluxDB) on Pro, and the web pages on Basic and Standard. The
check **warns**:

```text
[warn] public-address                 1 problem
          - enp1s0 carries the default route and holds the public address 203.0.113.7: the published ports, 3000 (Grafana), 8080 (the web admin), 8086 (InfluxDB) and, on a fleet lead, 8443 on Pro, the web pages on Basic and Standard (8080, 8081), are open to the Internet, not only to your network. To publish them on this host's tailnet address only: sudo smoking-pi fleet lead listen tailscale. Or Docker publishes them past ufw and firewalld, so restrict them in the host's DOCKER-USER chain or in the provider's firewall or security group, allowing only your own addresses (docs/doctor.md, "public-address")
```

What to do, on Pro: publish them on one address that is not public, the
host's tailnet address (`sudo smoking-pi fleet lead listen tailscale`, see
[A lead outside your home](fleet.md#a-lead-outside-your-home)). The check
is then `ok`: "enp1s0 holds the public address 203.0.113.7, but every
published port listens on 100.64.0.7 only (SMOKING_PI_LISTEN_ADDRESS):
nothing is published on it". Ports bound to a public address on purpose
(`fleet lead listen` with that address) still warn, without looking at
the route.

Otherwise, allow only your own addresses to reach those ports. A rule in
ufw or firewalld alone does not do it. Docker inserts its own rules for
published ports ahead of them, so the ports stay open whatever ufw says.
Two places work:

- the provider's firewall or security group, in front of the host;
- the host's `DOCKER-USER` chain, which Docker consults before its own
  rules. For example, to allow only `198.51.100.0/24` from outside on the
  public interface `enp1s0` (persist it with your distribution's
  iptables or nftables service):

```bash
sudo iptables -I DOCKER-USER -i enp1s0 ! -s 198.51.100.0/24 -p tcp -m multiport --dports 3000,8080,8086 -j DROP
```

A fleet probe that reaches its lead over a private overlay network needs
none of these ports from the Internet. A fleet lead's port (8443) is
built to be reached by probes, but on a public address it also tells
anyone that a Smoking Pi lead runs there; over Tailscale it does not.

Neither the check nor the install changes anything: where the ports
listen is `fleet lead listen`'s, and the firewall stays yours. A Pro
`smoking-pi install` prints the same warning once, at its end.

Private (RFC 1918), shared carrier-grade NAT (`100.64.0.0/10`), link-local
and loopback addresses are not public. IPv6 is not looked at: a global IPv6
address is the norm behind a home router, whose firewall drops unsolicited
inbound traffic, so a warning there would fire in most houses. The check
lists the interface's addresses with `ip -j -4 addr` and skips where there
is no `ip` command or no IPv4 default route.

### `listen-address`

Pro, when `SMOKING_PI_LISTEN_ADDRESS` is set (`smoking-pi fleet lead
listen`; it skips otherwise): whether the published ports really listen on
that address, and only there. It **fails** when:

- the host does not hold the address now (`ip -j -4 addr`): nothing
  published on it can start. Usually Tailscale is logged out or stopped
  (`tailscale ip -4`); once the address is back, `sudo smoking-pi up`;
- a container that publishes ports (the fleet lead, Grafana, InfluxDB,
  the web admin, ClickHouse) has a binding (`docker port`) on another
  address than it or loopback: it was created before the setting, and
  `sudo smoking-pi up` recreates it;
- such a container runs with no binding at all. That is what Docker
  leaves when it restored the container before the address existed (at
  boot, or on a Docker restart, with Tailscale late) and it was then
  started again: running, healthy to Docker, reachable by nobody. `sudo
  smoking-pi up` recreates it;
- the fleet lead runs but is not published on the address, or nothing
  answers there at its port;
- the fleet lead's port answers on the uplink's own address too (a
  forwarding rule or a proxy of your own).

```text
[ok  ] listen-address                 fleet-lead, grafana, influxdb listen on 100.64.0.7 only; the fleet lead answers on 100.64.0.7:8443
```

The two connections are made from the host itself, to its own addresses;
nothing leaves it.

### `uplink-counters`

Pro, where the SmokePing container runs the uplink meter: whether the
uplink interface's byte counters are whole. It reads the meter's state and
**warns** once the meter has seen a counter wrap at 2^32 on the interface
it now meters. That happens with a NIC driver that exposes 32-bit
counters. The meter corrects one wrap per five-minute interval, but more
than one is lost, so `smoking-pi traffic` and the Overview's traffic
panels hold a lower bound. The netmeter's Internet figure stays whole
([32-bit counters](measurement-budget.md#32-bit-counters)). It skips
without the SmokePing container or before the meter's first reading.

### `avahi-host-name`

Whether the host's Avahi still answers for `<hostname>.local`. On a name
conflict Avahi renames itself to `<hostname>-2.local` and stays there
until it restarts, so the plain name resolves nowhere; the reference Pi
did this eight seconds after boot, twice. The check reads Avahi's process
title (`avahi-daemon: running [smokingpi-2.local]`), so it needs no
journal, and no root unless `/proc` is mounted with `hidepid` (then it
skips and says why). Only that renaming pattern warns; a name set on
purpose in `avahi-daemon.conf` (`host-name=`, `domain-name=`) is
reported, not judged:

```text
[warn] avahi-host-name               1 problem
          - Avahi answers for smokingpi-2.local, not smokingpi.local: it renamed itself after a name conflict, so smokingpi.local resolves nowhere. `sudo systemctl restart avahi-daemon` takes it back until the next conflict; smoking-pi.local (the mdns service) still works (docs/mdns.md)
```

It skips when Avahi is not running or cannot be seen. `smoking-pi.local`, the mdns
service's name, is not this check's business: that service says which
name it holds itself (`smoking-pi url`).

### `disk-free`

How much of the filesystem under Docker's data root (`docker info`,
`DockerRootDir`) is free. Warns under 10 % or under 5 GB, fails under 2 % or 1 GB,
and the message names the mount and the free space. When images of the
project's registry carry tags no container runs, it says so and names the
command that removes them:

```text
[warn] disk-free                      1 problem
          - / (Docker's data root) has 4.1 GB free of 117 GB (3%): a full card stops PostgreSQL, Grafana and InfluxDB, and InfluxDB keeps refusing writes until its container is restarted; images of 24 other release(s) are on disk (tags 2.13.8, 2.14.0, 2.15.0, 2.15.1, 2.15.2, …): `smoking-pi upgrade` removes them
```

On 2026-10-16 the reference Pi's upgrade to v2.38.2 did exactly that:
every release's images since 2.13.8 were still on the card (513 images,
92 GB of 117), the pull filled it, PostgreSQL crash-looped on
`postmaster.pid`, Grafana's SQLite reported the disk full and InfluxDB
refused every WAL write until its container was restarted, sixteen
minutes of measurements lost. `smoking-pi upgrade` now removes the
images of other releases once the new ones run
([Upgrades](upgrades.md#with-the-command)); this check is for the card
that fills anyway. It skips without Docker, without a daemon, or where the
data root's filesystem cannot be read.

### `influxdb-query-limits`

The limits the running influxd actually has, from its own configuration
endpoint (`GET /api/v2/config`, asked inside the container so the token
never leaves it), and `GOMEMLIMIT` from the container's environment (every
other variable dropped unread):

```text
[ok  ] influxdb-query-limits              per query 32 MiB, all queries 64 MiB, 4 at once, 1024 queued, GOMEMLIMIT 768 MiB
```

Fails when influxd runs with no limits because its container was created
before them, and names the command that recreates it (`smoking-pi up`).
Warns when a memory limit was set to `0` (no limit) or `GOMEMLIMIT` is
missing, and when the endpoint cannot be read. Skips without InfluxDB.
Runs on a dedicated lead too: it holds every node's data.

### `targets-in-tsdb`

Every target SmokePing measures has recent points in InfluxDB.
`targets-measured` reads SmokePing's RRD files and `silent-series` reads
InfluxDB, so a target whose RRDs are fresh but whose points never reach the
TSDB (the exporter skipping a file, a write refused) passed both while
every dashboard, alert and assistant answer saw nothing for it. This takes
the targets `fresh` in the RRDs (the same `/measurements` classification
as `targets-measured`) and fails when one has no point in InfluxDB, or a
newest point older than three of its own steps plus ten minutes for the
exporter's cycle (the window it reads is that, and at least 30 minutes):

```text
[FAIL] targets-in-tsdb                 1 problem
          - 1 target(s) SmokePing measures have no point in InfluxDB in the last 30 min, so no dashboard, alert or answer sees them: Netflix_1
```

Within that time of SmokePing or InfluxDB starting (`smoking-pi upgrade`
runs the doctor right after recreating them) a finding is a warning, since
the exporter may not have caught up. A target added a minute ago can show
as absent until the exporter's next cycle; run the doctor again. It skips
without InfluxDB (Basic, Standard, and Pro on ClickHouse) and when no
target has fresh RRDs (that is `targets-measured`'s finding).

### `monitor-radio`

Whether the radio carrying the default route heard throughout the last
day. A Wi-Fi radio can hang with the link up and associated: it hears
nothing, every probe times out, and the charts draw a network outage that
is this host's own. The reference Pi did it twice in October 2026 (1 h
44 min and 5 h 31 min), and five of six confirmed microcuts were its radio.
Deaf is the definition the alerter and the assistant use,
`common/microcuts.uplink_flux`: the received-packet counter did not move
between two samples, or the radio lost its association, while its interface
carried the default route. Runs of consecutive deaf samples (the sampling
interval is measured from the day's samples) of at least one SmokePing step
are reported; a lone quiet sample is not a hang.

```text
[warn] monitor-radio                   1 problem
          - wlan0 heard nothing for 331 min in the last day (1 span(s), longest 331 min from 2026-10-12 15:15 UTC): the measurements in those minutes describe this host, not the network
```

It **fails** when the newest sample is inside a deaf run and the default
route has not moved to another interface (the radio is deaf now; a radio
that lost its association counts, though its samples then say it no longer
carries the route), **warns** on deaf runs in the last day (naming
`smoking-pi watchdog enable` when the watchdog is off) and when the Wi-Fi
collector's newest sample is over five minutes old, and skips without
InfluxDB or when Wi-Fi is not the uplink.

### `dashboard-queries-run`

Opens every provisioned dashboard the way a browser would, through
Grafana's API on the host (`127.0.0.1:3000`, the admin user and password
from the env file, read-only): each template variable is resolved by
running its query (the saved value when the variable still offers it, as
Grafana does on open, otherwise the first one), and every panel and
annotation query is then run through `/api/ds/query` with the dashboard's
default time range, against the datasource the panel names, with the
interval a browser would send (the range over 1000 points, or over the
panel's own `maxDataPoints`, never under the panel's minimum `interval`).
Sequential,
ten seconds per query and two minutes in all, with the elapsed time in the
summary line:

```text
[warn] dashboard-queries-run  11 provisioned dashboards, 254 queries in 39 s; 2 empty panel(s)
          - DNS Wizard: 2 panel(s) returned no rows in now-7d to now (often by design: no IPv6, no change in range, a target without that layer): 'Top-10 churn', 'Top services by presence'
```

It **fails** on a query that errors (a Flux compile or runtime error, an
SQL error, with Grafana's message; a query InfluxDB's query limits refused
says *refused by InfluxDB's query limits* instead, with what to do:
[Upgrades](upgrades.md#influxdb-query-limits)), a variable whose query errors or offers
no value at all (every panel using it opens empty), a `/d/<uid>` link to a
dashboard this Grafana does not have, and a dashboard of the repository's
tree (the InfluxDB one, or the ClickHouse one when `TSDB_TYPE=clickhouse`,
plus the Fleet one on a fleet lead: [Seeing the fleet](fleet.md#seeing-the-fleet))
that Grafana does not provision. A variable whose regex names its value
(`(?<value>…)`, as the Fleet node pickers do) and a custom variable written
`text : value` are read as Grafana reads them. In the Fleet folder, a picker
with nothing to offer (no node with data on the lead yet, or the lead's
first seconds before its `fleet` bucket exists) is one warning, "Fleet: no
node with data on this lead yet", not a failure; anywhere else it fails.
On a lead, a node's per-node views that are empty because that node sent
nothing for 15 minutes are one warning naming it, "Fleet: no recent data
from Cabin · Lake", once the doctor has checked that the node's bucket on
the lead really holds nothing recent ([the Fleet guide's doctor
warnings](fleet.md#the-doctors-fleet-warnings)).

Beyond those, the check **warns** on a query with no answer in
ten seconds, on running out of the two-minute budget, and with the list of
panels that returned no rows: many are empty by design, so they are listed,
not failed; panels inside a collapsed row and panels that set their own
"no value" text are left out of the list. Dashboards a person created are
not run, and the summary counts them. One value is checked per variable (the
one the dashboard opens with), so a query that fails only for another
value, or only under *All*, is not caught. A variable that cannot be
resolved is one finding, and the panels that use it are not run. If
Grafana stops answering mid-run, the check warns with how far it got.

A dashboard whose data cannot exist on this host is **not applicable**,
not failed: when every measurement a variable reads is one nothing writes
here by design, the variable's emptiness is said in the summary instead.
Two kinds of writer are absent by design: the Wi-Fi collector on a host
with no wireless interface (`wifi_link`; the check looks for a `phy80211`
interface in `/sys/class/net`, as the collector does, **and** asks InfluxDB
whether the bucket has ever held a `wifi_link` point: a Pi whose radio
driver dropped has no `phy80211` either, and since nothing expires there,
its history still says it is a Wi-Fi host, so it keeps failing; a history
that cannot be read excuses nothing), and a module whose
Compose profile is off in the env file's `COMPOSE_PROFILES` (`pathmeter`
and `inference`, both off by default; their measurement names are read
from the modules' source). Panels that read only such measurements are not
listed as empty either. The same variable fails as before on a host with a
wireless interface, or with the profile on: there the data should exist.
On the first wired install (an x86 server, v2.62.0) those two dashboards
were the one failure of a healthy stack (`variable $interface offers no
value`, `variable $focus offers no value`); the summary now ends:

```text
...; not applicable here: Internet Topology (experimental) (the pathmeter profile is off), Wi-Fi Link (no wireless interface on this host)
```

On 2026-10-15 a hand-run audit doing the same found the DNS Wizard's *Top
services by presence* failing on production with `pivot: specified row key
column does not exist in table: cdn`, and the CPE dashboard opening blank
because its variable picked an address no longer measured, with every
other doctor check green: a file cannot show a runtime error. The check
needs the env file, so run it as `sudo smoking-pi doctor --live`; it
skips without Docker, where no Grafana runs (Basic and Standard), when
Grafana does not answer, and without an admin password.

### `fleet-lead-credential`

On a [fleet](fleet.md) lead only (it skips where no `fleet-lead` service
runs, and on ClickHouse, where a lead has no store): whether the lead
service runs on its own InfluxDB credential. It reads the lead's status.
It **warns** when the lead still runs on InfluxDB's operator token (the
command falls back to it when giving the lead its own credential failed,
so that the store never stops): whoever took that container over would
administer InfluxDB. It runs on a dedicated lead too.

```text
[warn] fleet-lead-credential          1 problem
          - the fleet lead runs on InfluxDB's operator token, not a credential of its own: whoever takes that container over administers InfluxDB. sudo smoking-pi fleet lead credential gives it its own, and says why when it cannot (docs/fleet-reference.md, "Who holds which credential")
```

### `fleet-lead-role`

On a [fleet](fleet.md) lead only (it skips where no `fleet-lead` service
runs): whether this lead is still the fleet's current one. It reads the
lead's status. It **fails** when a probe proved that another lead of the
fleet published a newer list of lead addresses (the lead then refuses every
probe and collects no data, but keeps running), or when the lead is missing
from its own fleet's lead roster; it **warns** when probes hold a newer list
than the lead's own, which they can only have from an older copy of this
lead or from another one, and, for a day after it happened, when a probe
claimed this lead's own list too far ahead for the lead to act on (the
line says when, which probe, and which epoch):

```text
[warn] fleet-lead-role                1 problem
          - 1 probe(s) hold a lead list newer than this lead's (epoch 3): this lead may have been restored from an older backup, or replaced; smoking-pi fleet nodes --json shows each probe's lead_epoch, and sudo smoking-pi fleet lead catch-up brings a restored lead above them (docs/fleet.md, "The doctor's Fleet warnings")
```

On a retired lead ([Moving the lead](fleet.md#moving-the-lead)) it says so
(`retired lead`), and is otherwise satisfied: a retired lead is meant to
keep running for late probes. On a standby lead ([A second lead](fleet.md#a-second-lead)) it warns
when its copy of the active lead's registry is more than an hour old (or
was never taken), and when the active lead refuses it (the standby was
removed). On a standby whose active lead has not answered for over an
hour, with six copies in a row failed, the warning names `fleet lead
promote --old-lead-gone` ([When the lead is lost](fleet.md#when-the-lead-is-lost));
a restart or an upgrade of the lead stays well under both. After that
command, the new lead warns until the old lead has said it stepped down (or
was removed), and lists the probes it adopted; a lead that stepped down
says so, and what to run on the active lead. When two leads that both
served resolved by themselves ([Two leads serve](fleet.md#two-leads-serve)),
the one that stepped down says why, and the one that kept the role warns
while what the other had and it lacks is not yet applied or dismissed. On any lead it warns when the
lead's signing certificate has less than 90 days left. A lead of v2.58.0 or older reports no role, and
the check skips. What to do
for each result: [The doctor's Fleet warnings](fleet.md#the-doctors-fleet-warnings).

### `fleet-probe-sending`

On a [fleet](fleet.md) probe only (it skips where no `fleet-agent` runs, or
the probe sends no data): whether its measurements reach the lead. It
reads the agent's status and **warns** when queued data has not moved for
ten minutes, with what InfluxDB last answered:

```text
[warn] fleet-probe-sending            1 problem
          - nothing has reached the lead since 2026-11-30T21:20:00Z while 712105 bytes wait in the replication queue (InfluxDB's last answer 0: Post "http://fleet-agent:8186/api/v2/write?…": EOF). This node's own data is complete; the lead's copy is behind (docs/fleet.md, "A probe sends nothing")
```

The line says whether the lead does not answer, or answers while the
queue does not move. An agent of v2.58.0 or older does not report it, and
the check skips. On the lead, `fleet-lead-role` warns from the other side,
for probes of any release: a probe that reports in while nothing new has
arrived from it for 30 minutes (the lead cannot tell why: its data does
not move, or it measures nothing).

### `fleet-probe-verified`

On a [fleet](fleet.md) probe only: whether the lead's copy of its data is
complete. The probe counts each hour of its data, the lead counts the same
hours in its copy, and an hour the lead lacks is sent again
([Verifying the lead's copy](fleet.md#verifying-the-leads-copy)). The check
**warns** when an hour has been missing on the lead for more than a day,
or when three repairs did not fill it:

```text
[warn] fleet-probe-verified           1 problem
          - 2 hour(s) of this probe's data have been missing on the lead since 2026-12-07T10:00:00Z (the oldest from 2026-12-06T03:00:00Z) and are not repaired yet: repairs wait for the replication queue to drain and for the lead to answer. smoking-pi fleet status says where it stands; …
```

It passes with `the lead's copy is verified complete up to …`, and skips
for an agent that does not verify (an older release) or a lead that never
asked (a lead of an older release). On the lead, `fleet-lead-role` warns
from the other side about the probes that report such hours.

### `fleet-probe-renewal`

On a [fleet](fleet.md) probe only (it skips where no `fleet-agent` runs,
or the node is not in a fleet): whether its certificate is renewed in
time. A probe's certificate lasts 90 days. The agent renews it by itself,
with a new key, from two thirds of its life on (`renew_after`, 30 days
before it expires), and retries every 15 minutes while that fails. A
failing renewal changes nothing at first: the probe measures and sends as
usual until the certificate expires. Then it sends nothing until it joins
again. The check reads the agent's status:

- it **warns** when it is more than a day past `renew_after` and the
  certificate is still the old one;
- it **fails** when fewer than 7 days are left, or the certificate has
  expired.

Either line names the last failed attempt (when, what failed, and its
error id, which the agent's log line carries) and what to look at:

```text
[warn] fleet-probe-renewal            1 problem
          - this probe's certificate should have been renewed from 2030-03-02T00:00:00Z and is still the one that expires at 2030-04-01T00:00:00Z (28 days left). The probe measures and sends as usual until then. The last attempt failed at 2030-03-03T01:45:00Z (no lead renewed it (unreachable); error id 3f9c2a1b7d4e6f80: smoking-pi logs fleet-agent | grep 3f9c2a1b7d4e6f80 shows the line). Look at: smoking-pi fleet status (whether a lead answers this node), the agent's log (smoking-pi logs fleet-agent, lines with 'renew'), and the lead's (smoking-pi logs fleet-lead there) (docs/fleet.md, "The doctor's Fleet warnings")
```

An agent of v2.63.1 or older does not report the failed attempt; the
dates are checked all the same.

### `fleet-node-certificates`

On the active [fleet](fleet.md) lead only (it skips elsewhere, standbys
included): whether any active probe's certificate is about to run out. The
lead's registry knows each probe's newest certificate (`smoking-pi fleet
nodes`, CERTIFICATE UNTIL); the check reads it through `fleet nodes
--json` and **warns** for every active probe with fewer than 14 days left.
A probe renews 30 days before; one with less than 14 days left has failed
to for over two weeks. `fleet-probe-renewal` on that probe says why.

### `spool-health`

On a host whose fleet agent reports a measurement spool: whether the spool
holds what the lead has not taken yet, and no more. On [a probe with no
store](fleet.md#a-probe-with-no-store) the spool *is* the measurement — a
point sits in that one SQLite file and nowhere else until the lead answers
204 — so the check reads the agent's status and says how much waits and
from when:

```text
[ok  ] spool-health       9000 bytes (120 line(s) in 3 row(s)) waiting for the lead, the oldest point from 2026-12-06T05:44:40Z
```

It **warns** when the oldest measurement still waiting is older than half
an hour. The lead does not judge a node whose newest point is older than
15 minutes, and rows leave the spool in order, so nothing newer has
reached the lead either: while that lasts nothing alerts for this host at
all. The half hour is that rule plus the quarter-hour an exporter's points
can be late, so a late export alone never warns:

```text
[warn] spool-health       1 problem
          - the oldest measurement waiting for the lead is from 2026-12-06T04:31:40Z (75 min), with 712105 bytes (9400 line(s) in 188 row(s)) waiting: this host keeps no database, so the lead's copy of it is that far behind too. A node whose newest point is older than 15 minutes is not judged by the lead at all, so nothing alerts for this host while that lasts (fleet-probe-sending says whether the spool moves)
```

It **fails** when the spool refused writes within the last day: it is at
its size limit or its disk is short, so a writer could not store its
points (`rrd2influx` exports its window again once there is room; another
writer's cycle is gone). Older refusals are named on the passing line
instead — the count is never reset, so one full disk must not warn for
ever. It also **fails** when the spool cannot be read at all on a probe
that keeps no database, since then nothing can say whether anything is
being stored:

```text
[FAIL] spool-health       1 problem
          - the spool refused 41 write(s), the last at 2026-12-06T05:36:40Z: it is at its size limit or its disk is short (1073741824 of 1073741824 bytes held), so a writer could not store its points. rrd2influx exports its window again once there is room; every other writer's cycle is gone. Make room: the disk-free check above, and smoking-pi fleet status (whether the lead is taking the spool)
```

It **warns** for dead letters — rows whose points the lead's InfluxDB
refused as invalid, kept here out of the sending order and never sent
again — with how many, the oldest, and the command that shows them:

```text
[warn] spool-health       1 problem
          - 7 line(s) in 2 row(s) are dead letters: the lead's InfluxDB refused those measurements as invalid, so they are kept here, out of the sending order, and never sent again (the oldest point from 2026-12-05T04:46:40Z, 3 hour(s) of the lead's copy). smoking-pi fleet dead-letters shows them, and --requeue sends them again once what made the lead refuse them is fixed (fleet-probe-verified counts the hours they leave missing)
```

A host that stores its own measurements again, with rows left over from an
earlier no-store period still being sent, says so on the passing line and
is given a day before it warns: nothing but that file holds those points,
because they were never in this host's own database. An unreadable spool
there only warns. The check skips where no fleet agent runs and where the
agent reports no spool, which is every ordinary host.

### `spool-shared`

On [a probe with no store](fleet.md#a-probe-with-no-store) only: whether
every writer and the fleet agent open the same spool. It asks each running
service of `smokeping`, `netmeter`, `pathmeter` and `fleet-agent` for the
device and inode of the spool's file, and of its directory, as that
container sees them (each reads `SPOOL_PATH`, so the path is compared too)
and **fails** when they do not all agree:

```text
[FAIL] spool-shared       1 problem
          - netmeter opens a different spool from smokeping, pathmeter, fleet-agent: /spool/measurements.db (dir 42:99, file 42:101) against /spool/measurements.db (dir 42:17, file 42:23). Whatever the odd one measures is written where nothing ships it, and nothing else says so: its writes succeed and the lead is simply never offered those points
```

This is the failure that looks healthiest of all. A writer whose `/spool`
is not the shared volume creates the directory inside its own container,
SQLite takes every point, and nothing fails anywhere: the agent ships a
spool those points are not in, and no acknowledgment is ever missing
because nothing asked for one. A service with no `/spool` directory at all
is named with the volume it is missing. A file one service has not seen
yet is not a difference — the first writer creates it, and the directory
is the volume. It **warns** for a service that could not be asked, and
skips on every other host, without Docker, and where fewer than two of
those services run:

```text
[ok  ] spool-shared       smokeping, netmeter, pathmeter, fleet-agent all open /spool/measurements.db (dir 42:17, file 42:23)
```

### `pathmeter-targets`

On [a probe with no store](fleet.md#a-probe-with-no-store) running the
path meter: whether it has destinations to trace. With no database here it
cannot ask which targets are measured, so it reads SmokePing's own
`Targets` instead (the `smokeping-config` volume at `/config`). A file
that is not mounted, or mounted without the generated target list it
includes, reads as no targets at all: the meter starts, logs, writes its
status every hour and traces nothing, which looks exactly like a host with
no paths to show. The check reads the meter's status and **warns** when it
reports having found none:

```text
[warn] pathmeter-targets  1 problem
          - the path meter has no destination to trace: with no database here it reads SmokePing's Targets (/config/Targets) and found no target in it. The file is not mounted, or does not carry the generated target list it includes, so no path is traced and this node's Path row on the lead stays empty (smoking-pi logs pathmeter; the smokeping-config volume and the output directory belong at /config in editions/pro/docker-compose.role-probe-no-store.yml)
```

It passes with `14 destination(s) for 21 target(s), from SmokePing's
Targets`, and skips on a host with its own database (there the meter asks
it, and says nothing about `Targets`), where the path meter does not run
(its profile is off by default), and before its first cycle.

### What each live check covers, by edition and backend

| Check | Basic | Standard | Pro, InfluxDB | Pro, ClickHouse |
| --- | --- | --- | --- | --- |
| `deployed-code-current` | yes | yes | yes | yes |
| `container-dns-fresh` | yes | yes | yes | yes |
| `config-manager-database` | skips (no config-manager) | yes | yes | yes |
| `targets-measured` | yes (SmokePing's own files) | yes | yes | yes |
| `targets-labeled` | skips (no config-manager) | yes | yes | yes |
| `influxdb-query-limits` | skips (no InfluxDB) | skips (no InfluxDB) | yes | skips |
| `silent-series` | skips (no TSDB) | skips (no TSDB) | yes | skips |
| `targets-in-tsdb` | skips (no TSDB) | skips (no TSDB) | yes | skips |
| `monitor-radio` | skips (no TSDB) | skips (no TSDB) | yes, on a Wi-Fi uplink | skips |
| `uplink-interface` | yes | yes | yes | yes |
| `public-address` | yes | yes | yes | yes |
| `listen-address` | skips (not read) | skips (not read) | when set | when set |
| `uplink-counters` | skips (no meter) | skips (no meter) | yes | yes |
| `avahi-host-name` | where Avahi runs | where Avahi runs | where Avahi runs | where Avahi runs |
| `disk-free` | yes | yes | yes | yes |
| `fleet-lead-credential` | skips (no Fleet) | skips (no Fleet) | on a fleet lead | skips (no store) |
| `fleet-lead-role` | skips (no Fleet) | skips (no Fleet) | on a fleet lead | on a fleet lead |
| `fleet-probe-sending` | skips (no Fleet) | skips (no Fleet) | on a fleet probe | skips (no data sent) |
| `fleet-probe-verified` | skips (no Fleet) | skips (no Fleet) | on a fleet probe | skips (no data sent) |
| `fleet-probe-renewal` | skips (no Fleet) | skips (no Fleet) | on a fleet probe | on a fleet probe |
| `fleet-node-certificates` | skips (no Fleet) | skips (no Fleet) | on the active fleet lead | on the active fleet lead |
| `spool-health` | skips (no Fleet) | skips (no Fleet) | where the agent reports a spool | skips (no spool) |
| `spool-shared` | skips (no Fleet) | skips (no Fleet) | on a probe with no store | skips (no spool) |
| `pathmeter-targets` | skips (no Fleet) | skips (no Fleet) | on a probe with no store | skips (no spool) |
| `dashboard-queries-run` | skips (no Grafana) | skips (no Grafana) | yes | yes, the ClickHouse tree |

The three checks that read the TSDB read InfluxDB only: on ClickHouse they
skip and say so, rather than pass. The ClickHouse column of
`dashboard-queries-run` is covered by its tests, not yet by a ClickHouse
host.

The Docker checks skip cleanly when Docker is absent, so `--live` is safe
to run anywhere; `uplink-interface` and `public-address` ask the kernel
rather than Docker and answer on any Linux host, skipping only where
`/proc/net` (or, for `public-address`, the `ip` command) is not there, and
`avahi-host-name` skips where Avahi does not run.
Without the flag the behavior is exactly as before, and CI is unaffected.

## What is not covered yet

The remaining live checks are not built. They are the other half of the plan:

- **Active database rows against the generated `Targets`**: the generated
  file against the RRDs (`targets-measured`) and the RRDs against InfluxDB
  (`targets-in-tsdb`) are compared; whether every active row reached the
  generated file is not, beyond `config-manager-database` proving the
  database is the source.
- **Tag *values* nothing writes**: the static checks verify InfluxDB
  measurement and tag *names* against the exporter source (and ClickHouse
  `category` / `measurement_type` values); whether `category == "topsites"`
  ever actually occurs in InfluxDB can only be answered by the TSDB.
- **Measurement written but never displayed**: the reverse direction — a new
  metric someone added and forgot to chart.
- **Unit/semantics drift**: loss outside its declared range per measurement
  (ratio 0–1 for `latency`/`dns_latency`, percent 0–100 for `cpe_latency`),
  which is how both loss-denominator bugs would have announced themselves.

The TSDB checks above run their Flux inside the InfluxDB container
(`docker exec`, the token never on the host's command line); the remaining
ones can take the same path.

Exposing the doctor as an MCP tool, so it can be asked for from chat, comes with
that work.
