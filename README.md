<div align="center">
  <img src="img/logo.jpg" alt="Smoking Pi logo: a steaming raspberry pie" width="200"/>
</div>

# Smoking Pi

[![CI](https://github.com/estcarisimo/smoking-pi/actions/workflows/ci.yml/badge.svg)](https://github.com/estcarisimo/smoking-pi/actions/workflows/ci.yml)
[![Docs](https://github.com/estcarisimo/smoking-pi/actions/workflows/docs.yml/badge.svg)](https://estcarisimo.github.io/smoking-pi/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Smoking Pi measures your internet connection all day, every day, from a
Raspberry Pi or any Linux machine with Docker. When something goes wrong, you
can see whether it was your Wi-Fi, your provider or the site, and you still
have the evidence months later.

It is built on [SmokePing](https://oss.oetiker.ch/smokeping/). Around it come a
web admin, Grafana dashboards, alerts, and a server that lets an AI assistant
answer "how was my internet last night?" from the recorded history.

<div align="center">
  <img src="docs/img/connectivity-quality-window.png" alt="Grafana dashboard: three days of loss and latency by category, with the evening hours marked" width="800"/>
</div>

## What it does

- Pings every target every 5 minutes and keeps each individual ping, over IPv4 and IPv6.
- Times DNS lookups, TCP handshakes, and the same site over HTTP/1.1, HTTP/2 and HTTP/3.
- Watches your provider's first hop for cuts that last seconds, and the Wi-Fi link if the Pi uses one.
- Sends one message per problem, with the likely cause: your line, your provider, or the Pi itself.
- Answers questions from OpenClaw, Claude, ChatGPT and other assistants over MCP.
- Shows several Pis, in one house or in many, on one of them. This is called [Fleet](https://estcarisimo.github.io/smoking-pi/fleet/).

## Choose an edition

| Edition | What you get |
| --- | --- |
| [Basic](editions/basic/) | SmokePing, with its targets in a YAML file |
| [Standard](editions/standard/) | Adds a web admin with a login, PostgreSQL and a REST API |
| [Pro](editions/pro/) | Adds Grafana, a time-series database, Wi-Fi statistics, alerts, the MCP server and Fleet |

Pro is the default. It runs well on a Raspberry Pi 5 with 4 GB of memory.

## Install

You need Docker with the Compose plugin. `docker compose version` tells you
whether you have it. Raspberry Pi OS and Debian 12 need
[Docker's own repository](https://docs.docker.com/engine/install/debian/)
for it.

On Raspberry Pi OS, Debian 12 or 13, or Ubuntu 22.04, 24.04 or 26.04:

```bash
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://estcarisimo.github.io/smoking-pi/apt/smoking-pi.gpg | sudo tee /etc/apt/keyrings/smoking-pi.gpg >/dev/null
echo "deb [signed-by=/etc/apt/keyrings/smoking-pi.gpg] https://estcarisimo.github.io/smoking-pi/apt ./" | sudo tee /etc/apt/sources.list.d/smoking-pi.list
sudo apt update && sudo apt install smoking-pi
sudo smoking-pi install
```

`smoking-pi install` asks what to run, generates the passwords, starts the
containers and prints the address to open. The first measurements arrive after
5 minutes.

[Getting started](https://estcarisimo.github.io/smoking-pi/getting-started/)
has the same steps with what you should see after each one. It also covers
installing from a clone and on macOS, where Smoking Pi is untested.

## Use

```bash
smoking-pi                                  # what is installed and running
sudo smoking-pi url                         # the address to open
sudo smoking-pi passwords --show-secrets    # the passwords
sudo smoking-pi doctor --live               # is it really measuring?
sudo smoking-pi alerts --telegram --test    # send alerts to Telegram, and try one
sudo smoking-pi connect claude              # connect an assistant
sudo smoking-pi backup                      # save everything to a directory
sudo apt update && sudo apt upgrade && sudo smoking-pi upgrade
```

`smoking-pi --help` lists every command. From a clone you do not need `sudo`.

You add and remove targets in the web admin, on port 8080. In Basic, you edit
`editions/basic/config/targets.yaml` and restart. Standard and Pro also have a
[REST API](shared/modules/config-manager/README.md#rest-api).

The ports are open to your local network, not to the Internet. Before you
expose one, read [SECURITY.md](SECURITY.md).

## Documentation

Everything is at
**[estcarisimo.github.io/smoking-pi](https://estcarisimo.github.io/smoking-pi/)**.
These are the usual next pages:

- [Alerting](https://estcarisimo.github.io/smoking-pi/alerting/): what you are told about, and how to mute it.
- [Connecting any assistant](https://estcarisimo.github.io/smoking-pi/remote-connector/) and [OpenClaw](https://estcarisimo.github.io/smoking-pi/openclaw-integration/).
- [Fleet](https://estcarisimo.github.io/smoking-pi/fleet/): several Pis, one view.
- [Upgrading](https://estcarisimo.github.io/smoking-pi/upgrades/): what to do before a database's major version.
- [Architecture](https://estcarisimo.github.io/smoking-pi/architecture/): every container, and what it reads and writes.

Agents can start from [llms.txt](https://estcarisimo.github.io/smoking-pi/llms.txt).

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) covers the development setup, the tests and
what a pull request needs. [AGENTS.md](AGENTS.md) is the same for coding
agents, and the [changelog](CHANGELOG.md) says why each change was made.

Report bugs and ask questions in
[Issues](https://github.com/estcarisimo/smoking-pi/issues). Report a
vulnerability in private, as [SECURITY.md](SECURITY.md) explains.

## License and credits

Smoking Pi is under the [MIT License](LICENSE). It is built on
[SmokePing](https://oss.oetiker.ch/smokeping/) and RRDtool by Tobi Oetiker,
[LinuxServer.io's SmokePing image](https://docs.linuxserver.io/images/docker-smokeping/),
Grafana, InfluxDB and ClickHouse. The DNS observer runs
[AdGuard Home](https://github.com/AdguardTeam/AdGuardHome) (GPL-3.0), unmodified.
Lists of popular sites come from Tranco, the Chrome UX Report and Cloudflare Radar.
The [Netflix OCA Locator](https://github.com/estcarisimo/Netflix-OCA-Servers-Locator)
finds the Netflix servers near you.
