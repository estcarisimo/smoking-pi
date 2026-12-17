# Fleet: several Pis, one view

One Smoking Pi measures one network from one place. **Fleet** is for
several: Pis in different houses, offices or cities, all yours (or your
organization's), shown together on one of them. Each Pi keeps measuring on
its own, with its own full history (and its own Grafana, unless it is a
[light probe](#a-light-probe)), whatever happens to the others.

!!! note "Status: released, still young"
    Fleet has been in every release since v2.56.0 (the current one is
    v2.63.1). A real fleet runs from the installed package on three
    machines at two sites: a Raspberry Pi lead that also measures, a second
    Raspberry Pi that is a probe and a standby lead, and a wired Ubuntu
    server at another site. The lead role has moved between the two Pis and
    back. Some things have **not** been tried yet: taking the role without
    the old lead, more than two probes, a dedicated lead on a real host, a
    certificate renewal by the clock alone (about 60 days after a probe
    joins; no fleet is that old yet), and the root key's password-manager
    commands. [What has and has not been tried](#what-has-and-has-not-been-tried)
    lists them.

This page is the guide: what to run, what you will see, and what to do when
something is off. The protocol, the data path in detail and the internals
are in the [Fleet reference](fleet-reference.md).

## What a fleet is

A few words, used the same way on this page and in every command:

- A **probe** (or **node**) is one Smoking Pi Pro installation in a fleet.
  It measures its own network, exactly as it would alone, and sends a copy
  of its measurements to the lead.
- The **lead** is the one probe that the others report to. It keeps a copy
  of every probe's measurements and shows them together in its Grafana, in a
  folder called **Fleet**. The lead normally measures too: it is a probe like
  the others, with one more job. A [dedicated lead](#a-dedicated-lead)
  only leads: it stores and shows, and measures nothing.
- A **site** is a label for where a probe is: a house, an office, a city.
  Several probes can share a site.
- A **join string** is a one-time code that the lead prints for one new
  probe (it starts with `spfleet1_`). Pasting it on the probe is how the
  probe joins. It works once and expires after 15 minutes unless you ask
  for longer.

### When you want one

When you look after more than one network and want to see them side by
side: your house and a relative's, a home and a cabin, the offices of a
small organization. On the lead you can see whether a problem is one
house's line or something every probe sees at once (a destination's own
trouble, say), and compare one destination from every place.

A fleet is for probes that belong to **one person or one organization**.
Whoever can open the lead's Grafana sees every probe's measurements, and
also what each probe's Overview shows about where it is connected: its
public address, its network (ISP) and its approximate location.

### Staying alone is the default

Fleet is off on every installation. A Pi that never turns it on runs
exactly as it did before Fleet existed: no new container, no new setting
that takes effect, no change to its Grafana. (Every Pro env file has the
`FLEET_*` keys, and `smoking-pi fleet status` writes the Pi's id, but
nothing reads them until a fleet is created or joined.) The install's answer is preselected to
**No, it runs on its own**, and choosing it changes nothing at all.

Fleet only adds things on top. A probe in a fleet measures exactly the same
as it would alone, and nothing Fleet does is in its measurement path: if the
lead, the network between them or Fleet's own service stops, the probe goes
on measuring and storing, and catches the lead up later. A Pi that runs
alone can join a fleet whenever you like, and leave it again; leaving never
deletes a measurement.

## Requirements

| What | Why |
| --- | --- |
| **Pro**, on every probe and the lead | Fleet sends measurements by InfluxDB replication, and only Pro has InfluxDB. Basic and Standard never see a Fleet question, and `smoking-pi fleet` refuses there. |
| **InfluxDB** as the time-series backend, on the lead and on every probe that should send data | A lead on ClickHouse collects nothing and has no Fleet folder; a probe on ClickHouse joins and reports in, but sends no data. InfluxDB is the default. |
| **An address for the lead that every probe can reach** | Probes always connect *to* the lead; the lead never connects to a probe. In one house the lead's local address works; across places you make the lead reachable ([Reaching the lead](#reaching-the-lead)). |
| **The lead's port, 8443** (`FLEET_LEAD_PORT`) open from every probe to the lead | It is the one port Fleet uses: enrollment, reports and data all go through it, over HTTPS. It must be the port in the lead's address, unless something in front of the lead forwards another port to it. |
| **An address or a DNS name, not a `.local` name** | Fleet runs in a container, and containers cannot resolve `.local` names; `localhost` and loopback addresses would make each probe reach itself. The install refuses all three for the lead; `fleet init --url` accepts them with a warning ([Reaching the lead](#reaching-the-lead)). |
| **Disk on the lead** | The lead keeps every probe's measurements forever by default: about 1.7 GiB more per probe per year ([Retention](#retention-what-the-lead-keeps)). |

## Setting up a lead

You create a fleet once, on the Pi that will be its lead. You can do it
while installing that Pi, or at any time afterwards. Both ways run the same
command (`smoking-pi fleet init`) with the same questions.

### At install

On Pro, the guided install (`smoking-pi install`) asks one extra question
after the optional services. It is asked only in a guided install (not
with `--yes`) on a machine with `whiptail`; otherwise there is no question,
and the Pi runs on its own unless the [Fleet flags](#an-install-that-asks-nothing)
say otherwise.

<!-- TODO(image): install-fleet-screen.png. No capture of this screen on a
real Pi exists yet; until there is one, the text rendering below is copied
from the strings in cli/lib/install.sh. Capture: the whiptail screen on a
Pro install, "No, it runs on its own" selected, 80x24 terminal. -->

```text
┌──────────────────────────── Smoking Pi ────────────────────────────┐
│ Is this Pi part of a fleet?                                         │
│                                                                     │
│ A fleet is several Smoking Pis, in one place or many, shown         │
│ together on one of them, the lead. You can create or join one       │
│ later just as well.                                                 │
│                                                                     │
│        standalone  No, it runs on its own                           │
│        lead        Create a fleet: this Pi is the lead              │
│        join        Join an existing fleet                           │
│                                                                     │
│                  <Ok>                      <Cancel>                 │
└─────────────────────────────────────────────────────────────────────┘
```

*A text rendering of the screen, not a screenshot: no capture from a real
Pi exists yet.*

| Answer | What the install asks next | What it does once the containers run |
| --- | --- | --- |
| **No, it runs on its own** (the default; also Esc or Cancel) | nothing | nothing: the install is the same, setting for setting and container for container, as one that never saw the question |
| **Create a fleet: this Pi is the lead** | the address the other Pis will reach it at (this Pi's address on your network is offered; Enter takes it; [which address to give](#reaching-the-lead)), this Pi's name in the fleet and its site | runs `smoking-pi fleet init`, then lists the next steps under *Still to do*: a join string for each probe, and the port the others must reach |
| **Join an existing fleet** | this Pi's name and site, then [what joining shares](#what-joining-shares), and whether you agree (no, by default) | asks for the join string, hidden as you paste it, and runs `smoking-pi fleet join` ([Joining a fleet](#joining-a-fleet)) |

A lead created at install keeps measuring like any other Pi. Only Pro asks
the question.

### Later, with `smoking-pi fleet init`

On a Pro Pi that is already installed, on the Pi that will lead:

```bash
sudo smoking-pi fleet init
```

On a terminal it asks what it does not know yet:

```text
Where will the other probes reach this lead? This Pi's address on this network
works for probes in this house; for probes in other places, a name or address
they can reach (docs/fleet.md, "Reaching the lead"). Port 8443 unless you type one.
Address or name [192.168.1.10]:
This Pi's name in the fleet [node-<the first 8 characters of its id>]: Lead Pi
Its site (a house, an office, a city) [default]: Home
```

An address or name you type becomes `https://ADDRESS:8443` (`FLEET_LEAD_PORT`).
`--url` takes the same: `192.168.1.10`, `fleet.example.net`,
`fleet.example.net:9000` (that port), an IPv6 address (`2001:db8::10`), or a
full `https://` URL as it is. Names may use
letters of any script, digits, spaces and `. _ - ( )`, up to 64 characters.
Then:

```text
Created fleet 0b1e2f3a-5c6d-4e7f-8a9b-0c1d2e3f4a5b (fleet), led from here.
  lead URLs:   https://192.168.1.10:8443
  root SHA-256: 3f1c… (every join string carries it)
```

Then it turns the lead's service on, which restarts Grafana once to add the
Fleet folder (a ClickHouse lead gets no folder and no restart). With lead
mode `node` (the default: the lead measures too), this Pi's own fleet agent
then joins the fleet it leads, with a join string made on the spot and
never shown (`smoking-pi fleet join --self`). While this Pi leads, that
changes nothing about its data: it stays in its own bucket, and the lead
never sends it anywhere. It matters the day the lead role moves to another
Pi: this Pi's measurements then follow it like any probe's ([The old
lead's own probe](#the-old-leads-own-probe)). Then it says what comes next:

```text
This Pi's own fleet agent joins the fleet it leads: while it leads, its measurements stay in its own bucket; if the lead role moves to another Pi, they follow it there.
Joining this lead's own fleet: its agent enrolls here like any probe (its key is made here and never leaves it); this lead gives it no store, since its data is this lead's own bucket.
Joined fleet 0b1e2f3a-5c6d-4e7f-8a9b-0c1d2e3f4a5b as node 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b, through https://192.168.1.10:8443.
…
Next:
  smoking-pi fleet token --name NAME    a join string for the first probe (single use,
      15 minutes); on that probe: smoking-pi fleet join, and paste it.
  The views: this Pi's Grafana (http://192.168.1.10:3000/), folder Fleet.
  Port 8443 (FLEET_LEAD_PORT) must be reachable from every probe. In one house it
  is: probes on this network connect directly. From other places it is not until
  you make it so (forward port 8443 on this network's router to this Pi, or join
  the networks with a VPN), and their join uses the name or address they reach
  (docs/fleet.md, "Reaching the lead").
The fleet's root key is on this lead. Once it is set up, take it offline:
  smoking-pi fleet ca offline-root FILE   (docs/fleet.md, "The root key")
```

The same in one line, for a script (nothing is asked with `--yes` or
without a terminal):

```bash
sudo smoking-pi fleet init --url 192.168.1.10 --name "Home fleet" --yes
```

| Option | Meaning |
| --- | --- |
| `--url URL` | Where probes reach the lead: an address or a name (`https://` on `FLEET_LEAD_PORT`), `HOST:PORT`, or a full `https://` URL. Repeat it for each address (a local address for the probes at home, a public name for the others): the lead's certificate names them all. Checked before anything is created: one the probes cannot use (`http://`, a link-local `fe80::` address, a path with a query) is refused. |
| `--name NAME` | The fleet's own name (`fleet` unless given). |
| `--yes` | Ask nothing. |

`fleet init` creates the fleet and its private certificate authority (all
in the lead's `fleet-lead-state` volume) and turns on the `fleet-lead`
service. Running it again on a lead that already has a fleet is refused
("A fleet is already initialized here"). Without `--url` and without a
terminal, it prints the line to run, with this Pi's address in it.

Its exit status tells a script what happened: 0 done; 1 failed, or refused
by the lead (a fleet already there, say); 2 a wrong option or no address;
**3 created, but the lead's service did not start**, with the command that
finishes it (`smoking-pi up`). If this Pi's own agent could not join (its
first attempt and 5 more, 6 s apart, found no lead answering, say), it says
so with the command to run, `sudo smoking-pi fleet join --self`, and still
exits 0: the fleet is created and serving.

### Reaching the lead

Every probe opens HTTPS connections **to** the lead, at the address its
join string names, on port 8443. The lead never connects to a probe, so a
probe behind a home router needs nothing opened. The one thing to arrange
is that each probe can reach the lead's address and port. Smoking Pi does
not arrange that for you.

- **Every Pi in one house** (one network): nothing to do. Use the lead's
  address on that network, `https://192.168.1.10:8443`. Give the lead a
  fixed address (a reservation in your router's DHCP settings), so that the
  address in every probe's join still points at it next month.
- **Pis in other places** (another house, an office): the lead's port is
  not reachable from outside until you make it so, in one of two ways. Then
  give the lead that name or address as a `--url` (more than one `--url` is
  fine: the local address for the Pis at home, the public one for the
  others).
    - **Forward a port.** Forward TCP port 8443 on the lead's router to the
      lead's address, and use the router's public address or, better, a name
      that follows it (dynamic DNS: `fleet.example.net`). Only the lead's
      port is exposed, and it accepts nothing without a join string or a
      certificate the fleet issued ([Security in plain words](#security-in-plain-words)).
    - **Join the networks with a VPN** (WireGuard, Tailscale…), and use the
      lead's address on the VPN. Nothing is exposed to the Internet.
- **A lead on a host with a public address** (a rented server): every
  port of the stack is open to the Internet until you choose where they
  listen; [A lead outside your home](#a-lead-outside-your-home) does it
  with one command, the tailnet way recommended.
- **From the lead's own containers too.** The lead's own agent is a probe
  of its fleet (`fleet init` joins it), so the lead's address must also
  answer from a container on the lead itself: its heartbeats take that
  path, and so does a retired lead telling its own agent where the new
  lead is. On one network that is the case by default. A host firewall that
  drops what Docker's network sends to the host's own address, or an
  address the lead reaches only from outside (a router that does not loop
  a forwarded port back), breaks it: `fleet join --self` then says the
  lead's own agent could not reach it. Give the lead a `--url` that works
  from the lead too (its address on the local network, say), or allow it
  in the firewall.
- **Not a `.local` name.** Fleet's service runs in a container, and
  containers do not resolve multicast DNS names, so a probe would never
  find `smoking-pi.local`. Use an address, or a name your DNS answers. The
  install refuses a `.local` name, `localhost` and a loopback address for
  the lead (on a terminal it says why and asks again); `fleet init --url`
  accepts them with a warning.
- **Nothing in front of the lead that answers on its own.** Probes need the
  lead's port as it is: TCP straight through, with TLS ended by the lead.
  A reverse proxy or load balancer in between breaks the probes'
  certificates, and one that answers errors for its own reasons can make a
  probe drop data ([the reference explains why](fleet-reference.md#nothing-in-front-of-the-lead)).

To check from a probe before joining: the name must resolve, and the lead
must answer. `/fleet/root` is public (it is the certificate the join string
pins), so it answers without a certificate:

```bash
dig +short fleet.example.net
curl -sk -o /dev/null -w '%{http_code}\n' https://fleet.example.net:8443/fleet/root   # 200
```

## A dedicated lead

By default the lead is one of the Pis: it measures its own network like
every probe, and leads the fleet on top. A **dedicated lead** only does
the second job. It stores every probe's data, leads the fleet and shows
the Fleet views in its Grafana, and **measures nothing**: no SmokePing, no
web admin, no targets of its own. It is still a Smoking Pi Pro
installation, set to the role `lead` with one command.

### When you want one

- **The lead should live somewhere else than a measuring Pi.** A small
  server, a NAS that runs Docker, a virtual machine, a rented server: any
  Linux machine with Docker, arm64 or amd64. It holds every probe's
  history (about 1.7 GiB per probe per year, [Retention](#retention-what-the-lead-keeps)),
  so a disk you trust more than a Pi's SD card is a good reason.
- **Every place you measure has its own Pi**, and none of them should
  carry the whole fleet's storage and Grafana.
- **The lead's own network is not one you want measured**, or its
  measurements would mean nothing (a data center's uplink, say).

With one house and one Pi, or when the lead's own network is worth
measuring, keep the default: a lead that measures shows itself in the
Fleet views and needs no second machine.

### Making one

On a new machine, install Pro as usual, then give it the role and create
the fleet. `192.168.1.10` stands for the lead's address that every probe
can reach ([Reaching the lead](#reaching-the-lead)):

```bash
sudo smoking-pi install --edition pro --yes
sudo smoking-pi role lead --stop-measuring
sudo smoking-pi fleet init --url https://192.168.1.10:8443
```

The install starts SmokePing like on any Pro host, so by the time `role`
runs, the host has measured for a few minutes; `--stop-measuring` says
that is intended. `role lead` then:

- writes `SMOKING_PI_ROLE=lead` and `FLEET_LEAD_MODE=dedicated` to the env
  file, and turns the `fleet-lead` profile on;
- turns off the optional services a lead does not run (it names them);
- stops and removes every container that measures, and recreates Grafana
  with the Fleet folder only: on a host that had the local dashboards,
  Grafana deletes their PostgreSQL datasource and, once they are empty,
  their folders by itself (a folder holding a dashboard of yours stays,
  and `smoking-pi logs grafana` names it);
- ends on Grafana's address, and the `fleet init` line when there is no
  fleet yet.

**For a fleet that already has a lead**, a new machine that is to take the
role later joins first, and gets its role second:

```bash
sudo smoking-pi install --edition pro --yes
sudo smoking-pi fleet lead join --url 192.168.1.20   # a standby: "A second lead"
sudo smoking-pi role lead --stop-measuring
```

The other way round does not work: `role lead` turns the `fleet-lead`
service on, and `fleet lead join` then refuses, because it takes that
service for a lead that is already there. There is no `fleet init` on such
a host: that would create a second fleet.

The probes join exactly as they would join any lead ([Joining a
fleet](#joining-a-fleet)): `sudo smoking-pi fleet token --name Cabin` on
the lead, `sudo smoking-pi fleet join` on the probe.

Check it:

```bash
sudo smoking-pi role             # Role: lead: this host stores a fleet's data, ...
sudo smoking-pi fleet status     # host role:  lead ...; role: active lead, lead mode dedicated
sudo smoking-pi doctor --live    # the checks of what a lead does not run say "skip", with the reason
```

Open `http://192.168.1.10:3000/`: Grafana opens on **Fleet – Nodes**.

### Turning a measuring lead into a dedicated one

On a host that has measured (its SmokePing data volume exists, which is
what the command checks), `role lead` refuses and changes nothing until
you say so:

```text
$ sudo smoking-pi role lead
This host has measured: its SmokePing data volume exists (created 2026-11-02T10:00:00Z).
As a dedicated lead it stops measuring: SmokePing, the web admin, the config API, PostgreSQL and
the traffic meter stop and are removed from this host, with every optional measuring service.
What it measured is kept: InfluxDB keeps its data, and the SmokePing and PostgreSQL volumes stay;
'smoking-pi role all' measures again over them. While it leads, Grafana shows only the Fleet folder,
so this host's own history is not on screen.
Nothing was changed. To go ahead: smoking-pi role lead --stop-measuring
```

Nothing is deleted, ever: its measurements stay in InfluxDB, its targets
in PostgreSQL, its RRD files in SmokePing's volume. They are only not shown
while the host is a dedicated lead.

A dashboard or alert rule of your own built on the PostgreSQL datasource
stops working on a dedicated lead: that datasource is deleted from Grafana,
and `smoking-pi role all` brings it back.

Two things are refused until you deal with them first:

- **The DNS observer.** If the house's router sends its DNS to this host,
  removing the observer would take the house offline. `sudo smoking-pi dns
  disable` says what to change on the router; then `role lead`.
- **ClickHouse.** A lead keeps the fleet in InfluxDB; a ClickHouse host has
  no fleet store and cannot lead.

If the lead measured as a probe of its own fleet (`FLEET_LEAD_MODE=node`,
the default), its own node stays in `fleet nodes` and goes silent:
`sudo smoking-pi fleet revoke NAME` marks it revoked. Its data on the lead
is not touched.

### What a dedicated lead runs, and what it does not

| Runs | Does not run |
| --- | --- |
| `influxdb`: the store, with every probe's data | `smokeping`, `netmeter`: it measures nothing |
| `grafana`: the Fleet folder only, opening on Fleet – Nodes, with the InfluxDB datasource only | `web-admin`, `config-manager`, `postgres`: there are no targets to manage |
| `fleet-lead`: the fleet's CA, registry and the port probes connect to | `mcp-server`, `alerter`: they answer and alert about this host's own measurements |
| `mdns`: its name on the network | `inference`, `pathmeter`, `dns-observer`, `fleet-agent`: measuring services, and a dedicated lead is no probe |

Whatever `COMPOSE_PROFILES` says, the services on the right never start on
a lead: the role adds a compose file (`docker-compose.role-lead.yml`) that
leaves them out. So:

- **There is no web admin.** Grafana, on port 3000, is the lead's page;
  `smoking-pi url` and `smoking-pi` alone say so. Settings change with
  `smoking-pi config set`, as everywhere.
- **The commands that would measure are refused**, each with what to do
  instead: `enable mcp`, `alerts`, `inference`, `pathmeter`, `fleet` and
  `dns`; `dns enable`; the `alerts` and `openclaw` commands; `fleet join`;
  and `disable fleet-lead` (a lead without its lead would be an empty Grafana).
  `config set` refuses `SMOKING_PI_ROLE` (only `role` changes it), any lead
  mode but `dedicated`, and a `COMPOSE_PROFILES` without `influxdb` and
  `fleet-lead`. Behind those, `up` refuses to name a service a lead does
  not run.
- **The doctor excuses what is absent by design.** `doctor --live` skips
  the checks of SmokePing, the config API, PostgreSQL, the radio and the
  traffic meter, saying "absent by design on a dedicated lead", and runs
  every Fleet check as on any lead. Its dashboard check runs the Fleet
  dashboards only.
- **`backup` covers what the lead runs**: InfluxDB (every probe's copy),
  Grafana and the lead's state, its CA included, and the volumes a
  converted host kept from when it measured, so `role all` after a
  `restore` finds them. `purge` deletes those too, after its typed
  confirmation.
- **The watchdog** has no SmokePing to restart; its network check works as
  on any host.
- **The lead's own address only has to answer from the probes.** A
  dedicated lead has no agent of its own, so the note about reaching the
  lead from its own containers ([Reaching the lead](#reaching-the-lead))
  does not apply.

The lead service's own InfluxDB credential (`role lead` gives it one, as
`enable fleet-lead` does) can read and delete every bucket of the org. On
a lead that measures that includes its own history; on a dedicated lead it
reaches no measurements of its own, only the probes' data and, on a host
converted with `--stop-measuring`, the history it kept from before, which
Grafana no longer shows but the credential can still reach
([Who holds which credential](fleet-reference.md#who-holds-which-credential)).

### A standby that measures

A second lead does not have to be dedicated too. A measuring Pi can be the
dedicated lead's standby: it stays a probe, keeps a copy of the registry,
and is in every probe's list ([A second lead](#a-second-lead)):

```bash
sudo smoking-pi fleet lead token          # on the dedicated lead
sudo smoking-pi fleet lead join           # on the measuring Pi: paste it when asked
```

If the dedicated lead is lost, that Pi takes the role ([When the lead is
lost](#when-the-lead-is-lost)) and leads as a measuring lead, with its own
measurements in the Fleet views. The other way round works too: a
dedicated host can be the standby of a lead that measures.

### Measuring again

```bash
sudo smoking-pi role all
```

SmokePing, the web admin and Grafana's own dashboards come back over the
data the host kept; the gap while it led is a gap. It still leads its
fleet (`fleet-lead` stays on), and its lead mode stays `dedicated`, so its
new measurements stay out of the Fleet views until you put them in:
`sudo smoking-pi config set FLEET_LEAD_MODE node`, then `sudo smoking-pi
fleet join --self`. The optional services `role lead` turned off stay off;
`smoking-pi enable` lists them.

## A lead outside your home

A lead does not have to sit in a house. A rented server, a machine in an
office, a virtual machine at a hosting provider: any Linux host with
Docker can be a [dedicated lead](#a-dedicated-lead). Such a host usually
has a **public address**, and that changes one thing. Docker publishes
every port of the stack on every address of the host, and nothing like a
home router stands in front of it: the lead's port 8443, Grafana 3000,
InfluxDB 8086 (and the web admin 8080 on a lead that measures) are open to
the whole Internet. A ufw or firewalld rule does not close them: Docker
inserts its own rules ahead of those.

One command decides which address all of them listen on:

```bash
sudo smoking-pi fleet lead listen                # where they listen now, and whether that is public
sudo smoking-pi fleet lead listen tailscale      # this host's tailnet address only (recommended)
sudo smoking-pi fleet lead listen 192.0.2.10     # one address this host holds
sudo smoking-pi fleet lead listen all            # every address, the default
```

It writes `SMOKING_PI_LISTEN_ADDRESS` and recreates what publishes ports.
Each port is also published on `127.0.0.1`, because the services on the
host network (the alerter, the MCP server, the meters) and the
`smoking-pi` command itself reach InfluxDB, Grafana and ClickHouse there.
With the setting unset (every install before it, and every Pi at home)
the stack is exactly what it was.

### Two ways to reach it

| | Over Tailscale (recommended) | On a public port |
| --- | --- | --- |
| Command | `fleet lead listen tailscale` | `fleet lead listen all` (or the public address) |
| Lead URL | `https://<tailnet address>:8443` | `https://<public address or name>:8443` |
| What a probe needs | Tailscale on its host, signed in to the same tailnet | Nothing: it reaches the address like any website |
| What a machine outside your tailnet sees | Nothing of Smoking Pi. 8443, 3000, 8086 and 8080 refuse connections on the public address. It cannot tell a lead runs there. | Port 8443 answers TLS with the lead's certificate, which says it is a Smoking Pi fleet lead and names the fleet's and the lead's ids and every lead URL. `/fleet/root` answers anyone (it is the fleet's public root certificate). Nothing else answers without a join string or a certificate the fleet issued. Grafana's and InfluxDB's login pages answer too, unless you close 3000 and 8086 in the provider's firewall. |
| What a machine on your tailnet sees | The lead's port, Grafana and InfluxDB, as on a home network. Tailscale's access rules can narrow that further. | The same as anyone. |

**Tailscale is the recommended way**, and it stays optional: Smoking Pi
never installs it, never requires it, and a fleet at home never needs it.
Tailscale gives every machine you sign in an address in `100.64.0.0/10`,
reachable only from your other machines. A lead that listens there only
cannot be found from the Internet at all. The probes do not change: a lead
URL on a tailnet address is an address like any other, which they already
reach today wherever Tailscale runs on their host (the probe's agent runs
in a container, and the host routes the tailnet for it).

**A public port is an explicit choice.** Leave `all` (and say yes to the
warning `fleet init` and the doctor give), or name the public address.
The lead's port is built to be exposed: it accepts nothing without a join
string or a fleet certificate ([Security in plain words](#security-in-plain-words)).
Grafana and InfluxDB are not: each is behind its own login only. On a
public port, allow only your own addresses to 3000 and 8086 in the
provider's firewall (or the host's `DOCKER-USER` chain,
[docs/doctor.md](doctor.md#public-address)).

### Setting one up, step by step

On the server, with Tailscale installed and signed in first (`sudo
tailscale up`; `tailscale ip -4` prints its address, `100.64.0.7` below):

```bash
sudo smoking-pi install --edition pro --yes
sudo smoking-pi fleet lead listen tailscale
sudo smoking-pi role lead --stop-measuring
sudo smoking-pi fleet init --url https://100.64.0.7:8443
sudo smoking-pi fleet token --name Cabin
```

- `install` ends with a warning that the uplink holds a public address,
  naming `fleet lead listen`. Run it straight away: between the two, the
  install's ports are on the public address too. If that matters for
  those minutes, close them in the provider's firewall before installing.
- `fleet lead listen tailscale` asks Tailscale for this host's tailnet
  IPv4 address, checks that an interface of this host holds it, writes it
  and recreates Grafana, InfluxDB and the web admin on it. It refuses, and
  changes nothing, when Tailscale is not installed, is logged out or
  stopped, or runs without a network interface of its own (userspace
  networking, where Docker cannot publish on its address).
- `role lead` and `fleet init` run as for any [dedicated
  lead](#making-one). The lead's port is published on the tailnet address
  from the start. `fleet init` on a host with a public address and no
  listen address says so, and names `fleet lead listen tailscale`.
- On each probe: install Tailscale and sign in to the same tailnet, then
  `sudo smoking-pi fleet join` with the join string, as for any lead
  ([Joining a fleet](#joining-a-fleet)). Before joining, from the probe:
  `curl -sk -o /dev/null -w '%{http_code}\n' https://100.64.0.7:8443/fleet/root`
  answers `200`.

The order of `listen` and `fleet init` does not matter as long as the lead
URL is the tailnet address. `fleet lead listen` checks the lead URLs
(`FLEET_LEAD_URLS`) against the address it is given and **refuses** when
none of them leads there: a lead listening on its tailnet address while
its probes hold its LAN address is a lead no probe can reach. A URL whose
name this host cannot resolve is not held against it (a probe's DNS may
answer it), and `--force` goes on anyway, for a lead whose URLs reach it
through a port forward. `fleet lead addresses` refuses the converse: new
addresses none of which leads to the listen address.

To see Grafana: `http://100.64.0.7:3000/` from a laptop or phone signed in
to the same tailnet. It opens on Fleet – Nodes.

### Moving an existing lead onto the tailnet

A lead that probes already reach at its LAN address moves in three steps,
so that no probe is left without a way in:

```bash
sudo smoking-pi fleet lead addresses https://192.168.1.10:8443,https://100.64.0.7:8443
sudo smoking-pi fleet lead list                  # wait until every probe holds the new list
sudo smoking-pi fleet lead listen tailscale      # says the LAN URL no longer leads here
sudo smoking-pi fleet lead addresses https://100.64.0.7:8443 --yes
```

Each probe needs Tailscale before the third step. To go back, the other
way round: `fleet lead listen all` first, then `fleet lead addresses`.

### After a reboot

A port published on an address the host does not hold cannot start, and
at boot Docker comes up before Tailscale has its address: the containers
Docker restores by itself fail ("cannot assign requested address" in its
journal, expected), and Docker never tries them again. The `smoking-pi`
unit of a package install takes over:

- it is ordered after `tailscaled` where Tailscale is installed (ordering
  only: without Tailscale it changes nothing);
- its `smoking-pi up` waits for the listen address to appear on the host,
  up to 300 seconds (`SMOKING_PI_LISTEN_WAIT` in `/etc/default/smoking-pi`),
  then recreates those containers and starts everything else. Recreates,
  not restarts: a container Docker failed to bind, once started again
  (by `docker start`, `docker restart` or a plain `docker compose up`),
  runs with no port and no network at all, healthy to Docker and
  reachable by nobody, and only a new container publishes again;
- if the address never comes (Tailscale logged out), it says so in the
  unit's journal and starts the rest; the doctor's `listen-address` check
  fails until the address is back, and `sudo smoking-pi up` then finishes.

If you started the stack by hand after such a restart and the lead does
not answer, `smoking-pi doctor --live` says which containers run without
their ports, and `sudo smoking-pi up` recreates them.

So a reboot, or `systemctl restart docker`, brings an off-home lead back
by itself. While it is away, the probes queue their data (up to
`FLEET_STORE_QUEUE_MB`, about two weeks) and send it when it answers again
([When a probe or the lead is offline](#when-a-probe-or-the-lead-is-offline)).
An install from a clone has no unit: there, run `smoking-pi up` after each
boot, which `fleet lead listen` reminds you of.

A host's tailnet address stays the same as long as the host stays in the
tailnet. If it is removed and signed in again, it can get another one, and
the probes, which hold only the old one, lose the lead. Give it its old
address back in Tailscale's admin console (a machine's address can be
edited there). Otherwise, on the lead, `fleet lead addresses` and `fleet
lead listen tailscale` with the new one, and on each probe `sudo
smoking-pi config set FLEET_LEAD_URLS https://<new address>:8443`, which
the agent tries when no lead it knows answers.

### Checking it

```bash
sudo smoking-pi fleet lead listen      # They listen on 100.64.0.7, this host's tailnet address only.
sudo smoking-pi doctor --live
```

In the doctor, `public-address` is `ok` ("holds the public address ..., but
every published port listens on 100.64.0.7 only"), and `listen-address`
checks that the host holds the address, that every publishing container
was created with it, and that the lead's port answers there and not on the
uplink's own address ([docs/doctor.md](doctor.md#listen-address)). From a
machine outside the tailnet, `curl -m 5 https://<public address>:8443/`
fails to connect.

## A light probe

A probe is, by default, a whole Smoking Pi: it measures, and it also shows
its measurements in its own Grafana. Once it sends everything to a lead,
the lead already shows it ([One probe's own views, on the
lead](#one-probes-own-views-on-the-lead)), so a small Pi can give up its
own dashboards and keep only the measuring. That is the role `probe`:

```bash
sudo smoking-pi role probe
```

It stops three services, and only those: `grafana`, `mcp-server` and
`inference`. Everything that measures, stores and sends keeps running,
and every volume is kept as it is.

### What it saves

Measured on one Raspberry Pi 4 that measures a home network (the
services' memory as `docker stats` shows it):

| Service | Memory | Also |
| --- | --- | --- |
| `grafana` | about 183 MiB | an image of about 1.5 GB that `upgrade` no longer pulls |
| `inference` | about 460 MiB, when it is on | it is experimental and off by default |
| `mcp-server` | about 57 MiB | |

About 240 MiB on a probe without inference, about 700 MiB with it. Your
figures will differ with the targets and the dashboards opened; the
order of magnitude is what the role is for.

### What you lose on the probe, and what you keep

| Gone from the probe | Still on the probe |
| --- | --- |
| Every Grafana dashboard: Overview, Connectivity & Quality, Target Detail, Internet Topology, the DNS and the diagnostics ones | SmokePing's own graphs, on port 80 |
| The MCP server, so an assistant (`smoking-pi connect`, OpenClaw) has nothing to ask on this probe | The web admin, on port 8080: targets, probes, settings |
| The inference module (detected episodes) | `smoking-pi status`, `fleet status`, the doctor |
| | The alerts, by message or webhook, as before |
| | Its own full history, in its own InfluxDB, and sending to the lead |

The dashboards of this probe are on the lead: **Fleet – Node overview**,
**Node connectivity & quality**, **Node target detail** and **Node
internet topology**, with this probe picked under **Node**. `smoking-pi
url`, the brief `smoking-pi` prints, `smoking-pi status` and the web
admin's menu say so instead of offering a Grafana that is not there.

**When the lead is somewhere else and the probe's internet is cut**, there
is no dashboard of this probe anywhere you can reach during the cut: the
lead is on the other side of it. The probe keeps measuring and keeping
everything, and sends what it queued once the cut is over ([When a probe
or the lead is offline](#when-a-probe-or-the-lead-is-offline)); the
lead's views show the cut afterwards, complete. SmokePing's graphs on port
80 still show it live from inside the house. If seeing a cut as it
happens, from the house, matters more than the memory, keep the default
role.

### Links in alerts

An alert carries a link to the chart of what it is about. A light probe
has no Grafana, so its alerts link to its view on the lead, if it knows
where the lead's Grafana is. That is one setting, written by a command:

```bash
sudo smoking-pi links --lead-grafana http://192.0.2.20:3000
```

(or `sudo smoking-pi role probe --lead-grafana http://192.0.2.20:3000` in
one step). Use the address you open the lead's Grafana at from where you
read the alerts: a LAN address, a DNS name, or the URL of a proxy in front
of it. Without it, the alerts carry no Grafana link at all, rather than a
guessed one that does not open: the address a probe uses for the fleet
(port 8443) is not always one where the lead's Grafana answers. `role
probe` prints the command with the lead's address filled in as a hint,
and writes nothing it guessed. The web admin's **Grafana (lead)** menu
item follows the same setting. `smoking-pi links --lead-grafana off`
removes it.

### What it needs

`role probe` changes nothing and says why unless:

- this host is **enrolled in a fleet as a probe** (`fleet join` done),
  and its **data plane sends**: `fleet status` says so. A probe whose
  data does not reach the lead would leave its measurements visible
  nowhere;
- it stores in **InfluxDB**: the Fleet store is InfluxDB, and a probe on
  ClickHouse sends nothing;
- it **leads no fleet**, neither as the lead nor as a standby: a standby
  takes the role with the lead's Grafana views, which need Grafana;
- the weekly summary or the alerts are not pushed through the **OpenClaw
  agent** (`OPENCLAW_PUSH=agent`), which needs the MCP server: `smoking-pi
  openclaw --push message` first.

### On a light probe

Whatever `COMPOSE_PROFILES` says, the three services never start: the
role adds a compose file (`docker-compose.role-probe.yml`) that leaves
them out. So:

- **What it does not run is refused by name**, with the way back:
  `enable mcp`, `enable inference`, `connect`, and `up grafana` say
  "does not run on a light probe" and name `smoking-pi role all`.
  So are what would leave its measurements nowhere or need a Grafana:
  `fleet leave` and `disable fleet` (go back to `role all` first), and
  `fleet init`, `fleet lead join` and `enable fleet-lead`. `config set`
  refuses `OPENCLAW_PUSH=agent` and `OPENCLAW_WEEKLY=agent`, which call the
  MCP server.
- **The doctor excuses what is absent by design.** `doctor --live`
  reports the dashboard checks as "absent by design on a light probe",
  and a check of its own, `light-probe`, says where the dashboards are and
  warns when the probe has not reached its lead for six hours, or when a
  Grafana is running here after all.
- **`upgrade`, `down`/`up`, `restart` and the watchdog keep the role**:
  it lives in the env file, and every command reads it. An upgrade pulls
  no Grafana image and starts no Grafana.
- **`backup` covers Grafana's kept volume too**, while it exists, so a
  backup taken on a light probe restores a whole host; `restore` puts it
  back, and `purge` removes it with the rest.

### Going back

```bash
sudo smoking-pi role all
```

Grafana comes back over the volume it kept, with every dashboard, and the
host is a probe like any other. The MCP server and inference stay off
until you turn them on (`smoking-pi enable mcp`, `smoking-pi enable
inference`). A light probe does not become a lead in one step: `role
all` first, and `fleet leave` if it should stop being a probe, then
`role lead`.

## A probe with no store

A light probe still runs InfluxDB, its largest memory user, to keep data
its lead already has. A probe with no store runs no database at all:
every point goes through a spool to the lead, which keeps the history and
alerts for it.

```bash
smoking-pi role probe --no-store     # and back: smoking-pi role probe --store
```

It saves about 280 MiB more than a light probe. Nothing is lost in either
direction. It is refused where nothing would alert for the host. See
[A probe with no store](probe-no-store.md): what it saves and costs, who
alerts, a lead that is gone, dead letters, and the doctor's checks.

## Joining a fleet

Adding a probe takes two steps: the lead prints a join string, and you
paste it on the probe.

### On the lead: a join string

```bash
sudo smoking-pi fleet token --name Cabin --site Lake
```

```text
Join string (single use, expires 2026-12-01T12:15:00Z; shown once, never stored):
spfleet1_eyJmbGVldF9pZCI6…
On the node: run 'smoking-pi fleet join' and paste it when asked (never as an argument).
```

| Option | Meaning |
| --- | --- |
| `--name NAME`, `--site SITE` | Shows the probe under these names on the lead, whatever it calls itself (the same as [`fleet label`](#naming-probes) later). |
| `--ttl TIME` | How long the string works: minutes (`30`) or with a unit (`90s`, `30m`, `2h`), from 1 minute to 24 hours. 15 minutes unless given. |

A join string works **once** and **expires**. The lead keeps only a
fingerprint of it, so it cannot show it again: if it is lost or expires,
print a new one. Treat it like a password until it is used: it is what lets
a probe into the fleet.

### On the probe

**At install**, answer **Join an existing fleet** ([At install](#at-install)).
The install asks this Pi's name and site, shows what joining shares, and
asks you to agree. **The join string is asked at the end**, once the
containers run, not with the other questions: a first install downloads
the images and can take longer than the string's 15 minutes. Ask the lead
for it when the install gets there.

**On a Pi already installed:**

```bash
sudo smoking-pi fleet join
```

On a terminal it asks this Pi's name and site when they are not set yet,
shows [what joining shares](#what-joining-shares), and asks you to agree
(no, by default: then nothing is joined or written). Then:

```text
Paste the join string (from smoking-pi fleet token on the lead; it is not shown):
Joining: the lead's root is checked against the join string, then this node enrolls (its key is made here and never leaves it).
Joined fleet 0b1e2f3a-5c6d-4e7f-8a9b-0c1d2e3f4a5b as node 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b, through https://fleet.example.net:8443.
Its certificate is valid until 2027-02-27T12:00:00Z and renews by itself.
The lead named a store: the agent sets up the replication to it once it starts.
FLEET_LEAD_URLS=https://fleet.example.net:8443
The node keeps measuring as before; 'smoking-pi fleet status' shows its heartbeats.
```

**The join string is never an argument.** `smoking-pi fleet join spfleet1_…`
is refused, because every user of the machine can see a command's
arguments, and the shell keeps them in its history. Paste it at the prompt
(nothing is shown as you paste), or pipe it in from a file:
`sudo smoking-pi fleet join --yes < join.txt`. `--yes` skips the questions
and the agreement, for a script.

Within a minute of joining, the probe starts sending new measurements, and
the lead asks it once for a copy of its recent history
([The history copy](#the-history-copy)). There is nothing else to turn on.

#### What joining shares

This is shown before you agree, at install and by `fleet join`, word for
word (a test keeps this copy and the command's the same):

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

The *history from before it joined* is the history copy, and its span is
the lead's `FLEET_STORE_SEED_DAYS` ([The history copy](#the-history-copy)).
The *heartbeat* is the probe's short report to the lead
([what it carries](fleet-reference.md#what-a-node-reports)).

#### When the join does not go through

A join that fails keeps nothing: the probe is as it was, and goes on
measuring alone (the empty `fleet-agent-state` volume the attempt made is
removed too). The message says what to do:

| What went wrong | What to do |
| --- | --- |
| Not a join string | Copy it again from `fleet token` on the lead. |
| No lead answered | Nothing changed. Check [Reaching the lead](#reaching-the-lead); the same string works again until it expires. |
| The lead's root does not match the join string (**REFUSED**, nothing sent) | The string is from another fleet, or something between the probe and the lead is not the lead. |
| The join string is unknown, used or expired | Ask the lead for a new one. |
| The lead already has this probe (`node_exists`) | An earlier join whose answer was lost, for instance. On the lead, `smoking-pi fleet revoke NODE`, then a new join string. |
| Two installations with this probe's id (`duplicate_node`) | See [Two installations, one node id](#two-installations-one-node-id). |

**During install**, a join that fails (a mistyped, used or expired string,
or a lead that does not answer) or that you interrupt (Ctrl-C at the
prompt) does not stop the install. It finishes as a Pi that runs on its
own, with its settings put back as they were before the Fleet step, and
says so:

```text
The join did not complete (see above). Smoking Pi is installed and measuring on its
own, as a standalone Pi: nothing of the fleet is turned on or kept. To join later (with
a new join string from the lead if this one was used or has expired): smoking-pi fleet join
```

Two cases leave something behind, and the install names the command for
each under *Still to do*:

| What happened | What to run |
| --- | --- |
| The probe enrolled with the lead before the join stopped | `smoking-pi fleet leave --force`, then `smoking-pi fleet join` with a new string |
| Joined, but Fleet's service did not start | `smoking-pi up` (the probe is in the fleet) |

A lead the install could not create ends the same way: the Pi runs on its
own, and the install says to try again with `smoking-pi fleet init --url …`.
If the fleet was created but the lead was not set up to serve it, it says
instead to run `smoking-pi config set FLEET_LEAD_URLS …` and then
`smoking-pi enable fleet-lead`.

`smoking-pi fleet join` run by hand exits 0 when joined; **3** when it
joined but Fleet's service did not start, with the command to run; 2 for a
usage mistake (an unknown option, no join string, or something that is not
one, the string given as an argument); and 1 for everything else, a
declined agreement and any refusal from the lead included.

### An install that asks nothing

`smoking-pi install --yes` (or any install without a terminal) takes the
same answers as flags:

| Flag | Means |
| --- | --- |
| `--fleet-init --fleet-url URL` | Create a fleet, this Pi as its lead. `URL` as in `fleet init --url`; a bare address or name (`192.168.1.10`, `fleet.example.net`) means `https://` on port 8443. Repeat `--fleet-url` for each address. |
| `--fleet-name NAME` | With `--fleet-init`: the fleet's own name (`fleet` unless given). |
| `--fleet-join` | Join a fleet; the join string is read from stdin. Piped in, it needs `--yes`: the guided screens need the terminal that the pipe took. |
| `--fleet-join-file FILE` | Join a fleet; the join string is the first line of `FILE`. The file must be yours (under `sudo`, the user who ran it) or root's, readable by nobody else (`chmod 600 FILE`), not a link, and in a directory others cannot write to (your home; `/tmp` is accepted, it has the sticky bit). |
| `--fleet-node-name NAME`, `--fleet-site SITE` | With either: this Pi's name and site in the fleet. |

```bash
# The lead
sudo smoking-pi install --yes --database influxdb \
    --fleet-init --fleet-url 192.168.1.10 --fleet-node-name "Lead Pi" --fleet-site Home
```

```bash
# A probe: the join string from a file only you can read
sudo smoking-pi install --yes --database influxdb \
    --fleet-join-file ~/join.txt --fleet-node-name Cabin --fleet-site Lake
```

With `--yes`, the list of what joining shares is not shown: using the flag
is the agreement. An unattended install can take longer than 15 minutes on
a slow link, so print its join string with a longer life on the lead
(`smoking-pi fleet token --ttl 1h`). The join string is never an argument
(`install spfleet1_…` is refused) and never a setting: it goes from stdin or
the file to the enrollment, in memory, and is not written anywhere.

These are refused before anything changes (exit 2), with the reason:

- `--fleet-init` and `--fleet-join` together;
- `--fleet-url` or `--fleet-name` without `--fleet-init`;
- `--fleet-node-name` or `--fleet-site` without either;
- `--fleet-init` without `--fleet-url` when nothing can be asked;
- an address the fleet would refuse, or a `.local` name, `localhost` or a
  loopback address as the lead's address;
- a name outside 1 to 64 letters, digits, spaces and `. _ - ( )`;
- `--fleet-join` piped in without `--yes`;
- any fleet flag on Basic or Standard;
- `--fleet-join` with no join string on stdin, or something that is not
  one; a `--fleet-join-file` that others can read or that belongs to
  someone else.

A create or a join that fails once the containers run is not refused: the
install finishes as a Pi on its own, as above.

## Seeing the fleet

The lead's Grafana has a **Fleet** folder. Each probe keeps its own Grafana,
unchanged, unless you make it a [light probe](#a-light-probe), which has
none: its dashboards are only the lead's.

| Where you look | What you see |
| --- | --- |
| The lead's Grafana (`http://192.168.1.10:3000`), folder **Fleet** | **Fleet – Nodes**, **Fleet – Compare**, **Fleet – Node overview**, **Fleet – Node connectivity & quality**, **Fleet – Node target detail**, **Fleet – Node internet topology** |
| Each probe's own Grafana (`http://<probe>:3000`) | exactly what it showed before it joined: its own dashboards over its own full history (a [light probe](#a-light-probe) has none) |
| A Pi on its own, or a probe that is not the lead | no Fleet folder, no new datasource, no change to any dashboard |

The folder appears on the lead only, and only when the lead runs InfluxDB.
It fills in as probes join: **Fleet – Nodes** lists the lead at once (when
it measures) and each probe within a minute of its first report; a probe's
latency and loss, and its targets in **Fleet – Compare**, follow within a
few minutes of its first measurements reaching the lead.

### Fleet – Nodes

Every probe on one page.

![Fleet – Nodes over seven days on a lead with two probes: Cabin at the site Lake, Lead Pi and Office at the site Home, each with its state, last heartbeat, version, data, queue, newest point, median latency and loss, and an Open link; below, Cabin's latency well above the other two with a step up mid-week, an evening of loss on both Home nodes at once, and one spike in Cabin's queue](img/fleet-nodes.png)

*Fleet – Nodes over a week, made from invented data. The loss is on
both Home nodes at once and not on Cabin: Home's network. Cabin's
latency step is its own, and so is its queue spike: an afternoon when it
measured but could not reach the lead, then sent it all.*

| Column | What it says |
| --- | --- |
| **Name**, **Site** | what the lead shows: yours if you set them ([Naming probes](#naming-probes)), else what the probe calls itself |
| **State** | `active`; **`silent`** (no report for 5 minutes: the probe is off, or cannot reach the lead); `revoked`; `left`; `conflict` ([Two installations, one node id](#two-installations-one-node-id)); **this lead** for the lead's own row |
| **Last heartbeat** | how long ago the probe last reported |
| **Version** | the Smoking Pi release the probe runs, as its heartbeats report it; on the lead's own row, the release the lead runs |
| **Data** | where its measurements stand on the lead: `replicating`, `seeding 42 %` (the history copy, with its progress), `seed paused`, `replicating, seed failed`, **`queue full`** (the lead's copy has a gap: [When a probe or the lead is offline](#when-a-probe-or-the-lead-is-offline)), `token sent`, `pending`, `closed (kept)`, **`NO STORE here yet`** (on the active lead, a probe not yet given a store here, after a move for instance: its next heartbeat does it; still so after 30 minutes is a fault, listed as no new data), `no store: the lead's InfluxDB is not available`, `- (sends no data: no replication)` (an older agent or a ClickHouse probe), `local bucket` for the lead itself |
| **Queue on the node** | how much is waiting on the probe for the lead |
| **Newest point** | how fresh the lead's copy is: orange past 15 minutes, red past an hour |
| **Median latency**, **Loss** | the probe's headline over the selected range: the median across its ICMP targets, and their mean loss |
| **Views** | **Open**: that probe's Overview, Connectivity & quality, Target detail or Internet topology, from its copy on the lead |

Above the table, **Nodes** counts the probes by state, and **Directory
written** says how long ago the lead last updated what this page reads
(every minute): older than a few minutes means the lead's service is not
running ([Troubleshooting](#troubleshooting)). Below it, **Median latency
per node** and **Loss per node** draw each probe on one axis: a jump on one
probe is that probe's network; on every probe at once, it is more likely the
destinations. **Queued on each node for this lead** shows each probe's
backlog over time: a line that climbs is a probe that cannot deliver.

The headline is a summary of what each probe sees, not a measurement of its
own: two probes that measure different targets have different headlines.
These charts start when the lead starts writing them; the history copy
fills each probe's own views, not these lines.

### Fleet – Compare

One destination seen from every probe that measures it: pick a **Layer**
(ICMP, TCP handshake, HTTP, DNS) and a **Target**, and see its latency and
loss with one line per probe, on the same axes.

![Fleet – Compare: Google over ICMP from three nodes over seven days, one line each on the same axes, Cabin solid around 30 ms with a step up and a straight stretch where it was off, Lead Pi dashed and Office dotted near 10 ms; their loss on the right; the "Who measures Google" table with each node's site, state and probe step; and the Top sites category per node below](img/fleet-compare.png)

*Fleet – Compare, made from invented data: one destination, one line per
node, each in its own style. Cabin's straight stretch is the night it was
off: the line joins the points either side of a gap.*

- The **Target** picker offers every target some probe measured in the
  last three hours; **Nodes** offers only the probes that measure the
  chosen one. A target only one probe has is a single line, and the table
  says who.
- **Who measures `<target>`** lists those probes, their site, state and
  probe step ("not reported" when the probe's exporter did not record it).
- It draws **up to 8 probes** at once, the first eight by name; pick fewer
  under **Nodes** to choose which. Each line has its own style (solid,
  dashed, dotted…), so two probes with nearly the same values do not hide
  each other.
- **Different probe steps.** Every line is reduced to the same windows, so
  they line up, but a probe at a shorter step has more samples per window
  and shows more of its short spikes. Compare shapes and levels, not the
  count of spikes.
- **The same name is not always the same server.** A CDN or anycast
  destination answers each probe from an edge near it, so two probes "on
  Google" may be measuring two different machines.
- **One category across nodes**, below: the same summary per category of
  targets (Top sites, Netflix, DNS resolvers…), one line per probe.

### One probe's own views, on the lead

**Fleet – Node overview**, **Fleet – Node connectivity & quality**,
**Fleet – Node target detail** and **Fleet – Node internet topology** are
the [Overview](public-address.md), Connectivity & Quality, [Target
Detail](target-detail.md) and [Internet Topology](topology.md) of a Pi on
its own, for the probe picked under **Node** (the lead itself is in the
list too, reading its own data). They read that probe's copy on the lead:
everything since it joined, plus the history copy. Each one links the other
three for the same probe. For the full history, open the probe's own
Grafana: the lead does not link to it, because it knows no address for a
probe that is right to show (a probe reports its name, site and release,
never an address; the address its reports arrive from is a NAT's or
Docker's, not one you can open).

**Fleet – Node connectivity & quality** is the probe's loss and latency on
one time axis, by kind of destination, and *when it happens* (day × hour
over the last 30 days). Its detected episodes (loss degradation,
persistent congestion, whole-connection loss) come from the probe's own
inference module, experimental and off by default (`smoking-pi enable
inference`, run on the probe); the path segment of a shared loss also needs
its path meter (`smoking-pi enable pathmeter`). Without them those panels
say so in plain words, in a neutral color, never a green "none found".

![Fleet – Node connectivity & quality for the probe "Office · Home" over seven days: mean loss and the share of probe cycles with loss on two or more destinations, the two experimental tiles reading "none found / module may be off" in the text color, ICMP loss by category on a 0 to 10 % scale with two evenings above it marked in red, and ICMP latency by category](img/fleet-node-connectivity-quality.png)

*Fleet – Node connectivity & quality for a probe without the inference
module, made from invented data: the two experimental tiles say so in the
text color, and the loss chart still shows both evenings.*

**A probe on a wired uplink** (a server with no Wi-Fi at all) has no radio
to measure. Its Overview's Wi-Fi tiles (network, signal, drops) read
**wired / not measured**, in the text color: the uplink is wired
(`host_uplink`, which every host writes) and there is no Wi-Fi sample. A
probe whose uplink is wireless and sends no sample still reads **no Wi-Fi
signal**, in red: that is a fault. A Pi on its own shows the same on its
own Overview.

The regular **Internet Topology** dashboard (folder Advanced) on the lead is
the lead's own: how the lead's network reaches its destinations, never a
probe's. A probe's topology is in **Fleet – Node internet topology**, and
only when that probe's path meter is on (`smoking-pi enable pathmeter`, run
on the probe): the path meter is off by default, and a probe without it
records no traces, so its topology says so in every panel.

![Fleet – Node overview for the probe "Office · Home" on a wired uplink: Uplink eno1 (wired), and the Wi-Fi network, Wi-Fi signal and Wi-Fi drops tiles reading "wired / not measured" in the text color; its public address 203.0.113.10, network AS64500 EXAMPLE-NET and location; targets answering by layer, ISP gateway latency, and its ICMP latency and loss by category over seven days](img/fleet-node-overview.png)

*Fleet – Node overview for a probe on a wired uplink, read from its copy
on the lead. Made from invented data: the address is a documentation
address and the network a documentation AS number.*

This is where the lead shows each probe's public address, network and
approximate location: the reason a fleet is for probes of one person or
organization.

### What an empty or quiet lead shows

- **A new lead, before its first probe joins** (or after every probe
  left): **Fleet – Nodes** lists only the lead's own row, State *this
  lead*, with **Last heartbeat** and **Queue on the node** at "—" (the lead
  sends itself no heartbeat and queues nothing for itself), and its
  latency and loss once its first 5-minute summary is written (*no recent
  data* until then). **Median latency per node** and **Loss per node** draw
  the lead's line alone (*no summary in this range yet* in its first
  minutes), and **Queued on each node for this lead** says that no node has
  reported a queue. **Fleet – Compare** offers only the lead's own targets,
  or nothing before the lead's first target list. No panel shows an error.
  `smoking-pi doctor --live` warns once, "Fleet: no node with data on this
  lead yet". None of this is a fault.
- **A probe that went silent** (off, or cut off from the lead) for more than
  15 minutes: its State turns `silent`, its line stops, and its per-probe
  views have nothing "now". The doctor on the lead warns "Fleet: no recent
  data from Cabin · Lake", naming it ([Troubleshooting](#troubleshooting)).

## Day to day

Every command below runs on the Pi named in the first column.

| Where | Command | What it does |
| --- | --- | --- |
| any | `smoking-pi fleet status [--json]` | This Pi's place in a fleet: its id, names, role, its link to the lead, and what it sends; on the lead, also what the lead serves |
| lead | `smoking-pi fleet nodes [--json]` | Every probe and where it stands |
| lead | `smoking-pi fleet token [--name N] [--site S] [--ttl T]` | A join string for one new probe |
| lead | `smoking-pi fleet label NODE [--name N] [--site S] [--reset]` | The name and site the lead shows for a probe |
| lead | `smoking-pi fleet revoke NODE` | Cuts a probe off ([Revoking a probe](#revoking-a-probe)) |
| lead | `smoking-pi fleet delete-data NODE [--yes]` | Deletes what a revoked or departed probe sent ([Deleting a probe's data](#deleting-a-probes-data)) |
| lead | `smoking-pi fleet ca status` | The fleet's certificate authority, and whether its root key is still on the lead |
| probe | `smoking-pi fleet join [--yes]` | Joins a fleet |
| lead | `smoking-pi fleet join --self` | This lead's own agent joins the fleet it leads, so its measurements follow the lead role if it moves ([The old lead's own probe](#the-old-leads-own-probe)); `fleet init` and `fleet lead promote` run it |
| probe | `smoking-pi fleet leave [--wait SECONDS] [--force]` | Leaves it ([Leaving a fleet](#leaving-a-fleet)) |
| probe | `smoking-pi fleet dead-letters [--requeue --all \| --requeue --hour HOUR]` | The lines its lead refused as content, held apart in its spool; `--requeue` sends them again ([Dead letters](probe-no-store.md#dead-letters)) |
| probe | `smoking-pi role probe --no-store` / `--store [--leave-unsent]` | Keeps no database, or one again ([A probe with no store](probe-no-store.md)) |

`NODE` is a probe's id, 8 or more of its first characters, or its exact
name, as `fleet nodes` shows them.

### Where each probe stands

On the lead:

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

The lead comes first when it measures. Its own row says `this lead`, as
the Fleet views do (`active (this lead)` if its own Fleet service joined the
fleet too, which it does not need: its data is its own InfluxDB bucket
either way). `active (silent)` is a probe
not heard from in 5 minutes. The **DATA** column:

| Value | Means |
| --- | --- |
| `local bucket` | the lead itself: its data is its own bucket, not a copy |
| `local (unconfirmed)` | the lead itself, but its InfluxDB did not answer, or has no bucket by that name |
| `replicating` | the probe sends its measurements to the lead |
| `token sent` | the probe has its place on the lead and has not started sending yet |
| `pending` | the lead's InfluxDB was away when the probe joined; the next report brings it |
| `closed (kept)` | revoked or left: nothing more is accepted, the data is kept |
| `-` | no data on the lead (none sent, or deleted) |
| `…, history here starts 2027-01-15 08:50` | the probe keeps no measurements and the lead role moved: what it measured before that time is on the lead that led then ([Probes with no store](#probes-with-no-store)) |
| `…, lacks 2027-01-10 08:00 to 2027-01-15 08:50` | the same, on a lead that led before too: that period is on the other lead |

`--json` prints one object per probe, for scripts; the
[reference](fleet-reference.md#fleet-nodes-json) lists its fields.

### This Pi's status

On any Pro Pi:

```bash
sudo smoking-pi fleet status
```

On a Pi that is not in a fleet, it shows the id the Pi would join with (the
first `fleet status` creates it):

```text
Fleet (docs/fleet.md)
  node id:    6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b
  node name:  node-6f1c2a3b
  site:       default
  role:       none (Fleet is off: smoking-pi enable fleet)
  leads:      none set
  enrolled:   not known (the fleet agent is off)
Join a fleet: smoking-pi fleet join (paste the join string 'smoking-pi fleet token' printed on the lead).
```

On a probe in a fleet, it also shows its link to the lead, when it last
reported, its certificate, and what it sends:

```text
  store:      https://fleet.example.net:8443/fleet/store (bucket node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b), replicating since 2026-11-27T12:00:00Z
  queue:      3.0 MiB waiting, limit 256.0 MiB; InfluxDB's last answer: 204 (as of 2026-11-27T12:01:00Z; looked at once a minute)
  seed:       running (as of 2026-11-27T12:01:00Z), 2026-10-28T12:00:00Z to 2026-11-27T12:00:00Z, copied up to 2026-11-10T00:00:00Z, 41.5 MiB sent at most 64.0 KiB/s
```

`store` is the URL the node's writes last went to. With more than one lead
in its list, when the store the lead named does not answer, the writes go to
the same path under the next lead, and the line says so ("through the next
lead of the list"). `queue` is what is waiting for the lead, and `204` is the
healthy answer.
The status is a snapshot the Fleet service writes about once a minute, so
right after a change it can lag by that much. Every other line it can show,
and what it means, is under [Troubleshooting](#troubleshooting).

On the lead, the role line says what the lead is now and what the lead
mode means, and `fleet status` adds what the lead serves. On a lead set
up before its own agent joined its fleet (`fleet init` does that now), the
`enrolled:` line says what is missing; `sudo smoking-pi fleet join --self`
adds it, after which the agent's lines are those of any probe:

```text
  role:       active lead, lead mode node (its own measurements are in the Fleet views)
  leads:      https://192.168.1.10:8443
  enrolled:   no, or its agent is off: its own measurements would not follow the lead role to another Pi ('smoking-pi fleet join --self' does both)
  lead:       serving fleet 0b1e2f3a-5c6d-4e7f-8a9b-0c1d2e3f4a5b (Home fleet) on port 8443: 2 active
  lead list:  epoch 3
  store:      ready: each node in its own bucket node-<id>, kept forever (smoking-pi fleet nodes)
  directory:  written every minute for the Fleet views (Grafana, folder Fleet)
  root key:   on this lead; take it offline: smoking-pi fleet ca offline-root FILE
```

A lead that is not the fleet's active one says so on that first line,
from the same facts as the `lead:` line below it: `standby lead`,
`retired lead` (the role moved to another Pi: it serves no probe, and tells
each where the active lead is), or `removed lead` (the active lead took it
out of the fleet's leads: `smoking-pi fleet lead leave` turns it off).

`lead list` is the version of the list of lead addresses the lead hands
its probes (its **epoch**): it goes up by one whenever the lead's addresses
or lead mode change, and each probe takes the new list at its next report
([the reference](fleet-reference.md#the-lead-roster-and-the-epoch) has the
rules).

### Naming probes

A probe proposes its own name and site (the ones given when it joined,
`FLEET_NODE_NAME` and `FLEET_SITE_NAME` on the probe). On the lead you can
set your own, and **yours win**: whatever the probe calls itself
afterwards, the lead shows yours, marked `*` in `fleet nodes`.

```bash
sudo smoking-pi fleet label Cabin --name "Lake cabin" --site "Lake Tahoe"
sudo smoking-pi fleet label 6f1c2a3b --reset     # back to what the probe proposes
```

The lead's own row is not a label: its name and site are the lead's own
settings, the ones it would join with, and `fleet label` on it says so. Set
them on the lead:

```bash
sudo smoking-pi config set FLEET_NODE_NAME "Lead Pi"
sudo smoking-pi config set FLEET_SITE_NAME Home
```

`fleet token --name N --site S` sets the same labels before the probe even
joins. A rename shows in the Fleet views within a minute and never splits a
probe's history: the lead files the data by the probe's id, not its name.

### Upgrading

The lead and the probes are upgraded one at a time, each with
`smoking-pi upgrade`, in any order: every request says which protocol
versions it speaks, so an older probe and a newer lead still understand
each other. While the lead is being upgraded the probes keep their data
queued and send it when it is back.

The first time a lead is upgraded to a release with the lead roster (the
release after v2.58.0), its `lead list` epoch goes up by one, once, and each
probe takes the new list at its next report: the list now names the lead's
signing certificate, which the probes then insist on
([Security in plain words](#security-in-plain-words)). Nothing to do; the
lead's log says "lead list epoch moved from the registry to fleet.json". A probe's id lives in its env file,
which upgrades never rewrite and `smoking-pi backup` and `restore` carry.

## A second lead

A fleet can have a **standby lead**: a second Pi, itself a full Pro
installation, that holds what it needs to lead the fleet one day. It keeps
its own signing certificate (signed by the fleet's root key), and every
probe's list of lead addresses names it after the active lead. Every ten
minutes it also takes a copy of the active lead's records of the probes
(the **registry**).

What a standby does **not** do, today:

- **It does not take over by itself.** The lead role moves to it by command:
  while the active lead is up ([Moving the lead](#moving-the-lead)), or,
  when the active lead is gone for good, from its last copy ([When the lead
  is lost](#when-the-lead-is-lost)).
- **It does not serve probes.** A probe that reaches it (when the active
  lead does not answer) is told where the active lead is, and tries again
  later; its data stays queued on the probe, as when the lead is away.
- **It does not receive the probes' data, and shows no Fleet views.** Its
  Grafana gets the Fleet folder (the lead's service brings it), and its
  dashboards stay empty: the doctor's Fleet warning "no node with data on
  this lead yet" is expected there.

The standby can be any Pro Pi on InfluxDB, including **one of the fleet's
own probes**: it then keeps measuring and reporting to the active lead
exactly as before, and runs the lead's service beside it.

### Adding one

You need: the standby Pi on Pro with InfluxDB, an address every probe can
reach it at ([Reaching the lead](#reaching-the-lead): the same rules as for
the lead), and the standby able to reach the active lead's port. Three
steps, on two Pis.

**1. On the active lead**, a lead join string (single use, an hour by
default; `--ttl` up to 24 hours):

```bash
sudo smoking-pi fleet lead token --name Staging
```

```text
Lead join string (single use, expires 2027-01-15T09:00:00Z; shown once, never stored):
spfleetlead1_eyJmbGVldF9pZCI6...
On the host that becomes a standby lead: 'smoking-pi fleet lead join --url ITS-ADDRESS',
and paste it when asked. Then approve it here: 'smoking-pi fleet lead approve NAME'.
```

**2. On the Pi that becomes the standby**, with its own address (never the
active lead's), and paste the string when asked:

```bash
sudo smoking-pi fleet lead join --url 192.168.1.20
```

```text
Paste the lead join string (from smoking-pi fleet lead token on the active lead; it is not shown):
Joining as a standby lead: the active lead's root is checked against the string, then this Pi asks for its own signing certificate (its key is made here and never leaves it).
Waiting for approval. On the active lead, run:
  sudo smoking-pi fleet lead approve Staging
(with --root-key FILE if its root key is offline), and check that it shows this lead's id and key:
  lead id:         1d2c3b4a-…
  its key SHA-256: 5b0f…
This waits up to 1800 s.
```

It waits there (`--wait SECONDS` changes how long). Its name in the fleet
is `--name`, or this Pi's own name (`FLEET_NODE_NAME`).

**3. On the active lead**, while it waits:

```bash
sudo smoking-pi fleet lead approve Staging
```

```text
Lead Staging (1d2c3b4a-…) asks to become a standby lead of this fleet:
  its addresses:   https://192.168.1.20:8443
  asked at:        2027-01-15T08:00:00Z
  its key SHA-256: 5b0f…
Compare the id and the key SHA-256 with what 'fleet lead join' shows on the new lead.
Approving signs its certificate with the fleet's root key: it can then lead this fleet's probes.
Type the new lead's name (Staging) to go ahead: Staging
Approved. The new lead fetches its certificate within seconds; this lead then lists it as a standby and hands its probes a new lead list ('smoking-pi fleet lead list').
```

Check the address, the id and the key SHA-256 against the standby's own
screen before you type the name: approving gives that Pi the power to lead
your probes, and exactly the key shown is what gets signed (if the request
changed in between, nothing is signed). If
the root key is offline ([The root key](#the-root-key)), bring its file:
`sudo smoking-pi fleet lead approve Staging --root-key /media/usb/fleet-root-key.pem`.
It is read from the file, used to sign, and never written to the lead.
From a password manager, `--root-key -` reads it on stdin, with
`--confirm LEAD_ID:KEY_SHA256` as this command shows it
([The root key](#the-root-key) has the 1Password line).

On the standby the join then finishes:

```text
Joined as a standby lead (lead id 1d2c3b4a-…). The active lead, https://192.168.1.10:8443, now hands its probes lead list epoch 4, with this Pi's address after its own.
```

and turns on its lead service. Within a few minutes every probe holds the
new list (`smoking-pi fleet lead list` on the active lead counts them).

### Seeing it

On either lead:

```bash
sudo smoking-pi fleet lead list
```

```text
Fleet 0b1e2f3a-…: lead list epoch 4
  active   Lead Pi (this Pi): https://192.168.1.10:8443; signs until 2031-11-27T00:00:00Z
  standby  Staging: https://192.168.1.20:8443; signs until 2031-12-01T00:00:00Z; registry copied 2027-01-15T08:10:00Z
  probes:  2 of 2 hold the current lead list
```

Only the active lead knows which list each probe holds (a probe reports it
to the lead it heartbeats). On a standby, the epoch and the probe count
come from its last copy of the active lead's records and say so: `lead list
epoch 7 (as of this lead's copy of the active lead's records, taken …)`,
`probes:  1 of 1 held lead list epoch 7 when this lead's copy … was taken`.
Before its first copy, a standby counts nothing and says to ask the active
lead.

A lead joined with `fleet lead join` has the name it was given. A fleet's
first lead has none (`fleet init` names the fleet, not its lead), so
every message names it `lead` and the first 8 characters of its id, with
its first address and the others in parentheses, for example `lead
0ca55c2b at https://192.168.1.10:8443 (also https://100.64.0.10:8443)`.
Every command that takes a lead (`fleet lead standby`, `fleet lead
remove`, `fleet lead name`, `fleet lead addresses`) accepts those 8
characters. Give it a name with
`fleet lead name` ([Naming a lead](#naming-a-lead)).

### Naming a lead

On the active lead:

```bash
sudo smoking-pi fleet lead name Production          # this lead
sudo smoking-pi fleet lead name Staging "Lab Pi"    # another lead
```

```text
Renamed: lead 0ca55c2b (no name) -> Production (this lead).
This lead's Fleet service restarted (probes kept their data queued for those seconds).
Standbys show the new name after their next copy of this lead's records (within 10 minutes); commands take it at once ('smoking-pi fleet lead list').
```

With one word it names the lead it runs on (the usual case: the fleet's
first lead, which has no name); with two, the first is the lead to name: its
name, its lead id or the id's first 8 characters. A lead that already has a
name gets the new one, and the line says the old one. The name follows the
rules of `fleet lead join --name` (1 to 64 letters, digits, spaces and `. _
- ' ( )`, no space at either end; quote one with spaces), and one another
lead already has, in any case, is refused, as is one like `lead 0ca55c2b`
(what a lead without a name is shown as), so commands and lists can always
tell leads apart. A name that starts with `-` goes after `--`. On a standby or a retired lead it is refused and says to run it
on the active lead.

It asks for no confirmation: it changes no role and is undone by naming the
lead again. Like `fleet lead standby` and `remove`, it restarts the active
lead's Fleet service (a few seconds; probes keep their data queued), and the
lead list goes to the next epoch with the same addresses, so each probe
takes it at its next report, a no-op for them (probes never see leads'
names). Standbys take the new name with their next copy of the registry;
if a standby takes the role without the old lead before that copy
([When the lead is lost](#when-the-lead-is-lost)), the name is lost: name
the lead again on the new lead.

### A lead's addresses

A lead is reached at the addresses it was given: `fleet init --url` for the
fleet's first lead, `fleet lead join --url` for a standby. To change them
later (a standby joined with only its LAN address, and should also be
reached at its VPN address, for example), on the active lead:

```bash
sudo smoking-pi fleet lead addresses Staging https://192.168.1.20:8443,https://100.64.0.20:8443
sudo smoking-pi fleet lead addresses https://192.168.1.10:8443,https://100.64.0.10:8443   # this lead
```

```text
Staging at https://192.168.1.20:8443 gets the addresses: https://192.168.1.20:8443, https://100.64.0.20:8443.
Done: the lead list moved to a new epoch with these addresses. Probes take it at their next heartbeat ('smoking-pi fleet lead list' counts them).
Staging at https://192.168.1.20:8443 takes it with its next copy of this lead's records (within 10 minutes), and its certificate names the new addresses from then on; nothing to run there.
This lead's Fleet service restarted (probes kept their data queued for those seconds).
```

The list **replaces** the lead's addresses: name every one it keeps. With
one argument it changes the lead it runs on; with two, the first is the
lead (its name, its lead id or the id's first 8 characters). Each address
is checked as `fleet lead join --url` checks it (a bare address or name
gets `https://` and this lead's port; give another lead's port in full).
Refused: an address another lead of the fleet already has (in any
spelling: `https://Lead.example:443/` is `https://lead.example`), a
loopback address (`localhost`, `127.0.0.1`, `::1`: each probe would dial
itself), and addresses that would not all fit the lead list probes get
(16 for all the fleet's leads together). Nothing is written then.

**Moving an address from one lead to another takes two steps**, with one
copy interval between them: drop it from the lead that has it, wait 10
minutes (that lead takes the new list at its next copy, if it runs), then
give it to the other. A standby treats the addresses its list gives it as
its own and never copies from them, so one that still held the address
when it became another lead's would not reach that lead there. The
refusal of an address another lead has says so.

The lead list goes to the next epoch with the new addresses, exactly as
when a standby is added or removed: probes take it at their next report,
and the standby itself with its next copy of the active lead's records
(its TLS certificate then names its new addresses, without a restart). On
the active lead itself, `FLEET_LEAD_URLS` is set to the same addresses
(its start reads its own from there). **No root key**: no certificate is
signed, because probes and leads check a lead by its signing certificate,
pinned in the lead list, never by its address; it is a roster change, like
`fleet lead name`, `standby` and `remove`, which only the active lead
makes. On a standby or a retired lead it is refused and says where the
active lead is; on a Pi that is not a lead, it says to run it on the
active lead.

Adding an address asks nothing. **Dropping** one asks for the lead's name
(or `--yes`): a probe or a standby that took the new list no longer tries
that address, and one that was off, or a standby that has not copied the
new list yet, still holds only the addresses it had. So keep an address
the active lead drops reachable until every probe and every standby holds
the new list (`fleet lead list` counts the probes; on a standby, `fleet
lead list` shows the epoch it holds). Like `fleet lead name`, it restarts the active
lead's Fleet service (a few seconds; probes keep their data queued).

`smoking-pi fleet status` on the standby says what it is. On a Pi that is
also a probe of the fleet, both roles:

```text
  role:       probe and standby lead: its agent reports and sends its data to the active lead like any probe; its lead service serves no probe, and keeps a copy of the active lead's registry
  lead:       standby of fleet 0b1e2f3a-… (Home fleet) on port 8443: it tells probes where the active lead is
  lead list:  epoch 4 as of 2027-01-15T08:12:00Z (this status is written every minute; the list changes at each copy below; 'smoking-pi fleet lead list' reads it now); this lead is standby: it serves no probe, and tells each where the lead is
  copy:       the active lead's registry (2 node(s)), taken 2027-01-15T08:10:00Z from https://192.168.1.10:8443; again every 10 minutes
  store:      not used: a standby serves no probe and asks no store; once promoted (fleet lead promote) it keeps the probes' data in this Pi's InfluxDB
```

A standby takes a new lead list (a lead named, added, removed or given
other addresses) only with
its next successful copy (every 10 minutes), and `fleet status` shows what its
Fleet service wrote at its last minute. So just after a copy, `fleet lead
list` (which reads the list itself) can show the next epoch a minute before
`fleet status` does.

On such a Pi, `FLEET_LEAD_URLS` now holds **its own** lead addresses (as
it does on any lead); its agent goes on using the list the active lead gave
it, as before. `fleet join` on a Pi that runs a lead (a standby that
becomes a probe, the active lead's `fleet join --self`) keeps the setting
as it is and says so: the agent follows the lead list it was given at
enrollment, and every move after it, never this setting first.

The doctor on the standby (`smoking-pi doctor --live`, `fleet-lead-role`)
warns when its copy of the registry is more than an hour old, and on any
lead when its signing certificate has less than 90 days left.

### What the standby keeps

In its own `fleet-lead-state` volume:

- its signing key (mode 0600) and certificate, its TLS key and certificate,
  a client certificate it fetches the copy with, and the fleet's root
  **certificate** (never the root key);
- the copy of the registry (`snapshot.json`, mode 0600): every probe's id,
  name, site and state, every certificate the fleet issued (fingerprints and
  expiry, not the certificates' keys, which never leave the probes) and
  which were revoked, the instance ids seen, the list of leads. **No key, no
  join token, and none of the store's facts** (buckets, write keys);
- an empty registry of its own.

The copy is at most 16 MiB (far more than a fleet of a few dozen probes
needs); a larger one is not sent, and `fleet status` on the standby says
so.

`smoking-pi backup` copies that volume (as for any service that is on), so
a backup of the standby holds its signing key: keep it as private as the
lead's. `smoking-pi restore` puts it back; `smoking-pi purge` deletes it
with everything else.

### Removing it

Two commands, one on each Pi, in either order:

```bash
sudo smoking-pi fleet lead remove Staging     # on the active lead
```

```bash
sudo smoking-pi fleet lead leave              # on the standby
```

`fleet lead remove` takes it out of the fleet's leads: the active lead's
service restarts (probes keep their data queued for those seconds), and
hands its probes a new lead list without the standby's address; the
standby's copies are refused from then on. `fleet lead leave` turns the
standby's lead service off and **deletes its `fleet-lead-state` volume**
(its signing key and certificates, its copy of the registry); on a Pi that
is also a probe, `FLEET_LEAD_URLS` goes back to the active lead's addresses
(its agent's list; if that cannot be read, the setting is kept and the
command says what to set) and its agent goes on as before. `fleet lead
leave` deletes only what it reads, from the Pi's own lead files, as a
standby made by `fleet lead join`: on the active lead, on any other lead,
or when it cannot read them, it refuses and deletes nothing. Its own measurements are never touched.
After both, the two Pis are as they were before, except that the active
lead's list is at a higher epoch, and its registry remembers the request
(the token's fingerprint, the name and addresses asked for; no secret).
Requests that lapsed are deleted after 30 days; a fetched one stays (it
records when that standby last copied the registry).

If the standby's join stops after the active lead added it (the Pi lost
power at that moment, say), the active lead's list names a standby that
does not answer: probes skip it, and nothing is lost. `fleet lead remove`
takes it out; join again with a new lead join string.

`smoking-pi disable fleet-lead` on the standby only stops its service and
keeps its state, like on any lead: it is still in the fleet's list, so do
`fleet lead remove` too, or turn it back on later.

## Moving the lead

With a standby in the fleet ([A second lead](#a-second-lead)), the lead
role moves to it with one command, run **on the standby**, while the
active lead is up. The old lead retires: it keeps everything it has (its
probes' data up to the move, its signing key, its Fleet views as they
were), serves no probe, and tells late probes where the lead is now.
Nothing is run on the probes.

Before you start:

- the standby's `fleet status` shows `copy: … taken …` a few minutes ago, and
  the active lead's `fleet lead list` shows every probe on the current lead
  list;
- the standby's disk has room for its probes' history (about 1.7 GiB per
  probe per year of history, [Retention](#retention-what-the-lead-keeps)).
  If its `FLEET_STORE_RETENTION_DAYS` is shorter than a probe's history,
  InfluxDB drops the older copied points as they arrive: the new lead
  holds only what its retention keeps (the probe keeps everything);
- what a [probe with no store](#probes-with-no-store) measured so far stays
  on the old lead: the command names those probes and asks first;
- a fresh backup of the standby (`sudo smoking-pi backup` on it): if the
  standby were lost in the middle of the move, that backup is the way back
  (below).

### The move

On the standby:

```bash
sudo smoking-pi fleet lead promote
```

```text
This makes this Pi (Staging) the fleet's lead. The active lead is asked to hand over: it retires (it keeps its data, its keys and its Fleet views as they are), and every probe is handed a lead list naming this Pi, at its next report.
For a few seconds no lead serves: probes keep their data queued. If this stops half-way, run it again.
Type the word (promote) to go ahead: promote
The lead at https://192.168.1.10:8443 handed over: it is retired now, and serves no probe until this Pi finishes. If anything below fails, run 'smoking-pi fleet lead promote' again.
This Pi is the fleet's lead (lead list epoch 9). Each probe takes the new list at its next report, renews its certificate from this lead, sends its new data here, and copies its history here at most 64 KiB/s ('smoking-pi fleet nodes', 'seeding NN %').
The old lead, Home at https://192.168.1.10:8443, is retired: keep its Fleet service running until 'smoking-pi fleet lead list' here shows every probe on the new list (it tells late probes where to go). Its data and keys stay there.
The old lead's own measurements follow it here if its agent is in the fleet ('smoking-pi fleet nodes' here lists it). A lead set up before this release whose agent never joined: here 'smoking-pi fleet token --name NAME', there 'smoking-pi fleet join'. To move back: 'smoking-pi fleet lead promote' on the old lead.
```

What happens, on each Pi:

| When | The new lead (was the standby) | The old lead | Each probe |
| --- | --- | --- | --- |
| The handover (seconds) | asks the old lead, imports its records of the probes | retires in one step: serves no probe from then on | its next report gets "not the current lead" and the new list; its data waits in its queue |
| The next minutes | serves; `fleet nodes` lists every probe, DATA `-` until its first report here, then `token sent`, then `replicating` | `fleet nodes` starts with "This lead was retired at …"; DATA `closed (kept)` | reports to the new lead, renews its certificate from it, sends its queued and new data there |
| The next hours | each probe's history fills in, newest data first, then the history copy (`seeding 42 %`) | its Fleet views stay as they were at the move | measures as before; its own data never changes |

The Fleet folder is already in the new lead's Grafana (it came with
`fleet lead join`): its views fill as data arrives, with no Grafana
restart. On the old lead the Fleet folder stays, frozen at the move.

**How long the history copy takes.** Each probe copies the range the old
lead held: from when it joined, minus `FLEET_STORE_SEED_DAYS` (30), up to
now, at most 64 KiB/s (`FLEET_SEED_KIBPS` on the probe can lower it). A
Pi's month of measurements is about 0.15–0.2 GiB, so each month of history
takes 0.15–0.2 GiB × 1,048,576 KiB/GiB ÷ 64 KiB/s ≈ 2,460–3,280 s: **about 40
to 55 minutes**. A probe that joined three months ago has four months to
copy: about 2.7 to 3.6 hours. Probes copy at the same time, each at its own pace (the
lead takes four writes at once; the others wait seconds). New measurements
do not wait for the copy: they reach the new lead within minutes.

**While it fills.** A just-promoted lead counts a probe's silence from the
move, not from when it joined: no probe is shown `no new data` in its
first 30 minutes. One still silent after that is named, as it would be any
day ([A probe sends nothing](#a-probe-sends-nothing)). A probe whose own
queue does not move says so itself (`STALLED`), on any lead.

### Probes with no store

A [probe with no store](probe-no-store.md) keeps no measurements of its
own. It sends each point once, to the lead of that moment, so it has no
history to copy to a new lead. **What it measured before the move stays on
the old lead, and nowhere else.** New measurements go to the new lead, and
what was still waiting in the probe's spool goes there too.

`fleet lead promote` asks the active lead which probes these are, before
anything changes:

```text
RISK: 1 probe(s) keep no measurements of their own: Cabin (6f1c2a3b). What they sent to Home at https://192.168.1.10:8443 is only there, and stays there: this Pi gets what they measure from the move on. Nothing is deleted: keep that lead's InfluxDB and its disk.
Type the word (promote) to go ahead: promote
Type 'accept the risk' to go ahead despite the RISK lines above: accept the risk
```

In a script, `--yes` alone is then refused and changes nothing; add
`--accept-risk`. A `NOTE:` line instead means that the old lead could not
tell (an older release, or a probe it has had no report from yet), or that
it has already handed over and this run finishes the move: those lines are
said, and nothing more is asked.

After the move, every view on the new lead says from when it has that
probe: `fleet nodes` and **Fleet – Nodes** (`replicating, history here
starts 2027-01-15 08:50`), and `fleet status` (a `history:` line). The
copy is verified from there on, never from before. That time is the
probe's first report to the new lead: for a probe that was offline during
the move, points a little older than it can be there too.

**To see the older history, open the old lead's Grafana**: its Fleet views
stay as they were at the move. So for such a probe:

- keep the old lead's InfluxDB and its disk, and back it up (`sudo
  smoking-pi backup` on it);
- do not run `fleet delete-data` there for it. The command says when it is
  about to delete the only copy.

Copying that history from lead to lead is the way this will be solved. It
is not built yet, and nothing here depends on it: the old lead's data does
not expire unless `FLEET_STORE_RETENTION_DAYS` is set there.

**Moving back** to the old lead brings the older history back on screen,
since it never left. What the probe measured in between is then on the
other lead, and the row says so: `lacks 2027-01-15 08:50 to 2027-01-20
10:00`.

**A probe that had no store only for a time** and has its store again
([Coming back](probe-no-store.md#coming-back)) is not named: it copies the
history it has, and the weeks it kept nothing stay on the lead that led
then, with no line that says so. Read [that
page's](probe-no-store.md#when-the-lead-role-moves) note before you move
the lead.

### If it stops half-way

`fleet lead promote` is safe to stop and to run again, at every step:

| It stopped | What is true | What to do |
| --- | --- | --- |
| before the old lead answered (the old lead unreachable, a refusal) | nothing changed | fix what it says; run it again |
| after the old lead handed over, before this Pi finished | the old lead is retired, this Pi is not yet the lead: **no lead serves**, probes queue their data | run `sudo smoking-pi fleet lead promote` again on this Pi: the old lead answers the same handover again, and this Pi finishes. **If this Pi (or its disk) is lost at that moment**: restore its backup taken while it was a standby (`sudo smoking-pi restore`, on this Pi or a replacement at the same address), then run `fleet lead promote` there; the old lead answers it the same. Without such a backup: on the retired lead, `sudo smoking-pi fleet lead promote --old-lead-gone` takes the role back from its own records ([When the lead is lost](#when-the-lead-is-lost)) |
| after this Pi became the lead, before its service started | this Pi's records say it leads; its service is stopped | run it again: it only starts the service and finishes its own steps |

Running it again on a Pi that already leads says so and changes nothing.

### The old lead's own probe

If the old lead measures (lead mode `node`, as most do), its own
measurements were in its local bucket, which its Fleet views read directly.
A lead never replicates to itself: its agent, a probe of the fleet it
leads (`fleet init` and `fleet lead promote` join it), gets no store there,
and the lead refuses any write from it to its own store. So nothing of the
lead's own data is ever written twice.

After the move:

- **its agent is in the fleet** (`fleet status` there says `enrolled: yes`;
  `fleet nodes` on the new lead lists it): nothing to do. At its next report
  (within a minute) the retired lead hands it the new list; the new lead
  gives it a store, its own `node-<id>` bucket there, under the same node
  id; its new measurements go there within minutes, and it copies its
  history from when its agent joined, minus `FLEET_STORE_SEED_DAYS` (30),
  at most 64 KiB/s ([The history copy](#the-history-copy)). The minutes
  while the role was moving are in that copy: the old lead kept measuring
  into its own bucket, and the copy reaches up to when the new lead asked
  for it. A point the copy and the replication both carry is one point
  (same series, same time), never two. To copy further back, raise
  `FLEET_STORE_SEED_DAYS` on the new lead before the move;
- **its agent is not** (a lead set up before this release, whose `fleet
  status` says `enrolled: no: its own measurements would not follow…`):
  its measurements reach the new lead only once it joins. Best before the
  move, on the active lead: `sudo smoking-pi fleet join --self`. After it,
  from the new lead:

```bash
sudo smoking-pi fleet token --name "Home"      # on the new lead
```

```bash
sudo smoking-pi fleet join                     # on the old lead; paste it
```

The same holds after `fleet lead promote --old-lead-gone`: if the old lead
comes back, it steps down and its agent follows the new lead's list; the
new lead knew its node from its last copy (when the agent joined before
it), and copies its history, the time it was away included.

The new lead reads its own data from its own bucket, as every lead does.
Its own agent, if it was a probe of the fleet, stops sending to the old
lead by itself (`fleet lead promote` drops that replication); if it was
not, `fleet lead promote` joins it now, so that the next move takes its
measurements along too.

### Moving back

The same command, on the old lead (retired):

```bash
sudo smoking-pi fleet lead promote
```

No root key is needed: a retired lead keeps its signing key (where the
root key itself is after a move: [The root key](#the-root-key)). That also
means **a retired lead keeps the power to become the lead again**; to take
it away (the old Pi given away, say), `sudo smoking-pi fleet lead remove
NAME` on the active lead: removed from the roster, it can ask for nothing. Its probes'
buckets are still there; each probe copies the gap since the move (from
when the old lead retired, minus an hour; at most the last
`FLEET_STORE_SEED_DAYS` days), except [a probe with no
store](#probes-with-no-store), whose gap stays on the other lead. The Pi that led meanwhile
retires in its turn and keeps what it received.

### What stays on a retired lead

Everything: its signing key and certificates, its records of the probes,
and every probe's data up to the move. Its Fleet service keeps running,
serves no probe, and tells late probes where the lead is now; keep it
running until every probe holds the new list. `smoking-pi disable
fleet-lead` there stops it (it then tells nobody anything) and removes its
Fleet folder from Grafana when empty; its state stays in its volume, and
`smoking-pi enable fleet-lead` brings the retired lead back as it was.
`fleet lead leave` refuses on a retired lead. On a retired lead, `fleet
nodes`, `fleet lead list` and `fleet ca …` work; `fleet token`, `fleet
revoke`, `fleet label` and the `fleet lead` commands that change the fleet
refuse and name the active lead (its records went to the new lead at the
move; a change here would reach nobody). Its probes' copies stay until you
delete one: `fleet delete-data NAME` there deletes the copy it kept at the
move, after you type the probe's name; nothing else of the fleet is touched.
For a [probe with no store](#probes-with-no-store) that copy is the only one.

**Do not take a retired lead back to v2.59.0 or older** with its Fleet
service on: those releases do not know a lead can retire (v2.59.0 has the
standby, not the move). Stop its Fleet service first (`smoking-pi disable
fleet-lead`).

## When the lead is lost

"Lost" means **gone for good**: its SD card died with no backup, it was
stolen, it burned, it was given away wiped. A lead that is restarting,
being upgraded, unplugged for an afternoon or cut off by its network is
**not** lost: wait for it. Probes keep measuring and queue what the lead
has not received (about two weeks of it, [When a probe or the lead is
offline](#when-a-probe-or-the-lead-is-offline)), and nothing is lost when it
answers again.

| Does the active lead answer (any of its addresses)? | Is there another lead? | Its records | What to do |
| --- | --- | --- | --- |
| yes | – | – | nothing to recover. If it answers but misbehaves, fix it, or move the role while it is up ([Moving the lead](#moving-the-lead)) |
| no, for less than an hour (a restart, an upgrade, a network cut) | – | – | wait. The doctor on a standby says nothing about it before an hour and six failed copies in a row |
| no, gone for good | a standby | its copy is minutes old (`fleet status` there: `copy: ok … taken …`) | on the standby: `sudo smoking-pi fleet lead promote --old-lead-gone`. Lost: at most the last 10 minutes of the old lead's changes |
| no, gone for good | a standby | its copy is older (copies failed for a while before the lead died) | the same command; lost: every change after that copy (it says how old) |
| no, gone for good | a **retired** lead (the lost lead is the one it handed the role to) | its own records, as they were at that move | on the retired lead: `sudo smoking-pi fleet lead promote --old-lead-gone`. Lost: everything only the lost lead knew since the move |
| no, gone for good | none | – | **without a standby, restore the lead's backup: there is no command.** `sudo smoking-pi restore` on a Pi at the same address ([A lead restored from an older backup](#a-lead-restored-from-an-older-backup)) |

### Taking the role without the old lead

On the standby (or the retired lead):

```bash
sudo smoking-pi fleet lead promote --old-lead-gone
```

It first knocks on **every address of the active lead** (5 seconds each),
over TLS against the fleet's root, and sorts what it finds:

When that check fails, it does not guess from the error. It connects
again without checking anything, reads the certificates the peer actually
presents, and looks whether they are a lead's of this fleet:

| At the address | It counts as | What happens |
| --- | --- | --- |
| a lead of this fleet: it answers over the fleet's TLS, or it presents a lead's signing certificate or a certificate one issued, even when the check failed (an out-of-date certificate, a chain without its intermediate, a TLS version it refuses) | **the lead answers** | refused, "use the planned move", naming the address and how it answered |
| nothing accepts a connection: refused, no route, or the connection attempt itself gets no answer in 5 seconds | **gone** | goes on. A connection attempt that times out is said in a `NOTE:` line: from this Pi, a Pi that is off and a firewall dropping this Pi's packets look the same |
| something that is provably **not this fleet's lead**: a plain HTTP server (no TLS), or certificates that no lead of this fleet issued (the address went to another device) | a **risk** | goes on only if you accept it (below) |
| nothing can be told: the connection is accepted but then nothing comes in time (a lead that hangs, or a paused container behind a proxy that accepts connections for it), or no certificates could be read (an EOF, a reset, a refused handshake: a lead restarting or overloaded looks like this), the name does not resolve from this Pi (its own resolver may be what is broken), or this Pi does not hold the old lead's signing certificate to check them | a **risk** | goes on only if you accept it |

Each risk says it plainly: if the lead is in fact alive, the fleet will
have two leads, and its probes will be split between them until one steps
down.

It also asks the other leads of the roster, and stops if one of them
already took the role. Then it says what it would lead from, how old that
is, how its copies were going, and what is lost:

```
No lead of this fleet answers, from this Pi, at the address(es) of the active lead, Home at https://192.168.1.10:8443.
This standby's last copy of the lead's records was taken at 2027-01-15T08:50:00Z: it is 12 min old (6 probe(s)). Enrollments, labels and REVOCATIONS made on the old lead since then are not on this Pi.
Its copy loop: failing, last success 2027-01-15T08:50:00Z, 1 failure(s) in a row, last error: https://192.168.1.10:8443: timeout.
A copy that worked minutes ago, and a lead that does not answer from here, can be a broken path between these two Pis rather than a dead lead. Check first: on a probe, 'smoking-pi fleet status' (its lead now, its last heartbeat): if probes still reach the old lead, it is alive; from another machine, whether the old lead's port answers.
LOST: what the old lead did after the copy: probes that joined after it must join again; probes revoked after it are active here again: REVOKE THEM AGAIN; labels changed after it are as they were. Probes it renewed after the copy are adopted.
Nothing is deleted, here or anywhere. Probes' data since then comes back from the probes.
Do this only if the old lead is gone for good, not restarting or cut off for a while: if it is ever started again it steps down by itself, reports the revocations made on it, and keeps what it received meanwhile.
Type the fleet's name (Home fleet) to go ahead:
```

**"Does not answer from here" is this Pi's view only.** If the two leads
cannot reach each other while the probes still reach the old lead (a
broken route, a firewall between two sites), the old lead is alive, and
this would make a second lead. Check from a probe first.

Type the fleet's name. (In a script: `--fleet-name "Home fleet"`; `--yes`
does not apply.) When there is a **risk** (a line starting `RISK:`), it
also asks you to type `accept the risk` (`--accept-risk` in a script). The
risks are:
- records **more than an hour old** (the doctor's own threshold);
- something that is not this fleet's lead answers at an old lead's address;
- nothing can be told from here.

A timed-out connection attempt is not a risk: it is what a Pi that is off
looks like, the very case this command is for. It is said, in a `NOTE:`
line, because a firewall dropping this Pi's packets looks the same; if
the old lead may be running behind one, stop it first (unplug it). A
connection that is accepted and then hangs is never counted as gone.

This Pi
becomes the lead at a new lead list epoch. In its roster, the old lead is
**retired**, and awaits its confirmation. No root key is needed, and nothing
is deleted on any Pi. Each probe then finds the new lead by itself, from
the lead list it already holds:
- It cannot reach the old lead, so it tries the next address in its list,
  this Pi's.
- It takes the new list there.
- It renews its certificate from this lead.
- It sends what it queued.
- It copies its history here (64 KiB/s, as after a planned move).

A [probe with no store](#probes-with-no-store) has no history to copy: what
it sent to the old lead was only there. The command names such probes in a
`NOTE:` line, not a risk: not going ahead would not bring that history
back. If the old lead's disk can still be read, keep it; its last `smoking-pi
backup` has that history up to when it was taken.

### What is and is not recovered

| | After `--old-lead-gone` |
| --- | --- |
| every probe that was in the copy | follows by itself; its data since the copy arrives from its queue, its history from its own disk |
| a probe the old lead **renewed** after the copy | **adopted**, then renewed from the new lead at once; `fleet nodes` shows `active, adopted`. Adopted only if: its new certificate chains to the fleet's root through the old lead's signing certificate (which the copy carries); it was issued before the takeover, with an ordinary lifetime; it names a probe the copy knows and does not show revoked; it has not expired; that probe was neither adopted nor renewed here already; and it is within **90 days** of the takeover (a certificate's whole life: by then every one the old lead issued has expired). Adoption closes by itself when every active probe renewed here, or at the end of the 90 days; `fleet nodes`, `fleet status` and the doctor show which |
| a probe that **joined** after the copy | refused (`unauthenticated`): the new lead never heard of it. On it, `sudo smoking-pi fleet leave --force`, then join again with a join string from the new lead |
| a probe **revoked** after the copy | active again: **revoke it again** on the new lead (the command says so, and `fleet nodes` there opens with it until the old lead is settled). If the old lead comes back, it reports the revocations made on it as it steps down. The new lead **does not apply them by itself**: only you can tell whether the old lead's word is good (whoever holds its key could claim every probe revoked, and a revocation is undone only by joining again). `fleet nodes`, `fleet status` and the doctor list the exact `sudo smoking-pi fleet revoke …` lines to run |
| names, sites and labels changed after the copy | as they were in the copy |
| a standby waiting for approval | its request is lost: ask it to join again |
| a retired lead taking the role back | it knows only the lead it handed over to. If that lead answers (retired since, say), it is refused and told which lead leads now. If none answers, it cannot know about a lead after that one: it says how old its own view of the fleet is (the lead list epoch, and when it handed over) |
| the old lead's **own** measurements (when it measured) | on its disk, gone with it, unless its own agent was a probe of the fleet *and* its data had already reached the lead. Nothing brings back what only that disk held |

The window is at most 10 minutes (the copy's period) while the standby's
copies worked; the command says how old the copy is.

**If the old lead is not coming back, take it out:** `sudo smoking-pi fleet
lead remove NAME` on the new lead. Until then, its signing key is still
trusted, for adoption during the 90 days, and by probes that list it.
Whoever holds that Pi or its disk holds the key: a stolen or discarded
lead could present probes' certificates it made, or claim revocations.
Removing it ends all of that.

The bounds on adoption that matter are the 90-day window, once per probe,
probes known and active in the records, and `fleet lead remove`. The
"issued before the takeover" rule does **not** stop a holder of the old
lead's key, who can backdate what it makes. It only refuses a certificate
that says it was made later. One honest side effect: a certificate the old
lead made while its clock ran more than 5 minutes ahead is refused too,
and that probe needs a new join.

Revocations the old lead reports (below) stay listed until each probe is
revoked here, or until `fleet lead remove` of the old lead dismisses the
whole list. Only the first 256 are listed, and the rest are counted ("N
more reported, not shown").

### If the old lead comes back

A lead that was only thought lost (a power supply replaced, a disk that
came back) still believes it leads, at the older epoch. It **steps down by
itself**:
- At start, and every minute while it serves, it asks the other leads of
  its roster who leads.
- When one answers that it took the role, it takes that lead's roster, in
  which it is retired.
- It closes its probes' stores and serves no probe again, across restarts.
- It tells the new lead it stepped down.

A probe that holds the new list and reaches it also makes it stop, which
covers leads that cannot reach each other. Its `fleet status` and the
doctor say "stepped down". It steps down even when it was restored from a
backup older than the takeover, or when a probe made it catch up above
the new lead's epoch: the new lead's roster names it retired, and that
decides. The new lead never steps down to a lead it replaced (unless
that lead also lists it retired and its term began later: [Two leads
serve](#two-leads-serve)), and probes
that still hold the old lead's higher list make the new lead catch up
above it (at most 8 above, three times per takeover: further above, the
doctor warns and `sudo smoking-pi fleet lead catch-up` does it). The
same goes for a list the old lead published at exactly the new lead's
version (the new lead starts one above its copy, and the old lead may have
changed its list once after that copy): the new lead moves one version up
at that probe's next report, and every probe follows.

When the role was taken from records that missed **more than 8** list
changes (an old copy, or a retired lead's records from long before), the
new lead does not move above the lost lead's lists by itself, and probes
that took one of those keep it. Their data still reaches the new lead
(its address is in their list, and they try it when the lost lead does
not answer), but they take no list it publishes (a new standby, a changed
address) until you run, on the new lead, `sudo smoking-pi fleet lead
catch-up` (or `sudo smoking-pi fleet lead remove OLD`, which also
publishes above them). Until then `smoking-pi fleet status` on the new
lead says "N probe(s) hold a newer one", the doctor warns that probes hold
a newer lead list (and, for a day, that a probe reported the replaced
lead's list too far above to act on), and `fleet status` on such a probe
still names the lost lead as its current one.

Between its start and its first check (seconds), it may serve a probe that
was off too and still holds the old list. What that probe sends it then
**stays there**. Nothing is lost:
- once the old lead steps down, the probe follows to the new lead;
- the new lead asks it for its history, which covers those points: they are
  on the probe's own disk.

Then, on the **active** lead, choose:

```bash
sudo smoking-pi fleet lead standby Home    # it copies the records again and can take the role
```

```bash
sudo smoking-pi fleet lead remove Home     # out of the fleet for good
```

`fleet lead standby` publishes a new lead list, with the old lead in it as
a standby; probes take it at their next report. The old lead, running all
along (no restart needed), takes the new roster with its next copy, within
10 minutes: `fleet lead list` there then says `standby`. To move the role
back to it, use the planned move ([Moving back](#moving-back)).

`fleet lead leave` does **not** delete such a lead's state. It was the
fleet's first lead, not made by `fleet lead join`, and its state holds the
fleet's root certificate, its records and perhaps the root key. `leave`
deletes only what `fleet lead join` made. To stop it, use `sudo smoking-pi
disable fleet-lead`, which keeps everything.

Nor does it delete a standby that **led** for a while (joined as a
standby, promoted, then moved back or stepped down, and made a standby
again): it keeps the signing key it issued probe certificates under, and
its records from when it led, as a retired lead does. To delete it all the
same, first take it out of the fleet on the active lead (`sudo
smoking-pi fleet lead remove NAME`); then `fleet lead leave` there deletes
it, and says that its signing key and those records go too. It deletes it
only once that Pi has **heard** that it was removed: it hears it at its
next copy of the active lead's records, every 10 minutes while its lead
service runs, so for up to 10 minutes after the remove `fleet lead leave`
there still refuses, and says it waits for that. `sudo smoking-pi restart
fleet-lead` there asks at once; `fleet status` there then says `removed
lead`, and `fleet lead leave` deletes it. A Pi whose lead service is
stopped (`disable fleet-lead`) never hears it.

### The doctor's part

- **On a standby**, when the active lead has not answered for **over an
  hour** and **six copies in a row** failed, the doctor names `fleet lead
  promote --old-lead-gone` and says it is refused while the old lead
  answers. Shorter outages (restarts, upgrades) get no such suggestion; a
  copy older than an hour for another reason is a plain warning.
- **On a lead that took the role without the old one**, the doctor warns
  until every old lead has confirmed it stepped down, or was removed. It
  also lists the probes it adopted, and whether adoption is still open
  (until when). It warns, with the exact `fleet revoke` lines, while the
  old lead has reported revocations that you have not applied.
- **On a lead that stepped down**, it says so and names `fleet lead
  standby` and `fleet lead remove` (to run on the active lead).

## Leaving, revoking and deleting

### Leaving a fleet

On the probe:

```bash
sudo smoking-pi fleet leave              # waits up to 15 minutes for the queue
sudo smoking-pi fleet leave --wait 3600  # waits up to an hour
sudo smoking-pi fleet leave --force      # leaves now
```

The probe first sends whatever is still queued for the lead, then tells
the lead it is leaving, removes its key and certificate, and turns its
Fleet service off:

```text
Sending what is still queued for the fleet store first (at most 900 s; --force skips this).
  2.1 MiB still to send (of 2.1 MiB); the store's last answer: 204
The queue is empty: everything this node measured has reached the store.
Left fleet 0b1e2f3a-5c6d-4e7f-8a9b-0c1d2e3f4a5b: the lead was told, and the key and certificate are removed.
This installation is standalone again. Its measurements and history are untouched.
```

If the queue does not empty in time, or no lead answers, **nothing is
removed** and the probe stays in the fleet: try again later, or use
`--force`. With `--force` the probe leaves without waiting: what was still
queued never reaches the lead (it stays in the probe's own data), and a lead
that was not told keeps listing the probe as active until its operator
revokes it.

**Leaving never deletes a measurement on the probe**, and the probe keeps
its id. On the lead, the probe's data stays (`closed (kept)`) until someone
deletes it. Joining again later, with a new join string, reuses the same
place on the lead, and the lead asks for a copy of the gap.

### Revoking a probe

On the lead, to cut a probe off (a Pi you gave away, one that was stolen,
one you no longer manage):

```bash
sudo smoking-pi fleet revoke Cabin
```

```text
Revoked node 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b (Cabin). Its writes to the store are refused from now on and its next heartbeat is told to stop; only a new join string brings it back. Its data stays on this lead (smoking-pi fleet delete-data removes it).
```

Its writes are refused at once, and its next report tells it to stop. On
the probe, `fleet status` then says it was revoked; it keeps measuring on
its own, and `smoking-pi fleet leave` there clears what is left. Revoked
and departed probes stay listed in `fleet nodes`.

### Deleting a probe's data

Only for a probe that was revoked or that left (an active probe is
refused: revoke it first):

```bash
sudo smoking-pi fleet delete-data Cabin
```

```text
This deletes everything node 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b (Cabin) sent to this lead: bucket node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b.
The node's own measurements, on the node, are not touched. It cannot be undone.
Type the node name (Cabin) to delete its data:
```

`--yes` skips the question, for a script. A probe that rejoins while you
type keeps its data. Nothing on the probe itself is touched.

### What remains after disable

`smoking-pi disable fleet` and `smoking-pi disable fleet-lead` stop a
service; they do not leave or end the fleet.

On the lead, `disable fleet-lead`:

- stops the `fleet-lead` service: probes cannot reach it and keep their
  measurements queued, and measuring, on their own;
- recreates Grafana without the Fleet views: the Fleet dashboards go, and
  so does the folder titled **Fleet** when nothing else is in it (no
  dashboard, subfolder, alert rule or library panel). A folder that holds
  anything of yours is kept, and the command says so; when Grafana cannot
  be asked, the command says to delete the empty folder in Grafana;
- **keeps** the fleet: its certificate authority, its registry of probes
  (the `fleet-lead-state` volume) and every probe's data in InfluxDB;
- **keeps** `FLEET_LEAD_URLS`, so that `smoking-pi enable fleet-lead`
  serves the same fleet again. Meanwhile `fleet status` shows the setting
  as kept, not in use:

```text
  role:       none (Fleet is off: smoking-pi enable fleet)
  leads:      none in use (FLEET_LEAD_URLS keeps https://192.168.1.10:8443 for when Fleet is turned on again)
```

On a probe, `disable fleet` stops its Fleet service and keeps its
enrollment: `smoking-pi enable fleet` resumes reporting. To end a probe's
membership, `smoking-pi fleet leave`; to cut it off from the lead,
`smoking-pi fleet revoke`. Nothing of the fleet is deleted except by
`fleet delete-data` (a probe's data on the lead) and `smoking-pi purge`.

## The history copy

New measurements reach the lead as they are made. For what the probe
measured **before** it joined, the lead asks it once for a **history copy**
(also called the seed): by default the last 30 days
(`FLEET_STORE_SEED_DAYS` on the lead; `0` copies none).

- **It is rate-limited.** It uses at most 64 KiB/s (half a megabit): the
  lower of what the lead asks and `FLEET_SEED_KIBPS` on the probe. A Pi's
  month is roughly 0.15–0.2 GiB, so the copy takes under an hour. It is not
  part of the [measurement budget](measurement-budget.md)'s estimate, which
  prices only the probes; the budget's measured traffic (the uplink meter,
  which counts everything on the interface) includes it. On a thin uplink,
  lower it on the probe:

    ```bash
    sudo smoking-pi config set FLEET_SEED_KIBPS 16
    ```

- **It resumes.** It goes an hour of history at a time and remembers where
  it got to, so a restart, a reboot or a lead outage continues from there.
  A point sent twice is still one point on the lead.
- **You can watch it.** `fleet status` on the probe shows its `seed:` line;
  **Fleet – Nodes** shows `seeding 42 %`, and the probe's Overview on the
  lead fills backwards as it goes.

| `seed` in `fleet status` | Means |
| --- | --- |
| `pending` | accepted, waiting for the probe's sending to be set up |
| `running` | copying; `copied up to` moves forward hour by hour |
| `paused` | the lead or the probe's InfluxDB is away; it continues by itself |
| `done` | the whole range is on the lead |
| `failed` | refused in a way a retry cannot fix; the error id is in `smoking-pi logs fleet-agent`. The lead asks once and does not ask again. |

After a probe rejoins, the lead asks for a copy of the gap since it left.

## Verifying the lead's copy

Replication can leave a hole in the lead's copy that only the probe still
holds: when the probe's queue fills (the lead away for weeks), when the
lead's InfluxDB refuses a batch of points, or when the replication was
removed and set up again. The probe and the lead now **check each other's
counts, hour by hour, and the probe sends again any hour the lead lacks**.
There is nothing to set up: a lead and a probe of this release do it by
themselves.

- **How.** Once an hour has settled (half an hour after it ended, and once
  the probe's queue has emptied since, so data still on its way is never
  taken for a hole), the probe counts that hour's measurements and sends
  the counts with its next report (a few hundred bytes). The lead counts
  the same hour in its copy and answers `complete` (it holds at least as
  many values of every measurement) or `missing`.
- **Repair.** A missing hour goes again through the same path as the
  history copy, at the same pace (at most 64 KiB/s), only while the
  replication has nothing waiting and after any history copy: it never
  slows down new data. A point sent twice is still one point. An hour the
  lead still lacks after three tries is marked **unrepairable** and tried
  again once a day.
- **The probe's data is the reference for what is missing, never for what
  the lead may keep.** "Complete" means the lead holds *at least* what the
  probe holds. A probe that lost its data (a new SD card, the same node id)
  never makes the lead delete anything; `fleet status` counts those hours
  as "the lead holds more".
- **Up to when.** The result is one time: the lead's copy is **verified
  complete up to** it. Nothing is deleted because of it, on the probe or on
  the lead.
- **What a count cannot see.** The check compares how many values each
  measurement holds in an hour, not which: a lead that lacks one target's
  points but holds as many extra of another's in the same measurement and
  hour would pass. Replication loses whole batches, not a target's points
  swapped for another's, so this does not happen in the holes above.
- **What it does not see.** Only the probe's counts reopen an hour. Points
  the lead loses after an hour was verified (deleted by hand, or a lead
  disk restored from an older backup) go unnoticed. A new lead or a store
  set up again starts the check over from the beginning.

Where to see it:

| Where | What it says |
| --- | --- |
| `smoking-pi fleet status` on the probe | `verified:   the lead's copy is complete up to 2026-12-08T09:00:00Z (from 2026-11-08T11:00:00Z; …)`, then hours waiting for the lead's answer, hours missing and being sent again (the oldest, when found), unrepairable ones, how many were repaired |
| the same on a [probe with no store](#probes-with-no-store) | `(from …)` is never before the current lead took the role; `nothing yet` until the first hour there has settled |
| `smoking-pi fleet nodes` on the lead | the `VERIFIED TO` column, and `3 h to repair` after the DATA phrase |
| **Fleet – Nodes** | the same phrase in the DATA column |
| `smoking-pi doctor --live` | on the probe, `fleet-probe-verified` warns when an hour stays missing for a day, or is unrepairable; on the lead, `fleet-lead-role` lists such probes |

The first check after joining (or after a new lead takes over) covers the
whole range the lead holds, by default the history copy's 30 days. It
counts one hour per query, spends at most 5% of the time counting, waits
while the Pi has less than 256 MiB of memory available, and stops for 6
hours if one hour takes 5 seconds to count, so on a Raspberry Pi the
first check takes a few hours, in the background;
after that, each new hour once, and the last 24 hours again every 12
hours, which catches points written late. A probe or a lead of an
older release does not take part: the probe's `fleet status` says `not
yet: no lead has asked to verify its copy`, and nothing else changes.

## Retention: what the lead keeps

**Nothing in a fleet deletes measurements by default.** Each probe keeps
its own full history, as it would alone. The lead keeps every probe's copy
**forever**: `FLEET_STORE_RETENTION_DAYS` is `0`, which means keep
everything. Data leaves the lead only when you delete it
([`fleet delete-data`](#deleting-a-probes-data)) or set a limit.

The cost is disk on the lead: about **1.7 GiB more per probe every year**
(10 probes: about 17 GiB a year), measured on an amd64 test machine at the
normal 300-second step, so take it as an order of magnitude. `df -h` on the
lead tells you how long yours lasts.

A limit, for a small disk:

```bash
sudo smoking-pi config set FLEET_STORE_RETENTION_DAYS 730
```

The command restarts the lead, which applies the limit to every probe's
copy and to the lead's own record of the fleet. From then on, data older
than that many days is deleted **from the lead**, continuously.

!!! danger "The retention limit is the one thing in Fleet that deletes data"
    Setting a number of days (or lowering it) deletes, **on the lead**,
    every probe's points older than that, and it cannot be undone.
    **Nothing is deleted on any probe**: each keeps its full history, and a
    history copy can bring a gap back to the lead only as far back as the
    probe still has it. Going back to `0` keeps everything from then on; it
    does not bring back what was already deleted.

Two more facts about deleting:

- A probe deleting its own data does not delete the lead's copy.
- Revoking a probe or a probe leaving deletes nothing: its data on the lead
  stays until [`fleet delete-data`](#deleting-a-probes-data).

## When a probe or the lead is offline

**The lead is away** (powered off, upgraded, its network down). Nothing on
the probes changes: they keep measuring and storing. Each probe's InfluxDB
keeps what it has not sent in a **queue** on the probe's disk and sends it,
in order, once the lead answers again. The queue holds 256 MiB by default
(`FLEET_STORE_QUEUE_MB`, set on the lead for every probe): an estimated
**two weeks** without the lead. That figure is an estimate from Fleet's
design tests (the queue's growth at the write rate before the exporters
began writing once per cycle); no queue has been run to its limit. A 10-minute cut catches up
in seconds; on staging, a lead down for a minute lost nothing and was
caught up within 45 seconds.

After 10 minutes without an answer, a probe's `fleet status` shows its link
to the lead as `failing`, with the attempts; the probe keeps trying, from
every 30 seconds up to every 30 minutes, for as long as it takes.

**When the queue is full** (the lead gone for longer than the queue
lasts), the probe keeps the oldest queued points and drops the newest ones
**for the lead**. Its own copy is untouched: the gap is only in the lead's
copy. `fleet status` shows `QUEUE FULL`, and **Fleet – Nodes** shows `queue
full`. Once the lead is back and the queue has emptied, the probe finds the
hours the lead lacks and sends them again
([Verifying the lead's copy](#verifying-the-leads-copy)); **Fleet – Nodes**
shows `N h to repair` until they are all there.

**A probe is away.** The lead shows it `silent` after 5 minutes, its line
stops, and the doctor on the lead warns after 15 minutes. When it comes
back, it sends what it queued, and the lead's copy fills in.

**A probe's certificate expires while the lead is away** (it renews by
itself from 60 days of its 90, so this takes a month without the lead).
Renewal needs the current certificate, so the probe stops sending and says
so. The way back is a new join: `smoking-pi fleet leave --force` on the
probe, a new join string from the lead, `smoking-pi fleet join`.

## Security in plain words

- **The fleet has its own certificate authority**, created by
  `fleet init` on the lead. Each probe trusts only that, never the
  certificates your system trusts for websites.
- **Joining** uses the join string: it names the lead, carries a one-time
  code, and carries the fingerprint of the fleet's certificate authority.
  The probe checks the lead against that fingerprint **before it sends
  anything**, so a join string from another fleet, or something pretending
  to be the lead, is refused.
- **Each probe makes its own private key**, which never leaves it. The lead
  gives it a certificate for 90 days, renewed automatically.
- **Every later connection is mutual TLS**: the probe proves who it is with
  its certificate, and the lead proves who it is with its own.
- **A probe can write only its own data.** On the lead, each probe has its
  own bucket, and a write-only key for that bucket alone. It cannot read
  anything, or write anywhere else.
- **The lead never connects to a probe, and cannot change what it
  measures.** It cannot touch a probe's targets, its env file, its settings
  or its software. What it can do is tell a probe, in its answer to the
  probe's report, to send its data somewhere else in the fleet, to take a
  new list of lead addresses, to renew its certificate, or to copy a span of
  its history; the probe's Fleet service carries those out.
- **The lead's port accepts nothing without a join string or a certificate
  the fleet issued.** Invalid join strings from one address are slowed down
  after five in 15 minutes; the codes are long enough that guessing is
  hopeless.
- **Revoking** a probe refuses its certificate on the very next request and
  deletes its write key.
- **Probes know which leads are the fleet's.** The list of lead addresses a
  lead hands its probes names each lead's signing certificate, and a probe
  talks only to a lead that presents one of them. A former lead, or any
  other machine that somehow holds a certificate of the fleet, is refused
  even if it takes over a lead's address. (A list from a lead of v2.58.0 or
  older names none; the probe then trusts any lead of its fleet, as
  before.)

What to protect:

- **The lead.** Whoever controls the lead's Fleet service can read, change
  and delete every bucket in the lead's InfluxDB: every probe's data, and on
  a lead that also measures, the lead's own. It is the one service exposed
  to the probes, which is why it runs with no privileges, a read-only
  filesystem, and an InfluxDB credential of its own rather than the
  administrator's: it cannot create users, change another user's password,
  or make itself an administrator. Whoever holds that credential can also
  give its InfluxDB user a password and sign in with the same rights. If
  you think it was taken over, `sudo smoking-pi fleet lead credential
  --rotate` replaces that user and deletes the old one, which ends every
  token and login made with it; an upgrade does not ([Who holds which
  credential](fleet-reference.md#who-holds-which-credential)).
- **The lead's Grafana.** Whoever can open it sees every probe's
  measurements and where each is connected.
- **Backups.** `smoking-pi backup` copies the volumes of the services that
  are on, so a probe's backup holds its private key (that is how a replaced
  SD card keeps its place in the fleet). Keep backups as private as the env
  file they also contain.
- **A standby, and a retired lead.** Each keeps its own signing key, and
  with it the power to take the lead role (`fleet lead promote`) for as
  long as it is in the roster. Protect it like the lead; when a former
  lead leaves your hands (given away, sold), `smoking-pi fleet lead remove
  NAME` on the active lead first ([Moving back](#moving-back)).
- **A removed standby.** `fleet lead remove` takes a standby out of the
  roster. But a Pi removed while it was off still holds its signing key, an
  old copy of the records and a roster naming itself a standby, and probes
  that were off during the removal still trust its signing certificate.
  Until its lead state is wiped, it could still claim the fleet from those
  probes. Nothing can stop that without a role certificate signed by the
  root, which is not built. When it next reaches the active lead, it is
  told it was removed: it records that and refuses every promotion from
  then on. The remedy is on that Pi: `sudo smoking-pi fleet lead leave`
  (`fleet lead remove` says so).
- **The root key**, below.

### The root key

The fleet's certificate authority has a **root key**, which could create a
whole new set of leads. `fleet init` leaves it on the lead, which does not
need it to serve probes. Once the fleet is set up, take it off the lead and
keep it somewhere offline: a file on a USB stick, or your password manager.
The lead keeps working without it: it is needed only to add a lead
([A second lead](#a-second-lead)). `smoking-pi fleet ca status` says where
it is.

**To a file** (a USB stick plugged into the lead):

```bash
sudo smoking-pi fleet ca offline-root /media/usb/fleet-root-key.pem
```

The command refuses a place in memory that vanishes at a reboot (`/tmp`,
`/dev/shm`, `/run`, any tmpfs), writes the key (mode 0600), flushes it to
the disk, has the lead check that the copy is its root key, and only then
deletes it from the lead. The file is then the only copy: keep the stick in
a drawer. `smoking-pi fleet ca restore-root FILE` puts it back, after
checking it is the same key.

**To a password manager**, in two steps, with the key never in a file on
either machine. Every password manager with a command line works the same
way: one command that stores what it reads on stdin, one that prints what
it stored. The lead's side is two commands:

- `smoking-pi fleet ca export-root` writes the key to standard output and
  **leaves it on the lead**. It refuses when its own output is a terminal
  (run on the lead's screen, or through `ssh -t`), and when the lead
  service is not running (a one-off container would keep the key in its
  Docker log on the disk until removed).
- `smoking-pi fleet ca remove-root -` reads the copy you stored back on
  standard input, and deletes the lead's key only when the lead finds that
  copy is **exactly** its root key: not another key, not a copy cut short,
  not the key with other text around it. A copy that fails changes nothing,
  so a bad copy never becomes the only one.

The password manager usually runs on your own computer, not on the Pi, so
the commands run there and reach the lead over SSH. With 1Password's
command line, `op` (signed in on your computer), and the lead reachable as
`lead` (`ssh lead` logs you in):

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

Set `VAULT` to the name of one of your own vaults first: there is no vault
name every account has (`op vault list` shows yours), and a name your
account does not have makes step 1 fail. Name it (`--vault "$VAULT"`) in
every line, or the item lands in, and is looked up in, whatever your `op`
setup takes by default.
Keep one item of that title: with two, `op document get` cannot tell which
you mean and prints neither. 1Password's own documentation has the rest
of `op`; any other password manager's two commands take the same places.

**Type the whole line, pipe included, before you press Enter.** Over
`ssh lead '…'` (no `-t`) the lead's output is a pipe even when yours is a
terminal, so the lead cannot see that the `| op …` part is missing: step 1
without it prints the key on your own screen (close that terminal, and
clear its scrollback). Step 2 without the part before `|` waits for a key
on your keyboard: press Ctrl-C; nothing changes on the lead.

Step 2 is the check: what it reads is what 1Password holds, not what left
the lead. If anything else got into the pipe at step 1 (a line your
`.bashrc` prints on every SSH login, a warning), or the store was cut
short, step 2 says so, the key stays on the lead, and you store it again
(delete the bad item first). No checksum to compare by hand, nothing to
`shred`.

Later, with the key in 1Password (`VAULT` set as above):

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

`--root-key -` and `restore-root -` read the key into memory, use it, and
write nothing of it but what they did before with a file (`restore-root`
writes the key itself, without any text that came around it). Both refuse
a terminal on stdin (a key is never typed or pasted), an empty one and
more than 16 KiB. With `--root-key -` there is no prompt to answer (the
key took the stdin it would read), and `--yes` is not accepted: it would
sign whatever request the lead holds under that name when the line runs.
`--confirm LEAD_ID:KEY_SHA256` says what you compared; if the request
changed since you looked, nothing is signed. If `op` is installed on the
lead itself, drop the `ssh lead` part and run the same commands there.

**`sudo` over SSH.** `ssh lead 'sudo …'` gives sudo no terminal, so it
cannot ask for a password. On Raspberry Pi OS the first user's sudo asks
none, and the lines above work as they are. If yours asks, sudo stops
(`sudo: a terminal is required to read the password`, then `sudo: a
password is required`) and runs nothing: at step 1 the password manager
receives nothing (delete the empty item it may have made), at step 2 and
later nothing changes on the lead. Do not add `-t` to ssh to get the
prompt: the key would then cross a terminal, which turns its line ends
into CRLF and mixes the password prompt into it, and `export-root`
refuses one. If sudo asks you for a password, use a file on the lead
instead (`offline-root` to a USB stick, logged in on the lead), or run
these lines from an account whose sudo asks none. Do not write a sudoers
rule that lets `smoking-pi` run without a password just for this: on an
install from a clone, the command is a link into a folder your own user
can change, and the rule would hand out root.

**Is an SSH pipe safe for it?** Yes, to your own password manager: the key
crosses the network encrypted end to end between the lead and your
computer (SSH checks the lead's host key), is written to no disk on either
side (`export-root` runs only in the running lead service, whose command
output Docker does not log), and arrives in a vault that encrypts it. What
not to do with it: send it by email or chat, put it on a share or cloud
folder that is not encrypted, print it to a terminal (it stays in the
scrollback), or leave a copy in a file on the lead or on your computer
next to the vault.

The root key signs one thing: the signing certificate of a second lead,
when you approve one ([A second lead](#a-second-lead)). With the key on the
lead, `fleet lead approve` uses it there; with it offline, `fleet lead
approve NAME --root-key FILE` (or `--root-key -`) reads it, signs, and
writes nothing of it on the lead. What of this has been tried on a real Pi:
[What has and has not been tried](#what-has-and-has-not-been-tried).

**After a move** ([Moving the lead](#moving-the-lead)) the root key stays
where it was: the move needs it nowhere and copies it nowhere. If it was
online on the old lead, it is still there, on a lead that is now retired;
if you took it offline, it is still in your file.
- `fleet ca status`, `offline-root`, `export-root`, `remove-root` and
  `restore-root` act on **this host's** copy, whatever the role. Run
  `fleet ca offline-root FILE` (or `export-root` and `remove-root -`) on the
  retired lead to take its copy offline, as on any lead.
- The new lead signs with it only through `fleet lead approve NAME
  --root-key FILE` (or `--root-key -`), on the new lead.
- `fleet ca restore-root` is refused on a standby: a standby signs nothing,
  so the key there would only be one more copy to lose.

### Two installations, one node id

Each installation has a **node id**, created once and kept in its env file
(`FLEET_NODE_ID`); it is never set by hand, and `smoking-pi config set
FLEET_NODE_ID` is refused. Restoring a backup onto a second machine while
the first keeps running gives two installations the same id. The lead
notices when both talk to it: it marks the probe `conflict`, refuses both
(`duplicate_node`), and their `fleet status` says so. It does not guess
which is the original. To resolve it: on the lead, revoke the probe; keep
one installation, and on it run `smoking-pi fleet leave --force` and then
`smoking-pi fleet join` with a new join string. The other one needs a fresh
env file (a new install) before it can join.

The opposite mismatch is caught on the probe itself: if `FLEET_NODE_ID`
does not match the id its Fleet service enrolled under (an older env file
restored beside a newer volume, or the reverse), it sends nothing and `fleet
status` says `identity_mismatch`. If its enrollment file is unreadable,
`state_corrupt`. Both wait for a person: `smoking-pi fleet leave --force`,
then a new join.

### Where the secrets live

| Secret | Where | Never in |
| --- | --- | --- |
| Join string | nowhere on the probe: read from the terminal or stdin, sent once; the lead keeps a fingerprint only | arguments, the environment, the env file, logs, status |
| Probe's private key | the probe's `fleet-agent-state` volume, mode 0600 | any message |
| Probe's write key for the lead | the same volume, and the probe's InfluxDB (which never shows it back) | logs, status, reports |
| Root key | the `fleet-lead-state` volume of the lead that created the fleet (still there after a move, on a retired lead), mode 0600, until `fleet ca offline-root` moves it to a file you keep, or `fleet ca export-root` and `remove-root -` to your password manager; on `fleet lead approve --root-key FILE` (or `-`), read into memory for that signature only | any message, the standby, any log, a terminal, the network except an SSH pipe you run to your own password manager |
| Lead join string | nowhere on the new lead: read from the terminal or stdin, sent until approved; the active lead keeps a fingerprint only | arguments, the environment, the env file, logs, status |
| A standby's keys (its signing key, TLS key, client key) | the standby's `fleet-lead-state` volume, mode 0600 | any message |
| The lead's own keys (its signing key, its TLS key) | the lead's `fleet-lead-state` volume, mode 0600 | any message |
| Each Pi's InfluxDB administrator token (`INFLUX_TOKEN`) | its env file, given to a probe's Fleet service as to every service that writes InfluxDB; on a lead, **not** to its Fleet service | logs, status, any message |
| The lead's own InfluxDB credential (`FLEET_LEAD_INFLUX_TOKEN`) | the lead's env file, written by `smoking-pi` (`enable fleet-lead`, `upgrade`, `fleet lead credential`), never by hand; buckets and bucket tokens only | logs, status, any message |

The [reference](fleet-reference.md#secrets-in-detail) has the file paths
and how the code keeps secrets out of logs.

## Troubleshooting

Start with `smoking-pi fleet status` on the probe, and `smoking-pi fleet
status` and `smoking-pi fleet nodes` on the lead.

### The doctor's Fleet warnings

`smoking-pi doctor --live` on the lead runs every query of the Fleet
dashboards, like the others ([doctor](doctor.md)). Two Fleet warnings are
expected situations, not faults:

| Warning | Means | What to do |
| --- | --- | --- |
| `Fleet: no node with data on this lead yet, so these offer nothing to show` | a new lead, or a lead in its first minutes | nothing: it clears within minutes of a probe's first data. A lead that does not measure and has no probe stays so. |
| `Fleet: no recent data from Cabin · Lake: nothing in its bucket on this lead for 15 minutes` | that probe is off or cannot reach the lead | see [A probe went silent](#a-probe-went-silent) |

Any other error in a Fleet dashboard is a real failure. (On a Pi on its
own, an empty Overview is a failure too: there it means the Pi stopped
measuring.)

The doctor warns when the lead service still runs on InfluxDB's operator
token (`fleet-lead-credential`, [doctor](doctor.md#fleet-lead-credential)):
`sudo smoking-pi fleet lead credential` gives it its own, or says why it
cannot.

The doctor also checks that the lead is the fleet's current one
(`fleet-lead-role`, [doctor](doctor.md#fleet-lead-role)):

| Result | Means | What to do |
| --- | --- | --- |
| `ok … active lead, lead list epoch 3` | this lead serves the fleet | nothing |
| warning: `2 probe(s) hold a lead list newer than this lead's` | probes hold a list this lead never published: it was restored from an older backup, or another lead replaced it | `smoking-pi fleet nodes --json` shows each probe's `lead_epoch`. If this lead was restored from a backup: [A lead restored from an older backup](#a-lead-restored-from-an-older-backup) |
| failure: `the lead this one replaced (…) is still publishing lead lists` | this lead took the role without the old one, already published above that lead's lists three times, and a probe brought one again within the last day: two leads serve, or that probe is the problem. It goes once that lead says it stepped down (by itself, when both leads run this release) | see [Two leads serve](#two-leads-serve) |
| warning: `2 probe(s) hold another lead's lead list at this lead's own epoch` | probes hold a list, at the same version as this lead's, that another lead published. A list from the lead this one replaced with `fleet lead promote --old-lead-gone` is replaced by itself at the probe's next report, at most once in 10 minutes, so the warning goes; one that stays is from another lead | `smoking-pi fleet lead list` on each lead: if two leads each say they are active, see [When the lead is lost](#when-the-lead-is-lost) |
| warning: `at …, probe … claimed this lead's own lead list at epoch …, far above` | within the last day, a probe reported this lead's list more than 64 versions ahead, which a restored backup rarely explains; the lead did not act on it | look at that probe (`smoking-pi fleet status` there; `smoking-pi logs fleet-lead` has every such report), and revoke it if you do not trust it. If this lead really was restored from a backup that old: [A lead restored from an older backup](#a-lead-restored-from-an-older-backup). The warning goes after a day without another such report |
| failure: `this lead was replaced` | a probe reported a newer list from another lead of this fleet: this lead refuses every probe and collects no data | another lead took the role while this one was away ([When the lead is lost](#when-the-lead-is-lost)). On the active lead, `sudo smoking-pi fleet lead remove NAME` takes this one out; then `sudo smoking-pi disable fleet-lead` here. To keep it, restart it once (`sudo smoking-pi up`): it asks the active lead, steps down (the warning below), and `fleet lead standby NAME` there makes it a standby |
| warning: `this lead stepped down by itself at …` | this lead and another both served, each listing the other retired, and the other's term began later: this one stepped down ([Two leads serve](#two-leads-serve)); it serves no probe and keeps its registry and stores | `smoking-pi fleet status` on the other lead lists what it lacks. On the active lead: `sudo smoking-pi fleet lead standby NAME` (a standby again) or `sudo smoking-pi fleet lead remove NAME` |
| warning: `a lead that stepped down to this one had what this lead does not` | after two leads resolved: probes enrolled there (unknown here), revoked or named differently there; nothing of it was applied | `smoking-pi fleet status` lists each with its command; a probe unknown here joins again. Each line goes once this lead agrees; the rest: `sudo smoking-pi fleet lead dismiss-differences` |
| warning: `this lead stepped down at …` | another lead took the role while this one was away; this one serves no probe and keeps what it received | on the active lead: `sudo smoking-pi fleet lead standby NAME` (a standby again) or `sudo smoking-pi fleet lead remove NAME` |
| warning: `this lead took the role without the old lead … have not said they stepped down` | after `fleet lead promote --old-lead-gone`; lists the probes it adopted | nothing while the old lead is off. Started again, it normally steps down by itself and the warning goes; if it is running and still serves, see [Two leads serve](#two-leads-serve); gone for good: `sudo smoking-pi fleet lead remove NAME` |
| warning: `the active lead said this lead was removed from the fleet` | `fleet lead remove` took this standby (or retired lead) out; it learned so when it next reached the active lead, and refuses every promotion | `sudo smoking-pi fleet lead leave` here turns it off and deletes its lead state |
| warning (on a standby): `the active lead has not answered this standby for over 60 minutes` | an hour without the active lead, and six copies in a row failed | if the active lead is gone for good: [When the lead is lost](#when-the-lead-is-lost). If it is only down, bring it back |
| failure: `this lead is missing from its own fleet's lead roster` | its `fleet.json` was edited or restored from another lead | restore this lead's own backup |

Two checks watch the lead's copy of each probe
([Verifying the lead's copy](#verifying-the-leads-copy)):

| Result | Means | What to do |
| --- | --- | --- |
| warning (on a probe, `fleet-probe-verified`): `2 hour(s) of this probe's data have been missing on the lead since …` | hours found missing a day ago are still not repaired: repairs wait for the replication queue to empty and for the lead to answer | `smoking-pi fleet status` on the probe: a queue that does not move or a lead that does not answer comes first ([A probe sends nothing](#a-probe-sends-nothing)). It clears by itself once they are sent |
| warning (on a probe, `fleet-probe-verified`): `… still missing on the lead after three repairs` | the lead's InfluxDB refuses those points, or each copy fails on the way. The probe keeps them, and tries again daily | `smoking-pi logs fleet-agent` names each hour; on the lead, `smoking-pi logs fleet-lead` (lines with `missing`) and InfluxDB's own log say why |
| warning (on the lead, `fleet-lead-role`): `2 probe(s) report hours of their data missing on this lead for over a day` | the same, seen from the lead | the probe's own check says more |

Two checks watch the probes' certificates, which last 90 days and renew by
themselves from 30 days before they expire
([doctor](doctor.md#fleet-probe-renewal)):

| Result | Means | What to do |
| --- | --- | --- |
| warning (on a probe, `fleet-probe-renewal`): `this probe's certificate should have been renewed from …` | over a day past the renewal date, the certificate is still the old one. The probe measures and sends as usual meanwhile | the line names the last failed attempt and its error id: `smoking-pi logs fleet-agent \| grep ID` shows why. Then `smoking-pi fleet status` (does a lead answer this probe?) and, on the lead, `smoking-pi logs fleet-lead`. A lead that does not answer: [A probe went silent](#a-probe-went-silent) |
| failure (on a probe, `fleet-probe-renewal`): `this probe's certificate expires at …, in 5.0 days` | fewer than 7 days are left, and it was not renewed | as above, now: once it expires, the probe sends nothing |
| failure (on a probe, `fleet-probe-renewal`): `this probe's certificate expired at …` | it sends nothing to the lead | join again: `smoking-pi fleet leave --force` here, a new join string from the lead, `smoking-pi fleet join` ([When a probe or the lead is offline](#when-a-probe-or-the-lead-is-offline)) |
| warning (on the lead, `fleet-node-certificates`): `2 active probe(s) have fewer than 14 days left on their certificate` | those probes have failed to renew for over two weeks | `smoking-pi doctor --live` on each names the failed attempt |

### Two leads serve

Two Pis can both act as the fleet's lead when the lead role was taken
without the old lead (`fleet lead promote --old-lead-gone`) while that
old lead was not really gone, or when such takeovers went both ways. Each
then serves the probes that report to it. A lead that took the role
publishes its list above the old lead's at most three times per takeover;
after that, when a probe brings it the old lead's list again,
`smoking-pi fleet status` on it says `TWO LEADS:` and `smoking-pi doctor
--live` fails with "the lead this one replaced is still publishing lead
lists", naming the probes that reported it, for a day after the last
report or until that lead restarts (it keeps the report in memory). Only
the lead that receives such a report says so: the other one may show
nothing, or only probes holding a newer list. When each lead keeps its own
probes, no probe brings either lead the other's list, and nothing reports
it: the lasting sign is then the warning on the lead that took the role,
that the old lead "has not said it stepped down" while that lead is
known to be running.

**What resolves by itself.** When the two leads each list the other as
retired (a planned move X → Y, Y lost, X takes the role back with
`--old-lead-gone`, Y returns; or `--old-lead-gone` in both directions),
the lead whose term as the fleet's lead began **later** keeps the role and
the other steps down by itself, within a minute of reaching it. "Later" is
the lead list version at which each term began (its first setup, the
planned move to it, or its `--old-lead-gone`), never a clock: a lead that
took the role from another held a list naming that other as the lead, so
its own term begins above that one's. At equal versions, the lower lead id
steps down: that says nothing of what you meant, so after `--old-lead-gone`
on both leads from records that end at the same list, check which one kept
the role (`smoking-pi fleet status` on both) and use the planned move if it
is not the one you wanted. Both leads compare the same two fixed numbers,
so exactly one steps down, never both. A lead steps down this way only to
a lead whose claim is plausible (a term no later than its own list, a list
no more than 8 versions above its own) and never to the lead it took the
role from and still awaits. The claim is that lead's word: whoever holds a
retired lead's key can make it, so remove retired leads you do not keep as
standbys (`sudo smoking-pi fleet lead remove NAME`). Then:

- `smoking-pi fleet status` on the lead that stepped down says so, to
  whom and why ("stepped down: ... its term began at lead list epoch 5,
  this lead's at 4"), and lists the probes it enrolled and revoked during
  its term. It serves no probe, and keeps its registry and its stores.
- On the lead that kept the role, `TWO LEADS:` and the doctor's failure
  go once the other says it stepped down. It publishes its list once above
  the other's last one, so the probes that held the other's list take its
  own at their next report.
- What the other lead had that this one lacks, by its own report (not
  verified: check each line before running its command), is listed, never
  applied,
  under `DIFFERS:` in `smoking-pi fleet status` on the lead that kept the
  role, each line with its command, and the doctor warns while any is
  left:
  - a probe **enrolled on the other lead** while both served is unknown
    here and refused: it must **join again** (`smoking-pi fleet token`
    here, then `smoking-pi fleet join` on that probe). Its measurements
    from that time are in the other lead's store, which is kept, not
    deleted; nothing copies them here;
  - a probe revoked (or that left) there and still active here: `sudo
    smoking-pi fleet revoke PROBE` applies it;
  - a probe named or filed under a site differently there: `sudo smoking-pi
    fleet label PROBE --name NAME` takes that name.

  A line goes by itself once this lead agrees (the probe joined, was
  revoked, was renamed here). `sudo smoking-pi fleet lead dismiss-differences
  [LEAD]` drops the rest once you compared; it changes no probe and no
  measurement. A probe known to both leads keeps all its data: the lead
  that kept the role asks it for its history over the time it reported to
  the other (as when [an old lead comes back](#when-the-lead-is-lost)),
  and the other lead keeps what it received.

**What still needs you.** Nothing resolves by itself when:

- either lead runs v2.60.0 or older, or took its role before this release
  (it does not know when its term began);
- the lead that should step down cannot reach the other one (it is its own
  question to the other that steps it down);
- the other lead's list is more than 8 versions above this lead's, or its
  claimed term is above its own list: neither is what a lead that took the
  role from this one's records publishes;
- the lead that should step down took the role from the other without it
  and still waits for it to say it stepped down: it never steps down to
  that lead.

Each lead that sees such a case says so: `smoking-pi fleet status` shows
`TWO LEADS:` with the reason, the doctor fails, and the log says it once.
The lead that keeps the role shows `TWO LEADS:` too, saying the other steps
down when it next asks; the doctor fails if that has not happened within
10 minutes. Then the steps below apply.

A lead that stepped down tells the other, and sends it again until it gets
an answer (at most an hour apart, across restarts); its `fleet status`
says `NOT DELIVERED YET` meanwhile, and the other keeps warning. A probe
that replicated to the lead that stepped down is moved back to the other's
store at its first report there once 5 minutes have passed since that lead
last gave it a token (at once, if they already have); until then its
writes are held and stay queued in its InfluxDB, and then go to the lead
that kept the role.

First, **one probe alone** reporting it while the other lead's Pi is
verifiably off (powered down, its lead service disabled) is not two
leads: that probe is broken or not yours. Revoke it on this lead (`sudo
smoking-pi fleet revoke PROBE`), and look at it.

Otherwise, choose the lead to keep. Most probes reporting to it
(`smoking-pi fleet nodes` on each shows when each probe was last seen) is
the first criterion, but not the only one: what was done on the other lead
while both served is **not** on the one you keep: probes that joined or
renewed there, and above all **revocations** made there (a probe revoked
on the other lead is still active on the one you keep). Compare `smoking-pi
fleet nodes` on both before stopping one, and afterwards revoke again on
the kept lead every probe revoked on the other. Then, on the **other** Pi:

```bash
sudo smoking-pi disable fleet-lead
```

It stops serving, and its probes go to the next lead in their list, the
one you keep. Then on the lead you keep (OTHER is the other lead's name or
the short id `fleet status` shows):

```bash
sudo smoking-pi fleet lead remove OTHER
```

It publishes a list without the other lead, above the highest of the other
lead's lists any probe reported to this lead, and probes take it at their
next report. A probe that only ever reported to the other lead may hold a
list above that: `smoking-pi fleet status` here then says "N probe(s) hold
a newer one" (or "another lead's list at this epoch"); run `sudo
smoking-pi fleet lead catch-up` here, which publishes above every list the
probes report. A probe the other lead renewed that the kept one cannot
accept joins again (`smoking-pi fleet status` on that probe says so).
Data a probe sent to the other lead stays on that Pi.

### A lead lists another lead's address as its own

`smoking-pi fleet status` on the active lead says, under `problems:`:

```text
FLEET_LEAD_URLS names https://192.168.1.11:8443, https://100.64.0.11:8443, which the fleet's roster gives to another lead: the setting is ignored, and this lead serves under its roster's own addresses, https://192.168.1.10:8443, https://100.64.0.10:8443. Set them here: 'sudo smoking-pi fleet lead addresses https://192.168.1.10:8443,https://100.64.0.10:8443' (on this lead it sets FLEET_LEAD_URLS too)
```

This Pi's `FLEET_LEAD_URLS` names an address of another lead of the
fleet. A lead's setting is its own addresses only, so the active lead
ignores it and keeps the addresses its roster gives it, and says so at
every start. `fleet join --self` in v2.66.0 left it this way on an active
lead whose fleet had a standby: it wrote the whole lead list there.
Probes were not affected (they hold the same addresses), and once this
release starts the lead serves under its own addresses again; what is
left is the setting. Run the command the line names, on the active lead:

```bash
sudo smoking-pi fleet lead addresses https://192.168.1.10:8443,https://100.64.0.10:8443
```

It sets `FLEET_LEAD_URLS` to exactly the addresses the lead already
serves under: nothing restarts, and no probe sees a change. The line is
gone at the next `fleet status`.

On a standby or a retired lead the same line says the setting is used as
it is (its copy of the roster may not have caught up with an address
change yet). If the setting does name another lead's address, set its own:
`sudo smoking-pi config set FLEET_LEAD_URLS <its own addresses>`.

### A lead restored from an older backup

The lead hands its probes a list of lead addresses with a version number
(its **epoch**), which goes up each time the lead's addresses or lead mode
change, and a probe never takes a list older than the one it holds. A lead
restored from a backup made before such changes publishes an older number
than its probes hold. A probe of this release or later says so in its next
report, and the lead publishes its list again above it, by itself, once in
any 10 minutes, as long as the gap is at most 64 versions. Nothing to do.

Two cases need a person: probes of v2.58.0 or older (they do not say whose
list they hold), and a gap of more than 64 (more address changes than a
backup normally misses; the lead does not trust a probe for that). The
doctor warns in both. On the lead, once you have checked that it is the
fleet's lead and that the probes are yours:

```bash
sudo smoking-pi fleet lead catch-up
```

```text
This lead publishes lead list epoch 3. Probes that hold a newer one, or another
lead's list at this epoch:
  Kitchen Pi (6f1c2a3b): epoch 70
It will publish epoch 71, one above the highest, and every probe takes it at
its next report. Do this only on the fleet's lead: one restored from an older
backup, one whose probes still hold the list of a lead it replaced, or after
'fleet lead remove'. Never while another lead still serves: run on two serving
leads in turn, it raises the epoch by hand without end (docs/fleet.md, "Two leads
serve"). Its Fleet service restarts (probes keep their data queued).
Type the new epoch (71) to go ahead: 71
This lead now publishes lead list epoch 71.
```

It takes the number from what the active probes reported (`fleet nodes
--json`, `lead_epoch`), only ever raises it, and refuses on a lead that is
not the fleet's serving one. `--yes` skips the question, for a script.

### A probe went silent

On the lead, `fleet nodes` shows `active (silent)` and **Fleet – Nodes**
`silent`. On the probe:

1. `smoking-pi fleet status`: is the Fleet service running (`agent:
   enrolled`), and what does `failing:` say?
2. If it cannot reach the lead: check the address and port from the probe
   ([Reaching the lead](#reaching-the-lead)), and the lead's firewall.
3. If it reaches the lead but is refused: the `refused:` line, or the
   agent's state, below.

Only the lead the probe's list names as current can stop it. Another lead
in its list (a standby, a retired lead, or a lead back from away that does
not know this probe's renewed certificate) that refuses it stops nothing:
the probe says so on its `failing:` line ("… refused this node, but is not
the lead its list names as current, so that stops nothing") and tries its
current lead again at its usual pace, and everything resumes when that
lead answers. Before this release such a refusal stopped the probe's
reports and data for 6 hours, which after two leads served was the usual
sequence: the lead that took the role renews its probes, misses one of a
probe's reports, and the probe tries the old lead, which does not know
that certificate. A lead of this release also answers such a certificate,
issued by another lead of its roster while it led, with where the lead is,
never with `unauthenticated`.

### A probe sends nothing

A probe can report in every minute, measure as usual, and still send the
lead nothing new: its measurements wait in its replication queue. Nothing
is lost while the queue has room (256 MiB, about two weeks), and the probe's
own data is complete, but the lead's copy and the Fleet views fall behind.
It is said everywhere it can be seen:

- on the probe, `smoking-pi fleet status` shows `STALLED: nothing has
  reached the lead since …, while … wait here` once queued data has not
  moved for 10 minutes, saying whether the lead does not answer or answers
  while the queue does not move, and `smoking-pi doctor --live` warns
  (`fleet-probe-sending`). The probe reports it to the lead too: DATA
  `STALLED: its queue does not move`;
- on the lead, whatever the probe's release: when a probe reports in but
  nothing new has arrived from it for 30 minutes, `smoking-pi fleet nodes`
  and **Fleet – Nodes** show `no new data` in the DATA column, `fleet status`
  shows `no data: Staging reports in, but nothing new from it here since …`,
  and `smoking-pi doctor --live` warns (`fleet-lead-role`). The lead cannot
  tell why: the probe's data does not move, or the probe measures nothing
  (SmokePing stopped, no targets). `fleet status` on the probe says which.
- `fleet nodes` run while the lead's service is not running shows
  `replicating (not checked)`: without the lead's own view it does not
  claim more.

What to do, on the probe:

1. `smoking-pi fleet status`: the `last error:` line is InfluxDB's own.
   `EOF`, `broken pipe` or `use of closed network connection` there, with
   a `saturated:` line, was the forwarder bug fixed in the release after
   v2.58.0 (below): `smoking-pi upgrade`.
2. Anything else (`no such host`, `certificate`, a `refused:` line): the
   same causes as [A probe went silent](#a-probe-went-silent).
3. After the fix, nothing else is needed: at the next measurement (within
   a few minutes) InfluxDB sends its whole queue, oldest first, and the
   `STALLED` line goes; the lead's copy fills in from where it stopped.

**What happened on 2026-11-30.** From 21:15 UTC (found on 2026-12-01 at
about 00:10 UTC), after an upgrade left a probe with more
than 16 measurements queued, its Fleet service took 16 of them, then closed
the next connection unanswered, because each of the 16 connections stayed
open after its answer; InfluxDB, which retries its whole queue when any
write fails, sent the same 16 again, forever. The probe sent nothing new
for hours, and every status looked fine. The Fleet service now closes each
connection after its answer, reads a refused write before answering it,
counts every connection it closes unanswered, and both sides watch for a
queue that does not move.

### What `fleet status` shows on a probe

| You see | Likely cause | What to do |
| --- | --- | --- |
| `agent: stopped` | the current lead answered something that means stop (the `stopped:` line says what); another lead's refusal never stops the probe | look at the lead; the probe tries again after 6 hours or when its service restarts |
| `agent: revoked` | the lead revoked this probe | `smoking-pi fleet leave`; to come back, a new join string |
| `agent: cert_expired` | the certificate expired while the lead was away | `smoking-pi fleet leave --force`, then a new join |
| `agent: state_corrupt` or `identity_mismatch` | [Two installations, one node id](#two-installations-one-node-id) | `smoking-pi fleet leave --force`, then a new join |
| `store: none named by the lead yet` for more than a few minutes | the lead's InfluxDB is away, or the lead runs ClickHouse | `smoking-pi fleet status` on the lead (its `store:` line) |
| `data error: … refused INFLUX_TOKEN (401)` | the env file's `INFLUX_TOKEN` is not this probe's InfluxDB token | `smoking-pi doctor` |
| `queue:` growing, last answer `none (the store cannot be reached)` | the probe cannot reach the lead's port | [Reaching the lead](#reaching-the-lead); the lead's firewall |
| `unreachable:` line | no lead could take a write | as above |
| `STALLED: nothing has reached the lead since …` | queued data has not moved for 10 minutes; the line says whether the lead answers | [A probe sends nothing](#a-probe-sends-nothing) |
| `saturated:` line | the Fleet service had too many connections open at once and closed some unanswered; InfluxDB retries them | a few after a long outage are harmless; steadily rising, `smoking-pi logs fleet-agent` and report it |
| `failing: … presented a certificate the lead list does not name` | something answers at a lead's address with a certificate of this fleet that is not a current lead's: a former lead, or another machine given that address. The probe does not use it, sends nothing there, and keeps trying the other leads | find what answers at that address (`smoking-pi fleet status` on it); give the lead back its address, or, if the lead itself was restored from a backup older than its last address change, see [A lead restored from an older backup](#a-lead-restored-from-an-older-backup) |
| `refused:` line | the lead refuses this probe's writes (the code is in quotes: `revoked`, `unauthenticated`, `bad_request`, `too_large`, `unavailable`). Once the lead takes a write again (after a restart, or a lead move), the line says `recovered`, with the time of the refusal and of the last write taken: that is history, nothing to do | `smoking-pi fleet status` on both ends; a revoked probe leaves and joins again. A `bad_request` that keeps showing is a bug: report it |
| `token:` line | the lead's InfluxDB refused this probe's write key | usually nothing: the lead sends a new one within 15 minutes and the queue drains. If it stays: `smoking-pi fleet nodes` on the lead; as a last resort `smoking-pi fleet leave` on the probe, then a new join |
| `rejected:` line | the lead's InfluxDB refused some data as invalid; it is missing from the lead's copy only | report it, with the error id from `smoking-pi logs fleet-agent` |
| `turned away:` line | Fleet's service refused what this probe's InfluxDB sent; the status says why (`413` a write over 16 MiB, `411`/`501` a body it cannot read, `415` an unknown encoding) | `smoking-pi logs fleet-agent`, and report it. Until it is fixed, InfluxDB retries that write and it blocks the queue behind it, so the `queue:` line grows |
| `cut:` line | writes from this probe's own InfluxDB arrived cut short or broken | they are sent again; a few around an InfluxDB restart are normal. Steadily rising: `smoking-pi logs fleet-agent` and report it |
| `busy:` line | many writes at once (the history copy and new data) | nothing: they are sent a few seconds later |
| `QUEUE FULL` | the lead has been unreachable for longer than the queue lasts (estimated two weeks) | fix the link. The gap is only in the lead's copy, and cannot be copied there again yet; the probe keeps everything |
| seed `failed` | a refusal a retry cannot fix | `smoking-pi logs fleet-agent`, search for the error id |
| `data: not sent: … ClickHouse` | this probe runs ClickHouse | nothing: it still reports in; only InfluxDB probes send data |

The [reference](fleet-reference.md#what-happens-to-a-write-the-lead-does-not-take)
explains every answer a write can get and what happens to it.

### On the lead

| You see | Likely cause | What to do |
| --- | --- | --- |
| **Directory written** orange or red, or `fleet status` says `lead: not running` | the lead's service is stopped | `smoking-pi up`, then `smoking-pi logs fleet-lead` |
| `directory: … failing for N node(s) … (error id …)` | some of the lead's own queries into probes' data fail | `smoking-pi logs fleet-lead`, search for the error id |
| `store: none: this lead runs ClickHouse` | Fleet collects data only on InfluxDB | nothing to fix; probes still report in |
| `store: unreachable` | the lead's InfluxDB is away; probes queue meanwhile | it recovers by itself; the lead asks again every minute |
| `fleet token` says `the lead is off` | the `fleet-lead` service is off | `smoking-pi enable fleet-lead` |
| The **Fleet** folder stays after `smoking-pi disable fleet-lead` | it holds dashboards of yours (the command keeps it and says so), or Grafana did not answer in time | move or delete yours, then delete the folder in Grafana |
| `lead list:  REPLACED: a probe reported epoch …` | another lead of the fleet published a newer list; this lead serves no probe | see [The doctor's Fleet warnings](#the-doctors-fleet-warnings) |
| `lead list:  epoch 3; 2 probe(s) hold a newer one` | probes hold a list this lead never published (an older backup restored here?) | see [A lead restored from an older backup](#a-lead-restored-from-an-older-backup) |
| `no data:    NAME reports in, but nothing new from it here since …` (or DATA `no new data` in `fleet nodes`) | that probe's data does not arrive, or it measures nothing | [A probe sends nothing](#a-probe-sends-nothing), on that probe |
| DATA `STALLED: its queue does not move` | the probe itself reports that its queued data does not move | the same |
| `fleet label` on the lead's own row: `That is this lead's own installation` | its name and site are the lead's settings, not a label | `smoking-pi config set FLEET_NODE_NAME "NAME"` (and `FLEET_SITE_NAME`) on the lead |

## Settings

In the env file's `## Fleet` section, changed with `smoking-pi config set`;
`smoking-pi config describe KEY` explains each.

| Setting | Default | Where | Meaning |
| --- | --- | --- | --- |
| `FLEET_NODE_ID` | created once | every Pi | This installation's id. Never set by hand (`config set` refuses it). |
| `FLEET_NODE_NAME` | `node-<first 8 of the id>` | every Pi | The name it proposes to the lead. |
| `FLEET_SITE_NAME` | `default` | every Pi | The site it proposes. |
| `FLEET_LEAD_URLS` | empty | both | On a probe: written by `fleet join`, cleared by `fleet leave`; on a Pi that runs a lead (or has one turned off, its state kept), both keep it. On the lead: where probes reach it (`fleet init --url`); a change re-issues its certificate and is sent to every probe. On a standby lead: its own addresses (`fleet lead join --url`), also on a Pi that is a probe too; `fleet lead leave` puts the active lead's back. Kept by `disable fleet-lead`, so `enable fleet-lead` resumes ([What remains after disable](#what-remains-after-disable)). |
| `SMOKING_PI_ROLE` | `all` | every Pi | In the `## Role` section. `all`: the host measures, stores and shows. `lead`: a [dedicated lead](#a-dedicated-lead), which measures nothing. Changed only by `smoking-pi role` (`config set` refuses it). |
| `FLEET_LEAD_MODE` | `node` | lead | `node`: the lead measures too and shows itself in the Fleet views; its own agent is a probe of its fleet (`fleet init` and `fleet lead promote` join it), so its data follows the lead role when it moves. `dedicated`: its own data stays out of the Fleet views, and `fleet join --self` refuses; a dedicated lead (`SMOKING_PI_ROLE=lead`) has this mode, and keeps it. Switching a lead whose agent already joined to `dedicated` is safe: in either mode a lead gives this Pi's own node no store, so its data is never copied into a bucket of its own InfluxDB; there `fleet nodes` lists that node with no data (DATA `-`), and its measurements no longer reach the Fleet views. If the role moves, its agent still follows to the new lead, which stores its data like any probe's; to keep it out of the fleet altogether, `sudo smoking-pi fleet leave` on it first. |
| `SMOKING_PI_LISTEN_ADDRESS` | empty (every address) | lead | In the `## Published ports` section. The one IPv4 address every published port listens on: Grafana, InfluxDB, the web admin and the lead's port ([A lead outside your home](#a-lead-outside-your-home)). Changed only by `smoking-pi fleet lead listen` (`config set` refuses it). |
| `FLEET_LEAD_PORT` | `8443` | lead | The port probes connect to. It must be the port in `FLEET_LEAD_URLS`, unless something in front of the lead forwards another one to it; nothing checks that they match. |
| `FLEET_STORE_RETENTION_DAYS` | `0` (keep forever) | lead | Days each probe's copy is kept. **Setting or lowering it deletes older data on the lead** (never on a probe) ([Retention](#retention-what-the-lead-keeps)). |
| `FLEET_STORE_QUEUE_MB` | `256` | lead | The queue, in MiB, each probe keeps for the lead while it is unreachable. |
| `FLEET_STORE_SEED_DAYS` | `30` | lead | Days of history a probe copies when it first sends; `0` copies none. |
| `FLEET_SEED_KIBPS` | `64` | probe | The most bandwidth the history copy may use, in KiB/s. |

Fleet's two services are Compose profiles, handled by the fleet commands:

| Service | Profile | Turned on by | What it is |
| --- | --- | --- | --- |
| `fleet-agent` | `fleet` | `fleet join` (or `smoking-pi enable fleet`: on a probe that has not joined, it only waits for a join) | A probe's side: reports to the lead and sends its data. |
| `fleet-lead` | `fleet-lead` | `fleet init` (or `smoking-pi enable fleet-lead` for a fleet that exists) | The lead: probes connect here, on `FLEET_LEAD_PORT`. |

## Known limits

- **One lead serves at a time.** A standby holds a copy of the registry and
  is in every probe's list, but serves no probe and receives no data until
  the role is moved to it ([Moving the lead](#moving-the-lead)), which needs
  the active lead up. A retired lead keeps its probes' data up to the move;
  the new lead copies the history again from the probes.

- **InfluxDB only.** A lead on ClickHouse has no Fleet folder and collects
  no data; a probe on ClickHouse sends none.
- **The lead takes four writes at a time from all probes together.** With
  many probes, or several copying their history at once, writes wait a few
  seconds and nothing is lost. The design target is a handful to a few
  dozen probes; no more than two have been tried.
- **Fleet – Compare draws eight probes at a time.** Fleet – Nodes has no
  such limit.
- **`fleet status` is a snapshot** the Fleet service writes about once a
  minute, so it can lag behind by that much.
- **A probe's Fleet service holds that probe's InfluxDB administrator
  token**, which can read and change everything in the probe's InfluxDB. It
  uses it only to set up and watch the sending, and to read history for the
  copy, and never sends it anywhere. A narrower token is planned (the lead
  already runs on one of its own).
- **The lead's own InfluxDB credential still reaches every bucket.**
  InfluxDB cannot limit a token to buckets that do not exist yet, so the
  lead's credential may read, change and delete every bucket of the org,
  the lead's own measurements included when it also measures. It cannot
  touch users, passwords, the administrator token or anything else
  ([Who holds which
  credential](fleet-reference.md#who-holds-which-credential)). Until
  `smoking-pi upgrade` or `smoking-pi fleet lead credential` has made it,
  the lead runs on the administrator token, and `fleet status` says so.
- **The lead's charts of headline latency and loss start when the lead
  does.** The history copy fills each probe's own views, not those charts.
- **Some problems are visible only on the probe.** A probe whose writes are
  turned away shows it in its own `fleet status`; the lead sees only a queue
  that grows.
- **A gap on the lead is not copied again.** A failed history copy is not
  asked for again (it shows in `fleet nodes --json`), and a gap from a full
  queue is not copied later; a rejoin copies only from the time the probe
  left. The probe's own data stays complete.
- **`FLEET_LEAD_MODE=dedicated` alone does not stop the lead from
  measuring**: it only keeps its own data out of the Fleet views. The role
  does: `smoking-pi role lead` ([A dedicated lead](#a-dedicated-lead)).
- **A dedicated lead is still a Pro installation.** It needs the Pro
  install first, which starts SmokePing for the few minutes before `role
  lead`; the install does not ask for the role yet.
- **Revoked and departed probes stay listed** in `fleet nodes`; there is no
  command to forget them, and a `conflict` is resolved only by revoking.

### What has and has not been tried

**Tried** on a real fleet, from the installed package (the `.deb` from the
apt repository), on three separate machines at two sites: a Raspberry Pi
lead that also measures (production); a second Raspberry Pi, a probe and a
standby lead (staging); and a wired Ubuntu 26.04 amd64 server at another
site, a probe that reaches the lead over a private overlay network. So:

- the `smoking-pi fleet` commands from an installed package;
- a lead and probes on separate machines, at separate sites;
- a standby lead on a real Pi;
- moving the lead role between the two real Pis, and back (v2.62.x,
  2026-12-03/04): the probes followed, renewed their certificates from the
  new lead when it asked (`renew_now`), and copied their history to it;
- all five Fleet dashboards with real data from two sites, on the
  production lead (v2.63.1).

Certificate renewal (a new key, then the new pair swapped in) has run on
real hosts only when a lead asked for it with `renew_now`, as above. A
renewal by the clock alone, 60 days after joining, has not happened on a
real host yet: it comes about 60 days after a probe joins, and no fleet is
that old yet. The doctor watches for it
on each probe and on the lead ([The doctor's Fleet
warnings](#the-doctors-fleet-warnings)).

**Tried** earlier on a staging Pi (a Raspberry Pi with real InfluxDB 2.9.1 and
Grafana 13.0.2), with a lead and one probe running from two separate copies
of the project on that one machine: joining; heartbeats; new measurements
reaching the lead within 10 seconds; a lead down for a minute and the
lead's InfluxDB down for 90 seconds, with nothing lost; `fleet leave`
sending its queue and then removing everything; all four Fleet dashboards
with real data from both.

**Tried** on a real Pi at the admin-command level (a throwaway fleet on the
staging Pi, v2.61.0 images, 2026-12-03): taking the root key offline;
approving a second lead with `--root-key`; the refusals (a wrong key file
when taking the key off the lead, when approving and when restoring;
restoring on a standby); restoring the key. Data kept flowing throughout,
and the lead restarted without the key.

**Tried** on the real fleet's active lead (production, v2.61.0,
2026-12-03): `smoking-pi fleet ca offline-root FILE` itself, to a file on
the lead's disk; the key then went to a password manager by hand (an SSH
pipe into `op document create`, a SHA-256 of both copies compared by eye,
the file removed with `shred -u`). The piped commands that replace those
manual steps (`fleet ca export-root`, `fleet ca remove-root -`,
`restore-root -` and `fleet lead approve --root-key -`) are tested with a
stubbed Docker and in-process, not yet on a Pi. The `op` lines above are
written from 1Password's documented command line; the project has not run
them.

**Not tried yet:**

- the install's Fleet screen on a real Pi;
- more than two probes;
- a dedicated lead (`smoking-pi role lead`) on a real host, and a lead with
  no probe of its own (tested with a stubbed Docker, in-process and
  with `docker compose config`);
- a certificate renewal by the clock alone (60 days after joining; no
  fleet is that old yet);
- `smoking-pi fleet ca offline-root FILE` to a real USB stick, and its
  refusal of a tmpfs, on a real install;
- the root key's piped commands (`fleet ca export-root`, `remove-root -`,
  `restore-root -`, `fleet lead approve --root-key -`) over SSH on a real
  Pi, with 1Password or any other password manager, and the `op` lines
  above;
- taking the role without the old lead (`fleet lead promote
  --old-lead-gone`) on real Pis, its return and step-down (tested
  in-process with two real leads and several probes through the service
  loop, and the commands with a stubbed Docker);
- a from-scratch install on Ubuntu 26.04 (the server above was installed
  before the 26.04 fix, then upgraded).

## Planned, not built

Stated plainly, so nothing here is mistaken for a feature:

- **A consensus signal across probes.** When every probe sees trouble
  toward the same destination at the same time, the cause is more likely
  on the destination's side than in any one house. The views already put
  the lines side by side; a detector that says so is not built.
- **A light probe.** Grafana and the stored data on a separate machine is
  built ([A dedicated lead](#a-dedicated-lead)); a Pi that only measures
  and sends, without a Grafana and a full history of its own, is not.
  Every probe is still a full installation.
- **An elected lead**: the lead role taken over automatically, by an
  election among several candidates (etcd style), with no person running a
  command. Today a standby takes the role by command: while the active lead
  is up ([Moving the lead](#moving-the-lead)), or once a person decides it
  is gone for good ([When the lead is lost](#when-the-lead-is-lost)).
- **Fleet views for ClickHouse**, and sending data from a ClickHouse probe.
- **Remote access to the lead set up for you** (it is explained in
  [Reaching the lead](#reaching-the-lead), not automated), and **a role
  chosen at install** (today `role lead` follows the install).
- **A narrower InfluxDB token** for each probe's Fleet service.
- **Reports the probes do not send yet**: their doctor's counts, whether
  they are measuring, and their uplink.
- **Renewing the fleet's own certificates**: the lead's signing certificate
  lasts five years and the root twenty, with no command to renew either.
