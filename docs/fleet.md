# Fleet: several Pis, one view

Fleet shows several Smoking Pi Pro installations together on one of them,
the lead. It is for Pis in different houses, offices or cities that belong
to one person or one organization. Each Pi keeps measuring and storing on
its own, whatever happens to the others.

Fleet has been in every release since v2.56.0. A real fleet of three
machines at two sites runs it from the installed package. On that fleet
the lead role has moved and come back, and a standby has taken the role
without the old lead.
[What has and has not been tried](#what-has-and-has-not-been-tried) lists
what has not run on real hosts yet. The protocol and the internals are in
the [Fleet reference](fleet-reference.md).

## What a fleet is

- A **probe**, or node, is one Pro installation in a fleet. It measures its
  own network as it would alone, and sends a copy of its measurements to
  the lead.
- The **lead** keeps a copy of every probe's measurements and shows them in
  a Grafana folder called **Fleet**. By default the lead measures too. A
  [dedicated lead](#a-dedicated-lead) only stores and shows.
- A **site** is a label for where a probe is, such as a house or a city.
- A **join string** is a one-time code that the lead prints for one new
  probe. It starts with `spfleet1_` and expires after 15 minutes unless
  you ask for longer.

Whoever can open the lead's Grafana sees every probe's measurements, and
each probe's public address, network (ISP) and approximate location. That
is why a fleet is for one owner.

Fleet is off until you set it up. If the lead or the network stops, a
probe goes on measuring and catches the lead up later. Leaving a fleet
never deletes a measurement.

## Requirements

- **Pro** on every probe and on the lead.
- **InfluxDB**, the default backend, on the lead and on every probe that
  sends data. A lead on ClickHouse collects nothing, and a probe on
  ClickHouse sends nothing.
- **An address for the lead that every probe can reach**, on port 8443
  (`FLEET_LEAD_PORT`). See [Reaching the lead](#reaching-the-lead).
- **Disk on the lead**, about 1.7 GiB per probe per year
  ([Retention](#retention-what-the-lead-keeps)).

## Setting up a lead

You create a fleet once, on the Pi that will lead it, at install or later.

### At install

A guided Pro install asks **Is this Pi part of a fleet?** Its default
answer, **No, it runs on its own**, changes nothing. **Create a fleet: this
Pi is the lead** asks the address the other Pis will reach it at, this
Pi's name and its site, then runs `smoking-pi fleet init` once the
containers run. **Join an existing fleet** is covered under
[On the probe](#on-the-probe). An install without a terminal takes
[flags](#an-install-that-asks-nothing) instead.

### Later, with `smoking-pi fleet init`

On the Pi that will lead:

```bash
sudo smoking-pi fleet init
```

On a terminal it asks the address probes will reach it at, this Pi's name
and its site. To ask nothing:

```bash
sudo smoking-pi fleet init --url 192.168.1.10 --name "Home fleet" --yes
```

`--url` takes an address or a name, which becomes `https://ADDRESS:8443`.
It also takes `HOST:PORT`, an IPv6 address, or a full `https://` URL.
Repeat `--url` for each address, such as a local address for the probes at
home and a public name for the others. An address probes cannot use, such
as `http://` or a link-local `fe80::` address, is refused before anything
is created. `--name` is the fleet's name, `fleet` by default. Names may use
letters, digits, spaces and `. _ - ' ( )`, up to 64 characters.

`fleet init` creates the fleet and its certificate authority in the lead's
`fleet-lead-state` volume, turns on the `fleet-lead` service, and restarts
Grafana once to add the **Fleet** folder. By default the lead measures too
(lead mode `node`), and its own fleet agent joins the fleet it leads. That
way its measurements follow the lead role if it moves. If that join fails,
`fleet init` says so. Run `sudo smoking-pi fleet join --self` once the
lead answers.

Once the fleet is set up, take the root key offline
([The root key](#the-root-key)).

### Reaching the lead

Every probe opens HTTPS connections to the lead, at the address in its
join string, on port 8443. The lead never connects to a probe, so a probe
needs nothing opened. You make sure each probe can reach the lead's
address and port. Smoking Pi does not do it for you.

- **Every Pi in one house.** Use the lead's local address, such as
  `https://192.168.1.10:8443`. Give the lead a fixed address with a DHCP
  reservation in your router.
- **Pis in other places.** Either forward TCP port 8443 on the lead's
  router to the lead and use a dynamic DNS name such as
  `fleet.example.net`, or join the networks with a VPN such as WireGuard or
  Tailscale. Give the lead that name or address as an extra `--url`. A
  forwarded port accepts nothing without a join string or a certificate the
  fleet issued.
- **A lead with a public address**, such as a rented server, has every port
  open to the Internet. See [A lead outside your home](#a-lead-outside-your-home).
- **The lead's own containers must reach the lead's address too**, because
  the lead's own agent is a probe of its fleet. A host firewall that drops
  Docker's traffic to the host, or a router that does not loop a forwarded
  port back, breaks it. Add a `--url` that works from the lead itself, such
  as its local address.
- **Not a `.local` name.** Containers do not resolve multicast DNS, so a
  probe would never find `smoking-pi.local`. The install refuses a `.local`
  name, `localhost` and a loopback address for the lead, and
  `fleet init --url` warns about them.
- **No reverse proxy or load balancer in front of the lead.** Probes need
  TCP straight through, with TLS ended by the lead
  ([why](fleet-reference.md#nothing-in-front-of-the-lead)).

To check from a probe before joining:

```bash
dig +short fleet.example.net
curl -sk -o /dev/null -w '%{http_code}\n' https://fleet.example.net:8443/fleet/root   # 200
```

## Joining a fleet

### On the lead: a join string

```bash
sudo smoking-pi fleet token --name Cabin --site Lake
```

`--name` and `--site` set how the lead shows the probe
([Naming probes](#naming-probes)). `--ttl` sets how long the string works,
from 1 minute to 24 hours, such as `30`, `90s` or `2h`. The default is 15
minutes. The string works once and is shown once. If it is lost or
expires, print a new one. Treat it like a password until it is used.

### On the probe

```bash
sudo smoking-pi fleet join
```

It asks this Pi's name and site if they are not set, shows what joining
shares, and asks you to agree. Then paste the join string. Nothing shows as
you paste. At install, answer **Join an existing fleet**. The install asks
for the join string at the end, because a first install can take longer
than 15 minutes.

The join string is never an argument, because every user of the machine
can see a command's arguments. In a script, pipe it from a file:
`sudo smoking-pi fleet join --yes < join.txt`. `--yes` skips the questions
and the agreement.

The probe checks the lead against the fingerprint in the join string
before it sends anything. Within a minute it sends new measurements, and
the lead asks it once for its recent history
([The history copy](#the-history-copy)).

#### What joining shares

`fleet join` and the install show this before you agree. A test keeps this
copy and the command's the same:

```text
Joining a fleet shares with its lead (docs/fleet.md, "What joining shares"):
  - every measurement this Pi records from now on (latency, loss, DNS and HTTP
    timings, Wi-Fi link, the gateway (CPE), traffic counters, alerts' records),
    exactly as stored;
  - once, its history from before it joined (the last 30 days unless the lead
    asks for another span);
  - what its Overview shows, in the lead's Grafana: its public address, its
    network (ISP) and approximate location, its uplink and Wi-Fi network.
    Whoever can open the lead's Grafana sees them;
  - a heartbeat every minute or so: its name, site, version, services, and how
    its copy to the lead is going.
Never its passwords, the env file, its private key, its Grafana, PostgreSQL
(targets, settings, alert rules), logs, or the DNS observer's queries.
Deleting data here does not delete the lead's copy. This Pi keeps measuring on
its own whatever the lead does; 'smoking-pi fleet leave' ends it.
```

#### When the join does not go through

A failed join keeps nothing, and the probe goes on measuring alone.

| What went wrong | What to do |
| --- | --- |
| No lead answered | Check [Reaching the lead](#reaching-the-lead). The string works until it expires. |
| **REFUSED**: the lead's root does not match | The string is from another fleet, or something in between is not the lead. |
| Unknown, used or expired | Print a new string on the lead. |
| `node_exists` | On the lead, `sudo smoking-pi fleet revoke NODE`, then a new string. |
| `duplicate_node` | See [Two installations, one node id](#two-installations-one-node-id). |

A join that fails during install does not stop it. The Pi finishes on its
own, and *Still to do* names any command left: `smoking-pi fleet leave
--force` if the probe enrolled before the join stopped, or `smoking-pi up`
if Fleet's service did not start.

### An install that asks nothing

`smoking-pi install --yes`, or any install without a terminal, takes
flags:

| Flag | Means |
| --- | --- |
| `--fleet-init --fleet-url URL` | Create a fleet with this Pi as its lead. Repeat `--fleet-url`. |
| `--fleet-name NAME` | With `--fleet-init`, the fleet's name. |
| `--fleet-join` | Join, with the join string on stdin. Needs `--yes`. |
| `--fleet-join-file FILE` | Join, with the join string on the first line of `FILE`. |
| `--fleet-node-name NAME`, `--fleet-site SITE` | This Pi's name and site. |
| `--role lead` | A [dedicated lead](#a-dedicated-lead) from its first start. Goes without the `--fleet-*` flags. |
| `--listen tailscale`, `public`, `ADDRESS` or `all` | Where the ports listen, from the first start ([A lead outside your home](#a-lead-outside-your-home)). |

```bash
# The lead
sudo smoking-pi install --yes --database influxdb \
    --fleet-init --fleet-url 192.168.1.10 --fleet-node-name "Lead Pi" --fleet-site Home

# A probe: the join string from a file only you can read
sudo smoking-pi install --yes --database influxdb \
    --fleet-join-file ~/join.txt --fleet-node-name Cabin --fleet-site Lake
```

The join file must belong to you or to root, be readable by nobody else
(`chmod 600 FILE`), not be a link, and sit in a directory others cannot
write to. With `--yes`, the flag is your agreement to what joining shares.
Print the join string with a longer life for a slow install:
`smoking-pi fleet token --ttl 1h`.

## Seeing the fleet

The lead's Grafana has a **Fleet** folder, when the lead runs InfluxDB.
Each probe keeps its own Grafana as it was, unless it is a
[light probe](#a-light-probe). **Fleet – Nodes** lists a probe within a
minute of its first report, and its data follows within minutes.

### Fleet – Nodes

![Fleet – Nodes over seven days with three nodes: a table with each node's state, heartbeat, version, data, queue, latency and loss, then latency, loss and queue charts per node](img/fleet-nodes.png)

*Invented data. The loss on both Home nodes at once is Home's network.
Cabin's latency step and queue spike are its own.*

- **State** is `active`, `silent` (no report for 5 minutes), `revoked`,
  `left`, `conflict`, or **this lead**.
- **Data** says where the probe's data stands on the lead
  ([What DATA says](#what-data-says)).
- **Newest point** turns orange past 15 minutes and red past an hour.
- **Median latency** and **Loss** cover the probe's ICMP targets over the
  selected range. Two probes with different targets have different
  headlines.
- **Open** links the probe's own views on the lead.

**Directory written** older than a few minutes means the lead's service is
not running. A jump in **Median latency per node** or **Loss per node** on
one probe is that probe's network. On every probe at once, it is more
likely the destinations. A rising line in **Queued on each node for this
lead** is a probe that cannot deliver. These charts start when the lead
does, and the history copy does not fill them.

### Fleet – Compare

Pick a **Layer** and a **Target** to see that destination's latency and
loss from every probe that measures it.

![Fleet – Compare for one target over seven days: one line per node on shared latency and loss axes, and a table of the nodes that measure it](img/fleet-compare.png)

*Invented data. A straight stretch is a gap: the line joins the points on
either side.*

It draws up to 8 probes, the first eight by name. Pick fewer under
**Nodes** to choose. A probe with a shorter probe step shows more short
spikes, so compare shapes and levels. A CDN or anycast destination answers
each probe from a nearby edge, so two probes may measure two different
servers.

### One probe's own views, on the lead

**Fleet – Node overview**, **Fleet – Node connectivity & quality**,
**Fleet – Node target detail** and **Fleet – Node internet topology** are
the [Overview](public-address.md), Connectivity & Quality,
[Target Detail](target-detail.md) and [Internet Topology](topology.md) of a
single Pi, for the probe picked under **Node**. They read the probe's copy
on the lead, since it joined plus the history copy. For the full history,
open the probe's own Grafana.

![Fleet – Node connectivity & quality for one probe: loss tiles, two experimental tiles reading "none found / module may be off", and loss and latency by category](img/fleet-node-connectivity-quality.png)

*A probe without the inference module, from invented data.*

- Detected episodes need the probe's inference module, and the path segment
  of a shared loss needs its path meter. Both are off by default
  (`smoking-pi enable inference`, `smoking-pi enable pathmeter`, run on the
  probe). Without them, those panels say so in a neutral color.
- **Fleet – Node internet topology** needs the probe's path meter. The
  lead's own **Internet Topology** dashboard shows the lead's network only.
- A probe with a wired uplink shows **wired / not measured** on its Wi-Fi
  tiles. **No Wi-Fi signal** in red on a wireless probe is a fault.

![Fleet – Node overview for a probe on a wired uplink: Wi-Fi tiles reading "wired / not measured", its public address, network and location, and its latency and loss](img/fleet-node-overview.png)

*Invented data, with a documentation address and AS number.*

### What an empty or quiet lead shows

A new lead lists only its own row, State *this lead*, and the doctor warns
"Fleet: no node with data on this lead yet". That is not a fault. A probe
silent for 15 minutes stops drawing, and the doctor on the lead warns
"Fleet: no recent data from Cabin · Lake"
([A probe went silent](#a-probe-went-silent)).

## Day to day

| Where | Command | What it does |
| --- | --- | --- |
| any | `smoking-pi fleet status [--json]` | This Pi's place in a fleet |
| lead | `smoking-pi fleet nodes [--json]` | Every probe and where it stands |
| lead | `smoking-pi fleet token [--name N] [--site S] [--ttl T]` | A join string for one probe |
| lead | `smoking-pi fleet label NODE [--name N] [--site S] [--reset]` | The name and site the lead shows |
| lead | `smoking-pi fleet revoke NODE` | Cuts a probe off |
| lead | `smoking-pi fleet delete-data NODE [--yes]` | Deletes what a revoked or departed probe sent |
| lead | `smoking-pi fleet ca status` | Where the root key is |
| probe | `smoking-pi fleet join [--yes]` | Joins a fleet |
| probe | `smoking-pi fleet leave [--wait SECONDS] [--force]` | Leaves it |
| probe | `smoking-pi fleet dead-letters` | Lines the lead refused ([Dead letters](probe-no-store.md#dead-letters)) |

`NODE` is a probe's id, its first 8 or more characters, or its exact name.

### Where each probe stands

```bash
sudo smoking-pi fleet nodes
```

```text
NODE      NAME      SITE    STATE            LAST SEEN  VERSION  DATA          CERTIFICATE UNTIL
0b1e2f3a  Lead Pi   Home    this lead        never      ?        local bucket  -
6f1c2a3b  Cabin     Lake    active           40 s ago   2.56.0   replicating   2027-02-27
7a2b3c4d  Office *  Work *  active (silent)  2 h ago    2.56.0   replicating   2027-02-20
* set on this lead (smoking-pi fleet label), whatever the node calls itself
```

`active (silent)` is a probe not heard from in 5 minutes. `--json` prints
one object per probe ([its fields](fleet-reference.md#fleet-nodes-json)).

#### What DATA says

| Value | Means |
| --- | --- |
| `replicating` | The probe sends its data to the lead. |
| `seeding 42 %` | The history copy runs. Also `seed paused`, `replicating, seed failed`. |
| `token sent`, `pending` | The probe has not sent yet. Its next report moves it on. |
| `3 h to repair` | Missing hours are being sent again. |
| `queue full` | The probe's queue overflowed, so the lead's copy has a gap. |
| `no new data` | The probe reports in, but sent nothing new for 30 minutes. |
| `STALLED: its queue does not move` | The probe says its queue is stuck. |
| `NO STORE here yet` | Seen after a move. Still there after 30 minutes, it is a fault. |
| `no store: the lead's InfluxDB is not available` | The lead's InfluxDB is away. |
| `closed (kept)` | Revoked or left. The data is kept. |
| `-` | No data on the lead. |
| `…, history here starts DATE`, `…, lacks DATE to DATE` | The lead role moved, and what this probe measured before DATE, or in that period, is on the other lead ([Bringing the history over](#bringing-the-history-over)). |
| `local bucket`, `local (unconfirmed)` | The lead itself, whose data is its own bucket. |
| `replicating (not checked)` | The lead's service is not running. |

### This Pi's status

```bash
sudo smoking-pi fleet status
```

It shows this Pi's id, names and role, and on a probe its link to the lead,
its `queue:` (`204` is the healthy answer), and its `seed:`. The first
`fleet status` creates the id. It is a snapshot written about once a
minute. [What `fleet status` shows on a probe](#what-fleet-status-shows-on-a-probe)
explains its warning lines.

On a lead, the `role:` line says `active lead`, `standby lead`,
`retired lead`, or `removed lead`. An `enrolled: no` line on a measuring
lead means its own agent never joined, and
`sudo smoking-pi fleet join --self` fixes it. `lead list` is the version of
the list of lead addresses that probes hold, its **epoch**
([the rules](fleet-reference.md#the-lead-roster-and-the-epoch)).

### Naming probes

The names you set on the lead win over what a probe proposes, and
`fleet nodes` marks them `*`:

```bash
sudo smoking-pi fleet label Cabin --name "Lake cabin" --site "Lake Tahoe"
sudo smoking-pi fleet label 6f1c2a3b --reset     # back to what the probe proposes
```

The lead's own row takes its name and site from its settings:
`sudo smoking-pi config set FLEET_NODE_NAME "Lead Pi"` and
`FLEET_SITE_NAME`. A rename never splits a probe's history, because the
lead files data by the probe's id.

### Upgrading

Upgrade the lead and the probes one at a time with `smoking-pi upgrade`,
in any order. An older probe and a newer lead still understand each other.
While the lead upgrades, the probes queue their data.

## Leaving, revoking and deleting

### Leaving a fleet

On the probe:

```bash
sudo smoking-pi fleet leave              # waits up to 15 minutes for the queue
sudo smoking-pi fleet leave --wait 3600  # waits up to an hour
sudo smoking-pi fleet leave --force      # leaves now
```

The probe sends what is queued, tells the lead, removes its key and
certificate, and turns its Fleet service off. If the queue does not empty
in time, or no lead answers, it stays in the fleet. With `--force`, what
was queued never reaches the lead, and a lead that was not told lists the
probe as active until you revoke it. The lead keeps the probe's data. A
later join reuses the same place on the lead and copies the gap.

### Revoking a probe

On the lead, to cut off a Pi you gave away or one that was stolen:

```bash
sudo smoking-pi fleet revoke Cabin
```

Its writes are refused at once. Only a new join string brings it back. The
probe keeps measuring on its own, and `smoking-pi fleet leave` there
clears what is left.

### Deleting a probe's data

For a probe that was revoked or that left, on the lead:

```bash
sudo smoking-pi fleet delete-data Cabin
```

It asks you to type the probe's name, then deletes that probe's bucket on
the lead. It cannot be undone. Nothing on the probe is touched.

### What remains after disable

`smoking-pi disable fleet-lead` stops the lead's service and removes the
Fleet dashboards, and the **Fleet** folder when nothing of yours is in it.
It keeps the certificate authority, the registry of probes, every probe's
data and `FLEET_LEAD_URLS`, so `smoking-pi enable fleet-lead` serves the
same fleet again. On a probe, `disable fleet` stops its Fleet service and
keeps its enrollment. Only `fleet delete-data` and `smoking-pi purge`
delete anything of the fleet.

## The history copy

For what a probe measured before it joined, the lead asks once for a
**history copy**, also called the seed. It covers the last 30 days by
default (`FLEET_STORE_SEED_DAYS` on the lead, `0` for none). It uses at
most 64 KiB/s, so a month of a Pi's history takes under an hour. On a thin
uplink, lower it on the probe:

```bash
sudo smoking-pi config set FLEET_SEED_KIBPS 16
```

It resumes after a restart or an outage. **Fleet – Nodes** shows
`seeding 42 %`, and `fleet status` on the probe shows a `seed:` line:
`pending`, `running`, `paused` (it continues by itself), `done`, or
`failed`. For `failed`, the error id is in `smoking-pi logs fleet-agent`.
After a probe rejoins, the lead copies the gap since it left. The
[measurement budget](measurement-budget.md)'s estimate leaves the copy
out.

## Verifying the lead's copy

The lead's copy can lose hours that the probe still holds: when the
probe's queue fills, when the lead's InfluxDB refuses a batch, or when the
replication is set up again. The probe and the lead compare counts hour by
hour, and the probe sends again any hour the lead lacks. There is nothing
to set up.

- A missing hour is sent at the history copy's pace, only while nothing
  else waits. After three failed tries it is **unrepairable**, and is tried
  again once a day.
- The probe decides what is missing, never what the lead keeps. A probe
  that lost its data never makes the lead delete anything.
- Counts cannot see points the lead loses after an hour was verified, such
  as on a lead restored from an older backup.
- The first check takes a few hours on a Raspberry Pi, in the background.

`fleet status` on the probe shows `verified:` up to a time, and
`fleet nodes` on the lead has a `VERIFIED TO` column. The doctor's
`fleet-probe-verified` check on the probe warns about an hour missing for a
day, and `fleet-lead-role` on the lead lists such probes.

## Retention: what the lead keeps

The lead keeps every probe's copy forever, because
`FLEET_STORE_RETENTION_DAYS` is `0`. That costs about 1.7 GiB of disk per
probe per year, an order of magnitude measured at the normal 300-second
step. Each probe also keeps its own full history. For a small disk, set a
limit:

```bash
sudo smoking-pi config set FLEET_STORE_RETENTION_DAYS 730
```

!!! danger "The retention limit is the one thing in Fleet that deletes data"
    Setting it, or lowering it, deletes every probe's points older than
    that many days on the lead, and it cannot be undone. Nothing is deleted
    on any probe. Going back to `0` does not bring back what was deleted.

Revoking a probe, a probe leaving, and a probe deleting its own data
delete nothing on the lead.

## When a probe or the lead is offline

**The lead is away.** Each probe keeps measuring and queues what the lead
has not received, then sends it in order once the lead answers. The queue
holds 256 MiB (`FLEET_STORE_QUEUE_MB`, set on the lead), an estimated two
weeks. No queue has been run to its limit. After 10 minutes, the probe's
`fleet status` shows its link as `failing`, and it keeps trying.

**The queue is full.** The probe drops the newest points for the lead, and
keeps its own copy whole. `fleet status` shows `QUEUE FULL`. Once the lead
is back and the queue has emptied, the probe sends the missing hours again
([Verifying the lead's copy](#verifying-the-leads-copy)).

**A probe is away.** The lead shows it `silent` after 5 minutes, and its
doctor warns after 15. The probe sends what it queued when it comes back.

**A certificate expires while the lead is away.** A probe's certificate
lasts 90 days and renews by itself from day 60, so this takes a month
without the lead. The probe then stops sending. Run
`smoking-pi fleet leave --force` on it, then `smoking-pi fleet join` with a
new join string. On a light probe, run `smoking-pi role all` first, because
a light probe refuses `fleet leave`.

## A dedicated lead

A **dedicated lead** stores every probe's data, leads the fleet and shows
the Fleet views, and measures nothing. Use one when the lead should live
on a small server, a NAS that runs Docker, or a virtual machine, on arm64
or amd64, with a disk you trust more than an SD card. Keep the default when
the lead's own network is worth measuring.

### Making one

`192.168.1.10` stands for the address every probe can reach:

```bash
sudo smoking-pi install --edition pro --yes --role lead
sudo smoking-pi fleet init --url https://192.168.1.10:8443
```

To do both from your own machine, over SSH, see
[Install a dedicated lead over SSH](install-lead-over-ssh.md).

The role is set before the first start, so nothing that measures ever runs
on the host. On a Pi that is already installed, run
`sudo smoking-pi role lead` instead.

`role lead` sets `SMOKING_PI_ROLE=lead` and `FLEET_LEAD_MODE=dedicated`,
turns on `fleet-lead`, and removes every container that measures. Grafana
keeps the Fleet folder only, and opens on **Fleet – Nodes** at
`http://192.168.1.10:3000/`. Probes join as for any lead. The doctor skips
the checks of what the lead does not run, as "absent by design on a
dedicated lead".

**When the fleet already has a lead**, join the new machine as a
[standby](#a-second-lead). Do not run `fleet init` on it, which creates a
second fleet:

```bash
sudo smoking-pi install --edition pro --yes --role lead
sudo smoking-pi fleet lead join --url 192.168.1.20
```

### Turning a measuring lead into a dedicated one

On a host that has measured, `role lead` changes nothing until you add
`--stop-measuring`. Nothing is deleted. The measurements, targets and RRD
files stay in their volumes, only hidden while the host is a dedicated
lead. Dashboards or alert rules of yours on the PostgreSQL datasource stop
working. Two things are refused first:

- **The DNS observer.** If the router sends the house's DNS to this host,
  removing the observer takes the house offline. Run
  `sudo smoking-pi dns disable` first, and change the router as it says.
- **ClickHouse.** A lead keeps the fleet in InfluxDB.

If the lead measured as a probe of its own fleet, its node goes silent in
`fleet nodes`. `sudo smoking-pi fleet revoke NAME` marks it revoked.

### What a dedicated lead runs

| Runs | Does not run |
| --- | --- |
| `influxdb`, `grafana` (Fleet folder only) | `smokeping`, `netmeter`, `pathmeter`, `inference` |
| `fleet-lead`, `mdns` | `web-admin`, `config-manager`, `postgres` |
| | `mcp-server`, `alerter`, `dns-observer`, `fleet-agent` |

`docker-compose.role-lead.yml` keeps those services out whatever
`COMPOSE_PROFILES` says. Grafana on port 3000 is the lead's only page.
Commands that would measure are refused with what to do instead, such as
`enable mcp`, `dns enable`, `fleet join` and `disable fleet-lead`.
`config set` refuses `SMOKING_PI_ROLE` and any lead mode but `dedicated`.
`backup` covers InfluxDB, Grafana, the lead's state and the volumes a
converted host kept. `purge` deletes those kept volumes too.

**This lead sends no alerts**, and the commands that make one end by saying so.
A probe that keeps its store sends its own alerts, once
`smoking-pi enable alerts` turned them on there. Nothing alerts for a
[probe with no store](probe-no-store.md#who-alerts) under a dedicated lead, and
`fleet status` here names it under `NO ALERTS`.

On a converted host, the lead service's InfluxDB credential still reaches
the history the host kept, although Grafana no longer shows it.

A measuring Pi can be the dedicated lead's standby, and take the role if
the dedicated lead is lost ([A second lead](#a-second-lead)).

### Measuring again

```bash
sudo smoking-pi role all
```

SmokePing, the web admin and the local dashboards come back over the kept
data. The host still leads with lead mode `dedicated`, so its new
measurements stay out of the Fleet views until you run
`sudo smoking-pi config set FLEET_LEAD_MODE node`, then
`sudo smoking-pi fleet join --self`. `smoking-pi enable` lists the optional
services `role lead` turned off.

## A lead outside your home

A lead on a rented server or a hosted virtual machine usually has a public
address, with no home router in front of it.

!!! warning "Unless you choose, every port is open to the Internet"
    Docker publishes every port of the stack on every address of the host:
    the lead's port 8443, Grafana 3000, InfluxDB 8086, and the web admin
    8080 on a lead that measures. A ufw or firewalld rule does not close
    them, because Docker puts its own rules first.

Choose at install with `--listen`, before any port is published
([step by step](#setting-one-up-step-by-step)). Later, one command changes
the address they all listen on:

```bash
sudo smoking-pi fleet lead listen                # where they listen now, and whether that is public
sudo smoking-pi fleet lead listen tailscale      # this host's tailnet address only (recommended)
sudo smoking-pi fleet lead listen public         # only the lead's port, on this host's public address
sudo smoking-pi fleet lead listen 192.0.2.10     # one address this host holds
sudo smoking-pi fleet lead listen all            # every address, the default
```

It writes `SMOKING_PI_LISTEN_ADDRESS`, and with `public` also
`FLEET_LEAD_LISTEN_ADDRESS`. It then recreates what publishes ports. Each
port also stays on `127.0.0.1` for the host itself. On a lead that measures,
SmokePing's own page on port 80 does not follow the address. Allow it only
from your own addresses in the provider's firewall.

### Two ways to reach it

**Over Tailscale, recommended.** A lead that listens on its tailnet address
cannot be found from the Internet. Each probe needs Tailscale on its host,
signed in to the same tailnet. You install it there and on the lead, with one
exception: `smoking-pi cloud apply` installs Tailscale on
[the server that it creates](lead-on-hetzner.md#create-the-auth-key).

**On a public port.** Use `fleet lead listen public`. The lead's port is
then the only published port on the public address, and Grafana, InfluxDB
and the web admin listen on `127.0.0.1` only. On a
[dedicated lead](#a-dedicated-lead), it is the only port of the stack there.
On a lead that measures, SmokePing's page on port 80 is there too. The lead's
port accepts nothing without a join string or a fleet certificate, but anyone
can read its certificate, which names the fleet. To open Grafana and the web
admin, use an SSH tunnel. `sudo smoking-pi url` prints the command.

Links in alerts cannot open pages that listen on `127.0.0.1`. That is true of
this host's own alerts, and of the alerts of a
[light probe](#links-in-alerts) that would link to this lead's Grafana. For
links, put [a tunnel](cloudflare-tunnel-setup.md) in front of the pages, and
give its address with `smoking-pi links --tunnel` here, or
`smoking-pi links --lead-grafana` on the probe.

`public` is refused when the host's own interface holds no public address,
as behind a router or a provider that translates addresses. There, give the
host's private address, and let only port 8443 through the router or the
provider's firewall.

With `all`, or with the public address itself, Grafana and InfluxDB are on
the Internet too, and have only their logins. Allow only your own addresses
to ports 3000 and 8086 in the provider's firewall or the host's
`DOCKER-USER` chain ([public-address](doctor.md#public-address)).

### Setting one up, step by step

`smoking-pi fleet lead install`, run on your own machine, does these steps
over SSH and then checks which ports answer
([Install a dedicated lead over SSH](install-lead-over-ssh.md)). To do them on
the server itself:

Install Tailscale on the server and sign in first (`sudo tailscale up`).
`tailscale ip -4` prints its address, `100.64.0.7` below:

```bash
sudo smoking-pi install --edition pro --yes --role lead --listen tailscale
sudo smoking-pi fleet init --url https://100.64.0.7:8443
sudo smoking-pi fleet token --name Cabin
```

The first start is already a dedicated lead on that one address. No port is
published on the public address, and nothing measures. On a host with a
public address, `--role lead` without `--listen` is refused. To make this
host a standby of a fleet you already have, run
`sudo smoking-pi fleet lead join --url https://100.64.0.7:8443` instead of
`fleet init` ([A second lead](#a-second-lead)).

`--listen tailscale` and `fleet lead listen tailscale` refuse when
Tailscale is not installed, is logged out or stopped, or runs in userspace
networking. `fleet lead listen` also refuses an address that none of the
lead URLs (`FLEET_LEAD_URLS`) leads to. `--force` goes on anyway, for a lead
reached through a port forward.

On each probe, sign in to the tailnet, check that
`curl -sk -o /dev/null -w '%{http_code}\n' https://100.64.0.7:8443/fleet/root`
answers `200`, and run `sudo smoking-pi fleet join`.

### Moving an existing lead onto the tailnet

Each probe needs Tailscale before the third step:

```bash
sudo smoking-pi fleet lead addresses https://192.168.1.10:8443,https://100.64.0.7:8443
sudo smoking-pi fleet lead list                  # wait until every probe holds the new list
sudo smoking-pi fleet lead listen tailscale
sudo smoking-pi fleet lead addresses https://100.64.0.7:8443 --yes
```

To go back, run `fleet lead listen all` first, then `fleet lead addresses`.

### After a reboot

Docker starts before Tailscale has its address. On a package install, the
`smoking-pi` unit waits up to 300 seconds for the address
(`SMOKING_PI_LISTEN_WAIT` in `/etc/default/smoking-pi`), then recreates the
containers that publish on it. On an install from a clone, run
`sudo smoking-pi up` after each boot. If a container runs without its
ports, `smoking-pi doctor --live` names it, and `sudo smoking-pi up`
recreates it. `docker start`, `docker restart` and a plain
`docker compose up` bring such a container back with no port at all.

If the host leaves the tailnet and signs in again, it can get another
address, and the probes lose the lead. Give it its old address back in
Tailscale's admin console. Otherwise, set the new address on the lead with
`fleet lead addresses` and `fleet lead listen tailscale`, and on each probe
run `sudo smoking-pi config set FLEET_LEAD_URLS https://<new address>:8443`.

### Checking it

`sudo smoking-pi fleet lead listen` says where the ports listen.
`sudo smoking-pi doctor --live` shows `public-address` as `ok`, and its
`listen-address` check confirms every container
([listen-address](doctor.md#listen-address)). From outside the tailnet,
`curl -m 5 https://<public address>:8443/` fails to connect.

## A light probe

Once a probe sends everything to a lead, the lead already shows it. A
light probe gives up its own dashboards and keeps the measuring:

```bash
sudo smoking-pi role probe
```

It stops `grafana`, `mcp-server` and `inference`, and keeps every volume.
On one Raspberry Pi 4, `docker stats` showed about 183 MiB for Grafana,
57 MiB for the MCP server, and 460 MiB for inference when it is on.

The probe keeps SmokePing's graphs on port 80, the web admin on port 8080,
the alerts, the doctor, and its full history. Its dashboards are the lead's
[per-probe views](#one-probes-own-views-on-the-lead). When the lead is
elsewhere and the probe's internet is cut, no dashboard of the probe is
reachable until the cut ends, except SmokePing's graphs from inside the
house. If that matters more than the memory, keep the default role.

### Links in alerts

A light probe's alerts link to its view on the lead once you say where the
lead's Grafana is:

```bash
sudo smoking-pi links --lead-grafana http://192.0.2.20:3000
```

`sudo smoking-pi role probe --lead-grafana URL` does both in one step.
Without it, alerts carry no Grafana link.
`smoking-pi links --lead-grafana off` removes it. A lead that listens with
`fleet lead listen public` keeps its Grafana on `127.0.0.1`, so port 3000 on
its address opens nothing. Leave the link unset there, unless a tunnel or a
proxy gives that Grafana an address.

### What it needs

`role probe` changes nothing, and says why, unless the host is an enrolled
probe whose data reaches the lead, on InfluxDB, leading no fleet. It also
refuses while OpenClaw's agent push (`OPENCLAW_PUSH=agent`) uses the MCP
server. Run `smoking-pi openclaw --push message` first.

### On a light probe

`docker-compose.role-probe.yml` keeps the three services out whatever
`COMPOSE_PROFILES` says. `enable mcp`, `enable inference`, `connect`,
`up grafana`, `fleet leave` and `disable fleet` are refused and name
`smoking-pi role all`. `config set` refuses `OPENCLAW_PUSH=agent` and
`OPENCLAW_WEEKLY=agent`. The doctor's `light-probe` check warns when the
probe has not reached its lead for six hours. `upgrade`, `restart` and
`backup` keep the role.

### Going back

```bash
sudo smoking-pi role all
```

Grafana comes back over its kept volume. The MCP server and inference stay
off until `smoking-pi enable mcp` or `smoking-pi enable inference`. A light
probe becomes a lead in three steps: `role all`, then `fleet leave` if it
should stop being a probe, then `role lead`.

## A probe with no store

A light probe still runs InfluxDB, its largest memory user. A probe with
no store runs no database. Every point goes through a spool to the lead,
which keeps the history and alerts for it. It saves about 280 MiB more.

```bash
smoking-pi role probe --no-store     # and back: smoking-pi role probe --store
```

[A probe with no store](probe-no-store.md) has the details.

## A second lead

A **standby lead** is a second Pro Pi on InfluxDB that can take the lead
role. It holds its own signing certificate, signed by the fleet's root key,
and copies the active lead's records of the probes, the **registry**,
every 10 minutes. Every probe's list of lead addresses names it after the
active lead. It does not take over by itself, serve probes, or receive
their data. The standby can also be one of the fleet's probes, or
[a dedicated lead](#a-dedicated-lead) that measures nothing. For a dedicated
one, run `sudo smoking-pi role lead` before or after the steps below.

### Adding one

The standby needs an address every probe can reach, and must reach the
active lead's port.

1. On the active lead, print a lead join string. It works once, for an hour
   by default (`--ttl` up to 24 hours):

    ```bash
    sudo smoking-pi fleet lead token --name Staging
    ```

2. On the standby, with its own address, never the active lead's, and the
   name it gets in the fleet. Paste the string when asked:

    ```bash
    sudo smoking-pi fleet lead join --url 192.168.1.20 --name Staging
    ```

    It shows its lead id and key SHA-256, and waits up to 30 minutes
    (`--wait SECONDS`). If it stops, run it again. If the first request
    still waits there, the new run waits with it. On a host that is
    already a standby it finishes what is missing, and a used string will
    do. If the active lead refuses the string instead, the stopped join
    kept nothing and its string is spent. On the active lead, run
    `sudo smoking-pi fleet lead remove Staging` if `fleet lead list` names
    the new lead, then print a new string.

3. On the active lead, while the standby waits:

    ```bash
    sudo smoking-pi fleet lead approve Staging
    ```

    It shows the request. Compare its address, lead id and key SHA-256
    with the standby's screen, then type the standby's name. Approving
    gives that Pi the power to lead your probes. With the root key
    offline, add `--root-key FILE`, or `--root-key -` from a password
    manager ([The root key](#the-root-key)).

Within a few minutes every probe holds the new list.
`sudo smoking-pi fleet lead list` shows the leads and how many probes hold
the current list. The doctor on the standby warns when its last copy is
more than an hour old. On any lead it warns when the lead's signing
certificate has less than 90 days left.

### Naming a lead

A fleet's first lead has no name. Messages call it `lead` plus the first 8
characters of its id, and commands accept those 8 characters. On the active
lead:

```bash
sudo smoking-pi fleet lead name Production          # this lead
sudo smoking-pi fleet lead name Staging "Lab Pi"    # another lead
```

A name is 1 to 64 letters, digits, spaces and `. _ - ' ( )`, and no other
lead may have it. A name that starts with `-` goes after `--`. The active
lead's Fleet service restarts for a few seconds, and standbys take the name
within 10 minutes.

### A lead's addresses

On the active lead:

```bash
sudo smoking-pi fleet lead addresses Staging https://192.168.1.20:8443,https://100.64.0.20:8443
sudo smoking-pi fleet lead addresses https://192.168.1.10:8443,https://100.64.0.10:8443   # this lead
```

The list replaces the lead's addresses, so name every one it keeps. No
root key is needed. Dropping an address asks for the lead's name, or
`--yes`. Keep a dropped address reachable until every probe and standby
holds the new list, because one that was off knows only the old addresses.
To move an address between leads, drop it from the first, wait 10 minutes,
then give it to the other.

### What the standby keeps

Its `fleet-lead-state` volume holds its signing key, the fleet's root
certificate (never the root key), and its copy of the registry.
`smoking-pi backup` copies that volume, so keep a standby's backup as
private as the lead's.

### Removing it

```bash
sudo smoking-pi fleet lead remove Staging     # on the active lead
sudo smoking-pi fleet lead leave              # on the standby
```

Run both, in either order. `fleet lead leave` turns the standby's lead
service off and **deletes its `fleet-lead-state` volume**. A standby that
is also a probe goes on as a probe. `smoking-pi disable fleet-lead` only
stops the service, and the standby stays in the fleet's list.

## Moving the lead

With a standby, the lead role moves to it while the active lead is up. The
old lead retires. It keeps its probes' data up to the move and its signing
key, serves no probe, and tells late probes where the lead is. Nothing is
run on the probes.

Before you start, check that the standby's `fleet status` shows a `copy:`
taken minutes ago, and that the standby has disk for its probes' history.
A `FLEET_STORE_RETENTION_DAYS` set on the standby drops older copied
points there. Take a fresh backup of the standby
(`sudo smoking-pi backup`). What a
[probe with no store](#probes-with-no-store) measured so far does not
follow the role by itself. One command
[brings it over](#bringing-the-history-over), before or after the move.

### The move

On the standby:

```bash
sudo smoking-pi fleet lead promote
```

Type `promote` when asked. For a few seconds no lead serves, and probes
queue. Then each probe takes the new list at its next report, renews its
certificate from the new lead, and sends its data there. Each probe also
copies its history to the new lead at 64 KiB/s, about 40 to 55 minutes per
month of history. The old lead's views stay as they were.

Keep the old lead's Fleet service running until `fleet lead list` on the
new lead shows every probe on the new list.

### Probes with no store

A [probe with no store](probe-no-store.md) sends each point once, to the
lead of that moment, and keeps none. **What it measured before the move is
only on the old lead, until you
[bring it over](#bringing-the-history-over).** New measurements, and what
still waited in its spool, go to the new lead.

`fleet lead promote` names these probes before it changes anything:

```text
RISK: 1 probe(s) keep no measurements of their own: Cabin (6f1c2a3b). What they sent to Home at https://192.168.1.10:8443 is only there, unless this Pi copied it: this Pi gets what they measure from the move on. While that lead answers, 'smoking-pi fleet lead copy-history' here brings the rest, before or after the move. Nothing is deleted: keep that lead's InfluxDB and its disk until that copy is done.
Type the word (promote) to go ahead: promote
Type 'accept the risk' to go ahead despite the RISK lines above: accept the risk
```

In a script, `--yes` alone is refused and changes nothing. Add
`--accept-risk`. A `NOTE:` line means that the old lead could not tell, or
that it already handed over. It asks for nothing more.

After the move, `fleet nodes`, **Fleet – Nodes** and `fleet status` on the
new lead say from when it has that probe. The copy is verified from that
time, never from before. The time is the probe's first report to the new
lead, so slightly older points from its spool can be there too.

- **Until you bring the history over**, it is in the old lead's Grafana.
  Keep that lead's InfluxDB and its disk, and back it up. Do not run
  `fleet delete-data` there for such a probe. The command says when it
  would delete the only copy.
- **Moving back** shows the older history again. What the probe measured in
  between is on the other lead, and the row says `lacks DATE to DATE` until
  you bring that over too.
- **A probe that has its store again**
  ([Coming back](probe-no-store.md#coming-back)) is not named. The weeks it
  kept nothing are only on the lead that led then, and no line says so.
  Bringing the history over covers them too, also when that probe is now the
  lead ([This Pi's own weeks](#this-pis-own-weeks)).
- **A probe that left before the move** is named once it joins the fleet
  again, unless its history was brought over before that.

### Bringing the history over

`fleet lead copy-history` copies to this lead what another lead holds of the
fleet. It covers every probe, those that left or were revoked, and the
fleet's own records. It does not copy the other lead's own measurements
([The old lead's own probe](#the-old-leads-own-probe)).

On the new lead:

```bash
sudo smoking-pi fleet lead copy-history
```

The first run stops, because no lead may read another one's history until a
person says so on that lead. It prints the command to run there:

```text
Home does not let this lead read its history. On Home, run:
  sudo smoking-pi fleet lead share-history --with 1c52…:9f3a…
```

Run that command on the old lead. It shows the new lead's name, id and key.
Compare the id and the key with the ones on the new lead before you say yes,
because you open the measurements of every probe to whoever holds that key.

Then run the copy on the new lead again:

```bash
sudo smoking-pi fleet lead copy-history
sudo smoking-pi fleet lead copy-history --status    # hours done, pending, failed, gone
```

```text
Home lets this lead read its history: id 1c52…, key SHA-256 9f3a….
Copying from Home: up to 1.7 GiB, with 40.2 GiB free here. A run that is stopped goes on from where it was.
Cabin: 8760 hours, 2026-01-31 05:00 to 2027-01-31 05:00
Cabin: 65 of 8760 hours, about 134 min left
```

A run that can start ends with one of these lines, and its exit code follows it:

| The last line | Exit code | What it means |
| --- | --- | --- |
| `Done: …` | 0 | No lead that led before has anything left to copy. |
| `Done, except what this bucket's retention refuses: …` | 0 | The same, but some of this Pi's own hours are older than `INFLUX_BUCKET` keeps. They exist only on the old lead's disk ([This Pi's own weeks](#this-pis-own-weeks)). |
| `Done for now: …` | 0 | This Pi does not lead yet. Run the command again when it does. |
| `NOT DONE: …` | 1 | It counts the leads that are not finished, and names them. |

A run can also stop before it has a verdict. It then prints only the reason, with
exit code 1. That is so when this Pi keeps its history in ClickHouse, when its
InfluxDB is not ready or fails during the run, when another copy is running, and
when `--from` names a lead that is not on the list or never led. Ctrl-C stops it
with exit code 130. What was copied stays in each case.

Above `NOT DONE`, each of those leads has a `NOT FINISHED` line with the reason
and the command to run:

```text
NOT FINISHED: Second. It led this fleet, and no run asked it what it holds. It can have hours that are nowhere else, also of this Pi's own measurements.
Keep its data, and run here:
  sudo smoking-pi fleet lead copy-history --from Second
If its disk is gone, take it off the lead list:
  sudo smoking-pi fleet lead remove Second
NOT DONE: 1 lead is not finished (Second). What to run for each is above.
```

It copies one hour at a time and reads each hour back on this lead. A year of
a probe can take hours, so run it in a session that stays open, such as
`tmux`. You can stop it, or lose the connection, at any point. Run it again
and it goes on from the hours it has.

- **Before or after the move.** On a standby it copies up to the last full
  hour. Run it again after the move. It copies what came since, and counts
  the earlier hours on the old lead once more.
- **More than one old lead.** When the role went from Home to a second lead
  and then to this Pi, each of the two holds its own part. Every run names the
  leads that are left, with the command for each, and ends with `NOT DONE`.
  Until you ran it for all of them, `fleet nodes` keeps naming the period of the
  one that is left, and the command says that it `stays on record as missing`.
- **An old lead whose disk is gone** has nothing to copy. Take it off the lead
  list with `sudo smoking-pi fleet lead remove NAME`, and it counts as finished.
  The command says `REMOVED` when that lead was not compared before. When no old
  lead is on the list, it says `Done: there is no lead left to copy from`.
- **Two leads with one name**, such as a Pi that you installed again: the command
  adds the start of the lead's id to the name, and uses that id in the commands
  that it prints.
- **On a standby, from a lead that no longer leads.** That part comes over
  now. When this Pi has the lead role, run the command once more, so that it
  records whose history is here.
- **When it says `Done:`** after the move, `fleet nodes` and `fleet status`
  no longer name the periods that are here. A probe that has not reported
  since the move is listed. Run the command again after its next report.
  That run also works when the old lead is off or no longer shares. It
  counts here what was copied, and closes nothing that is gone.
- **What stays on record**: a period goes only when its points are here and
  the lead that sent them counted them again after the move. The command
  prints each period that stays, with the reason:
    - `no lead that was copied from says that it held this time`: copy from
      the other lead that led then. If the probe's data was deleted there,
      nothing brings it back.
    - `hours of it were not copied, or were deleted`: see the next two
      points.
    - `no lead that was copied from has a point of it`: no point for more
      than an hour. The probe was off, or its points were lost. The leads
      cannot tell which, so an outage of the probe stays on record too.
- **An hour that did not arrive whole** keeps its lead in `NOT FINISHED`, which
  counts these hours and gives the reason. Another run tries them again. Until
  then, keep that lead's data.
- **`DELETED on Home`** counts the hours that the old lead deleted before
  they were copied and counted again there. Its
  `FLEET_STORE_RETENTION_DAYS` or `fleet delete-data` did that. `--status`
  lists them as gone. They hold nothing up, and `fleet nodes` goes on naming
  that period.
- **It refuses before it writes** when `FLEET_STORE_RETENTION_DAYS` here
  would delete part of the copy, or when the copy could leave less than
  1 GiB free on this disk. The reason is in the `NOT FINISHED` line.
- **Nothing is deleted** on either lead. If you deleted a probe's data here
  and run it again, that data comes back.
- **Do it before `fleet lead remove`** of the old lead. The command asks
  only a lead that is still in the fleet's list of leads.
- **One lead at a time, for 7 days.** After that the old lead stops
  answering this one, and so it does when you name another lead there. The
  copy then stops and prints the command again. What it copied stays.
- **`smoking-pi fleet status` on the old lead** says who may read its
  history, and until when.
- **`--from LEAD`** names the lead to copy from. Without it, that is the
  active lead, or the lead this one took the role from. When that one was
  removed, it is another lead that led.

#### This Pi's own weeks

A new lead that was a probe of the old one has its own measurements in its own
InfluxDB. The old lead has a copy of them. When this Pi ran
[with no store](probe-no-store.md) for some weeks, that copy is the only one of
those weeks. On the active lead, `copy-history` compares the two copies hour by
hour and value by value. It writes to this Pi's own InfluxDB (`INFLUX_BUCKET`)
only the values that it lacks:

```text
This Pi's own measurements: 1344 hours that its own InfluxDB did not have whole were copied from Home and read back here.
```

A later run says the same number, with `by earlier runs`.

- **When this Pi lacked nothing**, the command says `Not copied: this Pi's own
  measurements, which are in its own InfluxDB`. The first run still reads each
  hour from the old lead, which takes about as long as the history of one more
  probe. The command says how far it is, and a later run does not read them
  again.
- **On a standby** it compares and writes none of them, and says that they
  `wait until this Pi leads`. What a standby writes to its own InfluxDB also goes
  to the active lead, and weeks of it could fill that queue. Run the command
  again after the move.
- **Where you see them.** A lead that measures shows them on its own dashboards,
  and in the Fleet folder with `FLEET_LEAD_MODE=node`. A
  [dedicated lead](#a-dedicated-lead) keeps them in `INFLUX_BUCKET`, and its
  Grafana does not show that bucket. After `smoking-pi role all` its own
  dashboards show them.
- **A value that this Pi has stays as it is.** What the
  [inference service](inference.md) found and later withdrew here does not come
  back either.
- **The size that the command shows first** does not count these hours. It
  stops when less than 1 GiB is free here, as for any probe.
- **Every lead that led is asked once**, also one that never had anything of this
  Pi, and one that is a standby again. Until then it is in `NOT FINISHED`. A lead
  that led again since the last run is asked again. If it no longer lets this
  lead read, the line has the `share-history` command to run there.
- **When `INFLUX_BUCKET` has a retention** that somebody set by hand, InfluxDB
  refuses the hours that are older. The command does not change the retention.
  Each run says `NOT KEPT`, with the number of hours, the bucket, and how long it
  keeps points. Those hours exist only on the old lead's disk, so keep it or a
  backup of it if they matter. They do not hold the command up, and the last line
  is then `Done, except what this bucket's retention refuses:`. `--status` counts
  them as failed. If you raise the retention, another run brings the hours that
  now fit. The old lead has to share its history again for that run, if you
  stopped it or its 7 days are over. No run can bring them from a lead that you
  removed, and `NOT KEPT` says so.
- **Which leads it can name.** This Pi knows of a
  lead that is a standby again only if one of the two took the role from the
  other, or if a lead that it copied from did. Take a role that went from Home
  to Second and then to this Pi, with Home a standby again. If you remove Second
  before this Pi copied from it, nothing here says that Home led. The command
  then says `Done: there is no lead left to copy from`, and Home can still hold
  hours. Run it once with `--from Home` in that case.

When the command says that the old lead does not need to share its history
any more, take the permission back there:

```bash
sudo smoking-pi fleet lead share-history --stop
```

### If it stops half-way

`fleet lead promote` is safe to run again. Run it again on the same Pi
until it says this Pi leads. If the standby is lost right after the old
lead handed over, restore the standby's backup on a Pi at the same address
(`sudo smoking-pi restore DIR`) and run `fleet lead promote` there. Without
that backup, take the role back on the retired lead with
`sudo smoking-pi fleet lead promote --old-lead-gone`.

### The old lead's own probe

A measuring lead's own data follows the move only if its agent is in the
fleet and running. The `enrolled:` line of `smoking-pi fleet status` on that
lead says what to do:

- **`yes, fleet …`**: nothing. The agent follows the lead role by itself.
- **`yes, fleet …, but the certificate expired`**: run
  `sudo smoking-pi fleet leave --force`. Then join again, as for `no`.
- **`no`**, or **`no, or its agent is off: its own measurements would not
  follow the lead role`**: before the move, run
  `sudo smoking-pi fleet join --self`. After the move, run
  `sudo smoking-pi fleet token --name "Home"` on the new lead, then
  `sudo smoking-pi fleet join` on the old one.
- **`no, or its agent is off: this host is not the fleet's active lead`**,
  after the move or on a standby: what it measures reaches the active lead only
  through its agent. Run `sudo smoking-pi enable fleet` and look at the line
  again. If it then says `no`, join as above.
- **`not known (the fleet agent is off)`**: run `sudo smoking-pi enable fleet`
  and look at the line again.
- **`not needed`**: this host measures nothing, or you set
  `FLEET_LEAD_MODE=dedicated` to keep its measurements out of the fleet. On the
  active lead, `not needed (this host is the lead)`.
- **`not known: this host's lead service does not say now`**: the lead service is
  not running, or has no fleet yet. Look at the line again when it runs.
- **Any other `not known`**, **`not as this node`** or **`revoked`**: the
  line names the step or the page to read. Look at the line again after that.

The history it copies starts `FLEET_STORE_SEED_DAYS` before its agent joined.
Everything older stays only on the old lead, and `fleet lead copy-history`
does not copy it. Keep that machine's disk or a backup if it matters.

### Moving back

Run `sudo smoking-pi fleet lead promote` on the retired lead. No root key
is needed, because a retired lead keeps its signing key. So a retired lead
keeps the power to lead. Before you give the old Pi away, run
`sudo smoking-pi fleet lead remove NAME` on the active lead.

### What stays on a retired lead

Its keys, its records and its probes' data up to the move all stay.
Commands that change the fleet are refused there and name the active lead.
`fleet delete-data NAME` there deletes its copy of one probe. For a
[probe with no store](#probes-with-no-store), that is the only copy until
you [bring it over](#bringing-the-history-over).
`smoking-pi disable fleet-lead` stops its service and keeps its state.
Stop that service before you take a retired lead back to v2.59.0 or older,
which do not know a lead can retire.

## When the lead is lost

Lost means gone for good: a dead SD card with no backup, a stolen Pi. A
lead that is restarting, upgrading or cut off for an afternoon is not lost.
Wait for it. Probes queue about two weeks of data.

| The active lead | The other lead | What to do |
| --- | --- | --- |
| answers | any | Nothing to recover. Use [Moving the lead](#moving-the-lead) to change leads. |
| silent for less than an hour | any | Wait. |
| gone for good | a standby | On the standby: `sudo smoking-pi fleet lead promote --old-lead-gone` |
| gone for good | the retired lead it took over from | On the retired lead: the same command |
| gone for good | none | Restore the lead's backup. There is no command. |

**Without another lead**, put a Pi at the lost lead's address with the
package installed, and run `sudo smoking-pi restore DIR` with the lead's
backup. On a Pi where `smoking-pi install` already ran, add `--force`, or
`restore` keeps that Pi's own env file. See also
[A lead restored from an older backup](#a-lead-restored-from-an-older-backup).

### Taking the role without the old lead

**Check from a probe first.** If the two leads cannot reach each other
while probes still reach the old lead, the old lead is alive, and taking
the role makes two leads. Run `smoking-pi fleet status` on a probe. If it
still reaches the old lead, stop here.

On the standby, or the retired lead:

```bash
sudo smoking-pi fleet lead promote --old-lead-gone
```

It tries every address of the active lead, 5 seconds each, and asks the
other leads whether one already took the role.

- If an address answers as a lead of this fleet, it refuses.
- If nothing accepts a connection, it goes on. A timeout gets a `NOTE:`
  line, because a firewall dropping packets looks like a Pi that is off.
  If the old lead may still run behind one, unplug it.
- If something else answers, nothing can be told, or the records are more
  than an hour old, it prints a `RISK:` line.

It says what it would lead from and what is lost. Type the fleet's name,
and `accept the risk` after a `RISK:` line. In a script, use
`--fleet-name "Home fleet"` and `--accept-risk`. `--yes` does not apply.
No root key is needed, and nothing is deleted on any Pi. Each probe then
fails to reach the old lead, tries this Pi from the list it holds, renews
its certificate here, and sends what it queued.

### What is and is not recovered

The standby leads from its last copy, at most 10 minutes old while its
copies worked. What the old lead did after that copy:

| What | After `--old-lead-gone` |
| --- | --- |
| Probes renewed after the copy | Adopted within 90 days, shown `active, adopted`. |
| Probes that joined after the copy | Refused. On each: `sudo smoking-pi fleet leave --force`, then join again. |
| Probes revoked after the copy | Active again. **Revoke them again.** |
| Names, sites and labels | As they were in the copy. |
| A standby waiting for approval | Lost. Join it again. |
| The old lead's own measurements | Gone with its disk. |
| What a [probe with no store](#probes-with-no-store) sent to the old lead | Only on its disk, or in its last backup. A `NOTE:` line names these probes. |

If the old lead comes back, it reports the revocations made on it, and the
new lead does not apply them by itself. `fleet nodes`, `fleet status` and
the doctor list the `sudo smoking-pi fleet revoke …` lines to run. The full
adoption rules are in the [Fleet reference](fleet-reference.md).

**If the old lead is not coming back, take it out** with
`sudo smoking-pi fleet lead remove NAME` on the new lead. Until then its
signing key is still trusted, and whoever holds its disk could use it.

### If the old lead comes back

The old lead steps down by itself. At start, and every minute while it
serves, it asks the other leads who leads, and stops serving once one says
it took the role. Its `fleet status` and the doctor say "stepped down".
Anything a probe sent it in the seconds before is still on that probe, and
comes back with the history copy. What a
[probe with no store](#probes-with-no-store) sent it is only there, so
[bring it over](#bringing-the-history-over). Then, on the active lead,
choose:

```bash
sudo smoking-pi fleet lead standby Home    # a standby again
sudo smoking-pi fleet lead remove Home     # out of the fleet for good
```

To move the role back to it later, use [Moving back](#moving-back).

The new lead publishes its list above the old lead's by itself, up to 8
versions above. If its records missed more lead list changes than that,
some probes keep the old lead's list. Their data still arrives, and
`fleet status` on the new lead says "N probe(s) hold a newer one". Run
`sudo smoking-pi fleet lead catch-up` there.

`fleet lead leave` does not delete the fleet's first lead, or a standby
that once led. Stop such a lead with `sudo smoking-pi disable fleet-lead`,
which keeps everything. To delete a standby that once led, run
`sudo smoking-pi fleet lead remove NAME` on the active lead first. Wait for
its `fleet status` to say `removed lead`, up to 10 minutes or at once after
`sudo smoking-pi restart fleet-lead`, then run `fleet lead leave`.

### The doctor's part

- **On a standby**, after an hour and six failed copies in a row, the
  doctor names `fleet lead promote --old-lead-gone`.
- **On a lead that took the role without the old one**, it warns until the
  old lead stepped down or was removed, lists the adopted probes, and gives
  the `fleet revoke` lines for revocations the old lead reported.
- **On a lead that stepped down**, it names `fleet lead standby` and
  `fleet lead remove`, to run on the active lead.

## Security in plain words

The fleet has its own certificate authority. A probe checks the lead
against the fingerprint in its join string before it sends anything. Each
probe makes its own private key, which never leaves it, and gets a 90-day
certificate that renews by itself. Every later connection is mutual TLS. A
probe can write only into its own bucket on the lead, and talks only to a
lead its list of lead addresses names, so a machine that takes over a
lead's address is refused. The lead never connects to a probe, and cannot
change what it measures, its settings or its software.

What to protect:

- **The lead.** Its Fleet service can read, change and delete every bucket
  in the lead's InfluxDB. If you think it was taken over, run
  `sudo smoking-pi fleet lead credential --rotate`
  ([Who holds which credential](fleet-reference.md#who-holds-which-credential)).
- **The lead's Grafana**, which shows every probe and where it is.
- **Backups.** A probe's backup holds its private key. Keep backups as
  private as the env file they contain.
- **Standbys and retired leads.** Each can take the lead role while it is
  in the roster. Run `smoking-pi fleet lead remove NAME` on the active lead
  before one leaves your hands. A standby removed while it was off keeps
  its key until you run `sudo smoking-pi fleet lead leave` on it.

### The root key

The root key could create a whole new set of leads. The lead needs it only
to approve a second lead. Take it off the lead once the fleet is set up.
`smoking-pi fleet ca status` says where it is.

**To a file**, such as a USB stick plugged into the lead:

```bash
sudo smoking-pi fleet ca offline-root /media/usb/fleet-root-key.pem
```

It refuses a tmpfs such as `/tmp`, `/dev/shm` or `/run`, writes the key
with mode 0600, has the lead check the copy, and only then deletes the key
from the lead. The file is then the only copy.
`sudo smoking-pi fleet ca restore-root FILE` puts it back.

**To a password manager**, in two steps. `fleet ca export-root` writes the
key to a pipe and leaves it on the lead. It refuses a terminal, and needs
the lead service running. `fleet ca remove-root -` reads the stored copy
back, and deletes the lead's key only if the copy is exactly that key. With
1Password's `op` on your computer and the lead reachable as `ssh lead`:

```bash
# The vault to keep it in: one of YOUR vaults, by its name ('op vault list'
# shows them; the names differ between accounts).
VAULT="YOUR-VAULT"

# 1. Store it: the key goes from the lead, through SSH, into 1Password.
ssh lead 'sudo smoking-pi fleet ca export-root' \
  | op document create - --title "Smoking Pi fleet root key" --file-name fleet-root-key.pem --vault "$VAULT"

# 2. Check the stored copy and take the key off the lead: 1Password prints
#    what it stored, the lead compares it with its own key.
op document get "Smoking Pi fleet root key" --vault "$VAULT" \
  | ssh lead 'sudo smoking-pi fleet ca remove-root -'
```

- **Type each whole line, pipe included, before you press Enter.** Without
  the `| op …` part, step 1 prints the key on your screen. Close that
  terminal and clear its scrollback.
- Keep one item with that title, or `op document get` prints neither.
- If step 2 refuses, the key stays on the lead. Delete the bad item and
  store the key again.
- If your sudo asks for a password, these lines fail with
  `sudo: a terminal is required to read the password`. Do not add `-t` to
  ssh, and do not write a sudoers rule for `smoking-pi`. Use `offline-root`
  to a file instead.

Never send the key by email or chat, or leave a copy in a file. Later, with
the key in 1Password:

```bash
# Approve a standby lead (on the active lead): look first. It shows the
# request and the exact --confirm value for the line after.
ssh lead 'sudo smoking-pi fleet lead approve Staging'
# Compare the id and key SHA-256 it shows with the new lead's screen, then
# sign, saying what you compared (LEAD_ID:KEY_SHA256, as it was shown):
op document get "Smoking Pi fleet root key" --vault "$VAULT" \
  | ssh lead 'sudo smoking-pi fleet lead approve Staging --root-key - --confirm 1d2c3b4a-…:9f3e…'

# Put the key back on a lead (refused on a standby).
op document get "Smoking Pi fleet root key" --vault "$VAULT" \
  | ssh lead 'sudo smoking-pi fleet ca restore-root -'
```

With `--root-key -`, `--yes` is not accepted. If the request changed since
you looked, nothing is signed. After a move, the root key stays where it
was, so take it offline on the retired lead as on any lead.

### Two installations, one node id

Each installation has a node id in its env file (`FLEET_NODE_ID`), which
`config set` refuses to change. A backup restored onto a second machine
while the first runs gives two installations one id. The lead marks the
probe `conflict` and refuses both (`duplicate_node`). To resolve it:

1. On the lead, revoke the probe.
2. On the installation you keep, run `smoking-pi fleet leave --force`, then
   `smoking-pi fleet join` with a new join string.
3. Give the other one a new install before it joins.

`identity_mismatch` (the env file's id is not the enrolled one) and
`state_corrupt` (an unreadable enrollment file) need
`smoking-pi fleet leave --force`, then a new join.

### Where the secrets live

| Secret | Where |
| --- | --- |
| Join strings | Nowhere. Read from the terminal or stdin, sent once. |
| A probe's private key and write key | The probe's `fleet-agent-state` volume, mode 0600 |
| The root key | The first lead's `fleet-lead-state` volume, until you take it offline |
| Each lead's own keys | That lead's `fleet-lead-state` volume, mode 0600 |
| `INFLUX_TOKEN`, `FLEET_LEAD_INFLUX_TOKEN` | The env file, written by `smoking-pi` |

None of them appears in arguments, logs or `fleet status`. The
[reference](fleet-reference.md#secrets-in-detail) has the paths.

## Troubleshooting

Start with `smoking-pi fleet status` on the probe, and with
`smoking-pi fleet status` and `smoking-pi fleet nodes` on the lead.

### The doctor's Fleet warnings

`smoking-pi doctor --live` on the lead runs every Fleet dashboard query
([doctor](doctor.md)). "No node with data on this lead yet" is expected on
a new lead. "No recent data from" a probe means that probe is off or cannot
reach the lead ([A probe went silent](#a-probe-went-silent)). Any other
Fleet dashboard error is a real failure. `fleet-lead-credential` warns
while the lead service runs on InfluxDB's operator token, and
`sudo smoking-pi fleet lead credential` fixes it.

The `fleet-lead-role` check:

| It says | What to do |
| --- | --- |
| `probe(s) hold a lead list newer than this lead's` | See [A lead restored from an older backup](#a-lead-restored-from-an-older-backup). |
| `the lead this one replaced (…) is still publishing lead lists` | See [Two leads serve](#two-leads-serve). |
| `probe(s) hold another lead's lead list at this lead's own epoch` | Clears within 10 minutes after a takeover. Otherwise run `fleet lead list` on each lead. |
| `probe … claimed this lead's own lead list at epoch …, far above` | Revoke that probe if you do not trust it. Clears after a day. |
| `this lead was replaced` | Drop it: `fleet lead remove NAME` on the active lead, `disable fleet-lead` here. Keep it: `smoking-pi up` here, `fleet lead standby NAME` there. |
| `this lead stepped down` | On the active lead: `fleet lead standby NAME` or `fleet lead remove NAME`. |
| `a lead that stepped down to this one had what this lead does not` | Run the commands `fleet status` lists, then `fleet lead dismiss-differences`. |
| `this lead took the role without the old lead …` | Nothing while it is off. Gone for good: `fleet lead remove NAME`. Serving: [Two leads serve](#two-leads-serve). |
| `the active lead said this lead was removed from the fleet` | `sudo smoking-pi fleet lead leave` here. |
| `the active lead has not answered this standby for over 60 minutes` | Gone for good: [When the lead is lost](#when-the-lead-is-lost). |
| `this lead is missing from its own fleet's lead roster` | Restore this lead's own backup. |
| `this lead's signing certificate expires at …` | No command renews it yet ([Planned, not built](#planned-not-built)). |

On a probe, `fleet-probe-verified` warns about hours missing on the lead.
Fix a stuck queue first ([A probe sends nothing](#a-probe-sends-nothing)).
`fleet-probe-renewal` warns when the certificate is not renewing. Search
`smoking-pi logs fleet-agent` for the error id it names. Once the
certificate expired, run `fleet leave --force` and join again. On the lead,
`fleet-node-certificates` lists probes with under 14 days left.

### Two leads serve

Two Pis can both act as the lead after `--old-lead-gone` while the old lead
was not gone. `fleet status` on a lead says `TWO LEADS:`, and the doctor
fails with "the lead this one replaced is still publishing lead lists".
When each lead keeps its own probes, the only sign is the warning that the
old lead "has not said it stepped down" while you know it runs.

**What resolves by itself.** When each lead lists the other as retired, the
lead whose term began at the higher lead list version keeps the role, and
the other steps down within a minute. At equal versions, the lower lead id
steps down, so check which lead kept the role and use the planned move if
it is the wrong one. What the other lead had and this one lacks shows under
`DIFFERS:` in `fleet status`, each line with its command, never applied by
itself. A probe enrolled on the other lead joins again. A probe revoked
there needs `sudo smoking-pi fleet revoke PROBE`.
`sudo smoking-pi fleet lead dismiss-differences [LEAD]` drops the rest.

**What needs you.** It does not resolve by itself when either lead runs
v2.60.0 or older, or began its term on one; when the lead that should step
down cannot reach the other; when one list is more than 8 versions above
the other; or when the lead that should step down still waits for the
other. `TWO LEADS:` then gives the reason. Then:

1. If one probe alone reports the other lead's list while that lead's Pi is
   verifiably off, revoke that probe (`sudo smoking-pi fleet revoke PROBE`)
   and look at it. That is not two leads.
2. Choose the lead to keep, most often the one most probes report to.
   Compare `smoking-pi fleet nodes` on both, and note every probe that
   joined or was revoked on the other.
3. On the other Pi: `sudo smoking-pi disable fleet-lead`. Its probes move
   to the next lead in their list.
4. On the lead you keep: `sudo smoking-pi fleet lead remove OTHER`.
5. If `fleet status` there says "N probe(s) hold a newer one", run
   `sudo smoking-pi fleet lead catch-up`.
6. Revoke again every probe revoked on the other lead. A probe the kept
   lead cannot accept says so, and joins again.

Data a probe sent to the other lead stays on that Pi.

### A lead restored from an older backup

A probe never takes a lead list older than the one it holds. A lead
restored from an older backup publishes an older epoch, and republishes
above its probes by itself when the gap is 64 versions or less. When the
gap is larger, or probes run v2.58.0 or older, the doctor warns. Check that
this is the fleet's lead and that the probes are yours, then run on it:

```bash
sudo smoking-pi fleet lead catch-up
```

It asks you to type the new epoch (`--yes` skips that), and refuses on a
lead that does not serve. Never run it on two serving leads in turn.

### A probe went silent

On the probe, run `smoking-pi fleet status` and read the `failing:` line.
If the probe cannot reach the lead, check the address and port
([Reaching the lead](#reaching-the-lead)) and the lead's firewall. If it is
refused, read the `refused:` line or the agent's state
([What `fleet status` shows on a probe](#what-fleet-status-shows-on-a-probe)).
Only the lead the probe's list names as current can stop it.

### A probe sends nothing

A probe can report in and still send nothing new, because its data waits
in its queue. Nothing is lost while the queue has room. The probe's
`fleet status` shows `STALLED: nothing has reached the lead since …` after
10 minutes, and its doctor warns (`fleet-probe-sending`). After 30 minutes
the lead shows `no new data`, and its doctor warns too.

Read the `last error:` line in the probe's `fleet status`. On a probe older
than v2.59.0, `EOF`, `broken pipe` or `use of closed network connection`
with a `saturated:` line is a known bug: run `smoking-pi upgrade`. Other
errors have the causes of [A probe went silent](#a-probe-went-silent). Once
fixed, the queue drains within minutes, oldest first.

### What `fleet status` shows on a probe

| You see | What to do |
| --- | --- |
| `agent: stopped` | The current lead said stop. It retries after 6 hours or a restart. |
| `agent: revoked` | `smoking-pi fleet leave`, and a new join string to come back. |
| `agent: cert_expired` | `smoking-pi fleet leave --force`, then a new join. |
| `agent: state_corrupt`, `identity_mismatch` | See [Two installations, one node id](#two-installations-one-node-id). |
| `store: none named by the lead yet` | The lead's InfluxDB is away, or the lead runs ClickHouse. |
| `data error: … refused INFLUX_TOKEN (401)` | Run `smoking-pi doctor`. |
| `unreachable:`, or a queue with `none (the store cannot be reached)` | See [Reaching the lead](#reaching-the-lead). |
| `STALLED:` | See [A probe sends nothing](#a-probe-sends-nothing). |
| `failing: … presented a certificate the lead list does not name` | Something else answers at a lead's address. Give the lead its address back. |
| `refused:` | The lead refuses writes, with a code. `recovered` means it is over. |
| `token:` | Usually nothing. A new write key comes within 15 minutes. |
| `rejected:`, `turned away:` | Report it, with the error id from `smoking-pi logs fleet-agent`. `turned away:` blocks the queue. |
| `saturated:`, `cut:` | A few after an outage are normal. Steadily rising: report it. |
| `busy:`, `data: not sent: … ClickHouse` | Nothing. |
| `QUEUE FULL` | Fix the link. The missing hours are sent once the queue empties. |
| seed `failed` | Search `smoking-pi logs fleet-agent` for the error id. |

The reference has
[what happens to a write the lead does not take](fleet-reference.md#what-happens-to-a-write-the-lead-does-not-take).

### On the lead

| You see | What to do |
| --- | --- |
| **Directory written** orange or red, or `lead: not running` | `smoking-pi up`, then `smoking-pi logs fleet-lead`. |
| `directory: … failing` | Search `smoking-pi logs fleet-lead` for the error id. |
| `store: unreachable` | The lead's InfluxDB is away. It recovers by itself. |
| `fleet token` says `the lead is off` | `smoking-pi enable fleet-lead`. |
| The **Fleet** folder stays after `disable fleet-lead` | It holds dashboards of yours. Move them, then delete it. |
| `lead list:  REPLACED: …` | See [The doctor's Fleet warnings](#the-doctors-fleet-warnings). |
| `no data: NAME reports in, but nothing new …` | See [A probe sends nothing](#a-probe-sends-nothing). |
| `problems: FLEET_LEAD_URLS names … another lead` | Run the `fleet lead addresses` line it names. On a standby or a retired lead, run `sudo smoking-pi config set FLEET_LEAD_URLS <its own addresses>`. |

## Settings

Most are in the env file's `## Fleet` section, changed with
`smoking-pi config set`. `SMOKING_PI_ROLE` is in `## Role` and
`SMOKING_PI_LISTEN_ADDRESS` and `FLEET_LEAD_LISTEN_ADDRESS` in
`## Published ports`, and only their own commands change them.
`smoking-pi config describe KEY` explains each.

| Setting | Default | Where | Meaning |
| --- | --- | --- | --- |
| `FLEET_NODE_ID` | created once | every Pi | This installation's id. Never set by hand. |
| `FLEET_NODE_NAME` | `node-<first 8 of the id>` | every Pi | The name it proposes. |
| `FLEET_SITE_NAME` | `default` | every Pi | The site it proposes. |
| `FLEET_LEAD_URLS` | empty | every Pi | On a probe, its leads. On a lead, its own addresses. |
| `SMOKING_PI_ROLE` | `all` | every Pi | `all`, `lead` or `probe`. Set by `smoking-pi role` or `install --role lead`. |
| `FLEET_LEAD_MODE` | `node` | lead | `node` puts the lead's own data in the Fleet views. |
| `FLEET_LEAD_GRAFANA_URL` | empty | light probe | The lead's Grafana for alert links. Set by `links --lead-grafana`. |
| `SMOKING_PI_LISTEN_ADDRESS` | every address | lead | Where ports listen. Set by `fleet lead listen` or `install --listen`. |
| `FLEET_LEAD_LISTEN_ADDRESS` | as the other ports | lead | Where the lead's port listens, when it has its own address. Set by `fleet lead listen public`. |
| `FLEET_LEAD_PORT` | `8443` | lead | The port probes connect to. |
| `FLEET_STORE_RETENTION_DAYS` | `0` (forever) | lead | **Setting it deletes older data on the lead.** |
| `FLEET_STORE_QUEUE_MB` | `256` | lead | Each probe's queue for the lead, in MiB. |
| `FLEET_STORE_SEED_DAYS` | `30` | lead | Days of history a probe copies when it joins. |
| `FLEET_LEAD_SHARE_HISTORY` | empty | lead | The one lead that may read the history this one holds of its probes. Written by `fleet lead share-history` ([Bringing the history over](#bringing-the-history-over)). |
| `FLEET_SEED_KIBPS` | `64` | probe | The history copy's top speed, in KiB/s. |

Fleet's services are `fleet-agent` on a probe (profile `fleet`, turned on
by `fleet join`) and `fleet-lead` on a lead (profile `fleet-lead`, turned
on by `fleet init` or `enable fleet-lead`).

## Known limits

- **InfluxDB only.** A ClickHouse host cannot lead, be a standby, or send
  data.
- **The lead takes four writes at a time from all probes together.** Writes
  wait a few seconds, and nothing is lost. The target is up to a few dozen
  probes, and no more than two have been tried.
- **A probe's Fleet service holds the probe's InfluxDB administrator
  token**, to set up and watch the sending. It never sends it anywhere.
- **The lead's InfluxDB credential reaches every bucket**, the lead's own
  measurements included.
- **Some problems show only on the probe**, such as writes turned away. The
  lead sees only a growing queue.
- **`FLEET_LEAD_MODE=dedicated` alone does not stop the lead measuring.**
  `smoking-pi role lead` does.
- **Revoked and departed probes stay listed** in `fleet nodes`.

### What has and has not been tried

Tried on a real fleet from the installed package, on three machines at two
sites: a Raspberry Pi lead that measures, a Raspberry Pi probe that is also
the standby lead, and a server at another site.

- The `fleet` commands, and the Fleet dashboards with data from two sites.
- Moving the lead role between the two Pis and back.
- A lead-loss drill: taking the role without the old lead, its return and
  step-down, and moving the role back.
- `fleet ca offline-root` to a file on the lead. On a throwaway fleet,
  `fleet lead approve --root-key FILE` and `fleet ca restore-root FILE`.

Not tried yet:

- `fleet lead copy-history` between two real hosts. It ran between two
  leads on one computer.
- A certificate renewal by the clock alone, about 60 days after a probe
  joins. No fleet is that old yet.
- More than two probes.
- A dedicated lead on a real host.
- The root key's piped commands with a password manager, including the
  `op` lines above.
- `offline-root` to a real USB stick, and the install's Fleet screen on a
  real Pi.

## Planned, not built

- **A consensus signal**: a detector that says every probe sees one
  destination fail.
- **An elected lead.** Today a person moves the role by command.
- **Fleet views for ClickHouse.**
- **Remote access to any lead set up for you.** Today
  [`smoking-pi cloud apply`](lead-on-hetzner.md) installs Tailscale on the server
  that it creates, and [`smoking-pi tunnel
  enable`](cloudflare-tunnel-setup.md#grafana-on-pro-with-one-command) puts
  Grafana behind a Cloudflare login. On any other lead, you install Tailscale
  or forward the port yourself.
- **A narrower InfluxDB token** for each probe's Fleet service.
- **More in the heartbeat**: the probe's doctor counts, whether it
  measures, and its uplink.
- **Renewing the fleet's own certificates.** The lead's signing certificate
  lasts five years and the root twenty, and no command renews either.
