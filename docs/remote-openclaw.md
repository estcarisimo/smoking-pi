# OpenClaw on another machine

Use this page when the Pi measures and OpenClaw runs somewhere else: a
desktop, a VPS, or a second Pi. The MCP server listens on `127.0.0.1:8090` and
the OpenClaw gateway on `127.0.0.1:18789`, and neither is reachable from
another machine. Keep it that way. Connect the two loopbacks with a tunnel or
a private network, so that nothing new listens on a public address. Then
[OpenClaw integration](openclaw-integration.md) applies unchanged.

The options go from least exposed to most.

## What crosses the wire

| Direction | From | To | Port | Bearer token |
| --- | --- | --- | --- | --- |
| OpenClaw to the Pi | The gateway's MCP client | `mcp-server`, `POST /mcp` | 8090 | `MCP_API_TOKEN` |
| The Pi to OpenClaw | The alerter, and `get_chart(deliver=true)` | The gateway, `POST /tools/invoke` | 18789 | `OPENCLAW_GATEWAY_TOKEN` |
| The Pi to OpenClaw, agent push | The alerter | The gateway, `POST /hooks/agent` | 18789 | `OPENCLAW_HOOKS_TOKEN` |

All three are plain HTTP with a bearer token, so they ride any TCP tunnel.
Both services on the Pi run on the host network, so "the Pi's loopback" is the
host's `127.0.0.1`, where an SSH `-R` or a `cloudflared access` listener
lands. The [deep links](mcp-server.md#deep-links) in chat answers are a
separate matter: they must open for the person reading the chat.

## Option A: SSH tunnel (recommended)

One SSH session carries both directions. Nothing is installed, and both
sides are configured as if they shared a machine.

Run this on the **OpenClaw host**, which dials the Pi:

```bash
ssh -N \
  -L 8090:127.0.0.1:8090 \
  -R 18789:127.0.0.1:18789 \
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes \
  smokingpi@smoking-pi
```

- `-L 8090:…` makes the OpenClaw host's `127.0.0.1:8090` the Pi's MCP server.
  Register `http://127.0.0.1:8090/mcp` with OpenClaw as on one machine.
- `-R 18789:…` makes the Pi's `127.0.0.1:18789` the OpenClaw gateway, so
  `OPENCLAW_URL` on the Pi keeps its default, `http://127.0.0.1:18789`.
  sshd's default `GatewayPorts no` keeps that listener on loopback. Do not
  turn it on.
- `-N` runs no shell, only the forwards.

If only the Pi can reach the OpenClaw host, for example OpenClaw on a VPS and
the Pi behind a home NAT, run the mirror image on the **Pi**:

```bash
ssh -N \
  -R 8090:127.0.0.1:8090 \
  -L 18789:127.0.0.1:18789 \
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes \
  openclaw@openclaw-host
```

Either way, only one side needs an SSH port that the other can reach. If
that port is on the public Internet, a VPN (Option B) removes it.

### Lock the key down

Give the tunnel its own key that can do nothing but these two forwards. On
the side being dialed into, in `~/.ssh/authorized_keys`:

```text
restrict,port-forwarding,permitopen="127.0.0.1:8090",permitlisten="localhost:18789" ssh-ed25519 AAAA… openclaw-tunnel
```

`restrict` turns off everything (pty, agent and X11 forwarding, commands),
`port-forwarding` turns forwarding back on, and the two `permit*` entries
limit it to these ports. Swap the two port numbers when the Pi is the dialing
side. A dedicated user with `/usr/sbin/nologin` as its shell goes further.

Write `permitlisten` with `localhost`, not `127.0.0.1`. For an `-R` with no
bind address, ssh sends the name `localhost`, and sshd treats it as distinct
from `127.0.0.1` (`authorized_keys(5)`). With `127.0.0.1`, sshd refuses the
forward, and only `ExitOnForwardFailure` tells you.

### Keep it up

A tunnel that dies stops your alerts without a word.
`examples/openclaw/smoking-pi-tunnel.service` is a systemd unit that restarts
it forever. Install it as a user service on the dialing host:

```bash
mkdir -p ~/.config/systemd/user
cp examples/openclaw/smoking-pi-tunnel.service ~/.config/systemd/user/
systemctl --user edit smoking-pi-tunnel   # set the host and, if needed, the key path
systemctl --user enable --now smoking-pi-tunnel
loginctl enable-linger "$USER"            # keep user services running with no session open
```

### Verify

```bash
# On the OpenClaw host: the MCP server through the tunnel, and it demands the token
curl -s -o /dev/null -w '%{http_code}\n' -XPOST http://127.0.0.1:8090/mcp      # 401
openclaw mcp probe smokeping                                                   # lists the tools

# On the Pi: the gateway through the tunnel. Prints the alerter's delivery
# preflight ("… reachable, 'message' tool permitted", or why not) and sends a test
sudo smoking-pi alerts --openclaw --test
```

`get_chart(target, deliver=true)` asked from the chat is the end-to-end
check, because it uses both directions.

## Option B: a private network (Tailscale or WireGuard)

On a mesh VPN, neither machine accepts a connection from the Internet.
Tailscale opens no port. WireGuard opens one UDP port that ignores packets
without a valid key. The simplest choice is then Option A over the tailnet.
The two variants below skip SSH.

### B1: keep loopback, and let Tailscale Serve front it

On the Pi:

```bash
tailscale serve --bg --https=8443 8090
```

The MCP server is then `https://<pi-magicdns>:8443/mcp`, with a certificate
Tailscale manages, reachable only from the tailnet. The process still listens
on `127.0.0.1`. Register that URL with OpenClaw. On the OpenClaw host, set
`gateway.tailscale.mode: "serve"` in `openclaw.json` (OpenClaw's
[Tailscale page](https://docs.openclaw.ai/gateway/tailscale) covers it), and
point the Pi at it: `sudo smoking-pi config set OPENCLAW_URL https://<openclaw-magicdns>`.

### B2: bind to the tailnet address

This needs no Serve and no TLS, but the services then listen on an address other than loopback, and only the tailnet's ACL
keeps it private. On the Pi, give `MCP_HOST` the Pi's own tailnet IPv4
(`tailscale ip -4`), **never `0.0.0.0`**:

```bash
sudo smoking-pi config set MCP_HOST 100.x.y.z
```

That recreates the MCP server on that address. On the OpenClaw host, set
`gateway.bind: "tailnet"` with token auth, and on the Pi
`sudo smoking-pi config set OPENCLAW_URL http://<openclaw-tailnet-ip>:18789`.

Either way, write a tailnet ACL that lets these two nodes talk on these ports
and nothing else. A tailnet where every device reaches every port is a LAN
with extra steps.

Keep Tailscale's DNS off the Pi's resolver (`tailscale up --accept-dns=false`).
Docker copies the host's `/etc/resolv.conf` into a container when it creates
it, so a container made while MagicDNS was up keeps `100.100.100.100` after
Tailscale logs out, and stops resolving names. The SmokePing container has its
own resolvers (`SMOKEPING_DNS`, default `1.1.1.1`, then `8.8.8.8`). For the
others, `smoking-pi doctor --live` warns (`container-dns-fresh`).

## Option C: Cloudflare Tunnel with an Access service token

Use this when neither machine can reach the other and you would rather not
run a VPN. Both sides connect out to Cloudflare, and a request without a valid
service token never reaches the Pi. In exchange, each service gets a public
hostname, and Cloudflare terminates TLS: it sees your latency figures, target
names and alert text.

### The MCP server, published from the Pi

The [permanent tunnel guide](cloudflare-tunnel-setup.md) sets up `cloudflared` and
a named tunnel for Grafana and the web admin. Add an ingress rule for the MCP
server to the same tunnel:

```yaml
ingress:
  - hostname: mcp.example.com
    service: http://127.0.0.1:8090
  # …existing rules…
  - service: http_status:404
```

In Zero Trust, create a self-hosted Access application for `mcp.example.com`,
a service token, and a policy of type *Service Auth* that allows it. OpenClaw
sends the token as two headers next to the bearer:

```bash
openclaw mcp set smokeping '{
  "url": "https://mcp.example.com/mcp",
  "transport": "streamable-http",
  "headers": {
    "Authorization": "Bearer <your-mcp-token>",
    "CF-Access-Client-Id": "<service-token-id>",
    "CF-Access-Client-Secret": "<service-token-secret>"
  },
  "connectionTimeoutMs": 10000,
  "requestTimeoutMs": 30000
}'
```

Keep `MCP_API_TOKEN` set even with Access in front: two independent checks,
one of which you control entirely.

### The gateway, published from the OpenClaw host

The alerter sends only the bearer header, so it cannot present a service
token. Run `cloudflared` on the
Pi in client mode instead. It presents the token and puts the far gateway on
the Pi's loopback, where `OPENCLAW_URL` already points:

```bash
# On the OpenClaw host: tunnel ingress for the gateway, as a raw TCP service
#   - hostname: openclaw-gw.example.com
#     service: tcp://127.0.0.1:18789
# plus an Access application + service-token policy for that hostname.

# On the Pi:
TUNNEL_SERVICE_TOKEN_ID=<id> TUNNEL_SERVICE_TOKEN_SECRET=<secret> \
  cloudflared access tcp --hostname openclaw-gw.example.com --url 127.0.0.1:18789
```

That client needs the same keep-alive as the SSH tunnel. A user unit for it
is the SSH one with another `ExecStart`:

```ini
[Service]
Environment=TUNNEL_SERVICE_TOKEN_ID=<id>
Environment=TUNNEL_SERVICE_TOKEN_SECRET=<secret>
ExecStart=/usr/local/bin/cloudflared access tcp --hostname openclaw-gw.example.com --url 127.0.0.1:18789
Restart=always
RestartSec=10
[Install]
WantedBy=default.target
```

Put the token in the unit's drop-in with `systemctl --user edit`, not in a
file you might commit. OpenClaw's
[Cloudflare Access page](https://docs.openclaw.ai/gateway/cloudflare-access)
describes the same setup from its side, and says to keep
`gateway.bind: "loopback"` while you do it.

## What not to do

- **Forward 8090 or 18789 on your router.** The bearer token was designed to
  guard a loopback port from local processes, not a server that can add
  targets and restart SmokePing from the whole Internet.
- **`MCP_HOST=0.0.0.0`**, or `gateway.bind: "lan"` on a machine whose LAN you
  do not fully trust. `MCP_HOST` exists for B2 (a tailnet address) and
  nothing else.
- **Tailscale Funnel or a Cloudflare tunnel with no Access policy** for either
  service. That is a public port with a nicer name. Remote assistants that
  sign in with a pairing code are a different case: see
  [Connecting any assistant](remote-connector.md).
- **A reverse proxy with basic auth on a public IP.** It is one password
  away from being brute-forced, and adds the proxy's vulnerabilities.

## Which one

| | A: SSH tunnel | B: Tailscale or WireGuard | C: Cloudflare Access |
| --- | --- | --- | --- |
| Public listener | SSH on one side, only if that side is on the Internet | None, or one silent UDP port for WireGuard | None on your machines |
| Third party in the path | None | Tailscale coordinates; relays see only encrypted traffic | Cloudflare sees the traffic |
| Extra software | None | Tailscale or WireGuard on both | `cloudflared` on both, and a Cloudflare zone |
| Setup on the Pi | None | `tailscale serve` (B1) or `MCP_HOST` (B2) | An ingress rule and client-mode `cloudflared` |
| Fits | Same LAN, a VPN, or a VPS you can SSH to | Two homes, a roaming laptop, no port forwarding | Neither side reaches the other, and no VPN |

In every case, finish with the same checks: the `401` without a token,
`openclaw mcp probe`, the alerter's preflight line, and a delivered chart.
