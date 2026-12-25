# The Pi's name on the network

Every edition answers for `smoking-pi.local` on the local network, so other
machines can open the Pi at `http://smoking-pi.local:8080/` without knowing
its address. On Basic the page is on `SMOKEPING_PORT`, so by default it is
`http://smoking-pi.local/`. The name does not depend on the Pi's hostname,
survives a DHCP lease changing the address, and works on hosts that do not
run Avahi.

The `mdns` service is a small multicast DNS responder (RFC 6762) in its own
container on the host network. It claims one name and answers for it with
the Pi's LAN addresses. The DNS-SD announcement that `smoking-pi discover`
lists is separate: the host's Avahi publishes it
([Getting started](getting-started.md)).

## Checking it

On the Pi:

```bash
sudo smoking-pi url
sudo smoking-pi logs mdns
```

`url` ends with the name the service holds, for example
`Also, from most computers on this network: http://smoking-pi.local:8080/`.
The log says what it claimed and on which interfaces:

```text
INFO listening on wlan0 (192.168.1.10)
INFO probing for smoking-pi.local
INFO answering for smoking-pi.local at 192.168.1.10, fd00::10
```

From another Linux machine on the network, either of these resolves it:

```bash
getent hosts smoking-pi.local
dig @224.0.0.251 -p 5353 smoking-pi.local +short
```

On a Mac, run `dns-sd -G v4 smoking-pi.local`. Windows 10 and later resolve
`.local` names in the browser. On the Pi itself, use `localhost` or the
address: the responder ignores packets from the Pi's own addresses, which is
what keeps it from fighting itself.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `MDNS_NAME` | `smoking-pi` | The name to claim, without `.local`: letters, digits and inner hyphens. `off` claims no name |
| `MDNS_INTERFACES` | Every LAN interface | Comma-separated interfaces to answer on, such as `wlan0,eth0` |
| `SMOKING_PI_LISTEN_ADDRESS` | Unset | On Pro, the one address the ports are published on. The service then answers only on the LAN interface that holds it, unless `MDNS_INTERFACES` is set |

With `SMOKING_PI_LISTEN_ADDRESS` on the tailnet or on `127.0.0.1`, no LAN
interface holds the address. The service then opens no socket, so UDP 5353
stays closed on a host with a public address, and `smoking-pi url` prints no
`.local` name. The address is set with `smoking-pi install --listen` or
`smoking-pi fleet lead listen`. With both settings, a `MDNS_INTERFACES` that
names no interface with an IPv4 address leaves the container `unhealthy`,
and its log says so.

```bash
sudo smoking-pi config set MDNS_NAME smoking-pi-lab
```

`config set` recreates the container. Docker bridges, veths, VPNs
(Tailscale, WireGuard) and the loopback are never used unless
`MDNS_INTERFACES` lists them. The answer carries the IPv4 address and every
stable global and unique-local IPv6 address of those interfaces. A Pi
without IPv6 says so, so a client asking for both does not wait for an
answer that never comes. The responder speaks multicast DNS over IPv4 only.

Do not set `MDNS_NAME` to the Pi's own hostname. Avahi already answers for
that name, with other addresses, and the two would contend for it.

## Two Smoking Pis on one network

The service probes the name before it uses it. If another host already
answers for `smoking-pi.local`, the second Pi takes `smoking-pi-2.local`, then
`-3`, and so on, and logs it:

```text
WARNING smoking-pi.local is taken by another host; trying smoking-pi-2.local
```

Which Pi gets the plain name depends on which started first. A Pi on `-2`
keeps it while it runs, and probes from the plain name again after a
restart. After twenty taken names it stops, says so, and starts over five
minutes later. Give each Pi its own name with `MDNS_NAME` instead.

## When the name does not resolve

- A guest Wi-Fi or client isolation blocks multicast between devices, so no
  `.local` name resolves. Use the address.
- The client has no mDNS resolver. Most desktops have one. A minimal Linux
  without `nss-mdns`, or without MulticastDNS in systemd-resolved, does not;
  the `dig @224.0.0.251 -p 5353` line above still works there.
- The container is not running, still probing, or `deaf`. Run
  `smoking-pi status`, then `smoking-pi logs mdns`. Probing takes under two
  seconds.
- The name is `smoking-pi-2.local`: another host holds the plain name.
- The client is on another network, such as a VPN, a Docker bridge or a
  routed subnet. Multicast DNS stays on the link.
- A firewall on the Pi must let UDP 5353 in on the LAN interface. Avahi needs
  the same, so a Pi where `<hostname>.local` resolves already allows it.

`deaf` means the service no longer hears the LAN. Once a minute it multicasts
a query for a name nobody holds and expects to hear it back. After three
misses the status turns `deaf` and the container `unhealthy`, the socket is
rebuilt, and `smoking-pi url` stops printing the `.local` name. After six
misses the process exits and Docker restarts it, about six minutes in all;
restarting it by hand is faster. The test cannot see a radio that drops
multicast before the kernel does.

## When `<hostname>.local` stops resolving

The host's own name, such as `smokingpi.local`, is Avahi's, not the mdns
service's. After a name conflict Avahi renames itself to
`<hostname>-2.local` and keeps that name until it restarts. Avahi can take
its own announcement, echoed back by a Wi-Fi access point, for another host.
`sudo smoking-pi doctor --live` reports it (`avahi-host-name`), and so do
these:

```bash
systemctl status avahi-daemon | grep running
journalctl -u avahi-daemon -b | grep -i "conflict\|Host name is"
```

`running [smokingpi-2.local]` and
`Host name conflict, retrying with smokingpi-2` mean it renamed itself.
Restart it:

```bash
sudo systemctl restart avahi-daemon
```

That holds until the next conflict. The cause is not proven. If it keeps
happening, tell Avahi to use the LAN interface only: set
`allow-interfaces=wlan0` (or `eth0`) under `[server]` in
`/etc/avahi/avahi-daemon.conf`, then restart it. Smoking Pi does not change
that file for you; it is the host's.

The name is readable by everyone on the network, like the Pi's hostname. It
carries no version, port or edition.
