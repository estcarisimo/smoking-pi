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

## Grafana on Pro, with one command

`smoking-pi tunnel enable` starts the connector, `cloudflared`, as a service of
the stack. It opens connections to Cloudflare on outbound port 7844 and
publishes no port. It works on a lead at home, on a rented server, and on a
single Pi. The connector starts only when the name already asks for Access's
login.

!!! note "Not yet run against Cloudflare"
    These commands have run against local servers that answer as Cloudflare
    does, and Grafana's sign-in against tokens signed with a test key.
    `cloud access` has run against a fake of Cloudflare's API. None of them has run
    against a real account. On your first run, look at the dashboard after each
    command.

### 1. Protect the name, then point it at Grafana

`smoking-pi cloud access apply` does this step from your own machine. You can also
do it [by hand](#by-hand).

#### Before the command

Four things stay manual, because an API token cannot do them or should not:

1. Have a domain whose DNS is at Cloudflare.
2. In Zero Trust, choose a team name. It is `TEAM` in
   `TEAM.cloudflareaccess.com`.
3. In Zero Trust, choose how people sign in, such as a one-time PIN by email.
4. Create an [API token](https://developers.cloudflare.com/fundamentals/api/get-started/create-token/)
   with these permissions and no others:

    | Scope | Permission |
    | --- | --- |
    | Account | Cloudflare Tunnel: Edit |
    | Account | Access: Apps and Policies: Edit |
    | Zone, only the domain of the name | DNS: Edit |

Then copy the **Account ID** and the **Zone ID** from the **API** section of the
domain's **Overview** page. They are not secrets.

Your machine needs `python3`, `curl` and OpenTofu, which the command can download
([Before you start](lead-on-hetzner.md#before-you-start)). The first run also
downloads Cloudflare's plugin for OpenTofu (39 MB).

#### With the command

```bash
smoking-pi cloud access apply grafana.example.com --team TEAM \
	--email you@example.com --account-id ACCOUNT_ID --zone-id ZONE_ID
```

The command asks for the API token and does not show it. A script can set
`CLOUDFLARE_API_TOKEN`. The command shows the plan, and asks you to type the name.
`cloud access plan` shows the same plan and changes nothing.

It creates these, in this order, so that the name never answers without the login:

1. A policy that lets in the addresses that you gave with `--email`, and nobody else.
   Repeat `--email` for each person.
2. The Access application for the whole name.
3. A tunnel.
4. The tunnel's route to `http://grafana:3000`. The connector refuses a request that
   does not carry a token of this application.
5. The DNS record.

Then it prints the commands of [step 2](#2-start-the-connector) and
[step 4](#4-sign-in-once), which run on the lead. The first one asks for the tunnel's
token. To copy it, open **Networking** > **Tunnels** in Cloudflare's dashboard, select
the tunnel, and use its **Tunnel token** card.

To let this command run both on the lead, add `--lead`:

```bash
smoking-pi cloud access apply grafana.example.com --lead USER@HOST
```

`ssh USER@HOST` and `sudo` on the lead must work without a password. On a lead that
`cloud apply` made, they do, and the user is `smokingpi`. The lead needs the package of the
Pro edition, in a release that has `tunnel sso`. The command checks this before it
changes anything at Cloudflare. Then it asks Cloudflare
for the tunnel's token, and sends it to the lead on SSH's standard input. The token is
in no argument and no file on your machine. If the command exits 4, the lead did not see
your team's login at the name, and says what it saw. For the login of another team, correct
`--team`. For no login, wait some minutes and run the command again.

The command remembers what you chose. Run it again to finish an interrupted run or
to change something. When you give `--email`, those addresses replace the whole list.

What it remembers and OpenTofu's state are in
`~/.local/state/smoking-pi/cloud-access/grafana.example.com`. They hold no token.

Before each plan, the command also asks Cloudflare what exists for the name. It shows what
this machine has no record of, and takes it over when you confirm. A run that was cut may
have left it, or another machine may have made it. So a second machine that you give the
same name takes the name over. Its list of addresses replaces the first one's, and its
`destroy` deletes what the first machine made.

If one of these things also serves something else, the command says so and changes nothing.
It looks at the tunnel's public hostnames and WARP routing, at the application's domains and
destinations, and at which applications use the policy. It does not look at the tunnel's
private network routes. If you added some, move them to another tunnel before `destroy`.

`apply` also refuses a name that has an A, AAAA or CNAME record to anything but its own
tunnel. `destroy` leaves such a record there and shows it, also when the command made the
record and somebody edited it. A CNAME to a tunnel that Cloudflare reports as deleted is
taken over.

If somebody deletes the tunnel in the dashboard, run `cloud access apply` again. It
creates another one, and the lead needs the new token.

#### By hand

Do this at Cloudflare, in this order. The menu names may differ.

1. In Zero Trust, choose a team name. It is `TEAM` in
   `TEAM.cloudflareaccess.com`.
2. Under **Access**, create a self-hosted application for
   `grafana.example.com`. Leave the path empty, so that it covers the whole
   name. Add a policy that allows only your own email addresses.
3. Create a tunnel of the **Cloudflared** type. Cloudflare shows an install
   command. Do not run it. Copy its last word, the long string that starts with
   `eyJ`. That is the tunnel's token.
4. Add a route to the tunnel for the public hostname `grafana.example.com`,
   with the service `http://grafana:3000`.

### 2. Start the connector

```bash
sudo smoking-pi tunnel enable grafana.example.com --team TEAM
```

Paste the token when the command asks for it. It is not shown. From a script,
send it on standard input:

```bash
sudo smoking-pi tunnel enable grafana.example.com --team TEAM < token-file
```

The command refuses a token as an argument, because `ps` and the shell's history
would keep it. It asks for the name without cookies, starts the connector, and
asks again. If Grafana answers without a login, the command stops the connector.
If you interrupt it, or the SSH session drops, it turns the connector off. Until
the second answer is right, Docker does not start the connector again after a
power cut either, and the next `smoking-pi up` turns the tunnel off.

To change the token or the name, run the command again. If the connector does not
connect, the one that ran before starts again with the settings it had. If that
one does not connect either, the tunnel is off, and the command says so.

The token stays in the env file, beside the stack's other secrets. Whoever has
it can run your tunnel. A `backup` holds it too, so turn the tunnel off on the
old host before you restore a backup on a new one. When `restore` uses the
backup's settings, it leaves the tunnel off, because the name may have lost its
login since the backup. When it keeps the settings of the host, a tunnel that
this host checked stays on.

The tunnel also belongs to the machine that checked the name. If its disk or card
moves to another machine, the next `smoking-pi up` there turns the tunnel off.
Until then, Docker starts the connector by itself. The apt package runs `up` at
every boot, so there the connector runs for a moment at most. On a clone or a
Homebrew install nothing runs `up` at boot, and the connector keeps running. Run
`smoking-pi up` as soon as the card or the disk is in the other machine.

A complete copy of a PC's or a server's disk keeps its machine id, so the command
does not notice that one. A copied Raspberry Pi card is noticed by the board's
serial number.

To turn the tunnel on again after a restore or a move, run
`sudo smoking-pi tunnel enable`, and press Enter to keep the
token.

### 3. Check it from outside

```bash
smoking-pi tunnel check grafana.example.com --team TEAM --ip 203.0.113.9
```

Run it on a computer outside the host's network, with the host's public address
in `--ip`. On the host itself, `sudo smoking-pi tunnel check` needs no arguments
and looks at the name only. Run the check again after every change at Cloudflare.

One tunnel can serve many names. If any name that you check answers without a
login, the command stops this host's connector, even if the connector was enabled
for another name. All the names of the tunnel then stop working.

| Asked | Right | Wrong |
| --- | --- | --- |
| `/api/health`, `/` and a `/d/` path of the name | A redirect to the login of `TEAM.cloudflareaccess.com` | Any answer from Grafana |
| Ports 3000 and 8086 of `--ip` | No connection | A connection |
| The fleet lead's port of `--ip`, with `--listen tailscale` | No connection | A connection |
| The fleet lead's port of `--ip`, with `--listen public` | The fleet lead answers | It does not |

The fleet lead's port is 8443. If you changed `FLEET_LEAD_PORT` on the lead, add
`--lead-port PORT`. Without `--listen`, the command shows whether the port answers
and does not judge it. The fleet's port never goes through the tunnel, because Cloudflare
would end the TLS that the lead and its probes
[need between them](fleet-reference.md#nothing-in-front-of-the-lead).

| Exit status | Meaning |
| --- | --- |
| 0 | Everything that was asked is right |
| 1 | The name answers without a login. The connector was stopped, if this host has one. If Docker did not remove it, the command says so |
| 2 | The command was typed wrong, or cannot do that on this host |
| 3 | A port, or how Grafana signs people in, is not as it should be, or Grafana does not run |
| 4 | An answer is not your team's login, and it does not say whether Grafana is open: a 403, a 5xx, another team's login, or no answer. Nothing was stopped |
| 5 | `enable`: the connector did not start, did not connect, or could not be kept on. It is off, or runs again with the settings it had. Or Docker did not remove a Grafana with the old name's tag, and nothing changed. `sso`: Grafana did not take the change. After `sso TAG`, the tag is the one it had before |

The check cannot see these:

- an Access exception on another path, such as a **Bypass** policy or a second
  application for part of the name
- who your policy lets in
- ports on an IPv6 address

A route at Cloudflare can name any service on the stack's network, not only
Grafana. Whoever can edit the tunnel in your Cloudflare account can publish
InfluxDB too, so protect that account with a second factor.

### 4. Sign in once

A person who passes Access's login then meets Grafana's own. `smoking-pi tunnel
sso` makes Grafana accept the identity that Access already checked. Access adds a
signed token to every request that it lets through, in the
`Cf-Access-Jwt-Assertion` header. Grafana checks the token on every request.

!!! warning "Each of these people can read everything that Grafana's data sources read"
    Grafana lets every signed-in person send any query to its data sources, a Viewer
    included. The data sources have
    [credentials that can only read](upgrades.md#what-the-data-sources-can-do), so
    nobody can write, delete, or run commands through them. A person whom your policy
    lets in can still:

    - read all the measurements and the `targets` table, not only what a dashboard shows
    - with InfluxDB, send what they read to a public address, with Flux's `http.post()`.
      InfluxDB refuses private, loopback, and tailnet addresses
    - make the PostgreSQL data source fail until Grafana restarts

    Let in only people who may see all of that.

1. In [Cloudflare's dashboard](https://dash.cloudflare.com/), go to **Zero
   Trust** > **Access controls** > **Applications**.
2. Select **Edit** for the application of `grafana.example.com`.
3. Under **Additional settings**, copy the **Application Audience (AUD) Tag**. It
   has 64 characters.
4. On the host, with the tunnel on, run the command with that tag:

    ```bash
    sudo smoking-pi tunnel sso TAG
    ```

Steps 1 to 3 follow
[Cloudflare's documentation](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/).
Nobody has followed them in a real account for this guide.

The command restarts Grafana. Open `https://grafana.example.com`: after Access's
login, Grafana opens without asking for another one.

| Question | Answer |
| --- | --- |
| Who gets in | A person whose token has your team's signature and issuer, the tag of this application, and dates that are valid now |
| Who they are in Grafana | A user named `you@example.com (access)`, created on the first visit |
| What they can do | The **Viewer** role, set again on every request. A role in the organization that you give them in Grafana does not last. Server administrator, membership of a team, and permissions on a folder or a dashboard do last, so do not give them to such a user by mistake |
| A token of another application or another team | Grafana's own login |
| A service token of Access | Grafana's own login, because it names no person |
| Port 3000, on your network or tailnet | Grafana's own login. A header that somebody writes there has no valid signature, so it changes nothing |

A person's token also works on port 3000 until it expires, as that same Viewer.
Treat it as a password, and note that port 3000 has no `https`.

The local `admin` account stays as it was. No address at Cloudflare becomes that
account, even if both have the same email. Through the public name, Access's token
wins over Grafana's login form, so you are always the Viewer there. To administer
Grafana, open port 3000 of the host and sign in as `admin`.

**Sign out** in Grafana does nothing through the public name, because the next
request carries Access's token again. To sign out, open
`https://grafana.example.com/cdn-cgi/access/logout`, which is Access's own. Nobody
has tried this against a real Access for this guide.

To go back to Grafana's own login after Access's, run:

```bash
sudo smoking-pi tunnel sso off
```

Grafana accepts Access's tokens only while the tunnel is on. `tunnel disable`, a
`restore`, a `check` that finds the name open, and a move to another machine all turn
off the tunnel and the sign-in. `tunnel enable` brings both back. If you enable
another name or another team, the command removes the tag, because it belongs to the
application before.

A command that turns the sign-in off, or changes its tag, does three things in this
order:

1. It removes Grafana's container. Grafana's data is in a volume and stays.
2. It writes the settings.
3. It makes Grafana's container again.

If the command is interrupted, no Grafana runs with a sign-in that the settings do not
describe. Grafana can be down then, and `smoking-pi up` makes it again. If Docker
cannot make the new container, the command says so, and `up` tries again too.

A `restore` that replaces the env file (with `--force`, or on a host that has none)
does the first two steps before it asks you to confirm. Grafana's container comes back
when the stack starts. If you answer no, or restore with `--no-start`, run
`smoking-pi up`.

If Docker does not remove the old container while the tunnel is on, three commands stop
before they write anything: `tunnel sso`, such a `restore`, and a `config set
COMPOSE_PROFILES` without `tunnel`. They start Grafana again as it was, with Access's
sign-in. `tunnel disable` has removed the connector by then,
and leaves the profile on. A `check` that finds the name open, and `up` on another
machine, turn the tunnel off all the same. So does `role probe`. They stop Grafana if
Docker lets them, and show a warning. `up` and `restart` never start such a container,
and start the other services. They fail for this reason only when you named `grafana`.
A `config set` of a key that Grafana reads writes the value, does not apply it to
Grafana, and fails too.

Three things can still leave a Grafana that takes tokens against your settings, until
the next `smoking-pi up`:

- Somebody edited the env file by hand.
- A `check`, an `up` or `role probe` turned the tunnel off, and Docker neither removed
  nor stopped the container. The warning says so.
- The disk or card is in another machine, which has booted. Docker starts Grafana's
  container as it was made, as it does the connector's
  ([Start the connector](#2-start-the-connector)).

`sudo smoking-pi tunnel sso` says how Grafana signs people in now. `tunnel check` and
`sudo smoking-pi doctor --live` compare the Grafana that runs with the settings.

The apt package runs `up` at every boot. On a clone or a Homebrew install, run
`smoking-pi up` yourself.

### 5. Turn it off

```bash
sudo smoking-pi tunnel disable
sudo smoking-pi config unset CLOUDFLARE_TUNNEL_TOKEN   # and forget the token
```

If `cloud access apply` created the Cloudflare side, delete that next, from your own
machine:

```bash
smoking-pi cloud access destroy grafana.example.com
```

It deletes the DNS record first and the login last. If the connector still runs,
Cloudflare does not delete the tunnel. The name is gone then, and the login stays. Turn
the connector off, and run the command again.

## Other pages and editions, by hand

Basic and Standard have no `tunnel enable`, and on Pro it publishes only
Grafana. For the other pages, run the connector yourself.

### 1. Create the tunnel

In the [Zero Trust dashboard](https://one.dash.cloudflare.com/), go to
**Networks** > **Tunnels** and select **Create a tunnel**. Choose
**Cloudflared**, name the tunnel, and save it. The next screen shows an
install command that ends in `--token`. Copy the token: the long string that
starts with `ey`.

### 2. Start the connector on the Pi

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

### 3. Add the public hostnames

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

## Put the addresses in alerts and answers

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

- `tunnel enable` exits 4: the name does not ask for your team's login yet. The
  application, the route or its DNS record is missing, or the DNS record is too
  new for this network. If the output names the login of another team, `--team` is
  wrong.
- `tunnel enable` exits 5: read the connector's last lines, which the command
  prints. `Unauthorized` means that Cloudflare no longer takes the token. A
  timeout means that the network blocks outbound port 7844.

The rest is about a connector that you run by hand.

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

To stop that tunnel, run `sudo docker compose down` in the same directory.
[Cloudflare's tunnel documentation](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)
covers everything else: routing, Access policies and logs.
