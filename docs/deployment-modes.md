# Deployment modes

Smoking Pi can run on one machine or on several. On one machine, the usual
install, a Raspberry Pi measures, stores and shows everything itself.
[Architecture](architecture.md) draws that one.

Split it when you measure more than one place, or when the history should
outlive the Pi that recorded it. Two choices describe every split: where the
lead runs, and how much each probe keeps. This page helps you make them. The
guides it links to have the steps.

## What can be apart

[![The path of a measurement when Smoking Pi is split. A probe measures and sends. The lead stores and shows.](img/deployment-planes.svg)](img/deployment-planes.svg)

A **probe** is a machine that measures one place. The **lead** is the machine
that stores the measurements of all the probes and shows them. Together they
are a [fleet](fleet.md#what-a-fleet-is). Four jobs are divided between them:

- **Measure and send.** This stays on the probe, because a measurement belongs
  to the network it was made from. The probe opens a connection to the lead on
  port 8443, and both sides show a certificate. The lead never connects to a
  probe, so a probe needs no open port.
- **Store.** The lead keeps what each probe has measured since it joined, and
  up to 30 days before that. `FLEET_STORE_SEED_DAYS` on the lead changes the 30.
  Older history [stays on the probe](fleet.md#the-history-copy). A probe can
  also keep its own copy of everything.
- **Visualize.** The lead's Grafana shows all the probes. A probe can also run
  its own Grafana.
- **Control.** You choose a probe's targets in that probe's own web admin.
  There is no page that configures all the probes. The lead has settings of its
  own, for the fleet: which probes belong to it, the names it shows for them,
  and how much each one queues for it.

The lead cannot change what a probe measures, its settings or its software
([Security in plain words](fleet.md#security-in-plain-words)). So a lead that
someone else takes over does not control your probes.

## Where the lead can run

[![Three places for the lead: at home, on a rented server over a tailnet, and on a rented server with Cloudflare Access in front of Grafana.](img/deployment-hosting.svg)](img/deployment-hosting.svg)

| | One machine | A. Lead at home | B. Rented server, tailnet | C. Rented server, Cloudflare Access |
| --- | --- | --- | --- | --- |
| **Set up with** | `smoking-pi install` | `smoking-pi fleet init` | `smoking-pi cloud apply` | `smoking-pi cloud apply --listen public`, then `smoking-pi tunnel enable` |
| **Probes reach the lead** | No probes | On your network. From elsewhere, by a forwarded port or a VPN | Over the tailnet | On the server's public address |
| **Port 8443 listens on** | Closed | Every address | The tailnet address | The public address |
| **Grafana and InfluxDB listen on** | Every address | Every address | The tailnet address | `127.0.0.1` |
| **You open Grafana at** | Port 3000 of the Pi | Port 3000 of the lead | Port 3000 of the tailnet address | A name of yours, after a login |
| **Ports of Smoking Pi open to the Internet** | None | None, or 8443 if you forward it | None | 8443 |
| **Run for real** | Yes | Yes, when the lead also measures | [Not yet](#what-has-not-run-for-real) | [Not yet](#what-has-not-run-for-real) |

"Every address" is safe at home because your router keeps the Internet out. A
rented server has no router in front of it, so B and C each choose an address.

SSH is not in the table, because its port is the server's own. `smoking-pi
cloud apply` creates a firewall that lets only your address reach it. On a
server that you created yourself, the provider's firewall is yours to set.

The web admin is on port 8080 of each machine that measures. You open it from
that machine's network, or over the tailnet. The leads in B and C measure
nothing, and have no web admin.

### A. At home

A Pro install on InfluxDB, the default database, can lead and go on measuring
its own network. It has to run its own Grafana, so a light probe or a probe with
no store cannot lead. Choose this place when all the probes are in one house, or
when the others can reach it through a forwarded port or a VPN. You need no
other machine.

If the power or the connection fails in the lead's house, the lead cannot show
you the other places until it is back.

A lead can also be a machine that measures nothing, such as a small server
with a better disk than an SD card. `smoking-pi role lead` makes a
[dedicated lead](fleet.md#a-dedicated-lead) of it.

### B. On a rented server, over a tailnet

The lead is a dedicated one, on a server outside every place that you measure.
It listens only on its address in your tailnet, the private network that
Tailscale makes between your machines. No port of Smoking Pi answers from the
rest of the Internet.

The cost is Tailscale on every probe and on every machine where you open
Grafana. `smoking-pi cloud apply` puts it on the server, and you install it on
the others. If every probe can run it, prefer this place to C.

[Run a dedicated lead on Hetzner](lead-on-hetzner.md) creates the server too.
For a server from another provider, use
[Install a dedicated lead over SSH](install-lead-over-ssh.md).

### C. On a rented server, with Cloudflare Access

Choose this when a probe cannot run Tailscale. Port 8443 is on the public
address, so a probe needs only an outbound connection. The port accepts only a
join string or a certificate of your fleet. Anyone can still see that a Smoking
Pi lead is there.

Grafana stays on `127.0.0.1`. To open it from a browser without Tailscale, the
server connects out to Cloudflare, and Cloudflare Access asks for a login
before it lets anyone through
([Grafana on Pro, with one command](cloudflare-tunnel-setup.md#grafana-on-pro-with-one-command)).
Without a Cloudflare account, an SSH tunnel opens the same page, and
`sudo smoking-pi url` prints its command.

Cloudflare Access is one more way to open Grafana. A lead in A or B can have
it too. The probes never go through Cloudflare, because the lead has to check
their certificates itself
([Nothing in front of the lead](fleet-reference.md#nothing-in-front-of-the-lead)).

## How much a probe keeps

This choice is made on each probe, and works with a lead in any of the three
places.

| | Full probe | Light probe | Probe with no store |
| --- | --- | --- | --- |
| **Set up with** | `smoking-pi fleet join` | `smoking-pi role probe` | `smoking-pi role probe --no-store` |
| **Its own Grafana** | Yes | No | No |
| **Its own history** | All of it | All of it | None |
| **Who can send its alerts** | The probe | The probe | A lead that also measures |
| **Choose it when** | Someone looks at it there | The Pi is short of memory | Nobody needs a copy there |

A [light probe](fleet.md#a-light-probe) runs no Grafana and keeps all its data. A
[probe with no store](probe-no-store.md) makes the lead's copy the only one.

Alerts have to be on, on the machine that sends them. For a probe with no store,
that machine is its lead. The guided install selects them unless you say no. An
install that asks nothing leaves them off, unless you pass `--profiles alerts`.
Later, `smoking-pi enable alerts` turns them on. Until you choose where they go
with `smoking-pi alerts`, they are only logged.

!!! warning "A probe with no store and a dedicated lead leave nobody to alert"
    A dedicated lead runs no alerter, and the leads in B and C are dedicated.
    If you want alerts about a probe there, let it keep its store. When the
    probe's alerts are on and its lead does not alert for it, `smoking-pi role
    probe --no-store` refuses. `smoking-pi role probe --no-store
    --without-alerts` goes on, and then nothing alerts for that probe.

## What a failure costs

Every probe goes on measuring in all of these cases, except the first.

| What fails | What is lost | What you see meanwhile |
| --- | --- | --- |
| A probe | The measurements of that place, until it is back | The other probes, and its history up to then |
| The connection between a probe and the lead | Nothing. The probe sends the rest later | The probe's own Grafana, if it runs one |
| The lead, for hours or days | Nothing from the probes. A lead that also measures stops with its own | The same |
| The lead's disk, for good | The history of the probes with no store, the lead's copy for probes that left or were revoked, and the lead's own measurements if it measures. The other probes have theirs | The same, until you promote a standby or restore a backup. [Neither brings everything back](#what-protects-the-history) |
| Tailscale, in B | Nothing. The probes wait as above | The same |
| Cloudflare, in C | Nothing. The probes do not use it | Grafana through an SSH tunnel |

"Later" has these limits:

- **Two weeks, estimated,** for the queue of a probe with a store. After that,
  its own copy still has everything, and the missing hours are sent when the
  lead is back.
- **30 to 90 days** for a probe's certificate. It lasts 90 days, and the probe
  renews it from day 60, which needs the lead. If it expires, the probe goes on
  measuring but cannot send until it
  [leaves and joins again](fleet.md#when-a-probe-or-the-lead-is-offline).
- **80 days, estimated,** for the spool of a probe with no store. When it is
  full, new points are refused.

### What protects the history

- **A probe that keeps its store** has everything it measured, whatever happens
  to the lead. How much of it reaches the next lead depends on that lead. A
  standby that takes over gets the probe's history from 30 days before the probe
  last joined. With no standby and no backup, the next lead starts a new fleet.
  Each probe has to leave the old fleet and join the new one, and sends the last
  30 days.
- **A [standby lead](fleet.md#a-second-lead)** can take over, by a command that
  you run. It holds the fleet's list of probes, not their measurements. It has
  the history of a probe with no store only if you ran `smoking-pi fleet lead
  copy-history` on it before the first lead was lost, and only up to that run.
- **A [backup](install-lead-over-ssh.md#a-data-device-is-not-a-backup) of the
  lead**, kept on another machine, has what the lead had on the day you made it.
  The probes do not send again the later hours that they had already
  [compared with the lead](fleet.md#verifying-the-leads-copy). Those hours are
  then only on the probes that keep a store.
- **[A disk of its own](install-lead-over-ssh.md#keep-the-data-on-its-own-disk)**
  for the lead's data survives a lost server, but not its own failure.
  `smoking-pi cloud apply` always uses one.

## Moving from one mode to another

You can start on one machine and split later. `smoking-pi fleet init` turns an
install that measures into a lead and deletes nothing.

To move the lead, you install the new one as a
[standby](fleet.md#adding-one), and then [hand it the role](fleet.md#moving-the-lead).
The new lead has to reach port 8443 of the old one, and every probe has to reach
the new one. For a move from A to B, first install Tailscale on every probe and
on the old lead. Then add the old lead's tailnet address with `smoking-pi fleet
lead addresses`, the first step of
[Moving an existing lead onto the tailnet](fleet.md#moving-an-existing-lead-onto-the-tailnet).

!!! warning "What the old lead measured itself does not all move"
    Its own measurements follow only if
    [its agent is in the fleet](fleet.md#the-old-leads-own-probe) before the move
    and joins the new lead after it. Even then, the copy starts 30 days before
    the agent joined. Months recorded before you ran `smoking-pi fleet init` stay
    on that machine. If they matter to you, keep its disk or a backup of it.

A probe with a store copies its history to the new lead by itself, from 30 days
before it last joined. Two parts stay on the old lead: what probes with no store
sent, and the history of probes that left or were revoked. [Bringing them
over](fleet.md#bringing-the-history-over) takes a command on each lead.
`smoking-pi fleet lead copy-history` on the new lead stops the first time, and
prints the `smoking-pi fleet lead share-history --with` command to run on the
old one. After you run that, run `copy-history` on the new lead again. Keep the
old lead's disk until a run after the move says `Done`.

## What has not run for real

A real fleet of three machines at two sites runs mode A, with a lead that also
measures. The role has moved between its leads and back. The rest has run only
in tests or on throwaway machines:

- **A dedicated lead**, at home or on a server, has not led a real fleet.
- **Hetzner.** The `smoking-pi cloud` commands have run against a fake of
  Hetzner's API. A test also installs the lead, removes it and brings it back
  on a real Ubuntu machine that is not at Hetzner.
- **The tailnet.** The commands for B have run with a fake `tailscale`, not in
  a real tailnet.
- **Cloudflare Access.** `smoking-pi tunnel` has run against local servers that
  answer as Cloudflare does, not against an account.
- **The history copy** has run between two leads on one computer, not between
  two hosts.
- **Light probes and probes with no store** have run in throwaway fleets.

On your first try of any of these, keep the machine you have now until the new
one shows your data. [What has and has not been tried](fleet.md#what-has-and-has-not-been-tried)
lists what the real fleet has covered: joining, the dashboards, and moving or
losing the lead. It says nothing of Hetzner, Tailscale, Cloudflare, light
probes or probes with no store.
