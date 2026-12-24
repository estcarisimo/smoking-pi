# Wi-Fi link stats

When the Pi reaches the Internet over Wi-Fi, every latency and loss figure
it records crossed that radio first. A microcut that lines up with a signal
dip or a burst of failed transmissions is a Wi-Fi problem, not an ISP one.
The `wifi_link` collector records the radio so that you can tell.

It runs inside the `smokeping` container (Pro edition, InfluxDB mode only)
and samples the wireless uplink every 10 s. On a host with no wireless
interface it idles and rescans every minute, so a USB adapter plugged in
later is picked up.

## What is recorded

Each sample is one point in the `wifi_link` measurement. Tags: `interface`
always, and `ssid` and `bssid` while associated. A roam starts a new `bssid`
series.

| Field | Unit | Meaning |
| --- | --- | --- |
| `associated`, `uplink` | 0 or 1 | Associated to an access point; carries the default route |
| `signal_dbm`, `signal_avg_dbm` | dBm | Received signal; the average only on some drivers |
| `noise_dbm`, `snr_db` | dBm, dB | Noise floor and signal-to-noise, with a driver survey |
| `tx_bitrate_mbps`, `rx_bitrate_mbps` | Mbit/s | Negotiated PHY rate, not throughput |
| `expected_throughput_mbps` | Mbit/s | The driver's own estimate, where it makes one |
| `tx_mcs`, `tx_nss`, `tx_width_mhz`, and `rx_*` | | Modulation, spatial streams, width |
| `channel`, `freq_mhz`, `width_mhz`, `band_ghz`, `txpower_dbm` | | Where the link sits |
| `tx_failed`, `tx_retries`, `beacon_loss`, `rx_drop_misc` | cumulative | Failure counters |
| `rx_bytes`, `tx_bytes`, `rx_packets`, `tx_packets`, `tx_dropped` | cumulative | Interface counters; they survive re-association |
| `carrier_down_count` | cumulative | Link drops since boot |
| `connected_seconds` | s | Time since the current association |
| `chan_active_ms`, `chan_busy_ms` | cumulative ms | Raw survey counters |
| `chan_busy_pct` | % | Share of the channel busy with anyone's traffic |
| `link_quality` | driver units | `/proc/net/wireless` quality (0 to 70 on `brcmfmac`) |

The bitrate is the PHY rate the two radios agreed on, for example 433 Mbit/s
on a 2×2 80 MHz link. The data rate is what went through: the byte counters'
derivative times 8, usually a small fraction of the bitrate. A falling
bitrate with a steady data rate is the radio adapting to a worse channel. A
data rate pinned at the bitrate is saturation.

Not every driver reports every field. The Pi 5's `brcmfmac` reports signal,
bitrates, `tx_failed` and connected time, and no survey. On a Pi 5,
`noise_dbm`, `snr_db`, `chan_busy_pct`, `signal_avg_dbm`, `tx_retries`,
`beacon_loss` and MCS are never written, and their panels stay empty.
`ath9k`, `iwlwifi` and most USB adapters fill them in.

The values come from `iw dev <if> station dump`, `iw dev <if> info`,
`iw dev <if> survey dump`, `/sys/class/net/<if>/` and `/proc/net/wireless`. Without `iw`,
only the signal and association are recorded.

## Configuration

| Setting | Default | Meaning |
| --- | --- | --- |
| `WIFI_INTERFACE` | auto | The wireless interface to sample |
| `WIFI_SAMPLE_INTERVAL` | `10` | Seconds between station samples |
| `WIFI_SLOW_INTERVAL` | `60` | Seconds between channel and survey reads |

Change one with `smoking-pi config set`. Left on auto, the collector samples
the wireless interface that carries the default route, else the first
wireless interface. A `WIFI_INTERFACE` that is not wireless, such as a typo
or `eth0`, turns the collector off and logs the wireless interfaces it did
find.

The `uplink` field says whether the sampled interface carries the default
route: the IPv4 one, else the IPv6 one, with the lowest metric. The Wi-Fi
diagnosis only blames a radio that carries it. `smoking-pi doctor --live`
prints the uplink, for example `measuring over wlan0 (wireless, IPv4)`, and
warns when the default route is on a tunnel or a Docker bridge
([Instrumentation doctor](doctor.md)).

### When the uplink changes

A change of uplink changes the path in the middle of every series. The
usual cause is a cable. On Raspberry Pi OS, NetworkManager gives Ethernet
route metric 100 and Wi-Fi 600, so plugging in a cable moves every
measurement onto Ethernet at once. Latency steps down, and the Wi-Fi
dashboard stops describing the measured path.

The collector records the uplink in a `host_uplink` point on every Pro
host, wireless or not. It writes one at once when the uplink changes and one
a minute otherwise:

