# Architecture

This is the Pro edition. Basic runs only SmokePing and mdns. Standard adds
web-admin, config-manager and PostgreSQL.

The drawing is the usual install, with everything on one machine.
[Deployment modes](deployment-modes.md) draws the other ones, where one machine
measures and another stores and shows.

![Smoking Pi architecture: containers, what each reads and writes](img/architecture.svg)

Solid boxes always run. Dashed boxes run only when the
[Compose profile](https://docs.docker.com/compose/how-tos/profiles/) named on
them is on. The two `you` badges are the pages you open: web-admin on port 8080
and Grafana on port 3000.

## The paths through it

**Configuration.** You edit targets and probes in web-admin, which calls
config-manager's REST API. config-manager keeps them in PostgreSQL, writes
SmokePing's `Targets` and `Probes` files, and asks SmokePing to reload.

**Measurement.** SmokePing probes the targets over ICMP, TCP, HTTP/1.1, HTTP/2,
HTTP/3 and DNS, and writes one RRD file per target. Scripts in the same container
copy those files into the time-series database. They also measure what SmokePing
does not: cuts shorter than one SmokePing step, the provider's first hop, the
Wi-Fi link, and which public resolver answers.

**Reading and alerting.** Grafana, the alerter and the MCP server read InfluxDB.
With ClickHouse, only Grafana does, through its own dashboards. The alerter sends
to Telegram, OpenClaw or a webhook. The MCP server answers assistants.

**Grafana from outside.** `cloudflared` connects Grafana to a public name at
Cloudflare, where [Access](cloudflare-tunnel-setup.md) asks for a login. No port
is open for it.

**The house's DNS.** When the router forwards the house's DNS to the Pi, the
[DNS observer](dns-observer.md) resolves it and counts which services the house
uses. `smoking-pi dns adopt` turns the top ones into targets.

**Uplink traffic.** [netmeter](measurement-budget.md#by-service) counts the
uplink's bytes per service.

**Experimental detectors.** [inference](inference.md) reads latency and loss from
InfluxDB and writes back periods of congestion and degradation.
[pathmeter](path.md) traces the path to every target once an hour. Grafana draws
both on Target Detail.

**Several Pis.** On a probe, the [fleet](fleet.md) agent sends a copy of its
measurements to the lead. The lead's Grafana shows every probe
([Seeing the fleet](fleet.md#seeing-the-fleet)).

**The host.** [mdns](mdns.md) answers for `smoking-pi.local`. The `smoking-pi`
command runs all of it with Docker Compose, and the package adds a systemd unit
that starts it at boot.

The drawing leaves out three lines. The MCP server asks config-manager for
targets. It also shares the alert mutes with the alerter. web-admin's optional
chat calls the Anthropic API.

## Editing the drawing

The drawing comes from one spec,
[`tools/architecture/architecture.py`](https://github.com/estcarisimo/smoking-pi/blob/main/tools/architecture/architecture.py),
which writes both this SVG and
[`architecture.excalidraw`](https://github.com/estcarisimo/smoking-pi/blob/main/docs/architecture.excalidraw).
To sketch a change by hand, open the `.excalidraw` file at
[excalidraw.com](https://excalidraw.com) (menu, then *Open*). To change the
diagram for good, edit the spec and run:

```bash
python3 tools/architecture/architecture.py
```

Its tests fail when a Compose service or an exporter is missing from the
drawing, or when the committed drawings are older than the spec.

The same command writes the two drawings of
[Deployment modes](deployment-modes.md), as SVG only. Their tests also fail when
an arrow crosses a box or a label covers one.
