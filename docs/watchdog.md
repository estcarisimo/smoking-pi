# Watchdog

`smoking-pi watchdog` recovers two failures that otherwise stop the
measurements until someone power-cycles the Pi:

- The Wi-Fi radio hangs. `wlan0` stays up, often still associated to the
  access point, and receives nothing. Every target goes to 100% loss, the
  LAN router included, and SSH over Wi-Fi is dead
  ([When the radio hangs](wifi.md#when-the-radio-hangs)).
- SmokePing does not start after a boot. The container runs, but the
  SmokePing service inside it stays `down (not started yet)`.

The watchdog checks for both every minute. It is off until you turn it on,
because it can reboot the host.

## Turning it on

```bash
sudo smoking-pi watchdog enable
```

This installs `smoking-pi-watchdog.timer` and `smoking-pi-watchdog.service`
in `/etc/systemd/system`. The timer starts two minutes after boot and then
runs `smoking-pi watchdog check` every minute, as root.

To reload the Wi-Fi driver but never reboot the host:

```bash
sudo smoking-pi watchdog enable --no-reboot
```

`sudo smoking-pi watchdog disable` removes both units. Uninstalling the
package removes them too.

## What it does

### The Wi-Fi radio

Each check pings the router, the default route's gateway, through the Wi-Fi
interface. If the router stays quiet, it pings `1.1.1.1` and `8.8.8.8`
through the same interface. One answer is enough. If none answers, the check
looks at the link: a working radio hears the router's ARP reply, so the
router's neighbor entry becomes `REACHABLE` (`ip neigh`). A deaf radio never
gets there.

The watchdog acts only when nothing answers at either level. An ISP outage
leaves the router answering, and a router that ignores ping still answers on
the link, so neither one triggers it.

| Nothing answers through Wi-Fi for | Action |
| --- | --- |
| 10 minutes | Reload the Wi-Fi driver. On a Raspberry Pi: `brcmfmac` and `brcmfmac_cyw` or `brcmfmac_wcc` |
| 5 more minutes | Reboot, unless the watchdog rebooted in the last 6 hours or runs with `--no-reboot` |

NetworkManager reconnects by itself after the reload. Any answer ends the
episode, and the log records how long it lasted. If the reload hangs in the
kernel, the unit's 5-minute timeout ends that check, and the next check
reboots. A driver that does not come back, or comes back under another
interface name, also leads to the reboot.

The minutes count from boot, not by the wall clock, because a Raspberry Pi
has no real-time clock and NTP can move it by hours after a boot. After a
reboot the count starts again, and a second reboot waits until 6 hours have
passed. A router that is off for a whole day therefore costs four reboots,
not a loop.

The watchdog watches Wi-Fi only. A host whose default route is a cable or a
tunnel is left alone. It also acts only on an interface it has seen work, so
a host whose Wi-Fi never worked here is never rebooted over it. A hung radio
can lose its DHCP lease and with it the default route; that memory covers
this case.

Each log line also records two clues, which trigger nothing: whether the
radio was still associated, and how many packets it received while the
router was unreachable. Associated with zero packets received is the
deaf-radio [signature](wifi.md#the-signature). Not associated looks more
like the access point being gone.

### SmokePing

Each check finds this stack's SmokePing container by its Compose labels and
asks its process supervisor, s6, whether the service is up:
`s6-svstat -o up,wantedup,updownfor /run/service/svc-smokeping`. The
container gets 5 minutes from its start; a normal start takes under two. If
the service is still not up on two checks in a row, the watchdog runs
`smoking-pi restart smokeping`.

It restarts SmokePing at most three times in any six hours, then only logs.
It skips a minute while another `smoking-pi` command changes the stack, such
as an `upgrade` or the start at boot. A stopped container or a stack that is
down is not checked, because that was a decision.

A SmokePing that dies as it starts is not restarted. s6 starts it again every
second or two, and a container restart would load the same broken
configuration. When the service changed state less than 30 seconds ago on two
checks at least 50 seconds apart, the watchdog logs once per loop and does
nothing else:

```text
smokeping: svc-smokeping keeps restarting 46 min after the container started: SmokePing exits at start, usually a configuration error, which a restart does not fix; not restarting (sudo smoking-pi logs smokeping)
```

`smoking-pi logs smokeping` shows the line SmokePing refused, for example
`ERROR: /config/General, line 17: table syntax error`.

## What it did

```bash
smoking-pi watchdog
```

```text
Watchdog: yes
  Wi-Fi: reload the driver after 10 min with nothing answering, reboot 5 min later (at most every 6 h)
  SmokePing: restart it when not running 5 min after its container started (at most 3 times in 6 h)

Last events (UTC):
  2026-10-13T03:12:00Z wifi: nothing answers on wlan0, neither router 192.168.1.1 nor the Internet (associated to aa:bb:cc:dd:ee:ff); watching
  2026-10-13T03:22:00Z wifi: nothing answers on wlan0 for 10 min (associated to aa:bb:cc:dd:ee:ff, 0 packets received meanwhile); reloading the brcmfmac driver
  2026-10-13T03:23:00Z wifi: wlan0 reaches the network again after 11 min
```

The last 200 events are kept in `/var/lib/smoking-pi/watchdog/events.log`,
so they survive a reboot. Every line is also in the unit's journal:

```bash
journalctl -u smoking-pi-watchdog
```

On Pro with InfluxDB, each event is also written as measurement
`watchdog_event`, and the alerter sends it. A driver reload, a reboot or a
SmokePing restart arrives as information. An action the watchdog could not
take, or a SmokePing that keeps dying at start, arrives as a warning. The
start of an episode and `enable` or `disable` are not sent. A reboot made
while the network was down is told once the Pi is back. Mute these with the
`watchdog` rule (`mute_alerts(rule="watchdog")`). If the write fails, the
journal says "could not record the event in InfluxDB".

A reboot ends the journal of the boot that hung. To read that boot's kernel
messages afterwards, keep the journal across reboots
([Keep the journal across reboots](wifi.md#keep-the-journal-across-reboots)).

## Trying it without waiting for a hang

`--dry-run` says what a check would do now, and does nothing. It records
nothing either, so the timer's next check is unchanged:

```bash
sudo smoking-pi watchdog check --dry-run
```

To watch the whole sequence, cut the host off at the firewall. Work from a
session that does not go through the router: a console, or SSH from another
machine on the same LAN. The rules are not saved, so the reboot clears them.

```bash
sudo nft add table inet wdtest
sudo nft add chain inet wdtest out '{ type filter hook output priority 0; }'
sudo nft add rule inet wdtest out oifname wlan0 ip daddr != 192.168.1.0/24 drop
sudo nft add rule inet wdtest out ip daddr 192.168.1.1 drop
sudo nft add table arp wdtest
sudo nft add chain arp wdtest out '{ type filter hook output priority 0; }'
sudo nft add rule arp wdtest out arp daddr ip 192.168.1.1 drop
```

Replace `192.168.1.0/24` with your LAN and `192.168.1.1` with your router
(`ip -4 route show default`). The rules cut everything beyond the LAN, then
the router itself, then the host's ARP requests for the router. Blocking
less is not enough: the Internet, or the router's answer on the link, keeps
the watchdog quiet. The driver reload does not clear the rules; the reboot
does, and that is the recovery to look for. The packet count in the log keeps
climbing during the rehearsal, because the radio still receives. In a real
hang it stays at zero.
