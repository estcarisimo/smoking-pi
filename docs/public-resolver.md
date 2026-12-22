# Which resolver answers

Your devices ask the router for DNS, but the router forwards each query to a
public resolver: the ISP, Google, Cloudflare, or the Pi's own
[DNS observer](dns-observer.md). CDNs pick which of their servers to send
you to from that resolver's public address, and from the client subnet it
may pass on (EDNS Client Subnet, ECS). A change of resolver can therefore
move every CDN-backed measurement at once, with nothing wrong on the line.
Smoking Pi (Pro, InfluxDB) records which resolver answers, over time.

## What is measured

Every `RESOLVER_INTERVAL` (15 minutes), the SmokePing container asks
through each path:

| Path | Asked through | Shows |
|---|---|---|
| `router` | The default gateway (`RESOLVER_VIA`) | What the house uses today |
| `observer` | The DNS observer on this host, when it answers | Which upstream AdGuard Home reaches |

It asks two names that answer with the address of whoever asked:

- `whoami.akamai.net` (A record): the resolver's egress address, as Akamai
  sees it.
- `o-o.myaddr.l.google.com` (TXT): the same from Google, plus
  `edns0-client-subnet <prefix>` when the resolver passed one on.

Big resolvers are anycast pools, so the egress address changes from query to
query. Their owner does not. The Pi looks up each address's owner, an ASN
and its registry name such as `AS15169 GOOGLE - Google LLC, US`, in its
local copy of CAIDA's routing table
([Where the networks come from](path.md#where-the-networks-come-from)). No
lookup leaves the Pi.

A resolver can spread queries across providers. The DNS observer's default
upstreams, `1.1.1.1` and `8.8.8.8`, show as Cloudflare and Google. Every
owner seen is kept.

Each cycle sends four small queries per path: three for `whoami.akamai.net`
and one for Google's name.

## What counts as a change

A change is marked when the owners seen share none with the owners seen
since the last change, for example Google, then Quad9. A pool seen as
Cloudflare and Google in one cycle and Cloudflare alone in the next is the
same resolver.

The trap: a resolver that adds a provider is not marked. Pointing the router
at the DNS observer does exactly that when Google was the router's resolver
before, since the observer also uses Google. The `owner` field still shows
the new mix, and the observer's canary proves the router forwards to it.

A path that gave no answer is written with `ok=0` and never counts as a
change. The observer path writes nothing while it gets no answer, which is
the case when the observer is off.

## Where it shows

- **The web admin's dashboard**, on the *Your connection* card: who answers
  DNS through your router, whether it passes your subnet on, and the
  addresses seen.
- **Grafana**: a *Resolver changed* annotation on the same dashboards as
  *Uplink changed* ([Wi-Fi link stats](wifi.md#when-the-uplink-changes)),
  and the Overview's *DNS answered by* tile.
- **The assistant**: `system_status` has a `resolver` block with the owner
  and client subnet per path, and the last change within a week.
- **InfluxDB**: measurement `dns_resolver`, tag `path`. Fields:
    - `owner`: the owners, joined with ` + ` when there are several;
    - `asn`: the owner of most addresses;
    - `egress`: the addresses seen;
    - `ecs`: the client subnet passed on;
    - `via`: the server asked;
    - `ok`: 0 when the path gave no answer;
    - `previous`: only on a change point.

## Settings

Change them with `smoking-pi config set`:

| Setting | Default | Meaning |
|---|---|---|
| `RESOLVER_INTERVAL` | `900` | Seconds between probes; at least 60 |
| `RESOLVER_VIA` | `auto` | Where the `router` path asks: `auto` (the default gateway), `off`, or an address |
| `RESOLVER_OBSERVER` | `auto` | `off` skips the DNS observer path |
