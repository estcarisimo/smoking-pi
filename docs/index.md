# Smoking Pi

<div align="center" markdown>
<img src="img/logo.jpg" alt="Smoking Pi logo: a steaming raspberry pie" width="180"/>
</div>

Smoking Pi measures your internet connection all day, every day, from a
Raspberry Pi or any Linux machine with Docker. When something goes wrong, you
can see whether it was your Wi-Fi, your provider or the site, and you still
have the evidence months later.

**[Getting started](getting-started.md)** takes a bare Raspberry Pi to a stack
that is measuring in about 20 minutes.

![Grafana dashboard: three days of loss and latency by category, with the evening hours marked](img/connectivity-quality-window.png)

## Find your page

| You want to | Read |
| --- | --- |
| Install it | [Getting started](getting-started.md) |
| Get a message when the Internet fails | [Alerting](alerting.md) |
| Ask an assistant about your connection | [Connecting any assistant](remote-connector.md), [OpenClaw](openclaw-integration.md) |
| Understand one target's graphs | [One target, every layer](target-detail.md) |
| Know whether the Wi-Fi is to blame | [Wi-Fi uplink stats](wifi.md) |
| Measure the services your house uses | [DNS observer](dns-observer.md) |
| See what the measuring costs in traffic | [Measurement budget](measurement-budget.md) |
| Show several Pis on one | [Fleet](fleet.md) |
| Open it from outside the house | [Quick tunnels](quick-tunnels.md), [permanent tunnels](cloudflare-tunnel-setup.md) |
| Upgrade, back up or restore | [Upgrading](upgrades.md), [Packaging](packaging.md) |
| Find out why a graph is empty | [Instrumentation doctor](doctor.md) |
| See how the pieces fit | [Architecture](architecture.md) |
| Choose what runs on which machine | [Deployment modes](deployment-modes.md) |

## Three editions

| Edition | What you get |
| --- | --- |
| **Basic** | SmokePing, with its targets in a YAML file |
| **Standard** | Adds a web admin with a login, PostgreSQL and a REST API |
| **Pro** | Adds Grafana, a time-series database, Wi-Fi statistics, alerts, the MCP server and Fleet |

Pro is the default, and most of these pages are about it.

The code, the issues and the releases are on
[GitHub](https://github.com/estcarisimo/smoking-pi). The
[changelog](changelog.md) says why each change was made.
