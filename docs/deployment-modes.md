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
- **Store.** The lead keeps the history of every probe. A probe can also keep
  its own.
- **Visualize.** The lead's Grafana shows all the probes. A probe can also run
  its own Grafana.
- **Control.** This one does not move. You choose a probe's targets in that
  probe's own web admin. The lead decides only which probes belong to the
  fleet. There is no page that configures all of them.

The last point is on purpose. A lead that is lost or taken over
[cannot change](fleet.md#security-in-plain-words) what a probe measures.

## Where the lead can run

[![Three places for the lead: at home, on a rented server over a tailnet, and on a rented server with Cloudflare Access in front of Grafana.](img/deployment-hosting.svg)](img/deployment-hosting.svg)

| | One machine | A. Lead at home | B. Rented server, tailnet | C. Rented server, Cloudflare Access |
| --- | --- | --- | --- | --- |
| **Set up with** | `smoking-pi install` | `smoking-pi fleet init` | `smoking-pi cloud apply` | `smoking-pi cloud apply --listen public`, then `smoking-pi tunnel enable` |
| **Probes reach the lead** | No probes | On your network. From elsewhere, by a forwarded port or a VPN | Over the tailnet | On the server's public address |
| **Port 8443 listens on** | Closed | Every address | The tailnet address | The public address |
| **Grafana and InfluxDB listen on** | Every address | Every address | The tailnet address | `127.0.0.1` |
| **You open Grafana at** | Port 3000 of the Pi | Port 3000 of the lead | Port 3000 of the tailnet address | A name of yours, after a login |
| **Open to the Internet** | Nothing | Nothing, or 8443 if you forward it | SSH, to your address | SSH, to your address, and 8443 |
| **Run for real** | Yes | Yes, when the lead also measures | [Not yet](#what-has-not-run-for-real) | [Not yet](#what-has-not-run-for-real) |

"Every address" is safe at home because your router keeps the Internet out. A
rented server has no router in front of it, so B and C each choose an address.

The web admin is on port 8080 of each machine that measures. You open it from
that machine's network, or over the tailnet. The leads in B and C measure
nothing, and have no web admin.

### A. At home

Any Pro install can lead, and go on measuring its own network. Choose this
when all the probes are in one house, or when you can forward a port. It costs
nothing more, and it is the mode that has run the longest.

If the power or the connection fails in the lead's house, the lead cannot show
you the other places until it is back.

A lead can also be a machine that measures nothing, such as a small server
with a better disk than an SD card. `smoking-pi role lead` makes a
[dedicated lead](fleet.md#a-dedicated-lead) of it.

### B. On a rented server, over a tailnet

The lead is a dedicated one, on a server outside every place that you measure.
It listens only on its address in your tailnet, the private network that
Tailscale makes between your machines. Nobody can connect to it from the rest
of the Internet.

The cost is Tailscale on every probe and on every machine where you open
Grafana. `smoking-pi cloud apply` puts it on the server, and you install it on
the others. Of the two rented servers, prefer this one, because it opens no
port of Smoking Pi to the Internet.

[Run a dedicated lead on Hetzner](lead-on-hetzner.md) creates the server too.
For a server from another provider, use
[Install a dedicated lead over SSH](install-lead-over-ssh.md).

### C. On a rented server, with Cloudflare Access

Choose this when a probe cannot run Tailscale. Port 8443 is on the public
address, so a probe needs only an outbound connection. The port accepts only a join string or a certificate of your
fleet. Anyone can still see that a Smoking Pi lead is there.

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
| **Who sends its alerts** | The probe | The probe | A lead that also measures |
| **Choose it when** | Someone looks at it there | The Pi is short of memory | Nobody needs a copy there |

A [light probe](fleet.md#a-light-probe) runs no Grafana and keeps all its data. A
[probe with no store](probe-no-store.md) makes the lead's copy the only one.

!!! warning "A probe with no store and a dedicated lead leave nobody to alert"
    A dedicated lead runs no alerter, and the leads in B and C are dedicated.
    If you want alerts from a probe there, let it keep its store.
    `smoking-pi role probe --no-store` refuses while the probe's alerts are on
    and its lead does not alert for it.

## What a failure costs

Every probe goes on measuring in all of these cases, except the first.

| What fails | What is lost | What you see meanwhile |
| --- | --- | --- |
| A probe | The measurements of that place, until it is back | The other probes, and its history up to then |
| The connection between a probe and the lead | Nothing. The probe sends the rest later | The probe's own Grafana, if it runs one |
| The lead, for hours or days | Nothing from the probes. A lead that also measures stops with its own | The same |
| The lead's disk, for good | The history of the probes with no store. The others have theirs | The same, until another lead takes over |
| Tailscale, in B | Nothing. The probes wait as above | The same |
| Cloudflare, in C | Nothing. The probes do not use it | Grafana through an SSH tunnel |

"Later" has a limit. A probe with a store queues an estimated two weeks for
the lead, and after that its own copy still has everything. A probe with no
store has room for an estimated 80 days, and after that it
stores no new points.

You can protect the lead's copy in two ways. A
[standby lead](fleet.md#a-second-lead) on another machine can take over, by a
command that you run. On a rented server, the history can be on
[a disk of its own](install-lead-over-ssh.md#keep-the-data-on-its-own-disk),
which stays when the server goes. `smoking-pi cloud apply` always does that.
Neither one is a [backup](install-lead-over-ssh.md#a-data-device-is-not-a-backup).

## Moving from one mode to another

You can start on one machine and split later. `smoking-pi fleet init` turns an
install that measures into a lead and deletes nothing.

To move the lead, for example from A to B, install the new one as a standby
and [hand it the role](fleet.md#moving-the-lead). Probes with a store copy their
history to it by themselves. What a probe with no store sent before is only on
the old lead, until you copy it: `smoking-pi fleet lead share-history` on the
old one opens it, and `smoking-pi fleet lead copy-history` on the new one
[brings it over](fleet.md#bringing-the-history-over). Keep the old disk until
that is done.

## What has not run for real

A real fleet of three machines at two sites runs mode A, with a lead that also
measures. The role has moved between its leads and back. The rest has run only
in tests or on throwaway machines:

- **A dedicated lead**, at home or on a server, has not led a real fleet.
- **Hetzner.** The `smoking-pi cloud` commands have run against a fake of
  Hetzner's API. A test also installs the lead, removes it and brings it back
  on a real Ubuntu machine that is not at Hetzner.
- **The tailnet.** The commands for B have run with a fake `tailscale`. In real
  use, a probe reaches a lead at home over Tailscale. No lead has listened only
  on a tailnet address yet.
- **Cloudflare Access.** `smoking-pi tunnel` has run against local servers that
  answer as Cloudflare does, not against an account.
- **The history copy** has run between two leads on one computer, not between
  two hosts.
- **Light probes and probes with no store** have run in throwaway fleets.

On your first try of any of these, keep the machine you have now until the new
one shows your data. [What has and has not been tried](fleet.md#what-has-and-has-not-been-tried)
has the full list for Fleet.
