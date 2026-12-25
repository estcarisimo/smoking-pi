# Permanent Cloudflare tunnels

A named Cloudflare tunnel gives the Pi's web pages fixed `https` addresses on
your own domain, and lets Cloudflare Access ask for a login in front of
them. You need a Cloudflare account and a domain whose DNS Cloudflare
manages. For a quick look without an account, use
[quick tunnels](quick-tunnels.md) instead.

!!! danger "Every hostname you add is on the Internet"
    SmokePing's page has no login in any edition, and the web admin and
    Grafana have only their own. Put a Cloudflare Access application in front
    of every hostname before you share it
    ([Security policy](https://github.com/estcarisimo/smoking-pi/blob/main/SECURITY.md#what-this-project-assumes-about-your-deployment)).

## 1. Create the tunnel

In the [Zero Trust dashboard](https://one.dash.cloudflare.com/), go to
**Networks** > **Tunnels** and select **Create a tunnel**. Choose
**Cloudflared**, name the tunnel, and save it. The next screen shows an
install command that ends in `--token`. Copy the token: the long string that
starts with `ey`.

## 2. Start the connector on the Pi

The connector is `shared/cloudflare-tunnel/docker-compose.yml`: one
`cloudflared` container named `smokeping-tunnel`, on a Docker network also
named `smokeping-tunnel`. On a package install the directory is
`/opt/smoking-pi/shared/cloudflare-tunnel`; from a clone it is in the
checkout.

```bash
cd /opt/smoking-pi/shared/cloudflare-tunnel
sudo cp .env.template .env
sudo nano .env                      # CLOUDFLARE_TUNNEL_TOKEN=<the token>
sudo docker network create smokeping-tunnel
sudo docker compose up -d
```

`.env` holds the token, which is a secret: anyone with it can run your
tunnel.

Then attach the connector to the stack's network, so it reaches the pages by
service name. With the default project names:

| Edition | Network to attach |
| --- | --- |
| Basic | `basic_smokeping-net` |
| Standard | `standard_smokeping-net` |
| Pro | `pro_default` |

```bash
sudo docker network connect pro_default smokeping-tunnel
```

`docker network ls --filter label=com.docker.compose.project=pro` shows the
real name if your project is named differently. Attach again whenever the
connector's container is recreated.

## 3. Add the public hostnames

In the tunnel's **Public Hostname** tab, add one hostname per page. The
service is the address as the connector sees it on the stack's network:

| Page | Edition | Service |
| --- | --- | --- |
| SmokePing | Basic, Standard | `http://smokeping:80` |
| Web admin | Standard, Pro | `http://web-admin:8080` |
| Grafana | Pro | `http://grafana:3000` |

Pro's SmokePing runs on the host network, so the connector cannot reach it by
name. Grafana shows the same measurements.

Then add an Access application for each hostname under **Access** >
**Applications** > **Self-hosted**, with a policy that allows only your own
email addresses.

## 4. Put the addresses in alerts and answers

Links in alerts and assistant answers can use the tunnel. With one hostname
per page:

```bash
sudo smoking-pi config set GRAFANA_TUNNEL_URL https://grafana.example.com
sudo smoking-pi config set WEB_ADMIN_TUNNEL_URL https://admin.example.com
```

With one hostname that routes every page, use
`sudo smoking-pi links --tunnel https://smokingpi.example.com`. Include the
scheme: a bare host gets `http://` and a port, which no tunnel answers.
`smoking-pi links` shows what is set. The two tiers of links, at home and
from anywhere, are explained in [MCP server](mcp-server.md), *Deep links*.

Do not give an assistant a tunnel address. `sudo smoking-pi connect
--tailscale` publishes only the MCP server, behind its own sign-in
([Connecting any assistant](remote-connector.md)).

## When it does not work

- The connector exits or never connects: read `docker logs smokeping-tunnel`.
  An invalid token means the token was cut short; copy it again. The Pi
  needs outbound HTTPS (port 443).
- A hostname answers 502: the service address is wrong, or the connector is
  not attached to the stack's network (`docker network inspect pro_default`).
  Check that the page answers on the Pi first (`sudo smoking-pi url`).
- `smoking-pi down` reports that the network has active endpoints: the
  connector is still attached. Run
  `sudo docker network disconnect pro_default smokeping-tunnel`, then `down`
  again, and attach it after the next `up`.

To stop the tunnel, run `sudo docker compose down` in the same directory.
[Cloudflare's tunnel documentation](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)
covers everything else: routing, Access policies and logs.
