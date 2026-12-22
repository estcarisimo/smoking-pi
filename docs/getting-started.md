# Getting started

Follow these steps to take a Raspberry Pi with nothing on it to a stack that
measures your internet connection. They take about 20 minutes, and most of that
is Docker downloading images.

The steps are written for **Raspberry Pi OS (64-bit)**. Ubuntu 22.04, 24.04 and
26.04 and Debian 12 and 13 work the same way. macOS is [untested](#macos).

## Step 0: what you need

| | Minimum | Comfortable |
| --- | --- | --- |
| Board | Raspberry Pi 4, 2 GB | Raspberry Pi 5, 4 GB |
| Storage | 16 GB SD card | 32 GB or more, or an SSD over USB |
| Network | Ethernet or Wi-Fi | Ethernet |

Any x86-64 or arm64 Linux machine with Docker works too.

Check that your network lets pings out. If it blocks them, every target reads
100% loss:

```bash
ping -c3 google.com
```

## Step 1: Docker with the Compose plugin

```bash
docker compose version
```

If this prints a version starting with `v2` or later, go to step 2. If not,
install Docker from its own repository:

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
newgrp docker
```

On Raspberry Pi OS and Debian 12, do not use `apt install docker.io`. Its
Compose is too old to read these files.

## Step 2: install the package

```bash
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://estcarisimo.github.io/smoking-pi/apt/smoking-pi.gpg | sudo tee /etc/apt/keyrings/smoking-pi.gpg >/dev/null
echo "deb [signed-by=/etc/apt/keyrings/smoking-pi.gpg] https://estcarisimo.github.io/smoking-pi/apt ./" | sudo tee /etc/apt/sources.list.d/smoking-pi.list
sudo apt update && sudo apt install smoking-pi
```

Check it:

```bash
smoking-pi version
```

You see the release number. Nothing runs yet.

Every [GitHub release](https://github.com/estcarisimo/smoking-pi/releases) has
the same `.deb` if you prefer to download it, but then `apt upgrade` does not
bring you the next one.

### From a clone

Use a clone to develop, or to run a branch that is not released:

```bash
git clone https://github.com/estcarisimo/smoking-pi.git
cd smoking-pi
./cli/smoking-pi link
smoking-pi version
```

`link` makes `smoking-pi` a command in every directory. The rest of this page is
the same, with three differences:

- The images are built on your machine, unless you check out a release tag.
- You do not need `sudo`, because the settings file is yours.
- Nothing starts at boot. Run `smoking-pi up`, or install the unit in
  `packaging/systemd/`.

### macOS

A Homebrew formula exists, and nobody has run it on a Mac yet. It needs Docker
Desktop:

```bash
brew tap estcarisimo/smoking-pi https://github.com/estcarisimo/smoking-pi
brew install smoking-pi
```

On a Mac, Pro measures the first hop and the Wi-Fi of Docker's virtual machine,
not of the Mac. If you try it,
[tell us how it went](https://github.com/estcarisimo/smoking-pi/issues).

## Step 3: choose what to run

```bash
sudo smoking-pi install
```

It asks up to four questions. Each one has an answer already selected, and
that answer is a good one:

| Question | Preselected | When to change it |
| --- | --- | --- |
| Edition | Pro | Basic is only SmokePing. Standard adds the web admin. |
| Database | InfluxDB | You already want [ClickHouse](clickhouse.md). |
| Optional services | Alerts | Add `mcp` for an assistant, or `dns` to learn which services your house uses. |
| Is this Pi part of a fleet? | No | You have [several Pis](fleet.md) to show on one. |

It uses the Pi's time zone. If `timedatectl` shows the wrong one, set it first
with `sudo timedatectl set-timezone <zone>`.

After the questions it generates every password, starts the containers, and asks what
each optional service needs, such as where alerts go. You can skip those
questions. The end of the install lists the command for each one.

!!! warning "Run it once"
    `install` refuses to run again, because it would make new passwords while
    your data still has the old ones. To start the stack, use `smoking-pi up`.

It ends with the address to open:

```text
Open Smoking Pi:
  Web admin  http://192.168.1.10:8080/   (user admin)
  Grafana    http://192.168.1.10:3000/   (user admin)
  Passwords: sudo smoking-pi passwords --show-secrets (on this machine)
```

Open it from your computer, not from the Pi's terminal. `sudo smoking-pi url`
prints the address again. Most computers on the same network can also use the
name, `http://smoking-pi.local:8080/`
([The Pi's name on the network](mdns.md)).

Read the passwords when you need them:

```bash
sudo smoking-pi passwords --show-secrets
```

It refuses to write the secrets into a pipe or a file unless you add
`--force`.

### Change your mind later

```bash
sudo smoking-pi enable mcp alerts         # turn optional services on
sudo smoking-pi disable alerts            # and off
sudo smoking-pi config list               # every setting, with secrets hidden
sudo smoking-pi config describe TZ        # what one does and what it accepts
sudo smoking-pi config set TZ Europe/London
```

You cannot change the edition or the database of an installed stack. Each
edition keeps its own data, so moving to a bigger one is a new install.

### Hide the Pi from other computers

If the Pi runs Avahi, as Raspberry Pi OS does, the stack announces its address,
edition and version on the local network, and `smoking-pi discover` finds it
from another Linux machine. The announcement has no password in it. To stop it
on a shared network, set `SMOKING_PI_ANNOUNCE=0` in `/etc/default/smoking-pi`
and run `sudo smoking-pi up`.

## Step 4: check that it starts at boot

```bash
systemctl is-enabled smoking-pi
```

You see `enabled`. If you do not, run
`sudo systemctl enable --now smoking-pi`.

## Step 5: check that it is measuring

1. Check the containers.

    ```bash
    sudo smoking-pi status
    ```

    Pro with no optional services runs eight: `smokeping`, `influxdb`,
    `grafana`, `web-admin`, `config-manager`, `postgres`, `netmeter` and
    `mdns`. All of them say `Up`. If one says `Restarting`, read
    `sudo smoking-pi logs <service>`.

2. Wait 5 minutes. SmokePing measures every 300 seconds, so the graphs are empty
   until then.

3. Open the web admin. Its **Measurements** card says *Measuring* when every
   target has fresh data, and names the ones that do not.

4. Run the doctor.

    ```bash
    sudo smoking-pi doctor --live
    ```

    Every check says `ok`, or `skip` with the reason.
    [Instrumentation doctor](doctor.md) explains each one.

## Step 6: measure what you care about

The install starts with 21 targets: 5 popular sites, 3 DNS resolvers, 3 sites
over HTTP/1.1, HTTP/2, HTTP/3 and TCP, and one example. On Pro it also finds
your provider's first hop and the Netflix servers near you, and adds them.

The first time you log in, the web admin shows a short tour of these targets and
lets you pause the ones you do not want.

Then add your own:

- **Your router.** In Pro, the **Your connection** card shows your router and
  your DNS resolvers, each with an **Add…** button. Add the router first. If it
  loses packets, the problem is inside your house.
- **Anything else.** Use **Targets**, then **Add**.
- **What your house really uses.** On Pro, the [DNS observer](dns-observer.md)
  learns it from your router's DNS queries and suggests targets.

IPv6 targets are measured only when the Pi has working IPv6
([IPv6 gating](ipv6-gating.md)).

## Step 7: connect an assistant

This step is optional. It lets you ask "was the line bad last night?" in a chat
and get the answer from your recorded history.

| Your assistant | Run |
| --- | --- |
| OpenClaw on this Pi | `sudo smoking-pi connect openclaw` |
| Claude, ChatGPT, Grok or another one on the Internet | `sudo smoking-pi connect --tailscale`, then `sudo smoking-pi connect claude` |
| OpenClaw on another machine | [OpenClaw on another machine](remote-openclaw.md) |

An assistant on the Internet gets read-only tools, after it signs in with a code
you give it. [Connecting any assistant](remote-connector.md) has the details.

!!! warning "Do not forward these ports on your router"
    To open Smoking Pi from outside your house, use a
    [tunnel with a login in front](cloudflare-tunnel-setup.md).

## When something goes wrong

| What you see | What to do |
| --- | --- |
| `docker: 'compose' is not a docker command` | Install Docker from its own repository (step 1). |
| `permission denied` on `docker.sock` | Run `sudo usermod -aG docker "$USER"`, then log out and in. |
| `permission denied` on the env file | Add `sudo`. A package install keeps its secrets readable by root only. |
| `smoking-pi` not found after `apt install` | Run `hash -r`, or open a new terminal. |
| `install` says an edition is already installed | Run `sudo smoking-pi up`. |
| Graphs still empty after 5 minutes | Run `sudo smoking-pi logs smokeping`. |
| Every target at 100% loss | Run `ping -c3 google.com` on the Pi. If it fails too, your network blocks pings or is down. |
| Port 80 is already in use | Pro's SmokePing needs port 80. Free it, or use Basic or Standard, where `SMOKEPING_PORT` changes it. |
| The page opens on the Pi but not on your laptop | Run `sudo smoking-pi url`. It prints an SSH tunnel command with your addresses. |
| Alerts are on but nothing arrives | Run `sudo smoking-pi alerts` to choose where they go and send a test. |
| Grafana refuses the password | See [below](#grafana-refuses-the-password). |

If none of these is your problem, run `sudo smoking-pi doctor --live` and
[open an issue](https://github.com/estcarisimo/smoking-pi/issues) with what it
prints.

To start over, `sudo smoking-pi purge --config` removes the stack. **It also
deletes every measurement.**

### Grafana refuses the password

Grafana keeps the password from its first start. Run
`sudo smoking-pi restart grafana`, wait 30 seconds, and try again with the one
from `sudo smoking-pi passwords --show-secrets`. If it still refuses, set that
password again:

```bash
sudo docker exec -i "$(sudo docker ps -q --filter label=com.docker.compose.service=grafana)" grafana cli admin reset-admin-password --password-from-stdin
```

Paste the password, press Enter, then Ctrl+D.

## Next

- Make a backup before every upgrade: `sudo smoking-pi backup`
  ([Upgrading](upgrades.md)).
- Choose what you are told about: [Alerting](alerting.md).
