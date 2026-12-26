# MCP server

The MCP server lets an assistant read the Pi's measurements and manage its
targets. It is a Pro service, off until you turn it on. It reads the
config-manager API and InfluxDB, and its source is
`shared/modules/mcp-server/`.

```bash
sudo smoking-pi enable mcp
```

It then serves streamable HTTP at `http://127.0.0.1:8090/mcp`, on loopback
only. Connect an assistant:

- OpenClaw on the Pi: `sudo smoking-pi openclaw`
  ([OpenClaw integration](openclaw-integration.md)).
- OpenClaw on another machine: [OpenClaw on another machine](remote-openclaw.md).
- Claude, ChatGPT, Grok, Cursor, or any assistant that can add a remote MCP
  server: `sudo smoking-pi connect NAME`
  ([Connecting any assistant](remote-connector.md)). A remote assistant gets
  the read tools only. The tools marked *changes* below answer *read-only* to
  it, and `get_chart` does not post its picture.
- Claude Code on the Pi: [Claude Code on the Pi](#claude-code-on-the-pi).

## Tools

| Tool | What it answers |
|---|---|
| `list_targets(service_category)` | Every target: category, host, active state, `service` and `categories` ([taxonomy](taxonomy.md)) |
| `add_target(name, host, category, title, probe)` | *Changes.* Adds a target |
| `remove_target(name)` | *Changes.* Deletes a target |
| `toggle_target(name)` | *Changes.* Pauses or resumes a target |
| `apply_config()` | *Changes.* Regenerates the SmokePing config and restarts SmokePing |
| `system_status()` | Health of the services, the Wi-Fi, the uplink, the house's resolver, and the zone answers use |
| `get_latency_stats(target, hours)` | Median and p95 latency and mean loss per target: ICMP, DNS, HTTP and TCP |
| `diagnose_loss(hours)` | Each loss episode with its probable cause and the evidence, at most 168 h |
| `get_incident_history(days, include_probe_miss)` | Past incidents as `diagnose_loss` classified them, at most 365 days |
| `get_notification_history(days, kind)` | What the alerter told the user, from its ledger, at most 30 days |
| `get_incident_events(cursor)` | The optional [incident feed](external-agents.md) for a scheduled reader |
| `get_updates_since(since, include_non_material)` | What is new since a moment that the user was not told, at most 7 days |
| `get_weekly_summary(week)` | The weekly summary as data: `last` (default), `current`, or an ISO date |
| `get_loss_events(hours, min_loss_pct)` | Loss events and their shape: widespread runs and per-target episodes |
| `get_microcut_stats(hours)` | CPE microcuts as cuts with durations, and the gateway's loss floor |
| `get_wifi_stats(hours, interface)` | The host's own Wi-Fi: signal, bitrate, disconnects, roams |
| `get_chart(target, hours, with_peers, deliver)` | A PNG of one target, on request only ([below](#on-request-charts)) |
| `mute_alerts(target, rule, hours, reason)` | *Changes.* Stops sending alerts for a target or rule (`target="*"`: all), 2 h by default, at most 24 |
| `unmute_alerts(target, rule, all)` | *Changes.* Lifts a mute early, replaying nothing |
| `ack_incident(key, hours)` | *Changes.* Says nothing more about one open episode, or one signal |
| `list_alert_state()` | The open episode, the last day's episodes, active signals and mutes |

Each tool's description, which every client receives, lists the fields it
returns. A few rules are worth knowing before you ask:

- `get_loss_events` counts 1.5 lost pings' worth or more as an event, whatever the
  probe sends: 15% on ten pings, 30% on DNS's five. `min_loss_pct` sets a
  fixed percent instead. What each number means is in
  [Detection reliability](detection-reliability.md).
- An unknown `target` returns an error that lists the real names, and
  `get_latency_stats` adds a `did_you_mean`. The CPE gateway is discovered,
  not configured, so it is not a target: `get_chart` takes its IP as
  `get_microcut_stats` reports it.
- `get_incident_history` reads what the alerter stores once an incident is
  over, so the newest half hour is not there yet. `stored_from: null` means
  the `alerts` service has stored nothing yet.
- The mute and ack tools work whether or not the `alerts` profile runs. With
  the alerter stopped, a mute is recorded and takes effect when it starts.
  Incidents are still tracked while muted, and `ack_incident` takes its key
  (`episode:<id>`) from `list_alert_state()`. How muting can cost you an
  outage is in
  [Muting alerts without losing them](alerting.md#muting-alerts-without-losing-them).
- `get_incident_events` exists only with `MCP_INCIDENT_FEED=true`, and over
  HTTP only with authentication on.

## Heartbeats and the weekly

An assistant that speaks unprompted, like OpenClaw's
[heartbeat and weekly](openclaw-integration.md#heartbeat-and-weekly-through-the-agent),
asks two questions: what changed that the person was not told, and how was
the week.

`get_updates_since` reads only the alerter's state file and notification
ledger, never InfluxDB, so an hourly call is cheap. `since` is an ISO-8601
time or a span such as `90m`, `1h` or `2d`. Pass the previous answer's `as_of`
as the next `since`. Its `verdict` is one of three:

- `nothing_new`: say nothing.
- `material_pushed_already`: every material episode, pattern change or monitor
  blind span in the window was already pushed, held or queued. Do not repeat
  it.
- `worth_mentioning`: something the alerter did not push, with `reasons`.
  These are `pattern_change` (a recurring window appeared or went away),
  `non_material_cluster` (4 or more small episodes within an hour),
  `monitor_blind_unreported` (the monitor blind 15 minutes or more, with
  nothing pushed), and `material_unreported`.

A failed delivery counts as said, because the alerter's outbox retries it. No
readable alerter record is an error, never `nothing_new`.

`get_weekly_summary` reads and judges the week with the same code as the
alerter's weekly message (`common/weekly.py`). `has_material` says whether
that message is sent. Weeks start on `WEEKLY_DAY` (Monday by default). The
query takes a few seconds on a Pi, so a finished week is cached for 15
minutes.

Both answer in the zone of every alerter message: `DIGEST_TZ`, then `TZ`, then
UTC.

## On-request charts

`get_chart` is the only tool that returns a picture, and only when an
assistant calls it. An ordinary "how is my internet?" stays text. It is for
the moment a number is not enough, or for something to hand a person with no
login here, such as a housemate or the ISP.

It draws one target over 1 to 720 hours (default 24):

- The median latency is a line, with the spread of the individual pings
  shaded around it (min to max, and the inner quartiles), as SmokePing does.
- Packet loss is underneath, on an axis fixed at 0 to 100%.
- The axis is in local time, the last value is labeled, and a footer names
  the source and when it was drawn, because the image is meant to leave the
  chat.
- With `with_peers=true`, the target's same-category peers are faint lines.

![get_chart for one target over 24 hours: a congestion episode on the target while its peers stay flat](img/chart-on-request.png)

A congestion episode, drawn from made-up data by the real renderer
(`tools/chart-examples/render.py`): the median triples, the spread widens,
and loss crosses the threshold while the peers stay flat.

The PNG comes back as an MCP image block, with a JSON block that says what
was drawn and links to the same view in Grafana.

`deliver=true` also posts the file into the OpenClaw chat, through the
gateway the alerter uses and with the same `OPENCLAW_*` settings. OpenClaw's
agent can see an MCP image but cannot forward it, so the server hands the
file to the chat, and you forward it from there. The result says
`delivered: true`, or a `delivery_error` that says why not. The image is
returned either way.

The picture is a file you chose to send, not a public URL. Grafana snapshots
stay off, and nothing here publishes anything.

## Deep links

Tool answers can carry a `links` object that opens the target's own Grafana
dashboard, every layer measured for it ([Target Detail](target-detail.md)),
a side-by-side against its peers, and its web admin page:

```json
{"target": "Amazon", "median_ms": 21.4, "avg_loss_pct": 0.0,
 "links": {
   "graph": "http://192.168.1.10:3000/d/individual-pings-v1?var-target=Amazon&from=now-24h&to=now",
   "all_layers": "http://192.168.1.10:3000/d/target-detail-v1?var-target=Amazon&...",
   "compare_with_peers": "http://192.168.1.10:3000/d/side-by-side-v1?var-category=topsites&...",
   "edit": "http://192.168.1.10:8080/targets/?q=Amazon"}}
```

`get_microcut_stats` zooms each of its five worst windows to 15 minutes on
either side. `system_status` carries the entry points: `grafana_overview`,
`grafana_cpe_microcuts`, `grafana_wifi_link` and `web_admin_targets`.

Links are off until you say where the reader reaches the Pi. A LAN address, a
Tailscale name and a tunnel can all reach it, and a wrong guess looks right in
the chat and fails on the phone. With nothing set, the tools return numbers
and no links, and `system_status()` says so.

```bash
sudo smoking-pi links --lan auto                              # this machine's LAN address
sudo smoking-pi links --lan mdns                              # its .local name (smoking-pi.local)
sudo smoking-pi links --tunnel https://smokingpi.example.com  # from anywhere
sudo smoking-pi links --off                                   # no links
sudo smoking-pi links                                         # show where links point
```

`--lan auto` takes the address the local network sees, which is the source
of the default route, not the address an SSH session came in on. When the ports
listen on one address only (`smoking-pi fleet lead listen`), it takes that one.
For a tailnet address, the phone needs Tailscale. `--lan mdns` is refused there,
because the name leads to the local network. `--lan mdns`
stores the `.local` name the [mdns service](mdns.md) holds now, which
survives a new DHCP lease. After a name conflict that name is
`smoking-pi-2.local`, and `smoking-pi links` warns if the stored and held
names part ways. Only a device that resolves `.local` names can open such a
link, so check on the phone that reads the alerts. `--lan` also takes an
address, or `https://host` for a reverse proxy on the LAN, where no port is
added. `--tunnel` needs the scheme. The command writes `PUBLIC_BASE_HOST` or
`TUNNEL_BASE_HOST` and recreates the alerter and the MCP server.

Standard ports are added to a bare host: `:3000` for Grafana and `:8080` for
the web admin. An IPv6 address is bracketed for you, and `[2001:db8::5]:9999`
keeps its port. A link-local `fe80::` address is refused, because browsers
reject the zone id it needs. Pro's web admin listens on IPv4 only, so its
links do not open over IPv6. Grafana's do.

Where a proxy or tunnel hides the ports, set full URLs instead. Each one wins
over its base:

```bash
sudo smoking-pi config set GRAFANA_PUBLIC_URL https://grafana.example.com
sudo smoking-pi config set WEB_ADMIN_PUBLIC_URL https://admin.example.com
```

The dashboard UIDs in the links belong to the InfluxDB dashboards. Under
`TSDB_TYPE=clickhouse` the alerter leaves its links out, because each one
would open a Grafana 404.

### Two tiers: at home, and from anywhere

A LAN address is the better link at home and a dead one on cellular. Set
both, and every link comes twice, the second with a `_tunnel` suffix:

```bash
sudo smoking-pi links --lan 192.168.1.10 --tunnel https://smokingpi.example.com
```

```json
{"links": {
   "graph": "http://192.168.1.10:3000/d/individual-pings-v1?var-target=Amazon&...",
   "graph_tunnel": "https://smokingpi.example.com/d/individual-pings-v1?var-target=Amazon&...",
   "edit": "http://192.168.1.10:8080/targets/?q=Amazon",
   "edit_tunnel": "https://smokingpi.example.com/targets/?q=Amazon"}}
```

`system_status()` twins its entry points the same way, and
`GRAFANA_TUNNEL_URL` and `WEB_ADMIN_TUNNEL_URL` win over `TUNNEL_BASE_HOST`.

- With only a tunnel set, the tunnel is the primary link, with no twins.
- The same address in both tiers gives one link, not two.
- Quick tunnels expire. `smoking-pi tunnel start` gets a new
  `*.trycloudflare.com` name each time, so links to the old one 404. Use a
  named tunnel ([Permanent Cloudflare tunnels](cloudflare-tunnel-setup.md))
  for links that go into alerts. `smoking-pi tunnel` prints the current names.

### Re-timing a link

A link's window is the one part a consumer may rewrite, for example to link
an incident the agent recalls. It comes in two forms:

| Form | When | Example |
|---|---|---|
| Relative | a lookback in hours | `from=now-24h&to=now` |
| Absolute | an event time | `from=1788032400000&to=1788048900000` |

Absolute times are epoch milliseconds, 13 digits. A ten-digit seconds epoch
is read as milliseconds and lands in January 1970, and Grafana does not
complain.

## Settings

These live in the env file. `sudo smoking-pi config set KEY VALUE` changes one
and recreates the services that read it. The link settings have their own
command, above.

| Setting | Default | What it does |
|---|---|---|
| `MCP_PUBLIC_URL` | *(unset)* | The HTTPS address of a tunnel; turns on [remote sign-in](remote-connector.md) |
| `MCP_INCIDENT_FEED` | `false` | Offers `get_incident_events` ([incident feed](external-agents.md)) |
| `MCP_HOST` | `127.0.0.1` | Listen address; the only other value is a tailnet address ([remote OpenClaw](remote-openclaw.md)) |
| `DIGEST_TZ`, `WEEKLY_DAY` | *(unset)*, `mon` | The zone of answers and the start of a week; set with `smoking-pi alerts` |
| `OPENCLAW_URL`, `OPENCLAW_GATEWAY_TOKEN`, `OPENCLAW_CHANNEL`, `OPENCLAW_TO` | The alerter's | Where `get_chart(deliver=true)` posts ([Alerting](alerting.md)) |
| `CHART_THEME`, `CHART_MAX_BYTES` | `light`, `700000` | Chart rendering, shared with the alerter |

Install fixes `MCP_API_TOKEN`, `CONFIG_API_TOKEN` and the `INFLUX_*`
connection, and `config set` refuses them.
`sudo smoking-pi config get KEY --show-secrets` prints one. `MCP_API_TOKEN` is
the bearer token of the HTTP transport, and `smoking-pi openclaw` manages it.

The server runs on the host network, like the alerter, because the OpenClaw
gateway listens on the host's loopback only. `MCP_HOST` keeps the listener on
`127.0.0.1`, so nothing on the LAN can reach it.

Outside Compose, the server reads its own environment: `MCP_TRANSPORT`
(`stdio` by default, or `http`), `MCP_PORT` (`8090`), `CONFIG_API_URL`
(`http://config-manager:5000`) with `CONFIG_API_TOKEN`, and `INFLUX_URL`
(`http://influxdb:8086`), `INFLUX_TOKEN`, `INFLUX_ORG` and `INFLUX_BUCKET`
(both `smokeping`). **With `MCP_TRANSPORT=http`, set `MCP_HOST=127.0.0.1`
too: outside Compose the default is `0.0.0.0`.**

## Claude Code on the Pi

Point Claude Code at the running service, with the token:

```bash
claude mcp add --transport http smokeping http://127.0.0.1:8090/mcp \
  --header "Authorization: Bearer $(sudo smoking-pi config get MCP_API_TOKEN --show-secrets)"
```

Or run the server over stdio, which needs no token, because the caller starts
the process. Install it once, then register it with loopback URLs and the
InfluxDB token (`sudo smoking-pi config get INFLUX_TOKEN --show-secrets`):

```bash
cd ~/smoking-pi/shared/modules/mcp-server
python3 -m venv ~/.mcp-smokeping-venv
~/.mcp-smokeping-venv/bin/pip install .
claude mcp add smokeping \
  -e CONFIG_API_URL=http://localhost:5000 \
  -e INFLUX_URL=http://localhost:8086 \
  -e INFLUX_ORG=smokeping \
  -e INFLUX_BUCKET=smokeping \
  -e INFLUX_TOKEN=<your-influxdb-token> \
  -- ~/.mcp-smokeping-venv/bin/python3 ~/smoking-pi/shared/modules/mcp-server/main.py
```

Add `-e CONFIG_API_TOKEN=...` if the config-manager API has a token. Then ask
things like:

- "Were there microcuts last night?"
- "Which targets had the worst p95 latency in the last 6 hours?"
- "Add monitoring for 9.9.9.9, call it quad9, in the dns category."
- "Show me a chart of Cloudflare DNS for the last 24 hours."
- "Send me a picture of the gateway for the last week so I can forward it to
  the ISP." That is `get_chart(..., hours=168, deliver=true)`.

## Registry

`server.json` at the repository root describes this server for the MCP
Registry (`io.github.estcarisimo/smoking-pi`). It names the image
`ghcr.io/estcarisimo/smoking-pi/mcp-server:<version>`, whose label
`io.modelcontextprotocol.server.name` is the same string. `release.yml` is the
only publish: a `vX.Y.Z` tag pushes the image for both architectures, and
`:latest` moves only after the install tests pass. No workflow publishes
`server.json`. The maintainer puts it on a registry by hand, after the image
exists. On a release, bump its `version` and the tag in the package
`identifier` together with `CITATION.cff`.

A registry client runs the image over stdio (`MCP_TRANSPORT=stdio`, host
network, the config API and InfluxDB on loopback). Either way, the tools read
a Pro stack that is already running.

## Development

```bash
cd shared/modules/mcp-server
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q                       # unit tests, no network needed
.venv/bin/ruff check --select E9,F63,F7,F82 .
```
