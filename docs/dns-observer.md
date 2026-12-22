# DNS observer

The DNS observer shows which names this house resolves, from the house's own
DNS queries. Nobody's traffic is intercepted. You set the router to forward
DNS to the Pi. How fast public resolvers answer the Pi's own queries is a
different measurement: [DNS resolver probes](dns-probes.md).

It runs as one container, `dns-observer`, with two parts:

- [AdGuard Home](https://github.com/AdguardTeam/AdGuardHome) v1.0.0, with
  filtering off, is the DNS server. It answers on port 53, forwards to
  encrypted upstreams (DNS over HTTPS by default), and keeps the query log.
- The supervisor writes AdGuard's settings, restarts AdGuard when it stops
  answering, and says whether observations are arriving.

```
LAN devices ──DNS──▶ router ──forwards──▶ Pi :53 (AdGuard Home) ──DoH──▶ 1.1.1.1 / 8.8.8.8
                                               ▲                  └─plain DNS if DoH fails
                     canary every 5 min ───────┘ (supervisor → router → Pi)
```

It is a Pro feature and off by default (the `dns` profile). Until the router
points at it, it changes nothing about the house's DNS.

## Setup guide

This takes about 10 minutes. You need the Pro edition running and access to
the router's admin app or page. If your router is managed from an app, keep
a phone with mobile data at hand. If something goes wrong, the phone is how
you reach the router to undo step 5.

Your devices keep asking the router for DNS, as they do today. Only the
router's own upstream changes. That is one setting in one place, and one
change undoes it. This guide never changes the DNS server your devices get
by DHCP, and never turns on AdGuard's DHCP server.

### 1. Give the Pi a fixed address

The router is about to send the whole house's DNS to one address. If the
Pi's DHCP lease later gives it a new address, the router forwards to nothing.
In the router, reserve the Pi's current address. `hostname -I` on the Pi
shows it. Routers call this "DHCP reservation", "static lease" or "address
reservation", next to the DHCP settings.

### 2. Start the observer

```bash
smoking-pi dns enable
```

The command refuses and changes nothing if something else already listens
on port 53, such as a Pi-hole or dnsmasq. It generates `DNS_ADMIN_PASSWORD`
if the install has none, starts only `dns-observer`, and prints the address
to give the router.

`smoking-pi dns status` now reads `starting`, then `not_receiving`. That is
correct, because nothing sends queries here yet.

### 3. Check that the Pi answers, before touching the router

From a laptop on the same network, ask the Pi directly. Replace
`192.168.1.10` with the Pi's address from step 1:

```bash
dig @192.168.1.10 example.com
```

`status: NOERROR` and an address in the ANSWER SECTION mean the Pi
resolves. Without a laptop, `smoking-pi dns test` on the Pi checks the
same in its first three lines; its router lines fail until step 5. If the
query times out, do not point the router at the Pi yet.
Run `smoking-pi logs dns-observer` and see
[When the observer is not getting information](#when-the-observer-is-not-getting-information).

### 4. Decide on a secondary

Set the router's primary DNS to the Pi's address. For the secondary, use
`1.1.1.1` or your ISP's resolver.

**Keep the secondary.** Without one, the house has no DNS while the Pi is
off, until the router gives up on it. Some routers never give up.

The cost is coverage. Many routers spread queries across primary and
secondary, or switch to the secondary after one slow answer. The observer
then sees only part of the house's DNS, and its state says `partial`. An
incomplete record is better than a house without DNS.

### 5. Point the router at the Pi

Find the setting for the DNS servers the router itself uses. It is often
called "custom DNS", "DNS server" under the WAN or Internet settings,
"upstream" or "forwarders". Enter the primary and secondary from step 4 and
save. Then leave the settings and open them again. Some router apps show an
edit that was never applied.

This works on routers that answer the house's DNS themselves, which most
home routers do. To check, run `dig example.com` on a laptop. The `SERVER:`
line should show the router's address. If it shows another address, the
router hands devices a resolver directly, and this guide does not cover that
setup.

If the router has a second pair of DNS fields for IPv6, leave them as they
are. Queries sent there bypass the Pi, and the state reads `partial`. The
observer listens on IPv4 only by default. Serving IPv6 takes
`DNS_BIND=0.0.0.0,::` and an IPv6 address on the Pi that does not change,
which most ISP prefixes do not give.

### 6. Test it

Right after you save the router setting, run this on the Pi:

```bash
smoking-pi dns test
```

A working path looks like this:

```text
OK    Pi DNS server answers: 127.0.0.1:53
OK    answers on the LAN: 192.168.1.10:53
OK    upstreams answer: a unique name, NXDOMAIN in 165 ms
OK    router answers: a unique name via 192.168.1.1, NXDOMAIN in 169 ms
OK    router forwards to the Pi: 10/10 test names asked of 192.168.1.1 arrived here

The DNS path works: devices -> router -> Pi -> upstreams.
```

The last check is the one that matters. The Pi asks the router for ten
unique names and counts how many arrive in its own query log. Each failing
line prints its own fix. Fix the first one, then run the test again. `0/10`
means the router is not using the Pi. Either the setting did not save, or it
names another address. A count between 1 and 9 is expected when you kept a
secondary.

To run the same check by hand from a laptop, ask the router for a name
nobody else asks, then look for it in the query log of the admin UI (see
[Privacy](#privacy)):

```bash
dig test-$RANDOM.canary.smoking-pi.home.arpa
```

You do not need to reboot the router or renew your devices' DHCP leases.
If the test ends with a note that the Pi's address comes from DHCP, make
sure you reserved it in step 1.

After that, `smoking-pi dns status` reads `observing` once the house's
queries arrive. Every 5 minutes, the canary asks the router for one unique
name, so a router that reverts its setting is caught within about 15
minutes.

### Undo

Set the router's DNS back to automatic **first**. Then run:

```bash
smoking-pi dns disable
```

In the other order, a router that forwards only to the Pi leaves the house
without DNS while the observer is gone. The query log stays in the
observer's volumes until `smoking-pi purge`.

To go back to a release older than AdGuard Home 1.0, run
`smoking-pi dns config-restore 34` on this release first. The older AdGuard
Home refuses the migrated config file:
[Upgrades, *AdGuard Home*](upgrades.md#adguard-home).

## When the observer is not getting information

From inside the Pi, two different failures look the same, because no
queries arrive.

**The container or Docker is down.** Nothing on the Pi answers, and the
house depends on the router's secondary DNS. Recovery is automatic. Docker
restarts the container, the systemd unit starts the stack with Docker, and
the supervisor restarts AdGuard after about 30 s without an answer to its
self-test. The state reads `down` when the heartbeat is older than 90 s,
and `stopped` after a deliberate stop such as an upgrade.

**The router was never set, or it reverted.** Firmware updates, factory
resets and ISP-pushed settings can drop a custom DNS setting. A quiet house
at 4 a.m. and a reverted router both send no queries. The canary tells them
apart. Every `DNS_CANARY_INTERVAL` (300 s), the supervisor asks the router
for a unique name under `canary.smoking-pi.home.arpa`:

- Canaries arrive and no queries: `quiet`, a quiet house.
- `DNS_CANARY_MISSES` (3) canaries in a row miss, and no queries:
  `not_receiving`. The router does not send DNS here.
- Canaries miss while queries arrive: `partial`. The router splits between
  the Pi and its secondary.

The name is under `home.arpa` (RFC 8375), so a canary that leaks to a
public resolver reaches no real server. Do not move it under `.invalid` or
`.test`, which many routers answer themselves. With the canary off
(`DNS_CANARY_VIA=off`), silence reads as `idle`, which means "cannot tell".

### States

`smoking-pi dns status` reports one of these. A live state means the data
is current.

| State | Live | Meaning | What to do |
|---|---|---|---|
| `observing` | yes | Queries are arriving | Nothing |
| `quiet` | yes | No queries for `DNS_QUIET_AFTER` (30 min), canary arrives | Nothing |
| `partial` | yes | Queries arrive, canaries do not | Expected with a secondary; otherwise `smoking-pi dns test` |
| `upstream_fallback` | yes | Encrypted upstreams fail; answering over plain DNS | Check the Pi's Internet |
| `upstream_failing` | yes | Plain DNS fails too; recent names from the stale cache (12 h), new ones fail | Check the Pi's Internet |
| `idle` | no | Silence with the canary off | Turn the canary on |
| `not_receiving` | no | No queries and no canaries | Check the router's DNS setting; `smoking-pi dns test` |
| `server_down` | no | AdGuard not answering; being restarted | `smoking-pi logs dns-observer` if it persists |
| `starting` | no | Just started | Wait for the first canary |
| `stopped` | no | Stopped on purpose | `smoking-pi up` |
| `down` | no | No heartbeat: container or Docker down | `smoking-pi up`; `smoking-pi logs dns-observer` |

## The DNS wizard

The DNS wizard summarizes what the house uses. Every `DNS_WIZARD_INTERVAL`
(600 s), it reads what the query log gained and counts, per hour, how often
each service was asked for. A service is a registrable domain:
`nrdp.logs.netflix.com` counts as `netflix.com`, and `user.github.io` is its
own service. A CDN name that embeds a customer's domain, such as
`www.example.com.cdn.cloudflare.net`, counts as the CDN, `cloudflare.net`.

For each service, the wizard also records:

- the CDN that serves it, from the end of the CNAME chain;
- the network (origin AS and organization) of its address, looked up on
  the Pi with [originet](https://github.com/estcarisimo/originet) over
  CAIDA's data ([where the networks come from](path.md#where-the-networks-come-from)).
  No outside service is asked about any address.

Services rank by presence, which is the number of hours in the last week in
which they were seen. A burst of telemetry counts as one hour.

The Pi's own traffic is left out: image pulls, the tunnel, the alert bot,
the canary, names that are not on the public Internet, and every name
SmokePing measures. The house's own lookups of exactly those names are left
out too. `DNS_WIZARD_EXCLUDE` adds names to leave out.

!!! warning "The ranking is right only on a Pi that does nothing but measure"
    Every query reaches the observer from the router's address, so the
    observer cannot tell the Pi's other programs from the house. Anything
    else the Pi runs, such as an assistant, a chat bot, a tunnel or a
    desktop session, ranks as a service the house uses, and a selection
    built on the ranking would measure it. Add those names with
    `sudo smoking-pi config set DNS_WIZARD_EXCLUDE .example.com,api.example.net`,
    which restarts the observer, or move those programs to another machine.

The wizard changes no target by itself. To measure what it selects, see
[Measuring what the house uses](#measuring-what-the-house-uses). Its
dashboard is **DNS Wizard** in Grafana, and needs InfluxDB. The first pass
reads up to a week of log.

- **The house, as a whole.** Services and networks seen this week, and the
  effective number of each (1/HHI). An effective number far below the
  plain count means a few services dominate.
- **Diversity and concentration over time.** The effective number of
  services, CDNs and networks, and the share the top 5, 10 and 20 cover. The
  gap between services and networks is the diversity that grouping by
  network would hide.
- **Top services, latest snapshot.** Rank, presence, queries, the busiest
  stable host name, the CDN and the network. It needs the names in
  InfluxDB:

  ```bash
  smoking-pi config set DNS_EXPORT_NAMES 1
  ```

  Grafana may be reachable from outside, through a tunnel or a shared
  address. With names exported, anyone who can open Grafana sees which
  services the house uses. `smoking-pi config unset DNS_EXPORT_NAMES` stops
  the export. It does not delete names already written to InfluxDB.

For offline analysis, `tools/dns-explore` in the repository reads the same
query log and compares aggregation levels, scores and cutoffs.

### Measuring what the house uses

The wizard also selects which services to measure. The data decides how
many:

1. **Coverage.** Services in order of score until they cover
   `DNS_WIZARD_COVERAGE` (80%) of the house's activity. With
   `DNS_WIZARD_SCORE` set to `auto`, the score is query volume until there
   are 72 hours of data, then presence.
2. **Diversity.** Every network (AS) and CDN with at least
   `DNS_WIZARD_FLOOR` (0.5%) of the activity that step 1 left out adds its
   best service.
3. **Limit.** At most `DNS_WIZARD_MAX` (60) services. Over the limit, the
   tail of step 1 goes first.

Services whose names are all generated, such as hashes or pod ids, have no
stable host to measure and are skipped.

Adopt the selection:

```bash
smoking-pi dns adopt --dry-run   # what it would add, and whether it fits the budget
smoking-pi dns adopt
```

If the new targets do not fit the [measurement budget](measurement-budget.md),
adopting is refused. `--force` adopts anyway.

Each service gets five targets in the **DNS wizard** category (SmokePing
section `DNS_Wizard`), named `W_<service>_<protocol>`:

| Suffix | Probe | Measures |
|---|---|---|
| `_icmp` | FPing | Network round trip |
| `_tcp` | TCPPing, port 443 | TCP handshake |
| `_h1`, `_h2`, `_h3` | WizardHTTP1/2/3 | HTTPS HEAD over HTTP/1.1, /2, /3 |

The wizard's own HTTP probes run 20 requests in parallel with a 5 s
timeout, so about 50 services fit in a 300 s round.

**Adoption only adds services.** An adopted service stays measured even if
it drops out of the selection, so its history has no holes.
`DNS_WIZARD_MAX` caps the total.

**Each layer is judged on its own.** Many hosts drop ICMP, have no HTTP/3,
or run no web server. Such a layer would chart 100% loss forever, which
reads as an outage. So `smoking-pi dns adopt` does two things:

- It tries each new layer once and skips one that does not answer. It
  tries again at the next adoption.
- It deactivates adopted layers that answered nothing for a day, but only
  if at least half of the other layers answered that day, so a network
  outage deactivates nothing. A deactivated layer keeps its history and can
  be turned back on in the web admin.

The doctor's `silent-series` check names layers to deactivate. To
deactivate them without adopting anything new:

```bash
smoking-pi dns adopt --retire-only --dry-run   # what it would deactivate
smoking-pi dns adopt --retire-only
```

**Kept apart from the rest.** The alerter, the weekly summary, the
assistant, and the target pickers of the other dashboards leave the
`dns_wizard` category out. The DNS Wizard dashboard's *Measured services*
row shows them:

- the median latency per protocol across adopted services, on a log scale
  so that ICMP's few milliseconds stay readable under HTTP;
- the latest median and loss per service and protocol. ICMP and TCP medians
  turn orange at 80 ms and red at 200 ms. HTTP medians, which include TLS
  and the server's answer, turn orange at 300 ms and red at 1 s. Click a
  service for its Target Detail.

The tables look at the last 30 minutes only, so a target that stops
reporting drops out of them.

![DNS Wizard: per-protocol median of the adopted services on a log scale, and the latest median and loss per service, each service a link to its Target Detail](img/dns-wizard-services.png)

### How fast the house's queries resolve

The resolver probes time one SmokePing query every few minutes. This row
of the DNS Wizard dashboard times the house's own queries instead, from
AdGuard's log, without the Pi's own lookups. The observer exports them per
5-minute bucket as the `dns_resolution` measurement, in seconds, with the
path as a tag: `cache`, each upstream, `upstreams` for all of them, and
`local` for names AdGuard answers itself, such as blocked ones. The panels
show:

- the median resolution time of answers from upstream, with the 10th to 90th
  percentile band and the 99th percentile, which is what a person waits for
  on a cache miss;
- the share of queries answered from AdGuard's cache;
- the median per upstream, so that one slow resolver stands out.

Two traps:

- AdGuard writes its query log in batches of 1,000 queries. On a quiet
  network, times show up late, sometimes hours after the queries, and a
  bucket's percentiles can change for up to six hours. Queries read more
  than six hours late are left out, and the observer's log counts them.
- Over a range wider than 5 minutes, the panels average the buckets'
  percentiles. The result is close to, but not the same as, the percentile
  of the whole period. Under 100 queries, a bucket's p99 is its slowest
  query.

The *Queries (last hour)* stat does not wait for the batch, because it
adds the queries AdGuard still holds in memory. It counts the last 12
five-minute buckets, not the clock hour.

These are timings only. No name leaves the Pi for them, whatever
`DNS_EXPORT_NAMES` says.

## What it measures, and what it does not

The observer records DNS activity seen at the Pi, not traffic. That
`foo.example` was resolved at 10:02 does not mean an app transferred
anything from it. Caches, prefetching, CDNs behind CNAMEs, and many apps
behind one name all break that inference.

Coverage is partial. Apps and systems with their own encrypted DNS never ask
the router, so they bypass the observer. Examples are browsers with DoH,
Android Private DNS, iCloud Private Relay, VPNs, and devices with a
hard-coded `8.8.8.8`. The observer does not block port 853 or DoH endpoints
to force them through.

## Privacy

- Names stay on the Pi. They live in AdGuard's query log in the
  `dns-observer-work` volume for `DNS_RETENTION_DAYS` (7), and in the
  wizard's summary, `wizard.json`, in the `dns-observer-state` volume.
- Names never go into alerts. They reach InfluxDB, and so Grafana, only if
  you set `DNS_EXPORT_NAMES=1`. The wizard's numbers carry no names and
  always go to InfluxDB.
- Client addresses are masked (`DNS_ANONYMIZE_CLIENTS=1`). With the router
  forwarding, every query comes from the router anyway.
- The admin UI is AdGuard Home's own, with the query log and statistics. It
  listens on `127.0.0.1:3053` by default, so only the Pi itself can open it.
  Sign in as `smokingpi`. `smoking-pi passwords --show-secrets` shows the
  password.

To open the admin UI from another computer, use an SSH tunnel, then open
http://localhost:3053:

```bash
ssh -L 3053:localhost:3053 pi@192.168.1.10
```

You can also open it to the network with
`smoking-pi config set DNS_ADMIN_ADDRESS 0.0.0.0:3053`, then
http://192.168.1.10:3053. Anyone on the network who has the password then
sees every name the house resolves. `smoking-pi config unset
DNS_ADMIN_ADDRESS` closes it again.

## Safety rules the configuration enforces

The supervisor writes these into AdGuard's `AdGuardHome.yaml` on every
start. Change them with `smoking-pi config set`, not in the AdGuard UI. The
UI's other settings are kept.

- **No loops.** Upstream, fallback and bootstrap resolvers must be public
  addresses. The router forwards to the Pi, so the router as upstream sends
  every query in a circle. Reverse lookups of private addresses and rDNS
  client names are off for the same reason. `DNS_ALLOW_PRIVATE_UPSTREAM=1`
  lifts the rule for an internal resolver that does not forward back here.
- **No open resolver.** Only private, loopback, link-local, ULA and CGNAT
  (Tailscale) clients are answered. An empty `DNS_ALLOW_CLIENTS` means that
  default, never "everyone".
- **No rate limit.** Every query comes from the router's single address, so
  AdGuard's default of 20 queries per second per /24 would throttle the
  whole house.
- **Filtering off** on first start. If you turn blocking on in the UI, it
  stays on.

## Settings

Change these with `smoking-pi config set`. All are optional except the
password, which `smoking-pi dns enable` generates.

| Key | Default | Meaning |
|---|---|---|
| `DNS_ADMIN_PASSWORD` | generated | Admin UI password; re-hashed on each start, so you can rotate it |
| `DNS_ADMIN_ADDRESS` | `127.0.0.1:3053` | Admin UI address; `0.0.0.0:3053` opens it to the network |
| `DNS_UPSTREAMS` | `https://1.1.1.1/dns-query,https://8.8.8.8/dns-query` | Any AdGuard upstream (`tls://`, `quic://`, `h3://`) |
| `DNS_FALLBACK` | `1.1.1.1,8.8.8.8` | Plain DNS when every upstream fails; `none` for no fallback |
| `DNS_BOOTSTRAP` | `1.1.1.1,8.8.8.8` | Resolves upstream host names; never the router |
| `DNS_UPSTREAM_TIMEOUT_MS` | `2000` | Wait per upstream before the next one |
| `DNS_ALLOW_PRIVATE_UPSTREAM` | off | `1` allows a private upstream |
| `DNS_ALLOW_CLIENTS` | private ranges | Comma-separated CIDRs that are answered |
| `DNS_BIND` / `DNS_PORT` | `0.0.0.0` / `53` | Where it listens |
| `DNS_RETENTION_DAYS` | `7` | Days of query log and statistics |
| `DNS_ANONYMIZE_CLIENTS` | `1` | Mask client addresses |
| `DNS_CANARY_VIA` | `auto` | Where the canary asks: `auto` (default gateway), `off`, or an address |
| `DNS_CANARY_DOMAIN` | `canary.smoking-pi.home.arpa` | Change it only if `smoking-pi dns test` says the router answers it |
| `DNS_CANARY_INTERVAL` / `DNS_CANARY_MISSES` | `300` / `3` | About 15 min to `not_receiving` |
| `DNS_QUIET_AFTER` | `1800` | Seconds of silence before `quiet` or `idle` |
| `DNS_WIZARD_INTERVAL` | `600` | Seconds between wizard passes; `0` turns the wizard off |
| `DNS_WIZARD_TOP` | `25` | Services in the wizard's top list |
| `DNS_WIZARD_EXCLUDE` | none | More names to leave out, comma list (`.suffix` or a domain) |
| `DNS_WIZARD_SCORE` | `auto` | Ranking for the selection: `auto`, `presence` or `queries` |
| `DNS_WIZARD_COVERAGE` | `0.8` | Share of activity the selected services cover |
| `DNS_WIZARD_FLOOR` | `0.005` | Share at which a network or CDN gets a service |
| `DNS_WIZARD_MAX` | `60` | Most services selected and kept measuring |
| `DNS_EXPORT_NAMES` | `0` | `1` writes the top services' names to InfluxDB |
