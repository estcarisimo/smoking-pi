# Install a dedicated lead over SSH

`smoking-pi fleet lead install` turns another Linux host, such as a rented
server, into a [dedicated lead](fleet.md#a-dedicated-lead). You run it on
your own machine. It never makes Grafana or InfluxDB listen on a public
address of the host.

In the examples, `admin@203.0.113.7` is the host, and `100.64.0.7` is its
Tailscale address.

If you do not have the server yet, `smoking-pi cloud apply` creates one at
Hetzner and runs this command on it:
[Run a dedicated lead on Hetzner](lead-on-hetzner.md).

## Before you start

On your machine you need:

- The `smoking-pi` command, from the package or from a clone. It needs no
  `sudo`, and no Smoking Pi has to run there.
- An SSH key that logs in to the host. `ssh admin@203.0.113.7 true` must work
  without a password. The command uses your SSH agent and `~/.ssh/config`.
  It asks for no password and stores no key.

The host needs:

- A system from [Supported hosts](packaging.md#supported-hosts), on amd64 or
  arm64, with about 2 GB of memory and 10 GB of free disk.
- A user with `sudo` that asks for no password, or root.
- Tailscale, signed in, when the probes reach the lead over your tailnet.
  This command does not install it. `smoking-pi cloud apply` does, on the server
  that it creates.
- A blank disk, such as a provider's volume, when you want to be able to
  [replace the server](#keep-the-data-on-its-own-disk) and keep the lead.

## Choose where the lead listens

`--listen` is required, because a host with a public address has no router in
front of it.

| `--listen` | Lead's port 8443 | Grafana 3000, InfluxDB 8086 |
| --- | --- | --- |
| `tailscale` (recommended) | The host's tailnet address | The host's tailnet address |
| `public` | The host's public address | `127.0.0.1` on the host |
| `192.168.1.10`, a private address of the host | That address | That address |
| `all` | Every address | Every address |

The command refuses `all` on a host that holds a public address. It also
refuses the public address itself: use `public`.

Some providers translate the public address, so the host holds only a private
one. There, give the private address, name the public one with `--url`, and
open only port 8443 in the provider's firewall:

```bash
smoking-pi fleet lead install admin@203.0.113.7 --init \
    --listen 10.0.0.5 --url https://203.0.113.7:8443
```

Grafana and InfluxDB listen on the private address too, so only the
provider's firewall keeps them off the public one. The command cannot see
that firewall from the host. It tries the ports at the `--url` address when
the lead runs, and fails if Grafana or InfluxDB answers
([Read the last check](#read-the-last-check)).

## Check the host first

`--plan` checks the host, prints the steps, and changes nothing there:

```bash
smoking-pi fleet lead install admin@203.0.113.7 --listen tailscale --init --plan
```

The first connection prints the fingerprint of the host's key. Compare it with
the one in your provider's console. The command keeps that key in
`~/.local/state/smoking-pi/known_hosts`, apart from your own `known_hosts`,
and refuses the host if its key ever changes. If you reinstalled or replaced
the host yourself, delete its line from that file:

```bash
ssh-keygen -R 203.0.113.7 -f ~/.local/state/smoking-pi/known_hosts
```

Each check prints `ok` or `no`. A `no` says what to change.

## Install it and create a fleet

```bash
smoking-pi fleet lead install admin@203.0.113.7 --listen tailscale --init --name Home
```

The command adds this project's apt repository on the host and installs the
same release as your own command. Then it starts a dedicated lead, and creates
the fleet. Nothing on the host measures at any point. The fleet's address is
`https://100.64.0.7:8443`, unless you give one or more `--url`.

From a clone that is not on a release tag, say which release to install with
`--version X.Y.Z`.

Next, print a join string for each probe:

```bash
ssh admin@203.0.113.7 sudo smoking-pi fleet token --name Cabin
```

Then [take the root key off the host](fleet.md#the-root-key).

## Install it as a standby of your fleet

On the active lead, print a lead join string:

```bash
sudo smoking-pi fleet lead token --name Server
```

On your machine, use `--join` in place of `--init`, and paste the string when
the command asks for it:

```bash
smoking-pi fleet lead install admin@203.0.113.7 --listen tailscale --join --name Server
```

Here `--name` is the new lead's name in the fleet. Without it, the lead is
called `node-` and eight characters.

The string travels to the host on SSH's standard input only. It is never an
argument, there or here. From a script, pipe it in.

The command prints the new lead's id and key SHA-256, and waits up to 30
minutes. Approve it by its name on the active lead
([Adding one](fleet.md#adding-one), step 3):

```bash
sudo smoking-pi fleet lead approve Server
```

The host is then a standby. To hand it the lead role, see
[Moving the lead](fleet.md#moving-the-lead). This command promotes no lead.

## Keep the data on its own disk

By default the lead's data is on the server's disk, and it is lost with the
server. With `--data-device`, the data is on a second disk, the data device.
Delete the server, attach that disk to a new one, and run the same command:
the new server is the same lead, with the same fleet, history, settings and
passwords.

Attach a blank disk to the new host, and give its stable name:

```bash
smoking-pi fleet lead install admin@203.0.113.7 --listen tailscale --init \
    --data-device /dev/disk/by-id/scsi-0HC_Volume_12345
```

`ls -l /dev/disk/by-id/` on the host lists the names. A name such as
`/dev/sdb` works too, but it can belong to another disk after a reboot. The
host itself mounts the disk by its UUID.

The command formats a disk only when every byte of it is zero. It reads the
whole disk to know that. It refuses a disk that has a filesystem, partitions
or any other data, one that is mounted, and one that it does not find. If
nothing on a refused disk matters, the refusal says how to erase it. A volume
from an earlier version of `shared/cloud/hetzner/keep` has an empty ext4
filesystem, so the command refuses that volume too, until you erase it.

The command also refuses a disk while another one on the host has the label
`smoking-pi-data`. That other disk may hold your lead's data. Detach it before
you start a new lead on a blank one.

Three things are on the data device:

- Docker's volumes: InfluxDB, Grafana and the fleet's state.
- `/etc/smoking-pi`: the settings and the passwords.
- The newest release that ran on the data.

Docker does not start while the data device is missing. Without that rule, it
would start the lead on an empty database. The server still boots and answers
SSH, but a `docker` command there waits and prints nothing. Attach the disk
again, and run `sudo systemctl start docker` on the host.

Docker does not start either when `/etc/fstab` has lost the lines that mount
the data device. In that case, run the install command again with
`--data-device`. It puts the lines back and starts the lead.

The command moves no data. It refuses `--data-device` on a host that already
has a lead, or any Docker volume, on its own disk.

To see how full the data device is, run `df -h /var/lib/smoking-pi-data` on
the host. The doctor's `disk-free` check does not look at it.

### Replace the server

These steps are for a server that you created yourself. For one that
`smoking-pi cloud apply` created, see
[Run a dedicated lead on Hetzner](lead-on-hetzner.md#replace-the-server).

1. Shut the old server down, and detach the data device from it.
2. Create the new server, and attach the data device.
3. Give the new server the address that your probes know. For
   `--listen tailscale`, remove the old machine from your tailnet, sign the
   new one in, and give it the old address in Tailscale's admin console.
4. Delete the old host key on your machine
   ([Check the host first](#check-the-host-first)).
5. Run the command that you ran the first time, first with `--plan`.

The command finds the lead on the data device, and creates or joins no fleet.
It refuses a release older than the one that wrote the data, and it
says which `--version` to give. If the new server has another address, it
refuses too, because no probe would find the lead there. When a name in the
lead's address already leads to the new server, give that address with
`--url`.

These things are not on the data device, so set them up again if you use them:

- Tailscale's identity. A new server is a new machine in your tailnet. (On a
  server that `smoking-pi cloud apply` created, it is on the data device.)
- The [watchdog](watchdog.md), and your changes to `/etc/default/smoking-pi`.
- The images. The new server downloads them.

### A data device is not a backup

The data device survives the server. It does not survive its own failure, a
deleted volume, or a mistake that deletes data on it. Keep a backup of the lead
somewhere else. `sudo smoking-pi backup` stops the lead while it copies. Without
a directory, it writes to the current one, on the server.

```bash
ssh -t admin@203.0.113.7 sudo smoking-pi backup /root/lead-backup
ssh admin@203.0.113.7 sudo tar -C /root -cz lead-backup > lead-backup.tar.gz
```

If both commands ended without an error, delete the copy on the server:

```bash
ssh admin@203.0.113.7 sudo rm -r /root/lead-backup
```

The backup holds the lead's passwords. Store it as you store those.

[A standby lead](fleet.md#a-second-lead) on another host does not replace the
backup. It can take over when the first lead is lost, and then the probes that
keep their own store copy their history to it, from 30 days before they last
joined. It has no measurements of a [probe with no store](probe-no-store.md), or of one
that left or was revoked, unless you
[brought them over](fleet.md#bringing-the-history-over) before the loss.

## Read the last check

At the end, your machine tries ports 3000, 8086 and 8443 at the address where
the lead listens, the one SSH connects to, the one of the host's default
route, and the address of each `--url`:

```text
From this machine:
  100.64.0.7 answers on: 3000 8086 8443
  203.0.113.7 answers on: none (not on: 3000 8086 8443)
  the lead answers at https://100.64.0.7:8443
```

Before the install, the command knows only the addresses that the host holds.
What a provider translates or lets through shows here, once the lead runs. If
the host has another public address, name it with `--url`, or it is not tried.

| Exit status | Meaning |
| --- | --- |
| 0 | The lead runs. If your machine is not on the network of a private address, the check says that the lead does not answer from here. |
| 1 | A check or a step failed, or a port answers on a public address that you did not choose. |
| 2 | An option is missing or wrong. Nothing was contacted. |
| 3 | The lead runs, but its public address does not answer. Open port 8443 in the provider's firewall. |

## If it stops half-way

Run the same command again. It looks at what the host already has, and goes
on from there. It creates no second fleet, and it changes no password.

A run whose connection dropped may still be working on the host. The new run
waits for the package install, the containers and `fleet init` of the first
one. If the first one waits for its approval as a standby, the new run shows
that request again and waits with it. Approve that one. The new run uses its
own join string only if the first request ends without a join.

While the first run still prepares the data device, the new one waits one
minute, says so and stops. The first run may be reading the whole disk, so
give it some minutes before you run the command again.

A run that was cut while it prepared a data device either left the disk blank
or finished the filesystem. A server that lost power in the middle can leave a
disk that is neither. The command refuses that disk, and says how to erase it.

On a host that is a dedicated lead already, the command leaves the package
alone. It refuses a lead whose release is too old for it. To upgrade that
host, run on it
`sudo apt update && sudo apt upgrade && sudo smoking-pi upgrade`.
