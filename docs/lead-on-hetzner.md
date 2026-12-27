# Run a dedicated lead on Hetzner

`smoking-pi cloud` creates a [dedicated lead](fleet.md#a-dedicated-lead) on a
new server from Hetzner Cloud, shows what it has and costs, replaces its
server, and deletes it. You run it on your own machine.

| Command | What it does |
| --- | --- |
| `cloud plan NAME` | Shows what `cloud apply` would create or change, and the monthly cost. It changes nothing. |
| `cloud apply NAME` | Creates the server and installs the lead on it, or changes a lead that exists. |
| `cloud status NAME` | Shows what the lead has at Hetzner now. It changes nothing. |
| `cloud destroy NAME` | Deletes the server, and keeps the data unless you say otherwise. |

!!! note "What has not been tried yet"

    No one has run these commands against the real Hetzner, or signed a server in
    to a real tailnet with them. The tests run them against a fake of Hetzner's
    API and a fake `tailscale`. One of those tests creates a lead, destroys it and
    creates it again on a real Ubuntu server, but that server is not at Hetzner.
    On your first run, look at the project in Hetzner's console and at the machine
    in Tailscale's after each command.

## Before you start

No Smoking Pi has to run on your machine, and you use no `sudo` there. You
need:

- An API token of the Hetzner project where the lead will live. Create it in
  Hetzner's console, under **Security**, **API tokens**. `cloud apply` and
  `cloud destroy` need **Read & Write** permission. For the other two, **Read**
  is enough.
- An SSH key that `ssh` can use without a question. Its private half is in your
  SSH agent, or is a file without a passphrase that `ssh` tries by itself. The
  commands take the first of `id_ed25519.pub`, `id_ecdsa.pub` and `id_rsa.pub`
  in `~/.ssh`, or else the first key in your agent.
- OpenTofu 1.12 or later. [Install it](https://opentofu.org/docs/intro/install/),
  or add `--get-tofu` to the first run. That downloads one release (35 MB) from
  OpenTofu's GitHub page, for these commands only, and runs it only if its
  SHA-256 is the one this release of Smoking Pi expects.
- `python3`, `curl`, `ssh` and `timeout`. macOS does not have `timeout`.
- A Tailscale auth key, unless you use `--listen public`
  ([Create the auth key](#create-the-auth-key)).

The first run downloads Hetzner's plugin for OpenTofu (26 MB).

Each command asks for the token and does not show what you paste. To give it
once for several runs, put it in the environment without leaving it in your
shell's history:

```bash
read -rs HCLOUD_TOKEN && export HCLOUD_TOKEN
```

## Plan it

```bash
smoking-pi cloud plan office
```

`office` is the lead's name. The prices and the stock are the ones Hetzner
gives at that moment. The ones here are examples:

```text
Lead "office" on Hetzner, nbg1 (prices read now from Hetzner, without VAT)
  server   cx23, 2 vCPU, 4 GB, amd64  available            EUR 5.49/month
  IPv4                                released by destroy  EUR 0.50/month
  volume   10 GB                      kept by destroy      EUR 0.57/month
  total                                                    EUR 6.56/month
  open     22 from 203.0.113.9/32 only (listen: tailscale)
  tailnet  Tailscale on the server, installed and signed in with your key if it is not
  SSH key  ssh-ed25519 ...5J0tdRvmw0e operator@laptop
  version  smoking-pi 2.72.0, the same as this command
OpenTofu would, in the lead's two states:
  keep     create   volume
  host     create   SSH key, firewall, server, volume attachment
Nothing was created or changed. To do it: smoking-pi cloud apply office --init
```

The total leaves out VAT and any traffic above what the server includes.

`cloud plan` and `cloud apply` take the same options:

| Option | Without it |
| --- | --- |
| `--init`, to create a fleet, or `--join`, to make a standby lead of the fleet you have | `cloud apply` asks for one of them the first time |
| `--type cax11`, a Hetzner server type | `cx23` |
| `--location hel1`, a Hetzner location | `nbg1` |
| `--volume-gb 50`, the disk for the measurements | 10 |
| `--listen public`, which opens port 8443 to every address, for probes outside your tailnet | `tailscale`: no port open for the probes, and Tailscale on the server |
| `--ssh-from 198.51.100.7`, who can reach port 22. Repeat it for more than one address or network | The public IPv4 address of this machine, as 1.1.1.1 sees it |
| `--ssh-key FILE.pub` | See [Before you start](#before-you-start) |
| `--url`, `--name`, as in [Install a dedicated lead over SSH](install-lead-over-ssh.md) | The lead's address, and no name |
| `--version X.Y.Z`, the release for a new server | The release of this command |

The first `cloud apply` that you confirm writes your choices to
`~/.local/state/smoking-pi/cloud/office/lead.json`. After that you give only
the options that you want to change.

## Create the auth key

With `--listen tailscale`, the default, the probes and your browser reach the
lead over your tailnet. The command installs Tailscale on the server that it
created, and signs it in with an auth key of yours. No other host gets
Tailscale from it.

Create the key in Tailscale's admin console, under **Settings**, **Keys**:

- For one use. **Reusable** is off.
- With a tag, such as `tag:lead`. The sign-in of a tagged machine does not
  expire. Without a tag, turn off key expiry for the server in the console, or
  the probes lose the lead when it ends. The command says that date when there
  is one.
- Not ephemeral. Tailscale removes an ephemeral machine when it is offline, and
  the next one gets another address.
- Pre-approved, if your tailnet approves its machines by hand.

If your tailnet has access rules, let the probes reach port 8443 of the tag,
and your own machines ports 3000 and 8443.

The command asks for the key when the server is ready for it, and does not show
what you paste. For a run without a terminal, put it in the environment:

```bash
read -rs TS_AUTHKEY && export TS_AUTHKEY
```

The key goes to the server on SSH's standard input. There it is in a file that
only root can read, in memory, until Tailscale has used it. It is in no
argument, no file on your machine, no OpenTofu state and no cloud-init. The
command refuses an API access token and an OAuth client secret.

## Create it

```bash
smoking-pi cloud apply office --init
```

1. The command shows the plan and the monthly cost, and asks for the lead's
   name. Type `office` to confirm. `--yes` is refused. From a script, add
   `--confirm office`.
2. It creates the volume and, for `--listen public`, the IPv4 address. Then it
   creates the server, behind a firewall that opens port 22 to you only.
3. It waits until the server takes your SSH key, and shows the server's host
   key.
4. It mounts the volume, installs Tailscale from Tailscale's own apt repository,
   and signs the server in to your tailnet. `--listen public` skips this step.
5. It runs [`fleet lead install`](install-lead-over-ssh.md) on the server, with
   the volume as its data device.
6. It ends with what `cloud status` shows, and how to reach Grafana.

For a standby lead, use `--join` in place of `--init`. The command asks for the
[lead join string](install-lead-over-ssh.md#install-it-as-a-standby-of-your-fleet)
when the server is ready for it. From a script, pipe the string in.

### What listens where

| `--listen` | Hetzner's firewall lets in | Lead's port 8443 | Grafana 3000 |
| --- | --- | --- | --- |
| `tailscale` | 22 from your address | The tailnet address | The tailnet address |
| `public` | 22 from your address, 8443 from everywhere | The public address | `127.0.0.1` on the server |

InfluxDB 8086 listens where Grafana does. In a tailnet, a dedicated lead shows
its probes in Grafana, at `http://100.64.0.7:3000/` for a server with that
address. It has no web admin of its own.

Tailscale never changes the server's DNS (`--accept-dns=false`). To update it,
run `sudo apt update && sudo apt install tailscale` on the server.

### Without an auth key

The command creates the server, installs Tailscale on it, prints what is left,
and ends with exit status 4. It does the same if Tailscale refuses the key, or
if your tailnet still has to approve the machine. Sign the server in yourself:

```bash
ssh -t smokingpi@203.0.113.104 sudo tailscale up --accept-dns=false
```

In the admin console, turn off key expiry for it. Then run `smoking-pi cloud
apply office` again. It creates nothing more, and installs the lead.

## See what exists

```bash
smoking-pi cloud status office
```

```text
Lead "office" on Hetzner (prices read now from Hetzner, without VAT)
  server   cx23, 2 vCPU, 4 GB, amd64  running, nbg1        EUR 5.49/month
  IPv4     203.0.113.104              released by destroy  EUR 0.50/month
  volume   10 GB                      kept by destroy      EUR 0.57/month
  total                                                    EUR 6.56/month
  open     22 from 203.0.113.9/32
  answers  22 (tried from this machine: 22, 3000, 8086, 8443)
It is as the modules of this release ask for.
```

`open` is what Hetzner's firewall lets in. `answers` is what your machine
could connect to. The last lines name what is missing or was changed at
Hetzner since the lead was created.

Without a name, `smoking-pi cloud status` lists the leads that this machine
knows, and asks for no token. If `HCLOUD_TOKEN` is set, it also lists the
leads in that project, with their cost.

## Change it

Give `cloud apply` the option that changes, for example
`smoking-pi cloud apply office --type cx33`. `cloud plan` with the same option
shows first what it would do.

- **Your address.** After your own address changes, SSH to the server stops.
  Run `smoking-pi cloud apply office --ssh-from ADDRESS`.
- **The volume.** `--volume-gb` makes it larger while the lead runs. Hetzner
  does not make a volume smaller, or move it to another location. If you make it
  larger in Hetzner's console, run `smoking-pi cloud apply office`. It keeps
  that size and grows the filesystem.
- **The type.** Hetzner stops the server to change its type, and keeps its
  disk, so you can go back to a smaller type later. It changes a server only to
  a type with the same architecture, the same kind of storage, and a disk at
  least as large as the server's. For any other type, the command replaces the
  server. These rules come from
  [Hetzner's FAQ](https://docs.hetzner.com/cloud/servers/faq/) and API
  documentation.
- **`--listen`.** The command refuses to change it on a lead that exists,
  because the probes look for the lead at its address.
- **The release.** `--version` is for a lead that is not installed yet, and the
  command remembers it until the install is done. To change the release of a
  lead that runs, [upgrade on the server](upgrades.md).

The command always shows what it would change. It asks for the lead's name
before it changes anything but the firewall or the SSH key, and before anything
that stops the lead. A change of the firewall or the SSH key alone costs nothing
and deletes no data, so on a terminal the command shows it and goes on. Without
a terminal, every change at Hetzner needs `--confirm office`.

## Replace the server

```bash
smoking-pi cloud apply office --replace
```

The command stops the lead over SSH and unmounts its volume. Then it deletes
the server, creates a new one, and installs the lead again on the same volume.
The lead keeps its fleet, history, settings and passwords. It does not keep
[what is on the server's own disk](install-lead-over-ssh.md#replace-the-server).

If the server does not answer over SSH, the command stops there and changes
nothing. When the server is broken or gone, add `--server-gone`. What it had
not yet written to the volume is lost.

The new server gets the release of your `smoking-pi` command, or the one in
`--version`. A release that is older than the newest one that ran on the volume
may not read the data. The command asks the old server for that release, and
refuses an older one before it stops the lead. It names the `--version` to give.
With `--server-gone` it may not be able to check, and says so.

After a cut, the same command goes on with the new server and does not replace
it a second time. If the new server is broken too, delete it with `smoking-pi
cloud destroy office`, and create another with `smoking-pi cloud apply office`.

The new server has the same address. For `--listen public`, Hetzner keeps the
IPv4. In a tailnet, Tailscale's state is on the volume, so the new server is the
same machine there and needs no new auth key.

If its sign-in ended, or you removed that machine in Tailscale's admin console,
the command asks for an auth key and signs the server in again. A machine that
you removed can get another address, where no probe looks for the lead. The
command refuses that, and names the old address. Give that one to the server in
the admin console, and run the command again.

## Destroy it

```bash
smoking-pi cloud destroy office
```

The command asks for the lead's name, stops the lead, and deletes the server,
the firewall and the SSH key. It keeps the volume and, for `--listen public`,
the IPv4 address, and says what they cost each month. `smoking-pi cloud apply
office` creates a new server with the same choices, and the same lead is back.

If the server does not answer over SSH, the command changes nothing. That is so
with `--with-data` too. When the server is broken or gone, add `--server-gone`.

To delete the data too:

```bash
smoking-pi cloud destroy office --with-data
```

You lose the lead's keys and its place in the fleet, the history that the
probes sent it, its settings and its passwords. Hetzner keeps no copy of a
deleted volume. Before you run the command, do both:

1. [Move the lead role](fleet.md#moving-the-lead) to another machine. Then run
   `smoking-pi fleet lead copy-history` there until it says `Done:`
   ([Bringing the history over](fleet.md#bringing-the-history-over)). After
   `--with-data` there is nothing to copy from. If it says `Done, except what
   this bucket's retention refuses:`, only this volume and its backup have those
   hours.
2. [Copy a backup off the server](install-lead-over-ssh.md#a-data-device-is-not-a-backup),
   because `copy-history`
   [does not copy everything](deployment-modes.md#what-protects-the-history).

If you are giving up the fleet, the backup is enough.

No other command deletes the volume. In every other run OpenTofu refuses a plan
that would delete it, and Hetzner's own delete protection is on. `destroy
--with-data` turns both off, after you type the name and after the server is
gone. If that run is cut before it deletes the volume, the volume stays without
its protection: `cloud status office` says so, and the next `cloud apply office`
turns it on again. Hetzner's console can still delete a volume, once someone
turns the protection off there.

Your tailnet goes on listing the server. After `--with-data`, remove it in
Tailscale's admin console. Without `--with-data`, leave it there: the next
server needs it.

## When it refuses

- **Another run is at work on the lead.** For each lead, your machine runs one
  `cloud apply` or `cloud destroy` at a time. A run that waits for you to type
  the name counts. Answer it or stop it, and run yours again.
- **The volume is in use on the server.** The lead could not let go of it, so
  the server stays. If you cannot find what uses it, power the server off in
  Hetzner's console, and add `--server-gone`.
- **Hetzner protects or locks the server.** The command sees that before it
  stops the lead. Turn the protection off in Hetzner's console, or wait until
  Hetzner is done with the server.
- **SSH would be open to the whole Internet.** `--ssh-from` takes networks of
  /16 or smaller. If the command cannot find this machine's address, it asks
  for `--ssh-from` instead of opening the port to everyone.
- **`ssh` cannot use your key by itself.** Run `ssh-add FILE` with the private
  key, or give another key with `--ssh-key`.
- **Hetzner has no stock.** The message lists other types with at least the
  same memory, and their prices.
- **The project already has your SSH key.** Hetzner takes a key only once in a
  project, so two leads there need two keys.
- **This machine has no state for the lead.** See [A lost state](#a-lost-state).

## If it stops half-way

Run the same command again. It looks at what exists before each step, creates
nothing twice, and goes on. After Ctrl-C the command waits until OpenTofu ends
the request it is in, so that it can write down what it created. If the lead was
stopped by then, the command says how to start it again.

What a stopped run created costs money until you delete it. `cloud status`
shows it, and `cloud destroy` deletes it. A server that was created a moment ago
may not answer over SSH yet. To delete it without waiting, add `--server-gone`.

| Exit status | Meaning |
| --- | --- |
| 0 | It is done. For `cloud status`: the lead is as asked for. |
| 1 | A check or a step failed. For `cloud status`: something differs, a port answers that should not, or there is no such lead. |
| 2 | An option, the token or the confirmation is missing or wrong. Nothing was changed. |
| 3 | The lead runs, but its public address does not answer from here. |
| 4 | The server runs, and is not in your tailnet yet. The command says what is left. |

## A lost state

The directory `~/.local/state/smoking-pi/cloud/office/` has your choices and
OpenTofu's state, the list of what it created. With `XDG_STATE_HOME` set, the
directory is under that instead. Only your user can read it, and the token is
not in it. Include it in the backup of your machine.

Without that directory, the commands cannot change or delete the lead. The
resources at Hetzner have the labels `managed-by=smoking-pi` and `lead=office`,
so `cloud status office` still finds them and shows what they cost. `cloud
plan`, `cloud apply` and `cloud destroy` refuse, and name them.

- If another machine created the lead, copy the directory from it.
- If the directory is lost, the lead still runs, and you can log in to it. To
  stop paying for it, delete what `cloud status office` lists in Hetzner's
  console. No command takes over a lead without its state yet.
