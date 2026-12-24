# HTTP/1.1, HTTP/2, HTTP/3 and TCP probes

ICMP says the path is up. These four probes say whether a web server
answers over each HTTP version, how fast, and what the TCP handshake costs
underneath. All of them run in the SmokePing container.

| Probe | Class | One sample | Tool |
| --- | --- | --- | --- |
| `CurlHTTP1` | `Curl` | `HEAD https://<host>/` over HTTP/1.1 | static curl |
| `CurlHTTP2` | `Curl` | The same over HTTP/2 (TLS with ALPN `h2`) | static curl |
| `CurlHTTP3` | `Curl` | The same over HTTP/3 (QUIC, `--http3-only`) | static curl |
| `TCPPing` | `TCPPing` | SYN to SYN/ACK on port 443 | `tcpping` (`tcptraceroute`) |

The HTTP probes take 3 samples every 300 seconds, and the TCP probe takes 5.
Keep `pings` low. Twenty requests per cycle is unfriendly to the server.
[Measurement budget](measurement-budget.md) lists what one sample costs in
bytes.

## What the Curl sample measures

The sample answers two questions: does the server answer over this HTTP
version, and how fast. SmokePing's `Curl` probe records `time_total` minus
`time_namelookup`. That is the TCP or QUIC connect, the TLS handshake, the
request and the response headers. DNS is left out, so a slow resolver does
not show up as a slow site. The [DNS probes](dns-probes.md) measure the
resolver. Redirects are not followed, so a `301` is timed as a `301`.

The status code is not checked. Some servers answer `HEAD /` with a `405`
(www.netflix.com) or a `503` (www.amazon.com's bot protection). The server
still answered over that version after a full handshake, so the sample is
timed like a `200`. A sample fails when curl fails: no connection, a TLS
error, a timeout, or the wrong HTTP version.

All three HTTP probes run one binary, `/usr/local/bin/curl-h3`, a static
build of [stunnel/static-curl](https://github.com/stunnel/static-curl)
with HTTP/3 support. One TLS stack for all three means a difference between
versions is the protocol, not the build.

### The version is enforced, not just requested

`--http2` asks for HTTP/2 and accepts HTTP/1.1 if the server does not offer
`h2`. Charted under HTTP/2, that sample would be wrong. Each probe prints
the negotiated version with its own `-w` format, and `expect` turns any
other version into a loss:

```yaml
probes:
  CurlHTTP2:
    module: Curl                       # the SmokePing class; the name is ours
    binary: /usr/local/bin/curl-h3
    step: 300
    pings: 3
    forks: 5
    timeout: 10
    urlformat: https://%host%/
    require_zero_status: 'yes'
    extrare: '/;/'
    extraargs: '--http2;-s;-I;-o;/dev/null;-w;Time: %{time_total} DNS time: %{time_namelookup} Redirect time: %{time_redirect} HTTPv=%{http_version}\n'
    expect: HTTPv=2
  TCPPing:
    binary: /usr/bin/tcpping
    step: 300
    pings: 5
    forks: 5
    port: 443
```

A downgrade, a failed QUIC handshake and a timeout all count as loss. The
**Failed fetches** panel shows that loss. `extrare = /;/` splits
`extraargs` on semicolons, because the `-w` format contains spaces.

Probes live in `probes.yaml` in the config directory. The defaults are in
[`shared/modules/config-manager/templates/probes.yaml`](https://github.com/estcarisimo/smoking-pi/blob/main/shared/modules/config-manager/templates/probes.yaml).
`module` is the one key that is not SmokePing's. It names the SmokePing
class, so several probes can share the `Curl` class under names of your
choice.

## Targets

Google, Cloudflare and Facebook ship as examples, each over HTTP/1.1, 2
and 3, and over TCP. The Google entries look like this:

```yaml
  http:
    - {name: Google_h1, host: www.google.com, title: Google HTTP/1.1, probe: CurlHTTP1, category: http}
    - {name: Google_h2, host: www.google.com, title: Google HTTP/2,   probe: CurlHTTP2, category: http}
    - {name: Google_h3, host: www.google.com, title: Google HTTP/3,   probe: CurlHTTP3, category: http}
  tcp:
    - {name: Google_tcp443, host: www.google.com, title: Google TCP 443, probe: TCPPing, category: tcp}
```

Keep the `_h1`, `_h2` and `_h3` suffixes. The exporters read the HTTP
version from the suffix, and the dashboard groups the three versions of
one site by removing it. In the web admin's add form, pick **HTTPS fetch**
and a version, and the form adds the suffix. The form also offers **TCP
connect (port 443)**.

`host` is a hostname, not a URL. The probe asks for `https://<host>/`. To
probe a path or another port, change `urlformat` on the probe, which
changes it for every target of that probe, or add another probe.

## Where the data lands

| Section | Measurement | `probe_type` tag |
| --- | --- | --- |
| `HTTP` | `http_latency` | `http1`, `http2`, `http3`, or `http` without a suffix |
| `TCP` | `tcp_latency` | `tcpping` |

The fields have the same shape as `dns_latency`. Each sample is a field
(`ping1` to `ping3` on the HTTP probes, `ping1` to `ping5` on TCP), and
`median` is the median. Times are in seconds. Loss is `loss`, a 0 to 1
ratio, in InfluxDB, and `packet_loss`, a percent, in ClickHouse.

The **HTTP by Version – Side-by-Side** dashboard shows, for each site, the
median time of the three versions on one panel and the failed-fetch share
next to it. The TCP handshake time of every target is underneath. It exists
for InfluxDB and for ClickHouse. The ClickHouse variant returns data
through Grafana's query API but has not been looked at in a browser.

## Reading the numbers

- **The TCP handshake is about one round trip.** Everything above it is
  protocol cost. TLS 1.3 adds one more round trip, and TLS 1.2 adds two.
  The request adds one more, and the server adds its own time.
- **HTTP/3 is not faster on a clean link.** QUIC gains on loss recovery and
  connection migration. On a wired path with no loss, it often lands within
  a few milliseconds of HTTP/2, sometimes behind it. It should pull ahead
  when the loss panel is above zero.
- **Failures on one version only are the signal to look for.** HTTP/3
  failing while HTTP/1.1 and HTTP/2 succeed usually means something on the
  path drops or rate-limits UDP port 443. All three failing is the site or
  the path.
- **A target must accept a cold QUIC connection.** `--http3-only` does not
  read `Alt-Svc`, so a site that advertises `h3` only there shows HTTP/3
  loss. The three shipped sites accept it.

## Adding a probe that is not shipped

1. **A class and binary SmokePing already has** (`Curl`, `TCPPing`, `DNS`,
   `SSH`, `TraceroutePing`): add the probe to `probes.yaml`, as above.
2. **A class whose binary is missing** (`openssl` for a raw TLS probe,
   `mtr`): add one `apk add` line to `shared/modules/smokeping/Dockerfile`.
3. **A class SmokePing does not have**: add a `.pm` file to the repository
   and copy it into `/usr/share/smokeping/Smokeping/probes/`. SmokePing
   loads any `Smokeping::probes::Foo` by name. For example, a short
   subclass of `Curl` with a `-w` format of `time_appconnect` minus
   `time_connect` would chart the TLS handshake alone.
