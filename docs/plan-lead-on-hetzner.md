# Plan a dedicated lead on Hetzner

`smoking-pi cloud plan` shows what a [dedicated lead](fleet.md#a-dedicated-lead)
on a server from Hetzner Cloud would create, and what it would cost each
month. `smoking-pi cloud status` shows what exists. Neither can create, change
or delete anything at Hetzner.

!!! note "What is not there yet"

    No command creates or deletes the lead. `cloud apply` and `cloud destroy`
    will come in a later release. Until then, create the server in Hetzner's
    console, and [install the lead over SSH](install-lead-over-ssh.md).

    The tests run these two commands against a fake of Hetzner's API. They
    have not run against the real one.

## Before you start

You run both commands on your own machine, without `sudo`. No Smoking Pi has
to run there. You need:

- An API token of the Hetzner project where the lead would live. Create it in
  Hetzner's console, under **Security**, **API tokens**. **Read** permission
  is enough.
- An SSH public key. The command takes the first of `id_ed25519.pub`,
  `id_ecdsa.pub` and `id_rsa.pub` in `~/.ssh`, or else the first key in your
  SSH agent.
- OpenTofu 1.12 or later. [Install it](https://opentofu.org/docs/intro/install/),
  or add `--get-tofu` to the first run. That downloads one release (35 MB) from
  OpenTofu's GitHub page, for these commands only, and runs it only if its
  SHA-256 is the one this release of Smoking Pi expects.
- `python3` and `curl`. `cloud status` also needs `timeout`, which macOS does
  not have.

The first run downloads Hetzner's plugin for OpenTofu (26 MB).

## Plan it

```bash
smoking-pi cloud plan office
```

`office` is the lead's name. The command asks for the token and does not show
what you paste. To give it once for several runs, put it in the environment
without leaving it in your shell's history:

```bash
read -rs HCLOUD_TOKEN && export HCLOUD_TOKEN
```

The prices and the stock are the ones Hetzner gives at that moment. The ones
here are examples:

```text
Lead "office" on Hetzner, nbg1 (prices read now from Hetzner, without VAT)
  server   cx23, 2 vCPU, 4 GB, amd64  available            EUR 5.49/month
  IPv4                                released by destroy  EUR 0.50/month
  volume   10 GB                      kept by destroy      EUR 0.57/month
  total                                                    EUR 6.56/month
  open     22 from 203.0.113.9/32 only (listen: tailscale)
  SSH key  ssh-ed25519 ...5J0tdRvmw0e operator@laptop
  version  smoking-pi 2.72.0, the same as this command
OpenTofu would, in the lead's two states:
  keep     create   volume
  host     create   SSH key, firewall, server, volume attachment
Nothing was created or changed. To do it: smoking-pi cloud apply office
This release does not have that command yet.
```

The total leaves out VAT and any traffic above what the server includes.

These options change the plan:

| Option | Without it |
| --- | --- |
| `--type cax11`, a Hetzner server type | `cx23` |
| `--location hel1`, a Hetzner location | `nbg1` |
| `--volume-gb 50`, the disk for the measurements | 10 |
| `--listen public`, which opens port 8443 to every address, for probes outside your tailnet | `tailscale`: no port open for the probes |
| `--ssh-from 198.51.100.7`, who can reach port 22. Repeat it for more than one address or network | The public IPv4 address of this machine, as 1.1.1.1 sees it |
| `--ssh-key FILE.pub` | See [Before you start](#before-you-start) |
| `--version X.Y.Z`, the release for a new server | The release of this command |

For a lead that exists, the command keeps what the lead was created with, and
shows what each option you give would change at Hetzner. Two options have
limits there:

- `--type`: Hetzner stops the server to change its type. The new type needs
  the same architecture, the same kind of storage, and a disk at least as large
  as the server's. The command refuses any other type. These rules are the ones
  in [Hetzner's FAQ](https://docs.hetzner.com/cloud/servers/faq/) and API
  documentation. This project has not tried one on a real server yet.
- `--version` matters only when the server is new. The command does not read
  or change the release that a lead runs. To change it,
  [upgrade on the server](upgrades.md).

## When it refuses

- **SSH would be open to the whole Internet.** `--ssh-from` takes networks of
  /16 or smaller. If the command cannot find this machine's address, it asks
  for `--ssh-from` instead of opening the port to everyone.
- **Hetzner has no stock.** The message lists other types with at least the
  same memory, and their prices.
- **The project already has your SSH key.** Hetzner takes a key only once in a
  project, so two leads there need two keys.
- **The project already has a lead with this name**, and this machine did not
  create it. See [A lost state](#a-lost-state).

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

| Exit status | Meaning |
| --- | --- |
| 0 | The lead is as asked for. |
| 1 | Something differs, a port answers that should not, or there is no such lead. |
| 2 | An option or the token is missing or malformed. Hetzner was not asked. |

Without a name, `smoking-pi cloud status` lists the leads that this machine
knows, and asks for no token. If `HCLOUD_TOKEN` is set, it also lists the
leads in that project, with their cost.

## A lost state

OpenTofu keeps a file, its state, with what it created. For a lead named
`office` it is in `~/.local/state/smoking-pi/cloud/office/`, or under
`XDG_STATE_HOME` if you set it. Only your user can read it, and the token is
not in it.

Without that directory OpenTofu would create the lead a second time. The
resources at Hetzner have the labels `managed-by=smoking-pi` and `lead=office`,
so `cloud status office` still finds them, shows what they cost, and says that
this machine has no state for them. `cloud plan office` then refuses.
If another machine created the lead, copy that directory from it.
