<div align="center">
  <img src="img/logo.jpg" alt="Smoking Pi — a steaming raspberry pie" width="220"/>
</div>

# 🥧 Smoking Pi

Continuous network monitoring for your home or lab, in a box. Smoking Pi wraps [SmokePing](https://oss.oetiker.ch/smokeping/) in Docker Compose and grows with you: from a single container reading a YAML file, to a full stack with a web admin, Grafana dashboards, a time-series database, alerting that leads with a verdict, and an MCP server so an AI assistant can answer *"how's my internet?"* from months of recorded history instead of a live `ping`. Built for a Raspberry Pi (ARM64) and runs anywhere Docker does.

[![CI](https://github.com/estcarisimo/smoking-pi/actions/workflows/ci.yml/badge.svg)](https://github.com/estcarisimo/smoking-pi/actions/workflows/ci.yml)
[![Docs](https://github.com/estcarisimo/smoking-pi/actions/workflows/docs.yml/badge.svg)](https://estcarisimo.github.io/smoking-pi/)
[![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)](https://www.python.org/downloads/)
[![Docker Compose](https://img.shields.io/badge/docker-compose-2496ED.svg?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Raspberry Pi](https://img.shields.io/badge/raspberry%20pi-arm64-C51A4A.svg?logo=raspberrypi&logoColor=white)](https://www.raspberrypi.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

## ✨ Features

- 📡 **Continuous measurement**: ICMP latency and loss to every target on a 300 s cycle, plus DNS resolution timing and IPv6 — recorded for months, not sampled once
- 🌐 **HTTP/1.1 vs 2 vs 3**: a HEAD request over each version by separate probes, version enforced, with the bare TCP handshake underneath as the floor — see [docs/http-probes.md](docs/http-probes.md)
- 🎚️ **Three editions, one setup script**: Basic (YAML), Standard (web admin + PostgreSQL + REST API), Pro (everything + Grafana + InfluxDB/ClickHouse)
- 📊 **Grafana dashboards**: per-target detail with every individual ping, side-by-side comparisons, percentiles, CPE microcut detection sampled every 10 s, and the Wi-Fi uplink itself (signal, bitrate, throughput, disconnects) when the Pi is on wireless
- 🚨 **Alerts only when it matters**: one message per episode, sent only for the Internet down or materially degraded, its end, and the monitor blind for 15 min — each with its cause (*your line*, *your provider*, *this Pi*) and how sure — and mutable by asking in chat
- 🤖 **MCP server + agent skill**: ask an AI assistant about last night's outage; answers come with deep links into the exact Grafana view
- 🖼️ **Charts you can forward**: `get_chart` renders a PNG of any target — median with the spread of individual pings — for someone with no login here
- 🩺 **Instrumentation doctor**: static and live checks that the dashboards, exporters, containers and DNS actually agree with each other
- 🌐 **Remote access built in**: temporary Cloudflare tunnels with no account, or permanent ones with yours
- 🔐 **Secure defaults**: `smoking-pi install` generates every password and API token, the config API and MCP server bind to loopback, Grafana snapshots are off, and error responses never echo internals
- 🍿 **Netflix CDN monitoring**: discovers the Open Connect Appliances serving your network and tracks them
- 🛰️ **Several Pis, one view** (Pro, unreleased, off unless you create or join a fleet): Pis in several houses or offices report to one of them, the lead, whose Grafana shows them side by side; each keeps measuring, with its own Grafana and full history, whatever the others do. See [docs/fleet.md](docs/fleet.md)
- 🔎 **Measure what your house actually uses** (Pro, opt-in): point the router's DNS at the Pi and the DNS observer learns which services the house resolves and scores them (by query volume at first, by how many hours a week they appear once it has three days of data), and `smoking-pi dns adopt` turns the top-scoring ones into targets. It sees only the DNS queries the router forwards to it, never traffic, so browsers or apps with their own encrypted DNS, VPNs and iCloud Private Relay stay out of view. Off until you run `smoking-pi dns enable`; see [docs/dns-observer.md](docs/dns-observer.md)

## 🚀 Quick Start

### Installation

You need Docker with the Compose plugin (`docker compose version`). On Raspberry Pi OS and Debian 12 install Docker from [Docker's repository](https://docs.docker.com/engine/install/debian/) first — Debian 12 ships no Compose v2.

**As a package** (Raspberry Pi OS, Debian 12/13, Ubuntu 22.04/24.04/26.04 — the hosts each release is checked on, [docs/packaging.md](docs/packaging.md#supported-hosts)):

```bash
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://estcarisimo.github.io/smoking-pi/apt/smoking-pi.gpg | sudo tee /etc/apt/keyrings/smoking-pi.gpg >/dev/null
echo "deb [signed-by=/etc/apt/keyrings/smoking-pi.gpg] https://estcarisimo.github.io/smoking-pi/apt ./" | sudo tee /etc/apt/sources.list.d/smoking-pi.list
sudo apt update && sudo apt install smoking-pi
sudo smoking-pi install            # edition, backend, optional services; then the stack, at every boot
```

`smoking-pi install` generates every password and API token (and never prints them), detects your timezone, starts the containers, sets up the optional services you picked, enables the boot service, and ends on the address to open. On Pro it also asks whether this Pi is part of a [fleet](docs/fleet.md) (several Pis shown together on one of them); the default answer, "No, it runs on its own", changes nothing. The step-by-step version of all of this — requirements, what each answer means, how to check it is really measuring, and what to do when it is not — is **[Getting started](https://estcarisimo.github.io/smoking-pi/getting-started/)**.

**Or from a clone** (the development path, and the way to run an unreleased branch):

```bash
git clone https://github.com/estcarisimo/smoking-pi.git
cd smoking-pi

./cli/smoking-pi link          # `smoking-pi` in every directory
smoking-pi install             # the same questions as the package; no sudo, the env file is yours

# Or say it up front
smoking-pi install --edition basic --yes                          # SmokePing + YAML config
smoking-pi install --edition standard --yes                       # + web admin, PostgreSQL, REST API
smoking-pi install --edition pro --database clickhouse --yes      # Pro with ClickHouse instead of InfluxDB
```

From a clone the images are built locally rather than pulled (on a release tag, that release's are pulled), and `link` makes `smoking-pi` a command in every directory (a link to the checkout's `cli/smoking-pi` in `/usr/local/bin`, or `~/.local/bin` without a passwordless sudo). A clone set up before that: `./cli/smoking-pi link` once, or the next `upgrade` does it; a link made before v2.28.0 to the old `packaging/smoking-pi` keeps working and is repointed the same way.

**macOS, untested** (no Mac has run it yet — the formula exists, `Formula/smoking-pi.rb`; Docker Desktop required, and Pro's host-network measurements see Docker's Linux VM, not the Mac):

```bash
brew tap estcarisimo/smoking-pi https://github.com/estcarisimo/smoking-pi
brew install smoking-pi
smoking-pi install
```

`sudo smoking-pi upgrade` after every `apt upgrade` pulls that release's images; `backup`, `restore`, `purge`, `passwords`, `doctor` are the rest of the lifecycle (all under `sudo` when packaged — `/etc/smoking-pi` is root-only, which is where the secrets are) ([docs/packaging.md](docs/packaging.md#the-command)). The `.deb` is also attached to every [GitHub release](https://github.com/estcarisimo/smoking-pi/releases) for a one-off `apt install ./smoking-pi_<version>_all.deb`.

> `.env` files (from a clone) and `/etc/smoking-pi/env` (packaged) hold real secrets; never commit or share them.

### System Requirements

- Docker Engine with the Compose v2 plugin
- A Raspberry Pi 4/5 (ARM64) or any x86-64 Linux host. Pro with Grafana + InfluxDB is comfortable on a Pi 5 with 4 GB
- Outbound ICMP (the whole point) and, for the optional integrations, outbound HTTPS

### Choose Your Edition

| Edition | Perfect for | What you get | Setup time |
|---|---|---|---|
| 🟢 **[Basic](editions/basic/)** | Home users, one box | LinuxServer.io SmokePing, targets in a YAML file, classic web UI, RRD storage | 2 min |
| 🟡 **[Standard](editions/standard/)** | Small teams | + web admin with login, PostgreSQL as the source of truth, REST API, bulk target management | 5 min |
| 🔴 **[Pro](editions/pro/)** | Everything | + Grafana dashboards, InfluxDB or ClickHouse, IPv6 + DNS probes, alerting, MCP server, doctor | 10 min |

Upgrade path is `Basic → Standard → Pro`: each edition keeps its own volumes, so moving up is a fresh `smoking-pi install --edition …` (see [docs/getting-started.md](docs/getting-started.md)).

## 📖 Usage

### Basic Usage

From any directory (`sudo` first when installed by the package):

```bash
smoking-pi                               # what is installed, whether it runs, where to open it
smoking-pi --help                        # every command
smoking-pi passwords                     # URLs, usernames, health checks
smoking-pi passwords --show-secrets      # ...and the secret values themselves

# Container lifecycle
smoking-pi status
smoking-pi logs grafana
smoking-pi restart

# Settings, by name (the env file is the command's to edit)
smoking-pi config list
sudo smoking-pi config set TZ Europe/London
```

### Managing Targets

- **Basic**: edit `config/targets.yaml` and restart — it is validated on startup
- **Standard / Pro**: the web admin at `http://<host>:8080` (targets, sources, countries, bulk operations), or the config-manager REST API on `127.0.0.1:5000` with a bearer token. PostgreSQL is the source of truth; the YAML files are import/export only

```bash
# REST API, from the host.
TOKEN=$(sudo smoking-pi config get CONFIG_API_TOKEN --show-secrets)
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:5000/targets
curl -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:5000/generate
```

### Ask Your Network How It's Doing

Pro ships an MCP server and a ready-made agent skill, so *"how was the week?"* is answered from recorded history rather than a live probe:

```bash
sudo smoking-pi enable mcp        # the MCP server, kept across every later up/down
sudo smoking-pi connect claude    # a remote assistant: URL, pairing code, steps (or chatgpt, grok, cursor…)
sudo smoking-pi openclaw          # an OpenClaw gateway on this machine: token, registration, skill
```

Tools: `diagnose_loss` (what each loss episode was, with evidence and confidence), `get_latency_stats`, `get_loss_events`, `get_microcut_stats`, `system_status`, `get_chart` (a PNG, on request only), `mute_alerts` / `ack_incident`, and target management. Once `PUBLIC_BASE_HOST` (and optionally `TUNNEL_BASE_HOST`) is set, every answer carries deep links into the Grafana view for that target and window; until then, answers are numbers only, on purpose. See [docs/mcp-server.md](docs/mcp-server.md) and [docs/openclaw-integration.md](docs/openclaw-integration.md).

### Alerts

```bash
# Turns on the alerter and says where alerts go; --test sends one to prove it
sudo smoking-pi alerts --telegram --test     # or --openclaw, --webhook; see docs/alerting.md
```

Rules: target down, high loss, CPE microcut bursts, exporter stale. The rules' findings are folded into one episode per physical fact, classified (*your line*, *your provider, beyond the modem*, *this Pi's radio*) and pushed only when material: the Internet down, a broad lasting degradation, their end, the monitor blind for 15 min. One site's loss, short line cuts and the watchdog's quick fixes are recorded, not sent. A weekly summary, sent only when the week had something worth telling, says what it added up to; a dead man's switch says when the monitor itself goes silent. Muting is done by asking the assistant, capped at 24 h, and read back to you. See [docs/alerting.md](docs/alerting.md).

### Several Pis: Fleet

On Pro, several Smoking Pis (yours or your organization's, in one house or in many) can report to one of them, the *lead*. The lead's Grafana gets a **Fleet** folder: every probe on one page, one destination compared across probes, and each probe's own Overview and Target Detail. Each probe keeps measuring on its own, with its own Grafana and full history; Fleet never touches that, and a Pi that never joins a fleet runs exactly as before.

```bash
sudo smoking-pi fleet init                    # on the lead: create the fleet
sudo smoking-pi fleet token --name Cabin      # on the lead: a one-time join string (15 minutes)
sudo smoking-pi fleet join                    # on the probe: paste it when asked
sudo smoking-pi fleet nodes                   # on the lead: every probe and where it stands
```

<div align="center">
  <img src="docs/img/fleet-nodes.png" alt="Fleet – Nodes on a lead: every probe's state, last report, data, latency and loss" width="720"/>
</div>

The lead measures too, by default. A **dedicated lead** stores the fleet and shows its views and measures nothing: any Linux machine with Docker (arm64 or amd64, a small server or a VM), installed as Pro and then given the role with `sudo smoking-pi role lead --stop-measuring`, before `fleet init`. See [A dedicated lead](docs/fleet.md#a-dedicated-lead).

A probe can also keep no database of its own (`sudo smoking-pi role probe --no-store`): it measures and sends everything to its lead through a spool, and its lead keeps the history and alerts for it. See [A probe with no store](docs/probe-no-store.md).

The probes connect to the lead on one port (8443), over mutual TLS, and each can write only its own data there. The lead keeps every probe's copy forever unless you set a limit. Fleet is built but **not released yet**, and not yet tried across two physical sites: the [Fleet guide](docs/fleet.md) says what was tested, and covers requirements, joining, the views, leaving, retention and troubleshooting; the [Fleet reference](docs/fleet-reference.md) has the protocol.

### Remote Access

```bash
# Temporary public URLs, no account needed (*.trycloudflare.com)
sudo smoking-pi tunnel start
sudo smoking-pi tunnel            # the current URLs
sudo smoking-pi tunnel stop

# For assistants: the MCP server through Tailscale Funnel
sudo smoking-pi connect --tailscale

# Permanent tunnel with your own Cloudflare account and domain
(cd shared/cloudflare-tunnel && cp .env.template .env)   # then add CLOUDFLARE_TUNNEL_TOKEN
(cd shared/cloudflare-tunnel && docker compose up -d)
```

Anything you put a tunnel in front of should have authentication in front of the tunnel — see [SECURITY.md](SECURITY.md). Guides: [quick tunnels](docs/quick-tunnels.md), [permanent tunnels](docs/cloudflare-tunnel-setup.md).

### 🐳 Docker Usage

Everything is Compose, run by `smoking-pi`. Optional services are behind profiles so the default stack stays small; `smoking-pi enable NAME` / `disable NAME` records them in `COMPOSE_PROFILES`, so every later `up` and `down` keeps them (a profile given only on a `docker compose` command line is forgotten by the next one):

| Profile | Adds | Needs |
|---|---|---|
| `influxdb` *(the default backend)* | InfluxDB 2.x + the RRD→Influx exporter | — |
| `clickhouse` | ClickHouse + its exporter and dashboards (`-f docker-compose.clickhouse.yml`) | see [docs/clickhouse.md](docs/clickhouse.md) |
| `alerts` | The alerting engine and weekly summary | `smoking-pi alerts …` (where they go) |
| `mcp` | MCP server on `127.0.0.1:8090` | `smoking-pi enable mcp`, then `connect` or `openclaw` |
| `inference` | Experimental congestion and degradation detectors | `smoking-pi enable inference`; see [docs/inference.md](docs/inference.md) |
| `pathmeter` | Experimental hourly traceroute to every destination, on Target Detail | `smoking-pi enable pathmeter`; see [docs/path.md](docs/path.md) |
| `fleet`, `fleet-lead` | Unreleased: the Fleet node agent and lead (several Pis reporting to one). The lead's Grafana gets a **Fleet** folder (every node, one destination compared across nodes, each node's Overview and Target Detail) | `smoking-pi fleet init` / `fleet join`, never by hand; see [docs/fleet.md](docs/fleet.md) |
| `dns` | DNS observer (AdGuard Home) on port 53, for the router to forward the house's DNS to | `smoking-pi dns enable`; see [docs/dns-observer.md](docs/dns-observer.md) |

```bash
smoking-pi enable                 # which optional services are on
sudo smoking-pi enable alerts mcp # records them and starts them
sudo smoking-pi up                # the whole stack, ClickHouse overlay and profiles included
sudo smoking-pi upgrade           # after a new package or checkout: pull or rebuild, recreate, remove old images, doctor
```

Working on the code from a clone, rebuilding one service by hand is still
`docker compose build <service> && docker compose up -d <service>` from
`editions/pro` (see [CONTRIBUTING.md](CONTRIBUTING.md)).

## 🔧 Configuration

### Environment Variables

`smoking-pi install` writes the env file (`editions/<edition>/.env` from a clone, `/etc/smoking-pi/env` packaged) from `.env.template`, and `smoking-pi config list | get | set` reads and changes it by name; every secret in the template ships empty (non-secret defaults such as `TZ=UTC` and `INFLUX_ORG=smokeping` are filled in) and each key is documented inline. The ones you are most likely to touch:

| Variable | Purpose |
|---|---|
| `TZ` | Timezone for the stack and for chart axes |
| `CONFIG_API_TOKEN`, `MCP_API_TOKEN` | Bearer tokens for the config-manager API and the MCP server |
| `WEB_ADMIN_USERNAME`, `WEB_ADMIN_PASSWORD_HASH` | Web admin login |
| `PUBLIC_BASE_HOST`, `TUNNEL_BASE_HOST` | Where readers reach Grafana/web-admin; enables deep links (at home / from anywhere) |
| `NOTIFY_MODE`, `TELEGRAM_*`, `OPENCLAW_*`, `ALERT_WEBHOOK_URL` | Alert delivery |
| `CHART_THEME` | The theme of the charts `get_chart` sends |
| `IPV6_MODE` | `auto` (gate on real global IPv6), `force`, or `off` |
| `ANTHROPIC_API_KEY` | The web-admin assistant |

### Configuration Files

- **Basic**: `editions/basic/config/targets.yaml` is the whole configuration
- **Standard / Pro**: `editions/<edition>/config-manager/config/{targets,probes,sources}.yaml` (seeded from `shared/modules/config-manager/templates/` on first start; untracked; relocatable with `SMOKING_PI_CONFIG_DIR`, see `docs/packaging.md`) seed PostgreSQL on first start and serve as import/export afterwards — targets, probe definitions, and the top-sites sources (Tranco, CrUX, Cloudflare Radar) used to pick targets by country
- Generated SmokePing `Targets` / `Probes` are written by config-manager (a host directory in Pro, a named volume in Standard) and mounted into the SmokePing container; do not edit them by hand
- Grafana dashboards are provisioned from `shared/modules/grafana/provisioning/` — separate sets for InfluxDB and ClickHouse

## 🏗️ Architecture

Each edition is a Compose file that assembles services from `shared/modules/`; containers never import across each other, and the few pieces two containers share live in `shared/modules/common/`.

**[The architecture diagram](https://estcarisimo.github.io/smoking-pi/architecture/)** shows every container, what it reads and writes, and which Compose profile turns it on ([source](docs/architecture.md)).

```text
smoking-pi/
├── cli/                       # the smoking-pi command: entry + lib/<area>.sh + tests
├── editions/
│   ├── basic/                 # SmokePing + YAML
│   ├── standard/              # + config-manager, web-admin, PostgreSQL
│   └── pro/                   # + Grafana, InfluxDB/ClickHouse, alerter, MCP, AI, doctor
├── shared/
│   ├── modules/
│   │   ├── smokeping/         # LinuxServer.io SmokePing image, exporter hooks
│   │   ├── config-manager/    # Flask API: YAML ↔ PostgreSQL ↔ generated SmokePing config
│   │   ├── web-admin/         # Flask UI: targets, sources, countries, AI assistant
│   │   ├── grafana/           # Custom image with provisioned dashboards
│   │   ├── smokeping-exporters/  # RRD → InfluxDB / ClickHouse, CPE microcut detector, Wi-Fi link collector
│   │   ├── alerter/           # Rules → episodes → push policy, weekly summary, delivery
│   │   ├── mcp-server/        # MCP tools over the config API and InfluxDB
│   │   ├── dns-observer/      # AdGuard Home + the DNS wizard: what the house resolves
│   │   ├── mdns/              # answers for smoking-pi.local on the LAN (multicast DNS)
│   │   ├── netmeter/          # uplink traffic per service: counter-only nftables table (Pro)
│   │   ├── inference/         # experimental: persistent congestion (Jitterbug) and loss degradation (Pro)
│   │   ├── pathmeter/         # experimental: Paris traceroute to every destination, hourly (Pro)
│   │   ├── fleet/             # in progress: Fleet node agent and lead, and their protocol (Pro)
│   │   ├── doctor/            # Static + live instrumentation checks
│   │   └── common/            # Flux helpers, chart renderer, deep links, mutes, OpenClaw client, AS lookup
│   ├── scripts/               # helpers the command and setup.sh run; skill build/install (maintainers)
│   └── cloudflare-tunnel/     # permanent tunnel Compose
├── packaging/                 # .deb, apt repository, Homebrew, systemd unit, release checks
├── docs/                      # the documentation site (mkdocs.yml): probes, alerting, MCP, tunnels, doctor, upgrades
└── examples/openclaw/         # the agent skill
```

**Data flow (Pro):** YAML → config-manager bootstraps PostgreSQL → generates SmokePing `Targets`/`Probes` → SmokePing writes RRDs → exporters push to InfluxDB/ClickHouse → Grafana, the alerter and the MCP server read the time series. Standard stops at the RRDs (SmokePing's own graphs); Basic converts the YAML straight to SmokePing config.

## 🧪 Development

### Setup Development Environment

```bash
git clone https://github.com/estcarisimo/smoking-pi.git
cd smoking-pi

# Each module is its own package; use uv or a venv per module
cd shared/modules/config-manager
uv sync            # or: python -m venv .venv && pip install -e ".[dev]"
```

### Running Tests

Every module with a `tests/` directory is discovered by CI. Tests mock the network, the database and Docker; none needs a running stack.

```bash
for m in alerter mcp-server web-admin config-manager doctor smokeping-exporters dns-observer mdns netmeter inference pathmeter fleet; do
  (cd shared/modules/$m && pytest tests/ -q)
done
```

### Code Quality

```bash
# Lint (CI enforces the critical rules; modules configure ruff fully)
ruff check shared/modules editions

# The doctor: dashboards, exporters and compose defaults agree with each other
PYTHONPATH=shared/modules/doctor python -m doctor --repo-root . --verbose
# ...and against the running stack, from an edition directory
PYTHONPATH=../../shared/modules/doctor python -m doctor --repo-root ../.. --live
```

CI runs ruff, shell syntax, Compose config for every edition, Docker builds, the doctor, and module tests on Python 3.14; CodeQL runs on every PR through GitHub's default code-scanning setup rather than from the workflow file. Every change goes branch → PR → green CI → merge → deploy → smoke test; the [CHANGELOG](CHANGELOG.md) records the why, not just the what.

## 📊 Example Output

A SmokePing graph of ten days on a home line, as served by the Basic edition — the "smoke" is the spread of the individual pings around the median:

<div align="center">
  <img src="img/minimal.jpeg" alt="SmokePing graph: ten days of latency and loss" width="720"/>
</div>

An alert as it arrives in chat (Pro, `alerts` profile):

```text
🟡 warning — UBA
🌐 Not you — 12 of 16 destinations affected but your local link is clean
UBA: mean loss 22.5% over 15m
graph · per-ping · peers · edit · 🌐 anywhere
[chart attached]
```

And the answer to *"send me a picture of the gateway for the last week"* is a PNG: median latency with the spread of individual pings shaded, loss underneath on a fixed 0–100 axis, local time, and a footer naming the source — delivered into the chat so it can be forwarded to a friend or the ISP.

## 🤝 Contributing

Contributions are welcome. Please see the [Contributing Guidelines](CONTRIBUTING.md)
for setup instructions, the development workflow, and what to include in a bug report.
The workflow this repository follows for every change:

1. Fork the repository
2. Create a feature branch (`git checkout -b feat/amazing-feature`)
3. Add or update tests next to the module you changed
4. Commit with a message that says why (`git commit -m 'feat: add amazing feature'`)
5. Push to the branch and open a Pull Request — CI must be green

### Project documentation

Everything under `docs/` is published at **[estcarisimo.github.io/smoking-pi](https://estcarisimo.github.io/smoking-pi/)** (MkDocs, built in CI, deployed from `main`). Agents start from **[llms.txt](https://estcarisimo.github.io/smoking-pi/llms.txt)**.

| Document | Contents |
| --- | --- |
| [docs/getting-started.md](docs/getting-started.md) | Bare Pi to a measuring stack in seven steps: requirements, install, verification, troubleshooting |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development setup, workflow, PR expectations, the load-bearing oddities |
| [CHANGELOG.md](CHANGELOG.md) | Release history, with the reasoning behind each change |
| [AGENTS.md](AGENTS.md) | Guidance for AI coding agents working in this repo |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | Community standards |
| [SECURITY.md](SECURITY.md) | Vulnerability reporting, scope, and what this stack assumes about your network |
| [docs/alerting.md](docs/alerting.md) | Rules, episodes and the push policy, materiality, quiet hours, the weekly summary, muting, delivery |
| [docs/mcp-server.md](docs/mcp-server.md) | MCP tools, deep links, on-request charts |
| [docs/external-agents.md](docs/external-agents.md) | Optional read-only incident feed, private alerts, and an example journal workflow |
| [docs/openclaw-integration.md](docs/openclaw-integration.md) | Registering the MCP server and installing the skill for a chat assistant |
| [docs/remote-openclaw.md](docs/remote-openclaw.md) | OpenClaw on another machine: SSH tunnel, Tailscale/WireGuard, or Cloudflare Access — ranked by exposure |
| [docs/wifi.md](docs/wifi.md) | Wi-Fi uplink stats: what is recorded, from where, and how to query it |
| [docs/measurement-budget.md](docs/measurement-budget.md) | What the configured measurements cost (samples/h, MB/day per probe) against a ceiling: `smoking-pi budget`; what the Pi really sent and received per day, week and month: `smoking-pi traffic` |
| [docs/http-probes.md](docs/http-probes.md) | HTTP/1.1 vs 2 vs 3 fetch time and TCP handshake probes: how the version is enforced, where the data lands |
| [docs/cpe-last-mile.md](docs/cpe-last-mile.md) | Reading the physical last mile (optical/DSL/DOCSIS levels) from the CPE: what the gateway exposes, why it is parked |
| [docs/doctor.md](docs/doctor.md) | The instrumentation doctor: static and live checks |
| [docs/clickhouse.md](docs/clickhouse.md) | Running Pro on ClickHouse, and its traps |
| [docs/ipv6-gating.md](docs/ipv6-gating.md) | Why IPv6 targets disappear when there is no global IPv6 |
| [docs/web-assistant.md](docs/web-assistant.md) | The web admin's assistant chat |
| [docs/upgrades.md](docs/upgrades.md) | Upgrading between versions |
| [docs/fleet.md](docs/fleet.md) · [docs/fleet-reference.md](docs/fleet-reference.md) | Fleet: several Pis shown together on one, the lead (the guide); and its protocol, data path and internals (the reference) |
| [docs/packaging.md](docs/packaging.md) | The package: the layout, the published images, the apt repository, the supported hosts, the lifecycle |
| [docs/release-acceptance.md](docs/release-acceptance.md) | The checklist every release goes through on the reference Raspberry Pi |
| [docs/quick-tunnels.md](docs/quick-tunnels.md) · [docs/cloudflare-tunnel-setup.md](docs/cloudflare-tunnel-setup.md) | Remote access: temporary tunnels without an account, permanent ones with yours |
| [docs/maintenance.md](docs/maintenance.md) | Stuck containers, volumes, cleanup — what the `smoking-pi` command does not handle, and the raw Docker behind it |
| [editions/basic](editions/basic/README.md) · [standard](editions/standard/README.md) · [pro](editions/pro/README.md) | Per-edition guides |

### Getting Help

- 📖 **Documentation**: the per-edition READMEs and `docs/`
- 🐛 **Issues**: GitHub Issues for bug reports
- 💬 **Discussions**: GitHub Discussions for questions
- 🔒 **Security**: privately, as described in [SECURITY.md](SECURITY.md) — never in a public issue

## 📄 License

This project is licensed under the MIT License — see the [LICENSE](LICENSE) file for details.

## 🔗 Related Resources

- [SmokePing](https://oss.oetiker.ch/smokeping/) — the measurement engine, by Tobi Oetiker
- [LinuxServer.io SmokePing image](https://docs.linuxserver.io/images/docker-smokeping/) — the container the Basic edition and the Pro probes run on
- [Netflix Open Connect](https://openconnect.netflix.com/) — the CDN whose appliances the `netflix_oca` category tracks
- [Netflix OCA Locator](https://github.com/estcarisimo/Netflix-OCA-Servers-Locator) — the sibling project that discovers those appliances
- [Model Context Protocol](https://modelcontextprotocol.io/) — what the assistant integration speaks
- [Grafana](https://grafana.com/) · [InfluxDB](https://www.influxdata.com/) · [ClickHouse](https://clickhouse.com/)

## 🙏 Acknowledgements

- **Tobi Oetiker** for SmokePing and RRDtool, which still draw the best latency graph there is
- **LinuxServer.io** for a SmokePing image that is maintained
- **Tranco, the Chrome UX Report and Cloudflare Radar** for the top-sites lists that seed per-country targets
- **The Grafana, InfluxDB and ClickHouse communities** for the storage and the pictures
- **[AdGuard Home](https://github.com/AdguardTeam/AdGuardHome), its maintainers and contributors**: the DNS observer is built on their server (GPL-3.0), run unmodified with filtering off

---

<div align="center">
  <b>Start with Basic, grow to Pro.</b><br>
  Continuous, honest network monitoring for everyone.
</div>
