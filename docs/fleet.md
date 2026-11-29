# Fleet (in progress)

One Smoking Pi measures one network from one place. Fleet is for several:
installations in different houses, offices or cities ("nodes") report to one
"lead", which shows them together. Each node keeps measuring on its own, with
its own history, whatever happens to the lead.

!!! warning "What this release has, and what it does not"
    This release gives every Pro installation its **identity** (a node id and
    the names a lead will show), adds the two services **switched off by
    default**, the **protocol** the node agent and the lead speak, **the
    lead** (creating a fleet and its CA, join strings, the node registry and
    the HTTPS endpoints: [Setting up a lead](#setting-up-a-lead)) and the
    **node's side**: `smoking-pi fleet join`, heartbeats, certificate
    renewal and `smoking-pi fleet leave` ([On a node](#on-a-node)), and the
    **lead's store**: a bucket and a write token per node, and the route
    that takes their writes ([Data: what the lead stores](#data-what-the-lead-stores)),
    and the **node's data plane**: a node replicates its measurements to
    the lead and copies its history there
    ([Data: what a node sends](#data-what-a-node-sends)), and the **lead's
    views**: a Fleet folder in the lead's Grafana with every node, one
    destination compared across nodes, and each node's Overview and Target
    Detail ([Seeing the fleet](#seeing-the-fleet)). See
    [What is not built yet](#what-is-not-built-yet).

Fleet is part of the **Pro** edition. Basic and Standard have no fleet agent:
they have no InfluxDB to replicate from, and Fleet's data plane is InfluxDB
replication.

## Turning it on

Fleet is off on every installation, and a Pi that never turns it on runs
exactly as it would without it. There are two moments to turn it on, and
both end the same way:

- **At install.** On Pro, the guided install (`smoking-pi install`) asks one
  more question, after the optional services: *Is this Pi part of a fleet?*
  ([below](#at-install)).
- **Any time later.** The same steps as commands: `smoking-pi fleet init` on
  the Pi that leads ([Setting up a lead](#setting-up-a-lead)),
  `smoking-pi fleet join` on each of the others
  ([Joining a fleet](#joining-a-fleet)). A Pi that runs on its own can join
  a fleet whenever you like, and leave it again
  ([Leaving a fleet](#leaving-a-fleet)).

### At install

<!-- TODO(image): install-fleet-screen.png — the whiptail screen "Is this Pi
part of a fleet?" with its three answers, "No, it runs on its own"
selected, as the guided install shows it on a Pro install (staging Pi,
80x24 terminal). -->

| Answer | What the install asks next | What it does once the containers run |
| --- | --- | --- |
| **No, it runs on its own** (the default) | nothing | nothing: the install is the same, setting for setting and container for container, as one that never saw the question |
| **Create a fleet: this Pi is the lead** | the address the other Pis will reach it at (this Pi's address on your network is offered; [Reaching the lead](#reaching-the-lead)), this Pi's name and its site | what `smoking-pi fleet init` does, then prints the next steps: the first join string, where the views are, and the port the other Pis must reach. They are listed again under *Still to do* |
| **Join an existing fleet** | this Pi's name and its site, then [what joining shares](#what-joining-shares) with the lead, and whether you agree (no, by default) | asks for the join string (not shown as you paste it) and runs what `smoking-pi fleet join` does |

The installer runs the fleet commands themselves, with the same questions
and the same checks: there is one way to create a fleet and one way to join
one, whenever you do it. A lead created at install also measures, like any
Pi ([A lead that also measures](#a-lead-that-also-measures)).

Only Pro asks: Basic and Standard have no fleet agent (they have no
InfluxDB to send from).

**The join string is asked at the end**, once the containers run, not with
the other questions: it expires 15 minutes after the lead issued it, and
the first install of a Pi can take longer than that (it downloads the
images). Ask the lead for it when the install gets there.

**If the join fails during install** (a mistyped or already-used string,
one that expired, or a lead that does not answer), the install still
finishes, as a Pi that runs on its own: it measures, nothing of the fleet is
turned on (no fleet agent, no lead address recorded), and the end of the
install says so and lists the command to try again:

```text
The join did not complete (see above). Smoking Pi is installed and measuring on its
own, as a standalone Pi: nothing of the fleet is turned on. To join later (with a new
join string from the lead if this one was used or has expired): smoking-pi fleet join
```

Exactly a standalone's, that is: the env file is put back as it was before
the fleet step (the names you gave included), and the profiles with it, so
`smoking-pi fleet join` later asks everything again. An interruption
(Ctrl-C at the join string's prompt, or at any of the Fleet questions) ends
the same way. Two cases leave something behind, and the install names the
command for each:

| What happened | What the install says to run |
| --- | --- |
| The enrollment went through before the join stopped (an interruption at the wrong moment, or an answer the command did not expect) | `smoking-pi fleet leave --force`, then `smoking-pi fleet join` with a new string. The node id is kept: the enrollment is under it |
| Joined, but the fleet agent did not start (Docker refused) | `smoking-pi up`. Nothing is put back: the node is in the fleet |

A lead that could not be created ends the same way, with
`smoking-pi fleet init --url …` to try again. If the fleet was created in
the lead's volume but the step did not finish, `fleet init` would answer
"already initialized"; the install says instead to run
`smoking-pi config set FLEET_LEAD_URLS …` then `smoking-pi enable fleet-lead`,
which serve the fleet that exists. A lead created whose service did not
start: `smoking-pi up`.

`smoking-pi fleet init` and `smoking-pi fleet join` run by hand exit with
status 3 in the "created or joined, but its service did not start" cases,
with the same advice, so a script can tell them from a failure (1) and a
refusal (2).

#### An install that asks nothing

`smoking-pi install --yes` (or any install without a terminal) takes the
same answers as flags:

| Flag | Means |
| --- | --- |
| `--fleet-init --fleet-url URL` | Create a fleet, this Pi as its lead. `URL` as in `fleet init --url`; a bare address or name (`192.168.1.10`, `lead.example`) means `https://` on port `FLEET_LEAD_PORT` (8443). Repeat `--fleet-url` for each address. |
| `--fleet-name NAME` | With `--fleet-init`: the fleet's own name (`fleet` unless given). |
| `--fleet-join` | Join a fleet; the join string is read from stdin. Piped in, it needs `--yes`: the guided screens need the terminal the pipe took. |
| `--fleet-join-file FILE` | Join a fleet; the join string is the first line of `FILE`: a file (not a link) that belongs to you (under `sudo`, to the user who ran it) or to root, readable by nobody else (`chmod 600 FILE`), in a directory others cannot write to (your home, not a shared one; `/tmp` is accepted, it has the sticky bit). |
| `--fleet-node-name NAME`, `--fleet-site SITE` | With either: this Pi's name and site (`FLEET_NODE_NAME`, `FLEET_SITE_NAME`). |

```bash
# The lead
sudo smoking-pi install --yes --database influxdb \
    --fleet-init --fleet-url 192.168.1.10 --fleet-node-name "Home Pi" --fleet-site Home

# A node: the join string from a file only you can read
sudo smoking-pi install --yes --database influxdb \
    --fleet-join-file ~/join.txt --fleet-node-name Cabin --fleet-site Lake
```

The join string is **never an argument** (`install spfleet1_…` is refused:
arguments show in `ps` and in the shell's history) and never a setting: it
goes from stdin or the file to the enrollment, in memory, and is not
written anywhere. With `--yes`, the list of what joining shares is not
shown: running the flag is the agreement. As an unattended install takes
longer than 15 minutes on a slow link, issue its string with a longer life
on the lead (`smoking-pi fleet token --ttl 1h`).

Refused before anything is changed (exit 2), with the reason: `--fleet-init`
and `--fleet-join` together; `--fleet-url` or `--fleet-name` without
`--fleet-init`; `--fleet-node-name` or `--fleet-site` alone; `--fleet-init`
without `--fleet-url` when nothing can be asked; an address or a name the
fleet would refuse; a `.local` name, `localhost` or a loopback address as
the lead's address ([Reaching the lead](#reaching-the-lead));
`--fleet-join` piped in without `--yes`; a fleet flag on Basic or Standard; `--fleet-join` with
no join string on stdin, or one that is not a join string; a
`--fleet-join-file` that others can read or that belongs to someone else.
A join or a lead that fails once the containers run is not refused: the
install finishes standalone, as above.

### This installation's identity

```bash
smoking-pi fleet status
```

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

The first `fleet status` (or `smoking-pi enable fleet`) creates the node id.
`--json` prints the same as one JSON object.

| Service | Profile | Turn on | What it is |
| --- | --- | --- | --- |
| `fleet-agent` | `fleet` | `smoking-pi enable fleet` | The node agent: this host reports to a lead. |
| `fleet-lead` | `fleet-lead` | `smoking-pi fleet init` ([Setting up a lead](#setting-up-a-lead)) | The lead: other hosts report here. Its CA, node registry, HTTPS endpoints (port `FLEET_LEAD_PORT`) and the store nodes' data lands in. |

Both run the same image (`fleet`), with no capability, a read-only root
filesystem and one volume each (`fleet-agent-state`, `fleet-lead-state`).

## Setting up a lead

At install, answer **Create a fleet: this Pi is the lead** ([At install](#at-install)).
On a Pi already installed, run on the Pi that leads:

```bash
smoking-pi fleet init
```

On a terminal it asks what it lacks: the address the other Pis reach this
one at (this Pi's address on its network is offered; Enter takes it), then
this Pi's name and its site when they are not set yet. The same, in one
line, for a script:

```bash
smoking-pi fleet init --url https://192.168.1.10:8443 --name "Home fleet"
```

```text
Created fleet 0b1e2f3a-5c6d-4e7f-8a9b-0c1d2e3f4a5b (Home fleet), led from here.
  lead URLs:   https://192.168.1.10:8443
  root SHA-256: 3f1c… (every join string carries it)
Next: 'smoking-pi fleet token' prints a join string for a node.
```

`--url` is where nodes reach the lead: an address or a name every node can
reach, on the port `FLEET_LEAD_PORT` (8443 unless you change it). Give
`--url` once per address (a LAN address and a public name, say); the lead's
TLS certificate names them all, and changing them later
(`smoking-pi config set FLEET_LEAD_URLS …`) re-issues it and tells every
node. Without `--url` and without a terminal, the command prints the line to
run, with this host's address in it. `--name` is the fleet's own name;
`--yes` asks nothing (a script never is asked: it has no terminal).

When the fleet is created, the command says what comes next:

```text
Next:
  smoking-pi fleet token --name NAME    a join string for the first probe (single use,
      15 minutes); on that probe: smoking-pi fleet join, and paste it.
  The views: this Pi's Grafana (http://192.168.1.10:3000/), folder Fleet.
  Port 8443 (FLEET_LEAD_PORT) must be reachable from every probe. In one house it
  is: probes on this network connect directly. From other places it is not until
  you make it so (forward port 8443 on this network's router to this Pi, or join
  the networks with a VPN), and their join uses the name or address they reach
  (docs/fleet.md, "Reaching the lead").
```

`fleet init` creates the fleet id, the fleet's CA (a root, and this lead's
intermediate signed by it), the node registry and the lead's server
certificate, all in the `fleet-lead-state` volume, then turns the
`fleet-lead` service on. From then on:

| Command | What it does |
| --- | --- |
| `smoking-pi fleet token [--name N] [--site S] [--ttl 15m]` | Prints a join string for one node, once. It is single-use and expires (15 minutes unless `--ttl`, at most 24 h); the lead keeps only its SHA-256. `--name`/`--site` file the node under these names, whatever it calls itself. |
| `smoking-pi fleet nodes [--json]` | The nodes, this lead first when it measures too: state (`active`, `revoked`, `left`, `conflict`, "silent" when not heard from in 5 minutes), last heartbeat, version, where its data is, certificate expiry ([Seeing where each node stands](#seeing-where-each-node-stands)). |
| `smoking-pi fleet label NODE [--name N] [--site S] [--reset]` | The name and site this lead shows for a node; they win over what the node calls itself ([Naming nodes](#naming-nodes)). |
| `smoking-pi fleet revoke NODE` | Cuts a node off (its id, 8 or more characters of it, or its name). Its writes are refused at once, its write token is deleted, and its next heartbeat is told to stop; its data stays. Only a new join string brings it back. |
| `smoking-pi fleet delete-data NODE [--yes]` | Deletes everything a revoked or departed node sent ([Keeping and deleting data](#keeping-and-deleting-data)). |
| `smoking-pi fleet ca status` | The CA: root fingerprint, whether the root key is on this lead, the intermediate's expiry. |
| `smoking-pi fleet status` | Also shows what the lead serves, and whether its root key is still online. |

`FLEET_LEAD_MODE` says whether the lead also measures as a node of its own
fleet (`node`, the default) or only leads (`dedicated`). The lead never
opens a connection to a node: nodes behind NAT need nothing forwarded, and
only the lead's port must be reachable from them.

### Reaching the lead

Every node opens HTTPS connections **to** the lead, on port
`FLEET_LEAD_PORT` (8443), at the address its join string names (the lead's
`--url`). The lead never connects to a node. So the one thing to arrange is
that each node can reach that address and port; Smoking Pi does not arrange
it for you.

- **Every Pi in one house** (one network): nothing to do. Use the lead's
  address on that network, `https://192.168.1.10:8443`. Give the lead a
  fixed address, a reservation in your router's DHCP settings, so that the
  address in every node's join still points at it next month.
- **Pis in other places** (another house, an office): the lead's port is
  not reachable from the Internet until you make it so, in one of two
  ways, then give the lead that name or address as a `--url` (more than
  one `--url` is fine: the LAN address for the Pis at home, the public one
  for the others):
    - forward TCP port 8443 on the lead's router to the lead's address
      (`192.168.1.10`), and use the router's public address, or better a
      name that follows it (dynamic DNS: `lead.example`). Only the lead's
      port is exposed, and it takes nothing without a join string or a
      certificate the fleet issued ([Security model](#security-model));
    - or join the networks with a VPN (WireGuard, Tailscale…) and use the
      lead's address on the VPN. Nothing is exposed to the Internet.
- **Not a `.local` name.** The fleet agent runs in a container, and
  containers do not resolve multicast DNS names, so a node would not find
  `smoking-pi.local`. Use an address, or a name your DNS answers. The
  install refuses a `.local` name, `localhost` and a loopback address for
  the lead (on a terminal it says why and asks again); `fleet init --url`
  warns.

To check from a node before joining, the name must resolve and the lead
must answer (`/fleet/root` is public: it is the certificate the join string
pins):

```bash
dig +short lead.example
curl -sk -o /dev/null -w '%{http_code}\n' https://lead.example:8443/fleet/root   # 200
```

## Three topologies

Which one is a matter of configuration, not of a different install:

1. **A dedicated lead** that does not measure: a host running the
   `fleet-lead` service with `FLEET_LEAD_MODE=dedicated`. Every other
   installation runs `fleet-agent`. (Today that host is still a Pro
   installation, which measures: `dedicated` keeps its data out of the
   fleet's views. An install that only leads is
   [not built yet](#what-is-not-built-yet).)
2. **A measuring node that holds the lead role**: one installation runs both
   services (`FLEET_LEAD_MODE=node`, the default) and is a node of its own
   fleet. The role can move to another node by command (later).
3. **A lead elected among candidate nodes** (later, with etcd): needs at
   least three candidates that reach each other directly.

This release lets you choose 1 or 2 (`FLEET_LEAD_MODE` offers `dedicated` and
`node`). The protocol already serves 3: the lead mode travels as an open
value, agents never assume a single lead (they hold a list of lead endpoints,
follow the current one, and take a newer list from any lead), and the lead
tells each node where to replicate, so the store can move with the role.

## Identity

| Id | Created by | Where it lives |
| --- | --- | --- |
| `node_id` | `smoking-pi`, once per installation (a random UUID) | `FLEET_NODE_ID` in the env file |
| node name | you: `smoking-pi config set FLEET_NODE_NAME "Kitchen Pi"` | the env file |
| site name | you: `smoking-pi config set FLEET_SITE_NAME Home` | the env file |
| `site_id` | the lead, when the node enrolls | the agent's volume |
| `fleet_id` | the lead, when the fleet is created | the lead's volume; the join string |
| `instance_id` | the agent, at every start (never stored) | memory only |

The node id is in the env file because that is the one file every path
keeps: upgrades never rewrite it, `smoking-pi backup` copies it, `restore`
puts it back, and the command can read it with every service off.
`smoking-pi config set FLEET_NODE_ID` is refused: the id is created once and
never set. Names may change at any time; the lead shows the current ones.

Measurements are **not** tagged with any of these ids. A node's data lands in
its own bucket on the lead's store (`node-<node_id>`), which is the
attribution; nothing local changes, and no dashboard or exporter does.

### Two installations, one node id

Restoring a backup onto a second machine while the first keeps running gives
two installations the same node id, and the same key and certificate if the
agent's volume came along. Nothing cryptographic tells them apart, so the
protocol does it with the **instance id**:

- Each agent process makes a random `instance_id` when it starts and sends it
  with every request. It is never written to disk, so a backup cannot carry
  it.
- The lead remembers, per node, the instance it is talking to and the ones it
  saw replaced. A restart (or a restore onto a new card while the old one is
  gone) is a new instance that replaces the old one: accepted.
- A replaced instance that speaks again means two copies are alive. The lead
  answers `duplicate_node` (409) to **every** instance of that node from then
  on and marks the node as in conflict; the agents stop sending and stop
  replicating, and say so in `fleet status`. It is not guessed which copy is
  the original: a person resolves it by revoking the node and joining the
  installation to keep (the other needs a new node id first).
- Enrolling a node id the lead already has (a clone joining with a fresh
  token) is refused with `node_exists`.

The opposite mismatch is caught on the node itself. The agent's enrollment
file records the node id it was enrolled under; if `FLEET_NODE_ID` says
something else (an older env file restored beside a newer agent volume, or
the reverse), the agent reports `identity_mismatch` and sends nothing, and
`fleet status` shows it. An enrollment file that cannot be read or is not
what it should be is `state_corrupt`: never treated as "not enrolled", so
the agent will not enroll over it. Both wait for a person.

What it does not catch: two copies of which only one ever talks to the lead.
That one is simply the node.

## On a node

Everything here runs on the node, and none of it is in the measurement path:
the node measures exactly the same whether it is in a fleet or not, whether
the lead answers or not.

### Joining a fleet

At install, answer **Join an existing fleet** ([At install](#at-install)).
On a Pi already installed: on the lead, `smoking-pi fleet token` prints a
join string (`spfleet1_…`). On the node:

```bash
smoking-pi fleet join
```

On a terminal it first asks this Pi's name and site when they are not set
yet, then shows [what joining shares](#what-joining-shares) and asks you to
agree (no, by default: nothing is joined or written then). `--yes` skips
the questions and the agreement, for a script; piped in, nothing is asked
either, as before. Then:

```text
Paste the join string (from smoking-pi fleet token on the lead; it is not shown):
Joining: the lead's root is checked against the join string, then this node enrolls (its key is made here and never leaves it).
Joined fleet 0b1e2f3a-0000-4000-8000-000000000001 as node 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b, through https://lead.example:8443.
Its certificate is valid until 2027-02-25T12:00:00Z and renews by itself.
FLEET_LEAD_URLS=https://lead.example:8443
```

The join string holds a single-use token, so it is **never an argument**:
paste it at the prompt (it is not echoed), or pipe it in
(`smoking-pi fleet join < file`). `smoking-pi fleet join spfleet1_…` is
refused, because every user of the host sees a command's arguments in `ps`,
and the shell keeps them in its history.

#### What joining shares

Shown before you agree, at install and by `fleet join`, word for word (a
test keeps this copy and the command's the same):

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

Where each item is described: [What leaves the node](#what-leaves-the-node-and-what-never-does)
(the measurements, and the history copy, whose span is `FLEET_STORE_SEED_DAYS`
on the lead), [A node's own views, on the lead](#a-nodes-own-views-on-the-lead)
(what the lead's Grafana shows about the node) and
[What a node reports](#what-a-node-reports) (the heartbeat).

#### What happens

1. The command checks this installation has a node id and is not in a fleet
   already (joining twice, or over a corrupt or revoked enrollment, is
   refused: `fleet leave` first).
2. It runs the enrollment **in the fleet image** (`docker compose run` of the
   `fleet-agent` service, the join string on its stdin): that is where the
   key is made and kept, in the agent's volume as the agent's user, and the
   host needs no Python package. The token is held in memory, sent once, and
   never written, logged or printed.
3. The enrollment fetches `/fleet/root` from the leads in order, and refuses,
   **before sending anything**, a root whose SHA-256 is not the join
   string's. From then on that root is the only certificate it trusts (never
   the system's store).
4. It generates the P-256 key, sends a certificate request with the token,
   and checks the answer: the same fleet and node id, a chain that leads to
   the pinned root, a certificate for this key and this node id.
5. It writes the root, key (0600), chain and enrollment, the enrollment
   last. Then the command records the lead list in `FLEET_LEAD_URLS` and turns
   the agent on (`enable fleet`).

A join that fails keeps nothing: the node is as it was. The messages say
what to do:

| What went wrong | What the node says |
| --- | --- |
| Not a join string | copy it again from `fleet token` |
| No lead answered | nothing changed; the same join string works again until it expires |
| The root does not match the fingerprint | **REFUSED**, nothing sent: another fleet's string, or something between the node and the lead that is not the lead |
| Token unknown, used or expired | ask for a new join string |
| The lead already has this node id (`node_exists`) | it holds a live certificate there (an earlier join whose answer was lost, for instance): on the lead, `smoking-pi fleet revoke NODE`, then a new join string |
| Two installations with this id (`duplicate_node`) | see [Two installations, one node id](#two-installations-one-node-id) |
| The certificate does not check out | **REFUSED**, nothing kept; the lead has probably recorded the node: `smoking-pi fleet revoke NODE` there, and ask for a new string |

### What a node reports

The agent sends a heartbeat every `next_heartbeat` seconds (the lead
chooses), over mutual TLS. Today it reports what it knows without any new
privilege, and leaves the rest absent rather than guessing:

| Field | Reported | From |
| --- | --- | --- |
| node and site names | yes | `FLEET_NODE_NAME`, `FLEET_SITE_NAME` |
| software version | yes | the release the command runs (`SMOKING_PI_VERSION`; `dev` from a source checkout) |
| edition | yes | `pro` (the only edition with Fleet) |
| profiles, capabilities | yes | `COMPOSE_PROFILES`; `influxdb` or `clickhouse` as capability, plus `replication` and `seed` on a node that can send its data (InfluxDB) |
| last doctor's counts | not yet | needs the doctor's results where the agent can read them |
| measuring (freshness) | not yet | needs config-manager's answer or the RRD files |
| uplink interface | not yet | needs the host's routing table |
| replication, seed | yes | the node's InfluxDB (queued bytes, its last answer) and the history copy's progress: [Data: what a node sends](#data-what-a-node-sends) |
| results of the last directives | yes | the agent |

### Directives

| Directive | What this release does |
| --- | --- |
| `revoked` | stops for good (below). Overrides the rest of the response. |
| `lead_endpoints` | replaces the lead list, kept in the agent's volume, if its epoch is higher; reported `done`, or `ignored` when not higher. |
| `renew_now` | renews the certificate at once: `done` or `failed`. Within 15 minutes of a failed renewal it answers `failed` without asking the lead again, so a lead that keeps asking cannot make the node generate a key on every heartbeat. |
| `repoint_store` | replicates to that store from now on: updates the node's replication **in place** (whatever is queued goes to the new store); `done`, or `failed` with an error id when the node's InfluxDB did not take it (the agent tries again every 5 minutes). `ignored` on a node without InfluxDB. |
| `start_seed` | starts copying the history in that time range ([The history seed](#the-history-seed)); `done` once accepted, the progress then rides every heartbeat. `ignored` on a node without InfluxDB. |
| a type it does not know | `ignored`; one whose arguments fail validation, `invalid`; one without an id is dropped and logged. |

### Certificates

The node's certificate lives 90 days. From two thirds of its life on
(60 days) the agent renews it: a **new key**, made on the node, a request
over mTLS with the current certificate, and the answer checked like the
first one. The new key and certificate replace the old pair only once both
are written, each write and rename synced to the SD card with its directory
(a power cut mid-swap is finished at the next start, whichever rename the
card kept); until then the old pair stays in use, and a renewal that fails
is retried every 15 minutes, which leaves a month of margin.

### When the lead is away

Nothing on the node changes. The agent tries each lead it holds, in order
(the one that answered last first, then the list the lead gave, then any
`FLEET_LEAD_URLS` entry missing from that list: an operator's way in when
every lead moved), and when none answers it waits 30 s, doubling with
±20 % jitter up to 30 minutes, and tries again, for as long as it takes. It
logs a failure once (and once an hour while it lasts), not every attempt.

After 10 minutes (or three heartbeat intervals) without an answer, the
node's **link to the lead** is `failing` (`lead_link` in
`fleet status --json`): `fleet status` shows the failures, and the node
keeps measuring as a standalone one. The container's Docker health says
only whether the agent process is alive: a node whose lead is away, whose
certificate expired or that was revoked is measuring fine, and its
container stays `healthy` in `docker ps`.

**A certificate that expired while the lead was away** cannot be renewed
(renewal is authenticated with it). The agent stops sending and says so; the
way back is a new join: `smoking-pi fleet leave --force`, a new join string
from the lead, `smoking-pi fleet join`. The lead lets a node id whose
certificates all expired join again; it refuses (`node_exists`) only one
that still holds a live certificate, which `smoking-pi fleet revoke NODE` on
the lead releases.

### States that wait for a person

`smoking-pi fleet status` shows the agent's state; none of these makes the container unhealthy or the
agent exit or restart in a loop:

| State | Means | What to do |
| --- | --- | --- |
| `not_enrolled` | not in a fleet (idle) | `fleet join` |
| `enrolled` | heartbeats going (or retrying while the lead is away) | nothing |
| `stopped` | the lead answered something the protocol says to stop on (`unauthenticated`, `duplicate_node`, `bad_request`…); the agent tries again after 6 hours or when it restarts | look at the lead |
| `revoked` | the lead revoked the node; nothing is sent again, not even after a restart | `fleet leave` |
| `cert_expired` | above | `fleet leave --force`, then a new join |
| `state_corrupt` | the enrollment or its credentials cannot be used | `fleet leave --force`, then a new join |
| `identity_mismatch` | the agent's volume holds another node id's enrollment | [Two installations, one node id](#two-installations-one-node-id) |

### Leaving a fleet

```bash
smoking-pi fleet leave
```

The command first lets the running agent send what is still queued for the
lead ([Leaving, with data](#leaving-with-data)), then stops the agent, tells the lead (`/fleet/leave`, over mTLS),
removes the key, certificate, root and enrollment from the agent's volume,
turns the agent off and clears `FLEET_LEAD_URLS` (kept on a host that is
also the lead), and removes the replication from the node's InfluxDB.
If no lead answers, nothing is removed and the agent goes back to work; `--force` leaves anyway, and the lead keeps listing the node
as active until its operator revokes it (`smoking-pi fleet revoke NODE`;
revoked and left nodes stay in `fleet nodes`). A revoked node leaves without asking the
lead. Leaving never touches the measurements or their history, and the node
id stays: it belongs to the installation.

## Data: what a node sends

Once a node has joined, it sends the lead **a copy of its measurements**,
so the lead can show every node together. The node keeps everything it had:
its own InfluxDB, its own dashboards, its own full history. Nothing here is
in the measurement path: if the lead, the network or the agent stops, the
node measures and stores exactly as a standalone one, and catches up later.

There is nothing to turn on. `smoking-pi fleet join` gives the node a store
(the lead's address and a token for this node's bucket there) and the
agent does the rest within a minute; `smoking-pi fleet status` shows it.

### What leaves the node, and what never does

| Leaves the node | Never leaves it |
| --- | --- |
| Every point written to the node's measurement bucket (`INFLUX_BUCKET`) from the moment it joined: latencies, losses, DNS and HTTP timings, Wi-Fi link, CPE, traffic counters, alerts' records: whatever the node stores, exactly as stored, with no tag added | The InfluxDB operator token, the node's private key, the env file, any password |
| Once, on the lead's request: the history from before it joined (by default the last 30 days) | Grafana, PostgreSQL (targets, settings, alert rules), logs, the DNS observer's queries |
| Every heartbeat: a few facts about the replication (bytes queued, the lead's last answer, the history copy's progress) | Deletions: deleting data on the node does **not** delete the lead's copy, and the lead's retention is its own |

What the agent holds to do this: the stack's **InfluxDB operator token**
(`INFLUX_TOKEN`, the same one every Pro service that writes InfluxDB gets),
which can read and change everything in the node's InfluxDB. It uses it
only to set up and watch the replication and to read history for the
seed; it never sends it anywhere. It sits in the same container as the
node's private key and the forwarder's listener (which takes only
InfluxDB's write call, on the compose network). A narrower token for the
agent is planned, not built.

The data goes to **one place**: this node's own bucket on the lead
(`node-<node_id>`), with a token that can write that bucket and nothing
else. It travels over the same mutual TLS as the heartbeats, to the lead's
one port; it is never readable by other nodes.

### How it travels

```text
node's InfluxDB ──replication──▶ forwarder ──mutual TLS──▶ lead :8443/fleet/store ──▶ lead's InfluxDB
 (queues while away)             (in the fleet-agent        (checks the node's          (bucket node-<id>,
                                  container, port 8186,       certificate, then          checks the token)
                                  compose network only)       passes the write on)
```

1. The agent sets up **InfluxDB's own replication** on the node's InfluxDB:
   a *remote* and a *replication*, both named `smoking-pi-fleet`, from the
   measurement bucket to the node's bucket on the lead. It does this with
   the stack's operator token, over the compose network; **the `influxdb`
   service itself is not changed or restarted**.
2. The replication sends each new write to the **forwarder**, a small
   listener in the `fleet-agent` container (`http://fleet-agent:8186`,
   reachable only from the stack's own network; nothing publishes it).
3. The forwarder passes the write, untouched, to the lead over mutual TLS
   with the node's certificate, trying the leads in the agent's order, and
   gives InfluxDB an answer it knows how to act on (the table below).
   InfluxDB sends each write **chunked**, without saying its size, and the
   lead takes only writes that say it; so the forwarder reads each write
   whole first, in memory (one write is one local write as InfluxDB took
   it, tens of KiB on a Pi; at most 16 MiB, and 24 MiB for all writes in
   flight together, arriving within 2 minutes; one that does not fit now is
   asked to come back in 5 s). Nothing is written to disk on the way. An
   empty write is answered at once: there is nothing to send.
4. While the lead cannot be reached, InfluxDB **keeps the writes in a
   queue** on the node's disk and sends them, in order, once it can.

### When the lead or the network is away

Nothing is lost while the queue has room. The queue is 256 MiB by default
(the lead's `FLEET_STORE_QUEUE_MB` sets it for every node), on the node's
InfluxDB volume:

| A Pi at today's write rate | Lasts |
| --- | --- |
| queue of 256 MiB | about **two weeks** without the lead (longer once the exporters write once per cycle) |
| catching up after a 10-minute cut | seconds |

When the queue is full, InfluxDB **keeps the oldest points and drops the
newest** for the lead (the node's own copy is untouched: the gap is only
in the lead's copy). InfluxDB says so only in its own log; the agent
infers it from a queue within 2 % of its limit, and `fleet status` shows
`QUEUE FULL`. The lead can fill such a gap later with a history copy.

### What happens to a write the lead does not take

Everything below either reaches the lead or stays in the node's queue,
with one exception, the last row: points the lead's InfluxDB rejects as
invalid. Answers the **lead itself** makes carry `X-Fleet-Refused`;
anything else is the lead's InfluxDB.

Two facts about InfluxDB 2.9's replication shape the table (its source,
`replications/remotewrite/writer.go`, and the staging Pi). It waits for
`Retry-After` **only on a `429`**; on every other failed answer it backs
off on its own, retrying every 3–4 s at first and slowing to at most 15
minutes. And the agent sets the replication's `dropNonRetryableData` on, so
a **`400` makes InfluxDB drop that write** (only a `400`: every other
answer is retried). So when the forwarder wants a write kept and retried
later, it answers **`429` with `Retry-After`** ("held" below), and it
answers `400` only when dropping is the right thing.

| Answer | Means | What happens on the node |
| --- | --- | --- |
| `204` | stored | nothing more to do |
| no answer, or the connection cut mid-write | network, TLS, the lead restarting | InfluxDB sends the whole write again (its retries, then the next new point); a lead that cannot be reached at all is skipped for the next in the list |
| lead `unavailable` (503, `Retry-After`) | the lead's InfluxDB is away, no store for this node yet, or too many writes at once | held for the lead's `Retry-After` (5–300 s). Measured on staging (2026-11-29T00:12Z UTC): with the lead's InfluxDB down, the node's InfluxDB retried every ~10 s, as asked, and drained within 20 s once it was back |
| lead `bad_request` (400) | a body cut short on the way (transient), or a write that is not this node's (a real rejection) | held 15 s; `fleet status` shows `refused: … ('bad_request')` while it lasts. A cut transfer passes at the next try; a real rejection keeps showing, and costs one try per 15 s, never data |
| lead `too_large` (413) | a write over 32 MiB | held 60 s, shown in `fleet status` |
| lead `revoked` (403) | the node is out of the fleet | held 60 s, and the agent asks the lead at once; the revocation then **deletes the replication** ([Revoked](#revoked)) |
| lead `unauthenticated` (401) | the lead does not accept this node's certificate (expired, not its fleet's) | held 60 s, the agent asks the lead at once; `fleet status` says why |
| lead `internal` (500), or a code this agent does not know | the lead failed | passed on: InfluxDB backs off and retries |
| InfluxDB `429`, or a `503` with `Retry-After` (from the lead's InfluxDB or anything else) | busy | held for its `Retry-After` |
| a `503` without `Retry-After`, or another `5xx` | the lead's InfluxDB, or something in front of it, is failing | passed on as it is: InfluxDB backs off on its own and retries |
| InfluxDB `401` / `403` / `404` | the write token or the bucket is gone on the lead | held 60 s (passed on, InfluxDB would retry it every few seconds, forever: the Fleet spike, 3g); the next heartbeat reports no store, so the lead sends a **new token**, applied in place, and the queue drains. `fleet status` shows `token:` meanwhile |
| InfluxDB `400` / `422` | the lead's InfluxDB rejected the points themselves (malformed; `422` is a partial write whose valid points are stored) | answered `400`, which the replication **drops**: that one write is missing from the lead's copy, never from the node. Held instead, it would block every later write behind it until the queue filled. Counted, and shown in `fleet status` (`rejected:`) and the agent's log |
| the forwarder turns the request away itself (`404`, `405`, `411`, `413`, `415`, `501`) | not InfluxDB's write call as expected (a chunked write over 16 MiB, an unknown encoding or transfer encoding) | InfluxDB backs off and retries; every one is counted, and `fleet status` shows `turned away:` with the last status, so a refusal that repeats is never invisible |
| the forwarder is busy (four writes, or 24 MiB, in flight) | many writes at once (seed and replication) | held 5 s, counted |
| a write from the node's InfluxDB cut short, too slow (over 2 minutes), or with a broken chunked framing | the node's InfluxDB restarting, a bug | the connection is closed without an answer, so InfluxDB sends it again (never a `400`, which would drop it); counted, `fleet status` shows `cut:` |
| no lead can be reached, or the write is cut on the way to it | network, TLS, the lead restarting | closed without an answer; InfluxDB retries; counted, `fleet status` shows `unreachable:`. Measured on staging (2026-11-29T00:07Z UTC): lead down 60 s, 9 attempts, nothing lost, all delivered within 45 s once back |

Every write goes to the lead with its size (`Content-Length`, never
chunked) and at most 32 MiB. Opening the connection to a lead waits at
most 8 s (20 s for all of them in turn), then the lead's answer up to
45 s. The lead takes **four writes at once from all its nodes together**:
with many nodes, or several seeding, "busy" (`unavailable`, retry in 5 s)
is normal and costs nothing. The history seed sends batches of half a
megabyte before compression and waits when the lead says `unavailable`:
for its `Retry-After`, or from one minute doubling to fifteen.

**Only this node's `fleet status` shows the forwarder's counts** (turned
away, cut, unreachable, busy, rejected); the heartbeat carries the
replication's state (queued bytes, InfluxDB's last answer and error) but
not these, so the lead sees a node whose writes are all turned away only
as a queue that grows. See [What is not built yet](#what-is-not-built-yet).

Two InfluxDB habits worth knowing:

- After InfluxDB restarts, it resends its queue only **once the next point
  is written**. On a measuring node that is seconds; until then
  `fleet status` may show the error from before the restart.
- While the lead is away InfluxDB retries every few seconds at first
  (3–4 s measured), backing off to at most 15 minutes, and logs each
  attempt (Docker keeps its log at 30 MiB). Meanwhile `remainingBytesToBeSynced`
  (the `queue:` line) counts what is waiting; an empty queue still
  leaves an 8-byte file on disk.

### The history seed

Replication only carries what is written after it exists. For what the
node measured **before** it joined (or while it was out of the fleet), the
lead asks once for a **history copy** (`start_seed`): by default the last
`FLEET_STORE_SEED_DAYS` days (30).

- The agent reads the node's bucket **one hour at a time**, turns it back
  into points, and sends them gzip-compressed through the same forwarder
  and the same mutual TLS. Memory stays small (half a megabyte at a time).
- It is **paced**: at most the lower of what the lead asks (64 KiB/s) and
  `FLEET_SEED_KIBPS` on the node (64 KiB/s, half a megabit). A Pi's month
  is roughly 0.15–0.2 GiB: under an hour. It counts toward the node's
  measurement budget like any other upload; lower `FLEET_SEED_KIBPS`
  (`smoking-pi config set FLEET_SEED_KIBPS 16`) on a thin uplink.
- It **resumes**: the hour reached is saved, so a restart, a reboot or a
  lead outage continues from there. A point sent twice is still one point
  on the lead (same series, same time), so overlaps never duplicate.

| Seed state in `fleet status` | Means |
| --- | --- |
| `pending` | accepted, waiting for the store to be set up |
| `running` | copying; `copied up to` moves forward hour by hour |
| `paused` | the lead or the node's InfluxDB is away; it continues by itself |
| `done` | the whole range is on the lead |
| `failed` | the lead or InfluxDB refused something a retry cannot fix; the error id is in the agent's log (`smoking-pi logs fleet-agent`). The lead decides whether to ask again. |

### Reading `fleet status`

```bash
smoking-pi fleet status
```

```text
  store:      https://lead.example:8443/fleet/store (bucket node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b), replicating since 2026-11-27T12:00:00Z
  queue:      3.0 MiB waiting, limit 256.0 MiB; InfluxDB's last answer: 204 (as of 2026-11-27T12:01:00Z; looked at once a minute)
  seed:       running, 2026-10-28T12:00:00Z to 2026-11-27T12:00:00Z, copied up to 2026-11-10T00:00:00Z, 41.5 MiB sent at most 64.0 KiB/s
```

| Line | What it tells you |
| --- | --- |
| `store` | where the data goes, and since when. `none named by the lead yet`: the lead has no store (its InfluxDB is away, or it runs ClickHouse); `received, not set up yet`: the node's InfluxDB has not taken the replication (see `data error`); `this host's own InfluxDB`: a lead that measures sends nothing to itself |
| `queue` | bytes waiting for the lead, and the last answer InfluxDB got (from the forwarder: `429` when held), as of the time shown; the agent looks once a minute, so right after a change it may lag by that much: `204` is fine; `none yet` means nothing was sent so far; `none (the store cannot be reached)` is a network or TLS failure; `429` is the write held (the `last error` line says why) |
| `last error` | InfluxDB's own words about the last failed send |
| `QUEUE FULL` | see above |
| `seed` | the history copy, as in the table above |
| `data:  not sent` | this node has no data plane, and why (a ClickHouse install) |

`smoking-pi fleet status --json` has the same under `data`: `store_id`,
`store_url`, `applied`, `applied_at`, `local`, `replication`
(`remaining_bytes`, `max_queue_bytes`, `latest_response_code`,
`latest_error`, `queue_full`), `seed`, `forwarder` (writes passed on, kept
queued, unreachable; the last status) and `error`.

### Leaving, with data

```bash
smoking-pi fleet leave            # waits up to 15 minutes for the queue
smoking-pi fleet leave --wait 3600
smoking-pi fleet leave --force    # no wait
```

Removing the replication **throws away its queue** (InfluxDB has no pause),
so `fleet leave` first waits for the running agent to send everything
queued, showing what is left:

```text
Sending what is still queued for the fleet store first (at most 900 s; --force skips this).
  2.1 MiB still to send (of 2.1 MiB); the store's last answer: 204
The queue is empty: everything this node measured has reached the store.
Left fleet 0b1e2f3a-0000-4000-8000-000000000001: the lead was told, and the key and certificate are removed.
This installation is standalone again. Its measurements and history are untouched.
```

Then it tells the lead, removes the replication and the remote from the
node's InfluxDB, and removes the credentials. If the queue does not empty in
time (the lead is down), **nothing is removed** and the node stays in the
fleet: try again later, or `--force` to leave now; what was still queued is
dropped from the queue (it stays in the node's own data, and a re-join
copies the gap). **Leaving never deletes a measurement on the node.**

**Joining again** sets everything up anew, and the lead asks for a copy of
the gap since the node left.

### Revoked

When the lead revokes a node, its writes are refused at once. The agent
learns it on the next refused write or heartbeat, and **deletes the
replication and the remote** from the node's InfluxDB (otherwise InfluxDB
would retry the dead token every few seconds, forever). What was
queued is dropped; the node's own data stays, and it measures on as a
standalone node. `smoking-pi fleet leave` clears the rest.

### Troubleshooting

| You see | Likely cause | What to do |
| --- | --- | --- |
| `store: none named by the lead yet` for more than a few minutes | the lead's InfluxDB is away, or the lead runs ClickHouse | `smoking-pi fleet status` on the lead (`store:` line) |
| `data error: … refused INFLUX_TOKEN (401)` | the env file's `INFLUX_TOKEN` is not the node's InfluxDB operator token | `smoking-pi doctor`; the token the stack was set up with must be in the env file |
| `queue:` growing, last answer `none (the store cannot be reached)` | the node cannot reach the lead's port | from the node: `curl -sk https://<lead>:8443/fleet/root` must answer; check the lead's firewall and `FLEET_LEAD_PORT` |
| `cut:` line | writes from the node's own InfluxDB arrived broken or cut | they are sent again; a few around an InfluxDB restart are normal. Steadily rising: `smoking-pi logs fleet-agent` and report it |
| `unreachable:` line | no lead could take a write | as the `queue:` line with "cannot be reached": check the link to the lead |
| `turned away:` line | the forwarder refuses what this node's InfluxDB sends (the status says why: `413` a chunked write over 16 MiB, `411`/`501` a body it cannot read, `415` an unknown encoding) | `smoking-pi logs fleet-agent`; a write over 16 MiB means an unusually large local write: report it. Until fixed that write blocks the queue (InfluxDB retries it), so the `queue:` line grows |
| `refused:` line, or `last error` says "the lead refused this node's writes" | the lead refuses this node: revoked, its certificate, or a write that is not this node's (the code is in quotes; [the table above](#what-happens-to-a-write-the-lead-does-not-take)) | `smoking-pi fleet status` on both ends; a revoked node leaves and joins again |
| `token:` line (the lead's InfluxDB refused this node's token or bucket) | the token was deleted on the lead, or the bucket | usually nothing: the lead sends a new token within 15 minutes and the queue drains. If it stays: `smoking-pi fleet nodes` on the lead; as a last resort `smoking-pi fleet leave`, then a new join |
| `rejected:` line | the lead's InfluxDB refused some batches as invalid points; they are missing from the lead's copy only | look up the error id in `smoking-pi logs fleet-agent`, and the lead's InfluxDB log for why; the points are still on the node. Report it: it is a bug somewhere, not something to fix by hand |
| `QUEUE FULL` | the lead has been unreachable for days | fix the link; ask the lead's operator for a history copy of the gap |
| seed `failed` | a refusal a retry cannot fix | `smoking-pi logs fleet-agent`, search for the error id |
| `data: not sent: … ClickHouse` | Fleet's data plane is InfluxDB replication | nothing to do: the node still heartbeats |

## Data: what the lead stores

The lead keeps a copy of every node's measurements, so it can show them
together. Each node still keeps its own full history; the lead's copy is
in addition, never instead.

The node's side of the same path is [Data: what a node sends](#data-what-a-node-sends).

### Where a node's data lands

On the lead's own InfluxDB (the one the Pro stack runs), **one bucket per
node**, named `node-<node_id>`. The bucket is the attribution: the
measurements arrive exactly as the node wrote them, with no extra tag, so
the same queries and dashboards work on any node's bucket.

How it gets there:

1. When a node joins, the lead creates its bucket and a **write-only token
   for that bucket alone**, and gives both to the node in the answer to its
   enrollment. The node cannot read anything, list other buckets, or write
   anywhere else.
2. The node's InfluxDB replicates every new measurement (InfluxDB's own
   replication, queued on the node while the lead is away), through the
   node's fleet agent, to the lead's HTTPS port: the same port and the
   same mutual TLS as the heartbeats. The node's `influxdb` service is not
   reconfigured or restarted for it.
3. The lead checks the client certificate (this node's, not revoked) and
   that the write is for this node's bucket, then passes it unchanged to
   its InfluxDB, which checks the token. Anything else is refused.
4. Once the node replicates, the lead asks it once to **copy its history**
   (replication carries only new writes): the last `FLEET_STORE_SEED_DAYS`
   days (30 by default), rate-limited to 64 KiB/s. A point copied twice
   overwrites itself; nothing is duplicated.

The lead's InfluxDB never needs to be reachable by nodes: only the lead's
port (`FLEET_LEAD_PORT`) does. The Pro stack publishes InfluxDB on port
8086 for tools on your own network; Fleet does not use that port, but a
node's write token would be accepted there too (for its own bucket only).
That is one reason revoking a node deletes its token, not just refuses its
certificate. If nodes reach the lead over a network that is not yours,
keep 8086 closed to it (a firewall on the lead).

**Nothing that answers on its own in front of the lead's port.** The
nodes take a `400` they did not get from the lead itself (no
`X-Fleet-Refused` header) for the lead's InfluxDB rejecting the points,
and their replication **drops** that write
([What happens to a write the lead does not take](#what-happens-to-a-write-the-lead-does-not-take)).
A reverse proxy or a load balancer that answers `400` for a transport
problem (a header too large, a timeout) would make nodes drop data. Nodes
need the lead's port as it is: TCP straight through, TLS ended by the
lead (mutual TLS needs it anyway).

### What it costs

From the Fleet spike's measurements (InfluxDB 2.9, a node at the real 300 s
step; amd64, so take them as orders of magnitude for a Pi):

| What | Per node | Notes |
| --- | --- | --- |
| Lead disk | about 5 MiB a day: **1.7 GiB more every year** | growth, not a ceiling: by default the lead keeps everything, so the store grows for as long as nodes send (10 nodes: about 17 GiB a year). An upper bound on the rate: the spike's values were random, real latency series compress better. A small disk: set a limit ([Keeping and deleting data](#keeping-and-deleting-data)). |
| Node uplink | about 50 MiB a day up, 10 MiB down | almost all of it per-request HTTP overhead; the exporters writing once per cycle instead of once per target cuts it several times. Counted in the node's measurement budget. |
| History copy | 30 days: about 0.15–0.2 GiB, under an hour | once, when the node first replicates (and the gap after it rejoins). |
| Node queue | up to `FLEET_STORE_QUEUE_MB` (256 MiB) on the node's disk | while the lead is unreachable: about two weeks at today's write rate. When it is full the node drops the **newest** points, and only its log says so. |
| Lead CPU | about 1 % of a core per node | the lead's InfluxDB, plus the lead passing each write on. |

### Seeing where each node stands

```bash
smoking-pi fleet nodes
```

```text
NODE      NAME                      SITE    STATE   LAST SEEN  VERSION  DATA           CERTIFICATE UNTIL
0b1e2f3a  Lead Pi (this lead)       Home    active  12 s ago   2.56.0   local bucket   2027-02-25
6f1c2a3b  Kitchen Pi                Home    active  40 s ago   2.56.0   replicating    2027-02-25
7a2b3c4d  Office *                  Work *  active  2 min ago  2.55.0   token sent     2027-02-20
* set on this lead (smoking-pi fleet label), whatever the node calls itself
```

The **DATA** column:

| Value | Means |
| --- | --- |
| `local bucket` | this lead itself: its data is its own bucket (`INFLUX_BUCKET`), not a copy |
| `local (unconfirmed)` | this lead itself, but its InfluxDB did not answer, or has no bucket by that name |
| `replicating` | the node's last heartbeat says it replicates to this lead |
| `token sent` | the node has its bucket and token, and does not replicate yet (an older node, or one still setting up). A node that says it can replicate but does not report this store gets a fresh token, at most every 15 minutes. |
| `pending` | the bucket exists, no token yet (the lead's InfluxDB was away when the node joined; the next heartbeat brings it) |
| `closed (kept)` | revoked or left: no token, writes refused, data kept |
| `-` | no data on this lead (no store, or its data was deleted) |

`smoking-pi fleet nodes --json` prints one object per node, for scripts
(the lead's Grafana reads the same through its node directory:
[Seeing the fleet](#seeing-the-fleet)): `node_id`, `node_name`, `site_name` (and
`name_set_by`/`site_set_by`: `operator` or `node`), `state` (`active`,
`revoked`, `left`, `conflict`; `null` for a lead whose own agent has not
joined its fleet, which is listed all the same), `last_seen`, `version`,
`is_lead` (`true` for this lead's own installation), and

| Field | What |
| --- | --- |
| `data` | `location` (`bucket`, `local` or null), `state` (the DATA column: `local`, `unknown`, `replicating`, `token_sent`, `pending`, `closed`, `none`), `bucket_name`, `bucket_id`, `token_issued_at`, `closed_at` |
| `replication` | the replication state the node last reported (bytes queued, last response code and error, whether its queue overflowed) with `reported_at` |
| `seed` | the history copy's progress as the node last reported it, with `reported_at` |
| `seed_requested` | what the lead asked for: `since`, `until`, `sent_at`, and the node's `result` |

### Naming nodes

A node proposes its own name and site (`FLEET_NODE_NAME`,
`FLEET_SITE_NAME` on the node). On the lead you can set your own, and
**yours win**: whatever the node calls itself afterwards, the lead shows
yours.

```bash
smoking-pi fleet label "Kitchen Pi" --name "Ana's kitchen" --site "Buenos Aires"
smoking-pi fleet label 6f1c2a3b --reset     # back to what the node proposes
```

`smoking-pi fleet token --name N --site S` sets the same labels before the
node even joins. The bucket name never changes: it is the node id.

### Keeping and deleting data

- **Nothing on the lead expires by default.** `FLEET_STORE_RETENTION_DAYS`
  is `0`, which keeps every node's data, and the node directory, forever.
  Data leaves the lead only when you delete it (`fleet delete-data`, below)
  or when you set a number of days. The cost is disk: about 1.7 GiB more
  per node every year ([What it costs](#what-it-costs)); `df -h` on the lead
  tells you how long yours lasts.
- **A limit, for a small disk**:

  ```bash
  smoking-pi config set FLEET_STORE_RETENTION_DAYS 730
  ```

  The command restarts the lead, which applies it to every node bucket and
  to the `fleet` directory bucket. From then on, data older than that many
  days is deleted from the lead, continuously.

!!! danger "Lowering the retention deletes data on the lead"
    This setting is the one way Fleet loses data by itself. When the lead
    restarts with a number of days (or fewer days than before), InfluxDB
    deletes, **on the lead**, every point of every node bucket older than
    that, and it cannot be undone. **Nothing is deleted on any node**: each
    node keeps its own full history, and a history copy can bring a gap
    back to the lead only for as far back as the node still has it. Going
    back to `0` keeps everything from then on; it does not bring back what
    was already deleted.

- A node deleting its own data does not delete the lead's copy.
- **Revoking a node** (`smoking-pi fleet revoke NODE`) refuses its writes
  at once (by its certificate) and deletes its write token. **Its data
  stays.** (A token the lead created just before a crash, and never
  recorded, is found and deleted within the hour.)
- **A node leaving** (`smoking-pi fleet leave` on the node) does the same:
  token deleted, data kept.
- **Joining again** with a new join string reuses the same bucket, with a
  new token, and the lead asks for a copy of the gap since it left.
- **Deleting a node's data** is explicit, for a revoked or departed node
  only:

  ```bash
  smoking-pi fleet delete-data "Kitchen Pi"
  ```

  ```text
  This deletes everything node 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b (Kitchen Pi) sent to this lead: bucket node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b.
  The node's own measurements, on the node, are not touched. It cannot be undone.
  Type the node name (Kitchen Pi) to delete its data:
  ```

  `--yes` skips the question (for scripts). An active node is refused:
  revoke it first. The check is made again in the same transaction as the
  delete, so a node that rejoins while you type keeps its data, and only a
  bucket named `node-<node_id>` can ever be deleted this way.

### A lead that also measures

With `FLEET_LEAD_MODE=node` (the default) the lead is a node of its own
fleet. Its data is its own bucket: it gets no `node-` bucket and no token,
and it never replicates to itself. `fleet nodes` lists it first, marked
`(this lead)`, with `local bucket` as its data, whether or not its own
agent has joined.

### A lead on ClickHouse

Fleet's data plane is InfluxDB replication. A lead installed with
`TSDB_TYPE=clickhouse` has **no store**: nodes still join, heartbeat and
show in `fleet nodes`, but no data is collected, and `fleet status` says so:

```text
  store:      none: this lead runs ClickHouse, and Fleet's data plane is InfluxDB (nodes enroll and heartbeat; no data is collected)
```

### When the lead's InfluxDB is away

Nothing stops: nodes still join and heartbeat, and a node that joins then
gets its store from a later heartbeat. Writes are answered "try again"
(`503` with `Retry-After`; the node's agent passes it to its InfluxDB as a
`429` with the same `Retry-After`, the one answer InfluxDB waits out) and
wait in the node's queue. `fleet status`
shows `store: unreachable` until InfluxDB answers; the lead asks again every
minute.

## Seeing the fleet

The lead's Grafana has a **Fleet** folder: every node on one page, one
destination compared across nodes, and each node's own Overview and Target
Detail, read from the copy of its data on this lead. It appears on the
lead only, and only when the lead runs InfluxDB.

| Where you look | What you see |
| --- | --- |
| The lead's Grafana, folder **Fleet** | **Fleet – Nodes**, **Fleet – Compare**, **Fleet – Node overview**, **Fleet – Node target detail** |
| Each node's own Grafana (`http://<node>:3000`) | exactly what it showed before it joined: its own dashboards over its own full history. Joining a fleet changes nothing there |
| A standalone installation, or a node that is not a lead | no Fleet folder, no new datasource, no new bucket, no change to any dashboard |

On a lead that also measures (`FLEET_LEAD_MODE=node`), the lead itself is one
of the nodes, read from its own bucket.

### Bringing the views up

There is nothing to turn on beyond the lead itself:

```bash
smoking-pi fleet init --url https://192.168.1.10:8443 --name "Home fleet"
```

Turning the lead on (`fleet init`, or `smoking-pi enable fleet-lead`) applies
the profiles to the whole stack, and **restarts Grafana once** to add the
Fleet folder; the command says so (a ClickHouse lead's Grafana is left
alone: it gets no folder). From the lead's start, it writes its **node
directory** every minute (the `fleet` bucket is created in its first
seconds), and the views fill in as nodes join:

1. Open the lead's Grafana (`http://192.168.1.10:3000`), folder **Fleet**.
2. **Fleet – Nodes** lists the lead at once (when it measures), and each node
   within a minute of its first heartbeat.
3. A node's data appears once it replicates (`DATA` says `replicating`); its
   history arrives with the history copy (`seeding 42 %`). Its latency and
   loss, and its targets in **Fleet – Compare**, follow within a few minutes
   of its first measurements reaching the lead, and again as soon as its
   history copy finishes.

**What an empty lead shows.** A dedicated lead before its first node, or any
lead in its first minutes: **Fleet – Nodes** lists only the lead (or
nothing, on a dedicated lead), latency and loss say *no recent data*, the
node pickers and **Fleet – Compare**'s target picker offer nothing, and
`smoking-pi doctor --live` warns once, "Fleet: no node with data on this lead
yet". None of this is a fault; it fills in as nodes send data.

**A node that went silent** (off, or cut off from the lead) for more than 15
minutes leaves its per-node views with nothing "now": the Overview's
current tables are empty. `smoking-pi doctor --live` on the lead warns
"Fleet: no recent data from Cabin · Lake", naming the node, once it has
checked that the node's bucket here really holds nothing from the last 15
minutes; a query that fails for any other reason is still a failure. (On a
standalone Pi, the same empty Overview is a failure: there, it means the Pi
itself stopped measuring.)

Turning the lead off (`smoking-pi disable fleet-lead`) restarts Grafana again
without the Fleet provider. If the **Fleet** folder or its dashboards stay
listed afterwards, delete the folder in Grafana: nothing else uses it.

<!-- TODO(image, optional: the section reads without it): fleet-nodes.png — the whole "Fleet – Nodes" dashboard on a
lead with two nodes, last 24 h: the Nodes table (the lead's row, State
"this lead", and one replicating node, ideally one seeding), the state
counts and "Directory written" stats, and the latency/loss per node
charts. Invented names and sites only. -->

### Fleet – Nodes

One row per node, by name; the lead's own row, when it measures, says
**this lead** (or `active (this lead)` once its own agent joined the fleet):

| Column | What it says |
| --- | --- |
| **Name**, **Site** | what this lead shows: yours if you set them (`smoking-pi fleet label`), else what the node calls itself |
| **State** | `active`; **`silent`** (active, but no heartbeat for 5 minutes: the node is off, or cannot reach the lead); `revoked`; `left`; `conflict` (two installations with one node id: [Two installations, one node id](#two-installations-one-node-id)); **this lead** for the lead's own installation |
| **Last heartbeat** | how long ago the node last reported |
| **Version** | the Smoking Pi release the node runs |
| **Data** | where its measurements stand on this lead: `replicating`, **`seeding 42 %`** (the history copy, with its progress), `seed paused`, `replicating, seed failed`, **`queue full`** (the node's queue for this lead overflowed: the lead's copy has a gap; [When the lead or the network is away](#when-the-lead-or-the-network-is-away)), `token sent`, `pending`, `closed (kept)`, `local bucket` for the lead itself |
| **Queue on the node** | bytes waiting on the node for this lead (as its last heartbeat said) |
| **Newest point** | the age of the newest ICMP measurement in the node's bucket here: how fresh the lead's copy is. Orange past 15 minutes, red past an hour |
| **Median latency**, **Loss** | the node's headline quality over the selected range (below); *no recent data* until its first summary in the range |
| **Views** | **Open**: that node's Overview or Target detail on this lead (pick either from the menu it opens). Empty for a node whose data is not here (deleted, or never sent) |

Above the table, **Nodes** counts every row by state (the lead's own as
**this lead**), and **Directory written** says how long ago the lead last
wrote its node directory (every minute): older than a few minutes means the
`fleet-lead` service is not running, or the lead's InfluxDB refused the
write. On the lead, `smoking-pi fleet status` says the same in its
`directory:` line, and when one of the lead's queries into a node bucket
fails, which one, for how many nodes, and the error id to look up in
`smoking-pi logs fleet-lead` (logged once when it starts failing and once
when it works again):

```text
  directory:  targets failing for 2 node(s): the Fleet views lack it (error id 3f9a1c2e7b4d; smoking-pi logs fleet-lead)
```

Below it, **Median latency per node** and **Loss per node** draw each node's
5-minute summary on one axis: a jump on one node is that node's network, on
every node the destinations. **Queued on each node for this lead** shows
each node's replication queue over time: a line that climbs is a node that
cannot deliver.

What "headline quality" is: every 5 minutes the lead reads each node's
latest ICMP measurement per target within the last 30 minutes (a node's
newest point reaches the lead up to about 15 minutes late: its probe step,
its exporter's cycle, replication), the DNS wizard's targets left out, and
writes the **median across targets of their medians** and the **mean of
their loss**. Over a range, the table shows the median and the mean of those
summaries. It is a summary of what the node sees, not a measurement of its
own: a node that measures different targets from another one has a
different headline. The summaries begin when the lead began writing them:
the history a node copies to the lead fills its own views (**Views**), not
these lines, and a new lead's charts start empty.

What it looks like:

- a node that went **silent**: State `silent`, Last heartbeat growing,
  Newest point growing too (nothing arrives), its line stops in the charts;
- a node **seeding**: Data `seeding 42 %`, the percentage moving within the
  hour; its Overview fills backwards as the copy goes;
- a node whose **queue is full**: Data `queue full` in red, its queue line
  flat at its limit, and a gap in its charts here (not on the node: its own
  Grafana is complete). Fix the link; the lead's operator can ask for a
  history copy of the gap later.

### Fleet – Compare

One destination seen from every node that measures it: pick a **Layer**
(ICMP, TCP handshake, HTTP, DNS) and a **Target**, and see its latency and
its loss with one line per node, on the same axes, named by the node's name.
**Who measures `<target>`** lists those nodes, their site, state (the lead's
own as **this lead**) and **probe
step** ("not reported" when the node's exporter did not record it).

- The **Target** picker offers every target some node measured in the last
  three hours (the lead lists each node's targets hourly, and every five
  minutes while it has none); **Nodes** offers only the nodes that measure
  the chosen one.
  A target only one node has is one line: there is nothing to compare it
  with, and the table says who.
- It draws **up to 8 nodes** at once, the first eight by name; pick fewer
  under **Nodes** to choose which. Each node's line has its own style
  (solid, dashed, dotted, then the same with points), so two nodes with
  nearly the same values do not hide each other. It is designed for fleets of a handful to
  a few dozen nodes and a few hundred targets each.
- **Different probe steps**: each node probes at its own step (the table
  says which, e.g. 300 s and 60 s). Every line is reduced to the same
  windows (the median of each window, the mean for loss), so they line up,
  but a node at a shorter step has more samples per window, and shows more of
  its short spikes. Compare shapes and levels, not the count of spikes.
- The same name is not always the same server: a CDN or an anycast
  destination answers each node from an edge near it, so two nodes "on
  Google" may measure two different machines.

**One category across nodes**, below: the same 5-minute summary as the
Nodes view, per category of targets (Top sites, Netflix, DNS resolvers…, the
InfluxDB category names `topsites`, `netflix`, `dns`), one line per node.
Nodes may measure different targets within a category.

![Fleet – Compare: Google over ICMP from two nodes, one line each on the same axes, the "Who measures Google" table with each probe step, and the category section](img/fleet-compare.png)

*Fleet – Compare on a lead with two nodes: one destination, one line per node (the second dashed), and who measures it at which step.*

### A node's own views, on the lead

**Fleet – Node overview** and **Fleet – Node target detail** are the
[Overview](public-address.md) and [Target Detail](target-detail.md) of a
standalone install, for the node picked under **Node** (by name and site;
the lead's own install is one of them). Every panel reads that node's bucket
on this lead, so it shows what reached the lead: from when the node joined,
plus the history copy. Links stay between the two (a target in the Overview
opens its Target Detail, for the same node); links to dashboards a node has
only at home are left out. For everything else, and the full history, open
the node's own Grafana.

**What the lead can see about a node.** Everything the node measures,
including what its Overview shows about where it is connected: its uplink,
its Wi-Fi network, its **public address, its network (ISP) and its
approximate location**. That is the point (the lead shows each node's
connection), and it is also why a fleet is for installations of one person
or organization: whoever reads the lead's Grafana reads every node's
address and place.

The two are **generated** from the standalone dashboards
(`shared/scripts/build-fleet-dashboards.py`), never maintained by hand: a
change to the Overview or Target Detail reaches the lead's copies at the
next release, and a test fails until they are regenerated. For maintainers,
`shared/scripts/check-fleet-flux.py` runs every query of the four Fleet
dashboards and every query the lead runs itself against a real InfluxDB 2
(`--fixture` on a throwaway one; read-only on a lead), since no unit test
can run Flux.

![Fleet – Node overview for the node "Cabin · Lake": where it is connected, right now, and over the selected range, read from its bucket on the lead](img/fleet-node-overview.png)

*Fleet – Node overview for one node, from its data on the lead (the public address, network and location shown are invented for this picture).*

### How names and states get there

The names, sites and states live in the lead's registry; the measurements
live in InfluxDB buckets named by node id (`node-<node_id>`). The lead
joins the two by writing a small **node directory** into a bucket of its
own, `fleet`, on its InfluxDB, every minute:

| Measurement | Written | What it holds |
| --- | --- | --- |
| `fleet_node` | every minute, one point per node | name, site, state, last heartbeat, version, data state, queue, history copy progress, the newest point's time, and which bucket holds its data |
| `fleet_quality` | every 5 minutes per node with data here (every minute while it has none in the last 30 minutes) | the headline: median latency across its ICMP targets, mean loss, how many targets |
| `fleet_category` | with it | the same per category of targets |
| `fleet_target` | every hour per node (every 5 minutes while it has none) | which targets each node measures, per layer (`layer` is the measurement: `latency`, `tcp_latency`, `http_latency`, `dns_latency`), with the probe step when known |

Every point is tagged with the node id only: a name is a field, so renaming
a node never starts a new series, and the views show the new name within a
minute (`smoking-pi fleet label …`). The pickers read only the last minutes
of the directory, so a renamed node never lingers under its old name, and a
node whose data was deleted (`fleet delete-data`) leaves the pickers; it
stays listed in **Fleet – Nodes** (revoked and left nodes stay in the
registry), with Data `-`.

The `fleet` bucket follows the lead's retention (`FLEET_STORE_RETENTION_DAYS`:
by default it keeps everything), so the directory is also a history: when a
node went silent, when its queue filled. It is small (a few points per node
per minute). `fleet delete-data` never touches it.

**Cost**, by design: the views read the `fleet` bucket, a few points per
node per minute, never every node's bucket at once; the lead's queries into
the node buckets are bounded (the last 30 minutes every 5 minutes, the last
2 hours every hour, one node at a time), on a thread of their own, so a slow
InfluxDB never delays the lead's heartbeat answers or its health; a round
stops at the first InfluxDB that does not answer and is tried again a
minute later. Fleet – Compare reads one target
from at most eight node buckets. The per-node views read one node's bucket,
as the node's own Grafana reads its own.

### Limits

- **InfluxDB only.** A lead on ClickHouse has no store, so no Fleet folder
  ([A lead on ClickHouse](#a-lead-on-clickhouse)); its nodes still appear in
  `smoking-pi fleet nodes`.
- **Compare draws 8 nodes at a time**; Fleet – Nodes has no such limit.
- **Headline quality is ICMP**, and starts when the lead runs this release:
  the history copy brings a node's past measurements, not past summaries,
  so Fleet – Nodes' charts begin when the lead began writing them (the
  per-node views read the measurements themselves and show the whole copy).
  The summaries are not rebuilt from the past: that would read every node's
  whole history once, for charts the per-node views already draw.
- **The directory is the lead's view**: it is as fresh as the lead's last
  write (a minute) and the node's last heartbeat. When the `fleet-lead`
  service stops, the table empties within five minutes and **Directory
  written** turns red; the data in the node buckets is untouched.

### Later (documented, not built)

- **A consensus signal across nodes.** When every node sees congestion
  toward the same destination at the same time, the cause is more likely
  the destination's side than any one home's: a stronger indicator than one
  probe's. The views already put the lines side by side; a detector that
  says so is not built.
- **Decoupled planes.** Grafana and the store on a separate machine (a
  VPS), with every Pi only collecting and sending. Today the lead is a
  Smoking Pi installation; the store and the views move with it.

## Security model

- **Private CA, offline root plus one intermediate per lead.** Nodes trust
  only the root, which never changes when the lead does; each lead signs with
  its own intermediate, so every message that carries a certificate carries a
  chain (leaf, then intermediate), and the node stores and presents that
  chain.
- **Joining** takes a join string, `spfleet1_…`: the fleet id, the lead URLs,
  a single-use token that expires in minutes, and the SHA-256 of the root
  certificate. The node fetches the root, refuses it unless the fingerprint
  matches, and from then on trusts nothing else. It generates its P-256 key
  locally (the key never leaves the node), sends a certificate request with
  the token, and receives a 90-day client certificate for its node id.
- **Every certificate the sender or the node presents travels as a chain**
  (leaf, then intermediate). The exceptions are trust anchors, which are
  single certificates: the fleet root a node pins (`root_pem`) and the
  anchor of the store's TLS (`ca_pem`).
- **Every later request is mutual TLS.** Renewal uses the current
  certificate; revocation is a flag in the lead's registry, checked on every
  request (no CRL), and a revoked node is told to stop.
- **The agent always opens the connection** (outbound HTTPS), so a node
  behind NAT needs nothing opened. The lead never changes a node's
  configuration or triggers an upgrade: version 1 is read-only toward nodes.
- **Data plane**: InfluxDB replication, forwarded by the node's agent to the
  lead's one HTTPS port over the same mutual TLS as the control plane. The
  lead accepts a write only from an active node's certificate and only for
  that node's bucket, then InfluxDB checks the node's write-only token,
  scoped to that bucket. Revoking a node closes its writes at once (the
  certificate) and deletes its token.

### On the lead

- **TLS.** The lead serves HTTPS with its own certificate, issued by its
  intermediate for the hosts of `FLEET_LEAD_URLS` and sent with the
  intermediate; it re-issues it, with a new key, 30 days before it expires
  or when the URLs change. Client certificates are verified in the
  handshake against the **root**, so a certificate from any of the fleet's
  intermediates is accepted; enrollment is the one route that needs none.
- **Every request is looked up.** On heartbeat, renew and leave the lead
  finds the client certificate by its SHA-256 in the registry: one it did
  not issue, one for another node id than the request's, an expired one or
  a revoked one is refused (`unauthenticated`, or for a revoked node a
  `revoked` directive / error). Revoking a node revokes every certificate it
  ever held, so a node that joins again does not bring its old ones back.
- **Join tokens** are 256 random bits, stored as SHA-256 only, single-use,
  and consumed in the same transaction that issues the certificate. A
  request with a valid token and a bad certificate request is refused
  without spending the token. The token is always looked up first, so **a
  valid token always enrolls**, whatever else came from anywhere. Only
  invalid ones are throttled: from the fifth invalid token one address sent
  within 15 minutes, its invalid tokens are answered `rate_limited` (with
  `retry_after`) instead of `token_invalid`, and the lead logs one line
  saying so. Nothing locks enrollment out: behind Docker's port publishing
  every client may appear as one address, and a lockout would let anyone
  who can reach the port keep real nodes out. The tokens' size is what
  makes guessing hopeless.
- **Certificate requests** must be P-256, with a signature that verifies
  (proof the node holds the key), and must not name another node (a CN
  `node-…` or a node URN for a different id). The lead writes the subject
  itself. A renewal must be for a new key.
- **Errors** are the protocol's `ErrorResponse`: a fixed sentence per code
  and an `error_id`; what went wrong is in the lead's log under that id,
  never in the answer.

### The root key

`fleet init` leaves the root key on the lead because the lead needs it once
more only when another lead joins or the role moves. Taking it offline
removes the key that could mint a whole new set of leads from the one
machine that is online:

```bash
smoking-pi fleet ca offline-root /media/usb/fleet-root-key.pem
```

The command refuses a RAM-backed place (`/tmp`, `/dev/shm`, `/run`, any
tmpfs), writes the key to the file (mode 0600), flushes the file and its
directory to the disk, has the lead check that the copy is its root key, and
only then deletes it from the lead. The serving lead never loads the root
key, so once the file is gone no process on the lead holds it, not even in
memory. Keep the file offline (a USB stick in a drawer, a password
manager): it is the only copy. The lead keeps working without it: its
intermediate signs every node certificate. `smoking-pi fleet ca
restore-root FILE` puts it back, after checking it is the same key; a file
that is not the root key changes nothing either way.

**A second lead, or moving the role** (not built yet; the layout is ready
for it). The procedure will be: the new lead creates its own intermediate
key and a request for it; whoever holds the root key signs it with the root
(`fleet/pki.py` has both steps, `intermediate_csr` and `sign_intermediate`,
tested); the new lead installs the root and its intermediate, takes a copy
of the registry, and nodes find it through the lead list (a new epoch).
Nodes keep trusting the same root, their certificates from the old lead
stay valid until they renew, and the new lead asks them to renew from its
own intermediate (`renew_now` for a certificate another intermediate
issued). The commands for this (`fleet ca sign-lead`, `fleet promote`) do
not exist yet.

### Where the secrets live

| Secret | Where | Never in |
| --- | --- | --- |
| Join token | nowhere on the node: read by `fleet join` from the terminal or stdin (never an argument), passed on stdin to the enrollment, sent once; the lead keeps its SHA-256 only | arguments, the environment, the env file, logs, `repr`, status |
| Node private key | `fleet-agent-state`: `node/key.pem`, mode 0600 | any message |
| Store write token | `fleet-agent-state`: `node/store-token`, 0600; and the node's InfluxDB, inside the `smoking-pi-fleet` remote (it never shows it back) | logs, status, heartbeat, `seed.json` |
| InfluxDB operator token (node side) | the env file (`INFLUX_TOKEN`), passed to `fleet-agent` to set up and watch the replication and read the history | logs, status, any message |
| Root key | the lead that ran the fleet's creation, `lead/ca/root-key.pem`, 0600, until `fleet ca offline-root` moves it to a file you keep | any message |
| Intermediate key | `fleet-lead-state`: `lead/ca/intermediate-key.pem`, 0600 | any message |
| Lead TLS key | `fleet-lead-state`: `lead/tls/server-key.pem`, 0600 | any message |
| Join tokens | the lead's registry (`lead/registry.db`, 0600), as SHA-256 only | logs, status |
| Store write token (lead side) | nowhere on the lead: InfluxDB keeps it hashed and shows it only when created; the lead hands it to the node in the same exchange and keeps only InfluxDB's id for it, to delete it | the registry, logs, status, `fleet nodes` |
| InfluxDB operator token | the env file (`INFLUX_TOKEN`), passed to `fleet-lead` as to every service that writes InfluxDB; it creates and deletes buckets and tokens. **The `fleet-lead` container holds it, so whoever takes over that container is InfluxDB's administrator on the lead host**: every node's data and the lead's own. It is the one service exposed to nodes, which is why it runs with no capability, a read-only root, and refuses everything but the routes above | logs, status, any message |

`fleet/layout.py` is the one list of these paths. The protocol types the two
secrets that do travel (`Secret`): their `repr` and `str` are redacted, a
log gets `redacted()`, and only the encoder for the wire reveals them. A
`Secret` refuses to be pickled, so `copy.deepcopy` and `dataclasses.asdict`
fail on any message that holds one: use `encode()`, `redacted()` or
`dataclasses.replace()`. The
tests fill every secret file with a marker and check that no status file,
log line or `repr` ever shows it.

`smoking-pi backup` copies the volumes of the services that are on: with
the fleet agent on, a backup holds the node's key (which is how a replaced
SD card keeps its enrollment). Keep backups as private as the env file they
also contain.

## Protocol

HTTPS with JSON bodies. The routes:

| Route | Authentication | Request → response |
| --- | --- | --- |
| `GET /fleet/root` | none; the answer is pinned by the join string's fingerprint | → `RootResponse` |
| `POST /fleet/enroll` | TLS against the pinned root, plus the join token | `EnrollRequest` → `EnrollResponse` |
| `POST /fleet/heartbeat` | mTLS | `HeartbeatRequest` → `HeartbeatResponse` |
| `POST /fleet/renew` | mTLS | `RenewRequest` → `RenewResponse` |
| `POST /fleet/leave` | mTLS | `LeaveRequest` → `LeaveResponse` |
| `POST /fleet/store/api/v2/write` | mTLS, then the node's write token (checked by InfluxDB) | InfluxDB's write call → InfluxDB's answer ([The store route](#the-store-route)) |

Any other answer is an `ErrorResponse`.

### The store route

The data plane. A node's agent forwards each write its InfluxDB's
replication makes to `<store url>/api/v2/write?…`, where the store URL is
`StoreDescriptor.url` (the lead's URL plus `/fleet/store`). The lead:

- takes `POST` only, from a client certificate it issued, unexpired, of an
  `active` node;
- takes the query InfluxDB's write call has: `bucket` (this node's bucket
  id or name), `org` or `orgID` (the store's org id or name), optionally
  `precision` (`ns`, `us`, `ms`, `s`), each once, nothing else;
- requires `Authorization: Token …`, `Content-Length`, and a
  `Content-Encoding` of `gzip` or none, and a body of at most 32 MiB as
  sent; a gzip body may inflate to at most 256 MiB, which the lead counts
  as the body streams through (decompressing it, holding none of it), so
  the bound does not depend on InfluxDB;
- reads the body with a 15 s limit for each read and 120 s for the whole
  body, so a node that stalls mid-body cannot hold one of the four write
  slots;
- checks all of that **before reading the body**, then streams the body,
  byte for byte (gzip included), with the node's `Authorization` header, to
  its InfluxDB's `/api/v2/write`, under a query it builds itself from the
  registry's ids, and gives InfluxDB 30 s to take it and answer (the
  lead's own management calls get 10 s);
- passes InfluxDB's answer back as it came: status, body, `Content-Type`,
  `Retry-After` and `X-Platform-Error-Code`. InfluxDB's replication retries
  every failure except 204 forever (the Fleet spike: even 401 and 404), so
  the status matters to the node's agent, not to the replication.

What the lead refuses itself is an `ErrorResponse` carrying the header
`X-Fleet-Refused: <code>`, which an answer from InfluxDB never has:

| Code | Status | When | The node's agent |
| --- | --- | --- | --- |
| `revoked` | 403 | the node is revoked or left (or in conflict) | keeps the write queued (answers its InfluxDB 429, retry in 60 s), heartbeats at once; the revocation it learns there deletes the replication |
| `unauthenticated` | 401 | no certificate, one not issued here, or expired | the same; the heartbeat says why (an expired certificate, a stop) |
| `bad_request` | 400 | anything but this node's write call (another node's bucket, another org, a query key or encoding not listed, no `Content-Length`, a body shorter than it says) | keeps it queued (429, retry in 15 s: a cut transfer passes next time) and logs |
| `too_large` | 413 | a body over 32 MiB, or a gzip body inflating past 256 MiB | the same |
| `unavailable` | 503, `Retry-After` | the lead has no store for this node yet (300 s), its InfluxDB does not answer (10 s), the node's body stalled or took over 120 s (10 s), or four writes are already in flight (5 s) | answers its InfluxDB 429 with the same `Retry-After` (InfluxDB honors it only on a 429) |

A refusal of one kind for one node is logged once a minute at most: a
node whose agent did not hold the refusal would retry every few seconds.

### Compatibility rules

- **Versions are negotiated on every request.** A request says the range it
  speaks (`protocol_min` to `protocol`); the lead answers in the highest
  version both speak and says which in the response's `protocol`. With none
  in common it answers `protocol_unsupported` with its own range. Nothing is
  stored, so a lead and its agents upgrade independently: an older agent gets
  answers in its version, a newer agent gets the lead's newest.
- **Unknown fields are ignored**, at every level, by both sides. A newer
  version may add an optional field without a version bump; adding a
  required field, removing one or changing a meaning is a new version.
- **Known fields are strict**: a wrong type, a value out of range, a
  malformed id or a missing required field rejects the whole message
  (`bad_request`, with the failing fields' paths).
- **Open vocabularies** (lead mode, edition, profiles, capabilities, the
  `type` of a directive, the `code` of an error) accept any lowercase token;
  a value the receiver does not know is kept as-is and treated as "other".
  `lead_mode: elected` will need no version bump.
- **Unknown directives are not applied.** The agent reports each one in its
  next heartbeat as `ignored`, and the lead decides what to do about an agent
  too old for it. A known directive whose arguments fail validation is
  reported `invalid`; the rest of the response still applies.
- **A directive without a usable `id`** cannot be reported back: the agent
  drops it and logs why, and the rest of the response still applies
  (`revoked` first). The lead never sends one; seeing one is a lead bug.
- **Unknown error codes** are handled as `internal`: back off and retry.
- **Optional fields** may be omitted or `null`, both meaning absent; a
  required field is never `null`.
- **Patterns are matched whole, in ASCII**: an id with a trailing newline or
  another script's digits is malformed. Names are the exception: node and
  site names may use any script ("Zürich", "東京"), in NFC form.
- **Bodies are at most 256 KiB**, both ways; a larger one is refused unread
  (`too_large`).

### Heartbeats and directives

The agent sends a heartbeat every `next_heartbeat` seconds (10 to 3600; the
lead chooses), one at a time. It carries what the lead needs to see a node
from afar: the inventory (version, edition, profiles and capabilities, the
last doctor's counts, whether it is measuring, the uplink interface), the
replication's state as InfluxDB reports it (bytes waiting, last response
code and message) plus whether the log said "queue is full" (a full queue
drops the newest points, silently otherwise), the history seed's progress,
and what it did with the previous response's directives.

When no lead answers, the agent backs off from 30 s, doubling with jitter, up
to 30 minutes, and nothing else on the node changes: the agent is never in
the measurement path.

The response may carry directives, applied in order:

| Directive | The agent |
| --- | --- |
| `revoked` | deletes its replication and remote (a revoked node otherwise retries forever), stops sending, keeps its local data. Overrides the rest. |
| `repoint_store` | updates its remote and replication in place, which keeps the queue (delete and re-create would discard it). |
| `lead_endpoints` | takes the new lead list if its epoch is higher than the one it holds. |
| `renew_now` | renews its certificate now. |
| `start_seed` | copies its local history in a time range to the store, rate-limited (replication only carries new writes). |

`leave` waits, for a bounded time, until the replication queue is empty
before deleting anything, and says whether it got there.

### Reference

Generated from `shared/modules/fleet/fleet/protocol.py`; a test fails when
this section and the code differ.

<!-- protocol-reference:start (generated by shared/modules/fleet/write_reference.py) -->

Protocol versions spoken by this release: 1 to 1.
Types: *time* is UTC `YYYY-MM-DDTHH:MM:SSZ`; *token* is an open vocabulary value matching `[a-z][a-z0-9_-]{0,31}` (whole, ASCII); *name* is 1 to 64 letters and digits of any script, spaces and `. _ - ' ( )`, in NFC form; *secret* never appears in a log, a status or `repr`. Optional fields may be omitted or null, both meaning absent; required fields are never null. Bodies are at most 262144 bytes.

#### JoinString

What ``smoking-pi fleet token`` prints on the lead and ``fleet join`` takes on the node: ``spfleet1_`` + base64url (unpadded) of a compact JSON object with these fields. The token is single-use and short-lived; the lead stores only its SHA-256. ``root_sha256`` is the fingerprint the node pins the root certificate to before it trusts anything the lead says.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `fleet_id` | UUID | yes | The fleet's id, created by `fleet init` on the lead. |
| `lead_urls` | list of https URL | yes | Where to enroll: the lead's base URLs, in order of preference. (1..8 items) |
| `token` | string, secret | yes | Single-use enrollment token (32-128 base64url characters). (≤ 128 chars) |
| `root_sha256` | string | yes | SHA-256 of the fleet root certificate's DER, lowercase hex. |
| `expires_at` | time | no | When the token expires (informative: the lead decides). |

#### RootResponse

``GET /fleet/root``: the root certificate. The node accepts it only if its DER's SHA-256 equals the join string's ``root_sha256``.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `protocol_max` | integer | yes | Highest version the lead speaks. (1..65535) |
| `root_pem` | PEM certificate | yes | The fleet root certificate. |

#### EnrollRequest

``POST /fleet/enroll``. The CSR's key was generated on the node and never leaves it; the lead ignores the CSR's subject and issues a certificate for ``node_id`` (CN ``node-<id>``, SAN ``urn:smoking-pi:node:<id>``, EKU clientAuth).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `join_token` | string, secret | yes | The join string's token. (≤ 128 chars) |
| `fleet_id` | UUID | yes | The fleet the join string names. |
| `node_id` | UUID | yes | This installation's id (FLEET_NODE_ID). |
| `instance_id` | UUID | yes | This agent process's id (see Heartbeat). |
| `node_name` | name | yes | FLEET_NODE_NAME. |
| `site_name` | name | yes | FLEET_SITE_NAME. |
| `csr_pem` | PEM CSR | yes | P-256 certificate signing request. |
| `software` | `Software` | yes | What the node runs. |

#### Software

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `version` | string | yes | Smoking Pi version. |
| `edition` | token | yes | Edition. (known: `basic`, `standard`, `pro`) |

#### EnrollResponse

The node stores ``cert_chain`` (leaf first, then the issuing intermediate: the trust anchor it pinned is the root, which a lead change never changes) and presents the whole chain on every mTLS request.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `fleet_id` | UUID | yes | The fleet. |
| `node_id` | UUID | yes | Echoes the request. |
| `site_id` | UUID | yes | The site the lead filed this node under. |
| `cert_chain` | list of PEM certificates | yes | Client certificate, then its issuing intermediate(s). (2..4 items) |
| `not_after` | time | yes | When the leaf expires. |
| `lead_endpoints` | `LeadEndpoints` | yes | The lead list. |
| `heartbeat_interval` | integer | yes | Seconds to the first heartbeat. (10..3600) |
| `store` | `StoreDescriptor` | no | Where to replicate; null until the lead has a store. |

#### LeadEndpoints

Where the leads are. Agents never assume a single lead: they hold this list, send to ``current``, try the others in order when it does not answer, and replace their copy only with a list of a higher ``epoch``. A lead change (mode 2 move, mode 3 election) is a new epoch.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `epoch` | integer | yes | Version of this list; only a higher one replaces it. (1..9007199254740992) |
| `current` | https URL | yes | The lead to send to now. |
| `urls` | list of https URL | yes | Every lead endpoint, in order of preference; contains `current`. (1..16 items) |
| `lead_mode` | token | yes | How the lead role is held (open: an unknown value means 'other'). (known: `dedicated`, `node`, `elected`) |

#### StoreDescriptor

Where a node replicates (InfluxDB 2 native replication) and with what. The write token is scoped to this node's bucket only, write-only, and is shown by InfluxDB 2.9 only when created: this message is the one place it travels, and the node keeps it in ``store-token`` (layout.py).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `store_id` | UUID | yes | Identifies this store; a different id means repoint. |
| `url` | https URL | yes | The store's InfluxDB base URL (TLS, fleet CA or `ca_pem`). |
| `org_id` | string | yes | Remote organization ID (16 hex). |
| `bucket_id` | string | yes | This node's bucket on the store (16 hex). |
| `bucket_name` | string | yes | Its name, `node-<node_id>`, for display. |
| `write_token` | string, secret | yes | Write-only token for that bucket alone. (≤ 256 chars) |
| `ca_pem` | PEM certificate | yes | The certificate that anchors the store's TLS chain. |
| `max_queue_bytes` | integer | no | Replication queue size the node should set (InfluxDB --max-queue-bytes). (1048576..1099511627776) |

#### HeartbeatRequest

``POST /fleet/heartbeat``, every ``next_heartbeat`` seconds. ``instance_id`` is random per agent process start and never stored: a restart is a new instance that replaces the old one, and an instance the lead saw replaced that speaks again means two live installations share this ``node_id`` (a backup restored onto a second machine): the lead answers ``duplicate_node`` to every instance until an operator resolves it. The agent never sends two heartbeats at once.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `node_id` | UUID | yes | This installation's id. |
| `instance_id` | UUID | yes | This agent process's id. |
| `sent_at` | time | yes | When the agent sent it. |
| `lead_epoch` | integer | yes | Epoch of the lead list the agent holds. (0..9007199254740992) |
| `store_id` | UUID | no | Store the agent replicates to, if any. |
| `inventory` | `Inventory` | yes | What the node is. |
| `replication` | `ReplicationState` | no | Replication state; null when not replicating. |
| `seed` | `SeedProgress` | no | History seed; null when none. |
| `directive_results` | list of `DirectiveResult` | no | Outcomes of the previous response's directives. (0..64 items) |

#### Inventory

What the node is, sent with every heartbeat.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `node_name` | name | yes | The node's human name (FLEET_NODE_NAME). |
| `site_name` | name | yes | The site's human name (FLEET_SITE_NAME). |
| `version` | string | yes | Smoking Pi version. |
| `edition` | token | yes | Edition. (known: `basic`, `standard`, `pro`) |
| `profiles` | list of token | yes | Compose profiles enabled. (0..64 items) |
| `capabilities` | list of token | yes | What the node can do (open vocabulary). (0..64 items; known: `influxdb`, `clickhouse`, `replication`, `seed`) |
| `doctor` | `DoctorSummary` | no | Last doctor run. |
| `measuring` | `Freshness` | no | Measurement freshness. |
| `uplink` | `Uplink` | no | Uplink interface. |

#### DoctorSummary

The last `smoking-pi doctor --live` on the node, counted.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `ok` | integer | yes | Checks that passed. (0..10000) |
| `warn` | integer | yes | Checks that warned. (0..10000) |
| `fail` | integer | yes | Checks that failed. (0..10000) |
| `skipped` | integer | yes | Checks skipped. (0..10000) |
| `at` | time | yes | When the doctor ran. |

#### Freshness

"Is it measuring": what the node's targets last produced.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `state` | token | yes | Overall answer. (known: `measuring`, `stale`, `unknown`) |
| `targets` | integer | yes | Targets in the generated configuration. (0..100000) |
| `stale` | integer | yes | Of those, how many produced nothing for two steps. (0..100000) |
| `newest_age_seconds` | integer | no | Age of the newest measurement. (0..2147483648) |

#### Uplink

The interface the node measures through.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `interface` | string | yes | Interface name. |
| `kind` | token | yes | Link type. (known: `wifi`, `ethernet`, `other`) |

#### ReplicationState

The node's replication as InfluxDB reports it, plus what the agent saw in the log. ``latest_response_code`` 0 means a network or TLS failure (InfluxDB's convention); a full queue drops the *newest* points, and only the log says so, hence ``queue_full_seen``.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `store_id` | UUID | yes | The store this replication points at. |
| `remaining_bytes` | integer | yes | remainingBytesToBeSynced. (0..9007199254740992) |
| `latest_response_code` | integer | yes | Last HTTP status from the store (0: network). (0..599) |
| `latest_error` | string | no | Last error message InfluxDB recorded, truncated. (≤ 512 chars) |
| `queue_full_seen` | boolean | yes | A 'queue is full' log line since the last heartbeat. |
| `queue_full_last_at` | time | no | When the last one was seen. |
| `max_queue_bytes` | integer | yes | The queue's size limit. (0..9007199254740992) |

#### SeedProgress

Copying pre-existing history to the store (replication only carries new writes).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `state` | token | yes | Where the seed is. (known: `pending`, `running`, `done`, `failed`, `paused`) |
| `since` | time | yes | Oldest point to copy. |
| `until` | time | yes | Newest point to copy (the replication's start). |
| `cursor` | time | no | Copied up to here. |
| `bytes_sent` | integer | yes | Bytes sent so far. (0..9007199254740992) |
| `error_id` | string | no | Set when state is failed: the node's log id. |

#### DirectiveResult

What the agent did with a directive of the previous response.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `id` | string | yes | The directive's id. |
| `status` | token | yes | Outcome. (known: `done`, `failed`, `ignored`, `invalid`) |
| `error_id` | string | no | For failed: the node's log id. |

#### HeartbeatResponse

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `server_time` | time | yes | The lead's clock (the agent logs a skew over 60 s). |
| `next_heartbeat` | integer | yes | Seconds until the next heartbeat. (10..3600) |
| `directives` | list of object | no | Instructions, applied in order (types below); `revoked` overrides the rest. Read-only toward the node's configuration: none changes what or how the node measures. One without a usable `id` is dropped and logged by the agent (the lead never sends one); the others still apply. (0..32 items) |

#### Revoked — directive `revoked`

Stop: this node is no longer in the fleet. The agent deletes its replication and remote (a revoked node otherwise retries forever), stops heartbeating and keeps its local data. Overrides every other directive of the same response. Only a new join undoes it.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `revoked` |
| `id` | string | yes | Directive id. |
| `reason` | token | yes | Why (open). (known: `operator`, `left`) |

#### RepointStore — directive `repoint_store`

Replicate to this store from now on. The agent updates its remote and replication in place (never delete + create, which discards the queue).

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `repoint_store` |
| `id` | string | yes | Directive id. |
| `store` | `StoreDescriptor` | yes | The new store. |

#### SetLeadEndpoints — directive `lead_endpoints`

A new lead list; applied only when its epoch is higher than held.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `lead_endpoints` |
| `id` | string | yes | Directive id. |
| `lead_endpoints` | `LeadEndpoints` | yes | The list. |

#### RenewNow — directive `renew_now`

Renew the client certificate now, whatever its age.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `renew_now` |
| `id` | string | yes | Directive id. |

#### StartSeed — directive `start_seed`

Copy local history in [since, until) to the store, at most ``max_bytes_per_second`` and within the measurement budget.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | token | yes | `start_seed` |
| `id` | string | yes | Directive id. |
| `since` | time | yes | Oldest point. |
| `until` | time | yes | Newest point. |
| `max_bytes_per_second` | integer | yes | Rate limit. (1024..1073741824) |

#### RenewRequest

``POST /fleet/renew``, with the current certificate. The old one stays valid until it expires, so a lost response costs nothing.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `node_id` | UUID | yes | This installation's id. |
| `instance_id` | UUID | yes | This agent process's id. |
| `csr_pem` | PEM CSR | yes | A new CSR (a new key, generated on the node). |

#### RenewResponse

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `cert_chain` | list of PEM certificates | yes | The new leaf, then its issuing intermediate(s). (2..4 items) |
| `not_after` | time | yes | When the new leaf expires. |

#### LeaveRequest

``POST /fleet/leave``. The agent first waits (bounded) for the replication queue to drain, because deleting a replication discards its queue; it says whether it did.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Highest protocol version the sender speaks. (1..65535) |
| `protocol_min` | integer | yes | Lowest protocol version the sender speaks. (1..65535) |
| `node_id` | UUID | yes | This installation's id. |
| `instance_id` | UUID | yes | This agent process's id. |
| `drained` | boolean | yes | The queue reached 0 before the agent gave up waiting. |
| `remaining_bytes` | integer | yes | What was left when it stopped waiting. (0..9007199254740992) |

#### LeaveResponse

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `state` | token | yes | The node's state on the lead now. (known: `left`) |

#### ErrorResponse

Every non-2xx body. ``message`` is a fixed sentence chosen by ``code``, never derived from an exception; ``error_id`` finds the detail in the sender's log. The optional fields belong to specific codes.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `protocol` | integer | yes | Version of this answer. (1..65535) |
| `code` | token | yes | What went wrong (open; unknown = internal). (known: `bad_request`, `protocol_unsupported`, `unauthenticated`, `token_invalid`, `revoked`, `node_exists`, `duplicate_node`, `not_current_lead`, `too_large`, `rate_limited`, `internal`, `unavailable`) |
| `message` | string | yes | A fixed, human sentence. (≤ 300 chars) |
| `error_id` | string | yes | Find the detail in the sender's log. |
| `reasons` | list of string | no | bad_request: which fields failed (schema paths). (0..32 items) |
| `supported_min` | integer | no | protocol_unsupported: lowest the lead speaks. (1..65535) |
| `supported_max` | integer | no | protocol_unsupported: highest the lead speaks. (1..65535) |
| `retry_after` | integer | no | rate_limited, unavailable: seconds to wait. (1..86400) |
| `lead_endpoints` | `LeadEndpoints` | no | not_current_lead: where the lead is. |

#### Error codes

| Code | HTTP | Agent action | Message |
| --- | --- | --- | --- |
| `bad_request` | 400 | fix_request | The request did not match the protocol. |
| `protocol_unsupported` | 400 | renegotiate | No protocol version in common. |
| `unauthenticated` | 401 | stop | A valid client certificate is required. |
| `token_invalid` | 403 | stop | The join token is unknown, used or expired. |
| `revoked` | 403 | stop | This node is revoked. |
| `node_exists` | 409 | stop | A node with this id is already enrolled. |
| `duplicate_node` | 409 | stop | Two installations are using this node id. |
| `not_current_lead` | 421 | next_lead | This lead is not the current one. |
| `too_large` | 413 | fix_request | The request body is too large. |
| `rate_limited` | 429 | backoff | Too many requests. |
| `internal` | 500 | backoff | The lead failed; see its log. |
| `unavailable` | 503 | backoff | The lead is not ready. |

<!-- protocol-reference:end -->

## Settings

In the env file's `## Fleet` section; `smoking-pi config describe KEY`
explains each.

| Setting | Default | Meaning |
| --- | --- | --- |
| `FLEET_NODE_ID` | created once | This installation's id. Never set by hand. |
| `FLEET_NODE_NAME` | `node-<first 8 of the id>` | The name the lead shows. |
| `FLEET_SITE_NAME` | `default` | The site's name; the lead gives it an id. |
| `FLEET_LEAD_URLS` | empty | The leads' https base URLs, comma-separated, in order. On a node, `fleet join` writes it and `fleet leave` clears it; once joined, the agent follows the list the lead gives and tries these after it. On the lead: where nodes reach it (`fleet init --url`; `fleet leave` keeps it there); its certificate names these hosts. |
| `FLEET_LEAD_MODE` | `node` | On the lead: `node` (it measures too) or `dedicated`. |
| `FLEET_LEAD_PORT` | `8443` | On the lead: the host port nodes connect to. |
| `FLEET_STORE_RETENTION_DAYS` | `0` | On the lead: days a node's data is kept in its bucket; `0` (the default) keeps it forever. Applied to every node bucket, and to the node directory (`fleet` bucket), when the lead restarts: **lowering it deletes the older data on the lead** (never on a node) ([Keeping and deleting data](#keeping-and-deleting-data)). |
| `FLEET_STORE_QUEUE_MB` | `256` | On the lead: the replication queue, in MiB, each node is told to keep for the lead while it is unreachable. |
| `FLEET_STORE_SEED_DAYS` | `30` | On the lead: days of history a node copies when it first replicates; `0` copies none. |
| `FLEET_SEED_KIBPS` | `64` | On a node: the most bandwidth the history copy may use, in KiB/s; the lower of this and the lead's request wins. |

The lead and the node agent also read the stack's own InfluxDB settings
(`TSDB_TYPE`, `INFLUX_TOKEN`, `INFLUX_ORG`, `INFLUX_BUCKET`), passed to them
by the compose file; there is nothing to set for them.

## What is not built yet

Stated plainly, so nothing here is mistaken for a feature:

- **A lead that does not measure.** Every lead is a Smoking Pi Pro
  installation, which measures; the install creates no other kind.
  `FLEET_LEAD_MODE=dedicated` only leaves the lead's own data out of the
  fleet's views, it does not stop it measuring.
- **Remote access to the lead, set up for you.** Reaching a lead from
  another network (a forwarded port, dynamic DNS, a VPN such as Tailscale)
  is explained in [Reaching the lead](#reaching-the-lead), not automated.
- **A redesigned installer.** The install asks the Fleet question in the
  style of its other questions; a better installer overall is planned
  separately.

- **On the node**: reporting the doctor's counts, measurement freshness
  and the uplink interface in heartbeats.
- **Moving the lead role and a second lead**: the commands to sign another
  lead's intermediate with the root and to hand the registry over
  (`fleet ca sign-lead`, `fleet promote`). The CA layout and the signing
  step are built and tested ([The root key](#the-root-key)).
- **Renewing the intermediate**: it lasts five years, and there is no
  command to renew it, nor to replace one that expired; with the root key
  offline that will mean restoring the root key first.
- **Rotating the root** (it lasts twenty years): no command, and nodes pin
  it, so a new root means every node joins again.
- **Resolving a `conflict` node** other than by revoking it, and deleting
  nodes from the registry (revoked and left nodes stay listed).
- **A node on ClickHouse sends no data** (Fleet's data plane is InfluxDB
  replication); it joins and heartbeats.
- **The forwarder's counts reach only the node's own `fleet status`**
  (turned away, cut, unreachable, busy, rejected), not the heartbeat: the
  lead sees such a node only as a replication queue that grows.
- **A full queue is inferred**, not read: InfluxDB reports it only in its
  log, which the agent does not read; a queue that filled and emptied
  between two looks (one a minute) goes unseen.
- **Fleet views on a ClickHouse lead**, a **consensus signal** across
  nodes and **decoupled planes** ([Later](#later-documented-not-built)).
- **Re-asking for a history copy** that failed: the lead asks once per
  bucket (and once after a rejoin); a failed copy is shown in
  `fleet nodes --json` but not retried.
- **Election** (topology 3).
