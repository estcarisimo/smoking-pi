# The Overview page and the public address

Grafana opens on **Smoking Pi – Overview** (Pro, InfluxDB). It answers where
the Pi is connected, whether the link is healthy, and which targets need a
look. With ClickHouse, Grafana keeps its own home page, because this one
reads InfluxDB.

- **Where this Pi is connected**: the uplink interface and whether it is
  wireless, the Wi-Fi network (SSID), the public address, the network (AS)
  that announces it, an approximate location, and who answers DNS for the
  house ([Which resolver answers](public-resolver.md)).
- **Right now**, over the last 15 minutes: how many targets answered on each
  layer (ICMP, DNS, TCP, HTTP/1.1 to 3), how many are losing packets, the
  Wi-Fi signal, the round trip to the ISP's gateway, and how many
  measurements were written in the last hour. DNS wizard targets are counted
  apart, because many CDNs drop ICMP and a silent wizard target is usually
  not an outage.
- **Over the selected range**, 24 hours by default: ICMP latency and loss per
  category, the ISP gateway's latency against the Wi-Fi signal, and counts
  of gateway cut windows, Wi-Fi drops, uplink changes and resolver changes.
  A jump in every category at once is the house or the ISP. A jump in one
  category is its destinations.
- **Targets that need a look**: every target and layer, the lossiest first,
  then the ones furthest above their own 24-hour median latency. A click
  opens [Target Detail](target-detail.md).
- **Measurement budget** and **Traffic**: what the measurements cost
  ([Measurement budget](measurement-budget.md)).

On a wired uplink, the Wi-Fi network, signal and drops tiles read **wired /
not measured** in the text color. That is not a fault. A wireless uplink
with no Wi-Fi sample in five minutes reads **no Wi-Fi signal** in red.

## The public address

Every `PUBLIC_IP_INTERVAL` (15 minutes), the SmokePing container asks
Google's authoritative DNS server directly for `o-o.myaddr.l.google.com`
(TXT). The answer is the address the question came from: the house's public
address. It asks once over IPv4 and once over IPv6. A family with no route
writes nothing, so most houses show no IPv6.

- **Network**: the AS that announces the address, looked up on the Pi in its
  copy of CAIDA's routing table
  ([Where the networks come from](path.md#where-the-networks-come-from)).
- **Approximate location**: city, region and country from
  [ipinfo.io](https://ipinfo.io). Geolocation by address often finds the
  ISP's point of presence, sometimes another city, and never the house. It
  is asked only when the address changes, or once a day. IPinfo also returns
  coordinates, a postal code and a reverse hostname; none of them is kept.

It writes the measurement `public_ip`, tagged `family` (`ipv4` or `ipv6`). A
change of address or network also writes the old one as `previous`.

## Settings

Change them with `smoking-pi config set`:

| Setting | Default | Meaning |
|---|---|---|
| `PUBLIC_IP_INTERVAL` | `900` | Seconds between checks; at least 60 |
| `PUBLIC_IP_GEO` | `true` | `false`, `0`, `off` or `no` turns the location lookup off |
| `IPINFO_TOKEN` | empty | Optional; the free tier covers one lookup a day |

What leaves the house: one DNS query per family per cycle to Google's
authoritative server, and the routing table's download from CAIDA, which
carries nothing about the house. Unless `PUBLIC_IP_GEO` is off, one HTTPS
request a day also sends the address to ipinfo.io. Grafana sits behind its
login, and the address and location are stored in InfluxDB like every other
measurement.
