# CPE last-mile signal (dBm): why it is not measured

The physical last mile, such as optical power on fiber, SNR on DSL or
signal levels on DOCSIS, is where many residential faults live. If Smoking
Pi could read those numbers from the customer premises equipment (CPE), a
latency spike could read "your fiber dropped 3 dB at the same minute". This
page records why it does not, and what the reference gateway exposes
instead. Every check was read-only. The public addresses are RFC 5737
documentation addresses.

## What is measured on the last mile today

- ICMP to the first ISP hop, the `CPE_IPv4` target that
  `cpe_discovery.py` finds. That hop is the fiber, the ONT, the OLT and the
  ISP's first router together, so its latency series is the last mile in
  latency terms.
- The Wi-Fi hop from the Pi to the router ([Wi-Fi link stats](wifi.md)).
- TCP and HTTP fetch times through the whole path
  ([HTTP probes](http-probes.md)).

## Why the physical layer is out of reach

The customer sees PHY-layer numbers only when the ISP's own device is the
router: many DSL CPEs, most DOCSIS modems (at 192.168.100.1), and some
ISP-branded GPON routers. When the customer supplies the router, as with
Google Fiber, AT&T Fiber with a gateway in passthrough, or any
bring-your-own-router setup, the physical layer is behind a wall. Where it
is exposed, the page or TR-181 path differs per vendor and per firmware.

On the reference deployment, the Pi reaches a Nest Wifi Pro over Wi-Fi.
The router's WAN is plain Ethernet with a public DHCP address, so the
Google Fiber Jack in front of it is a transparent bridge:

```
Pi (wlan0) ──Wi-Fi── Nest Wifi Pro (192.168.86.1) ──Ethernet── Fiber Jack (ONT) ──fiber── Google Fiber
```

The Fiber Jack answers on none of the usual CPE management addresses
(192.168.100.1, 192.168.1.1, 192.168.1.254, 192.168.0.1, 10.0.0.1) and has
no customer-facing status page. Its optical power lives in OMCI, which only
Google Fiber's OLT can read.

So the feature is parked, with no code. Someone on a DOCSIS or DSL setup
could build it as a collector like `wifi_link.py` that writes a `cpe_phy`
measurement, with one scraper per vendor page.

## What the router's status API exposes

The Nest router answers on ports 80, 8080 and 53 from the LAN. Port 8080 is
only the Family Wi-Fi "paused" splash page. TR-069 on 7547 is the ISP's
channel to the device and is closed to the LAN.

`GET http://192.168.86.1/api/v1/status` is unauthenticated, read-only
JSON, the API the Google Home app uses on the LAN. No other path under
`/api/v1/` answers. It says whether the WAN is up and how it got its
address, and nothing about the physical layer, Wi-Fi clients or
throughput:

| Key | Meaning |
| --- | --- |
| `wan.online`, `wan.ethernetLink` | WAN up, physical link up |
| `wan.ipMethod`, `wan.localIpAddress` | How the WAN got its address, and the address |
| `wan.gatewayIpAddress` | The ISP's first hop, such as `203.0.113.1` |
| `wan.leaseDurationSeconds` | The DHCP lease |
| `wan.nameServers`, `dns.servers`, `dns.mode` | The resolvers the router uses and hands out |
| `system.uptime` | Seconds since the router booted |
| `system.modelId`, `software.softwareVersion` | Identity and firmware |

Three uses, none of them built:

- `wan.online` flipping, or `system.uptime` resetting, would mark "the WAN
  went down" or "the router rebooted" directly, instead of inferring it
  from every target failing at once.
- `wan.gatewayIpAddress` is what `cpe_discovery.py` derives from a
  traceroute today.
- A changed `wan.localIpAddress` would explain a short outage as a DHCP
  renewal that changed the public address.
