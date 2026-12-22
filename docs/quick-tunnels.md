# Quick tunnels

A quick tunnel (Cloudflare's TryCloudflare) gives a web page on the Pi a
public `https://<random-words>.trycloudflare.com` address, with no Cloudflare
account, domain or configuration. It is for a quick look from outside the
house, or for showing someone the graphs. `smoking-pi tunnel` starts one
`cloudflared` container per page the edition serves: SmokePing on Basic,
plus the web admin on Standard, plus Grafana on Pro.

!!! danger "Anyone with a URL reaches the page"
    The tunnel has no authentication. Only the page's own login is in the
    way, and SmokePing's page has no login in any edition, so its URL shows
    your graphs and target list to whoever holds it. Share a URL only with
    people you would let onto your network, and stop the tunnels when you are
    done ([Security policy](https://github.com/estcarisimo/smoking-pi/blob/main/SECURITY.md#what-this-project-assumes-about-your-deployment)).

## Start, check, stop

```bash
sudo smoking-pi tunnel start      # asks first; --yes skips the question
sudo smoking-pi tunnel            # each page and its current URL
sudo smoking-pi tunnel stop       # removes every quick tunnel
```

From a clone, leave out `sudo`. `start` prints one line per page, for
example on Pro:

```text
  smokeping  https://brief-texts-matter-actively.trycloudflare.com
  webadmin   https://proud-dolls-buy-gently.trycloudflare.com
  grafana    https://quick-foxes-jump-highly.trycloudflare.com
```

The containers restart with Docker, so the tunnels survive a reboot and
`smoking-pi down`. They keep publishing until `smoking-pi tunnel stop`, and
each restart gets a new address; `smoking-pi tunnel` shows the current one.
A page that shows `no URL` has not reached Cloudflare yet: wait a few
seconds, or read `docker logs` on the container it names. The stack must be
up, and outbound HTTPS (port 443) must be open.

## The URLs change on every start

That makes them wrong for anything that keeps a link.

- Links in alerts and assistant answers can use them until the next start:
  `sudo smoking-pi config set GRAFANA_TUNNEL_URL https://….trycloudflare.com`,
  and the same for `WEB_ADMIN_TUNNEL_URL`. For links that last, set up a
  [permanent Cloudflare tunnel](cloudflare-tunnel-setup.md).
- Do not give an assistant a quick tunnel's address. Use
  `sudo smoking-pi connect --tailscale`, which publishes only the MCP server,
  behind its own sign-in, at an address that does not change
  ([Connecting any assistant](remote-connector.md)).

A permanent tunnel also lets you put Cloudflare Access in front of the pages,
which a quick tunnel cannot.