| Field | Type | Meaning |
| --- | --- | --- |
| `interface` | string | The interface carrying the default route; `""` with none |
| `kind` | string | `wireless`, `wired`, `virtual` (tunnel, bridge, Tailscale) or `none` |
| `family` | int | 4, or 6 on an IPv6-only host; 0 with no default route |
| `previous` | string | Only on a change: the interface before, or `none` |

A change shows up within one sample on a Wi-Fi host, and within a minute on
a wired one. The collector remembers the last interface across a restart,
so a cable plugged in while the Pi was off is still marked.

Eight dashboards carry an **Uplink changed** annotation, a vertical marker
that reads *Uplink wlan0 → eth0 (wired)*: Overview, Target Detail,
Individual Pings, Side-by-Side, HTTP by Version, DNS Resolvers, Wi-Fi Link
and CPE Microcut Detection. Turn it off with the dashboard's annotation
toggles.

The alerter and the assistant read the same change points:

- The alerter treats a span with no default route as one of the monitor's
  blind spans. An episode inside it is *this Pi (it lost its own default
  route)*, never the line
  ([One episode, one message](alerting.md#one-episode-one-message)).
- In the MCP server, `system_status` has an `uplink` block with the last
  change within a week, and `get_loss_events` has `uplink_changes` when one
  falls in its window.

### Choosing the interface

SmokePing sends from whichever interface carries the default route. You
choose it on the host, with the route metric, and the choice applies to all
of the Pi's traffic. There is no per-probe interface setting: a probe bound
to an interface the host does not route through would measure a path no
real traffic takes.

With NetworkManager (Raspberry Pi OS), list the connections:

```bash
nmcli -t -f NAME,DEVICE,TYPE connection show
```

To keep measuring over Wi-Fi with a cable plugged in, give Ethernet a higher
metric than Wi-Fi's 600:

```bash
sudo nmcli connection modify "Wired connection 1" ipv4.route-metric 700 ipv6.route-metric 700
```

```bash
sudo nmcli connection up "Wired connection 1"
```

To never use Wi-Fi for traffic, even as a standby, stop it from installing a
default route. Replace `MyWiFi` with the connection name from the first
command:

```bash
sudo nmcli connection modify MyWiFi ipv4.never-default yes ipv6.never-default yes
```

Then check the `uplink-interface` line of `smoking-pi doctor --live`.

## The dashboard

**Wi-Fi Link** (folder *Network*) has one row per question, with an
`interface` picker:

1. **Link now**: SSID, BSSID, channel, width, signal, TX bitrate, time
   associated, and carrier drops in the range. Signal is green above
   −67 dBm, yellow down to −75 dBm, and red below.
2. **Signal**, with the −67 and −75 dBm lines dashed.
3. **Bitrate (PHY rate)**: the negotiated TX and RX rate.
4. **Data rate (throughput)**: bit/s and packets/s.
5. **Quality**: failures, retries, beacon loss and drops per second.
6. **Roaming and association**: the BSSID and the associated flag over
   time, and the cumulative carrier drops.
7. **Only on drivers that report it**, collapsed: noise floor and SNR,
   modulation, channel busy and link quality. It is empty on a Pi 5.

The **CPE Microcut Detection** dashboard has a Wi-Fi panel under its latency
panels, signal with TX failures per second, so that a cut and a signal dip
share a time axis.

## What the assistant and the alerter say

- **`get_wifi_stats(hours, interface)`** (MCP) answers "how is the Wi-Fi?"
  It returns the current association, the window's signal minimum, p10,
  median and maximum, the share of samples below `WIFI_WEAK_DBM`,
  disconnects, roams, failures, peak throughput, and the five weakest
  samples, each with a link to its moment. `system_status` carries a `wifi`
  block, so the assistant knows every other number crossed that link.
- **`diagnose_loss`** and the incident history call an episode *this
  host's Wi-Fi* when, for most of it, the radio heard nothing, lost its
  association or lost its carrier. They also call it the Wi-Fi when the
  signal had at least `WIFI_WEAK_SAMPLES` samples below `WIFI_WEAK_DBM`
  while the first hop cut out
  ([The diagnosis of the last hours](alerting.md#the-diagnosis-of-the-last-hours)).
  A radio that is not the default route is never blamed.
- **The weekly summary** counts the time the Pi's Wi-Fi heard nothing
  against the monitor's availability, never as a network episode, and says
  what the watchdog did.

| Setting | Default | Meaning |
| --- | --- | --- |
| `WIFI_WEAK_DBM` | `-75` | Signal below which a sample is weak |
| `WIFI_WEAK_SAMPLES` | `6` | Weak samples needed, one minute at a 10 s interval |

Rescale `WIFI_WEAK_SAMPLES` with `WIFI_SAMPLE_INTERVAL`.

## Writing queries against it

- Rates from counters: `derivative(unit: 1s, nonNegative: true)`.
- Totals over a range: `increase()`, not `spread()`. A reboot resets the
  counters, and `spread()` would count the fall. The disconnect count is
  `increase()` of `carrier_down_count`.
- The current state: `group(columns: ["_field"]) |> last()`. After a roam
  there are two `bssid` series, and a plain `last()` answers from both.
- In provisioned dashboards, select fields with `r._field == "…"`, never
  `pivot` and then `r.<field>`. The doctor reads every `r.<name>` as a tag
  and fails CI for a name no exporter writes as a tag.

## When the radio hangs

The reference Pi has lost every target at once for hours, with nothing
wrong on the network: its radio stayed associated and received nothing.
[Detection reliability](detection-reliability.md) has the evidence. This
section is about the radio itself.

### The signature

- Every target is at 100% loss in the same probe cycle, the LAN gateway
  too.
- `wifi_link` says the link is fine: `associated=1`, a normal signal,
  `uplink=1`, and `tx_packets` still climbing. `rx_packets` stays flat for
  the whole span.
- SSH to the Pi over Wi-Fi is dead.

The alerter treats that span as the monitor's own blind span: one silent
message about this Pi's radio, not an outage per target. `diagnose_loss`
calls it this host's Wi-Fi, deaf. `get_wifi_stats` does not return the raw
counter, but its `throughput_mbps.max_rx` drops to zero for the window.

### The suspected cause: power save

On a Raspberry Pi 5, the in-tree `brcmfmac` driver turns Wi-Fi power save
on by default: `iw dev wlan0 get power_save` answers `on`, and the kernel
logs `brcmf_cfg80211_set_power_mgmt: power save enabled` at boot.
NetworkManager leaves the driver's default alone when the profile says
`802-11-wireless.powersave: default` and `NetworkManager.conf` has no
`wifi.powersave` override.

"Associated, transmitting, receiving nothing until a reconnect" is the
failure widely reported for this driver family with power save on, and
turning it off is the usual advice. It is not proven here: the hangs left no
kernel messages, and there was no A/B run.

### If you decide to try it

!!! warning "You change the link you are logged in over"
    Power save is a host setting. On a headless Pi you reach it over the
    radio it changes, and a profile that comes back wrong needs a keyboard
    on the Pi. It also changes the measurement: with power save off, every
    target's latency floor may drop by a few milliseconds.

Do it in a way that undoes itself:

1. Turn it off until the next reboot. This does not drop the link:

   ```bash
   sudo iw dev wlan0 set power_save off
   sudo iw dev wlan0 get power_save   # → off
   ```

   `iw` lives in `/usr/sbin`, outside a normal user's `PATH`, so use `sudo`.
   Leave it for a few weeks. A hang with power save off rules the hypothesis
   out.

2. Make it persistent from a session that can lose the link, such as a
   wired console, or arm a revert first:

   ```bash
   sudo systemd-run --on-active=10m --unit=wifi-powersave-revert \
     sh -c 'nmcli connection modify "<profile>" 802-11-wireless.powersave 0 && nmcli connection up "<profile>"'
   sudo nmcli connection modify "<profile>" 802-11-wireless.powersave 2   # 2 = disable
   sudo nmcli connection up "<profile>"                                  # re-raises the link
   ```

   If the link comes back, cancel the revert with
   `sudo systemctl stop wifi-powersave-revert.timer`. Expect one partial
   probe cycle and possibly one transient `outage` from the alerter.

   `<profile>` is the active Wi-Fi connection's name, from
   `nmcli -t -f NAME,DEVICE connection show --active`. It is often the SSID.
   On Debian 13 and the Raspberry Pi OS based on it, netplan generates the
   profile as `netplan-wlan0-<SSID>` and writes the `modify` back to its
   YAML under `/etc/netplan/`. If step 1 already turned power save off, the
   `modify` alone is enough: it takes effect at the next activation, so
   skip `connection up` and the revert timer.

   After the next reboot, check that `sudo iw dev wlan0 get power_save`
   still says `off`.

3. Write the date down, for example in a CHANGELOG entry, so that a later
   shift in the latency floor can be read against it.

### Keep the journal across reboots

Raspberry Pi OS keeps the systemd journal in RAM to spare the SD card
(`/usr/lib/systemd/journald.conf.d/40-rpi-volatile-storage.conf`). The
reboot that ends a hang also erases its kernel messages. A capped override
keeps them, at the cost of some SD-card writes:

```bash
sudo mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nStorage=persistent\nSystemMaxUse=200M\nSystemKeepFree=1G\n' |
  sudo tee /etc/systemd/journald.conf.d/50-persistent.conf >/dev/null
sudo systemctl restart systemd-journald
```

After the next unexplained outage, `journalctl -b -1 -k` shows the kernel
messages of the previous boot, including what `brcmfmac` said before it went
quiet. On distributions without that RAM-only file, the journal is usually
persistent already.

### If it hangs again

A reboot ends a hang. `sudo smoking-pi watchdog enable` makes the host
reload the Wi-Fi driver, then reboot, when nothing answers through Wi-Fi
([Watchdog](watchdog.md)). Without the watchdog, power cycle the Pi.

