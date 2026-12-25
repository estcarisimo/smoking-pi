# IPv6 gating

Without global IPv6, every IPv6 target charts a flat 100% loss. That looks
like an outage but only means this network has no IPv6. config-manager
checks whether the host reaches the IPv6 Internet, and leaves IPv6 targets
(the `FPing6` probe) out of the generated `Targets` file when it does not.
The targets stay in the database as configured. They come back on their own
once a recheck sees IPv6 working.

## The check

All three must pass:

1. **A global unicast address** in `2000::/3`. A ULA address in `fd00::/8`,
   including Tailscale's `fd7a:115c:a1e0::/48`, does not count, and neither
   does a link-local address in `fe80::/10`. Linux reports ULA addresses as
   `scope global`, so `ip -6 addr show scope global` alone is not the test.
2. **A default IPv6 route.** A default route of type `unreachable`,
   `prohibit` or `blackhole` does not count.
3. **A reply from a probe host.** One reply from any address in
   `IPV6_PROBE_HOSTS` is enough. This ping runs only when the first two
   pass.

The check runs inside the SmokePing container, which uses the host's
network. config-manager's own Docker network has no IPv6, so a check from
there would always say no.

## When the verdict changes

The check runs at startup, before the first configuration is generated,
and then every `IPV6_RECHECK_INTERVAL` seconds. The configuration is
regenerated only when the verdict flips:

- IPv6 starts working: the targets return, and SmokePing reloads.
- IPv6 stops working: the targets drop out instead of charting 100% loss.

A check that cannot run, because the SmokePing container is down or
Docker does not answer, keeps the previous verdict. Before the first
successful check the verdict is unknown, and IPv6 targets stay in.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `IPV6_MODE` | `auto` | `auto` checks the host, `force` always keeps IPv6 targets, `off` always leaves them out |
| `IPV6_PROBE_HOSTS` | `2001:4860:4860::8888,2606:4700:4700::1111` | Addresses to ping, comma-separated |
| `IPV6_RECHECK_INTERVAL` | `900` | Seconds between rechecks |

On Pro, change them with `smoking-pi config set`, for example
`smoking-pi config set IPV6_MODE force`. Use `force` when the check cannot
see IPv6 that works, for example when outbound ICMP is filtered. Rechecks
run only in `auto` mode.

## Inspecting the current verdict

```bash
curl -H "Authorization: Bearer $CONFIG_API_TOKEN" \
  http://localhost:5000/ipv6-status
```

```json
{
  "available": false,
  "reason": "no global IPv6 address on this host (only ULA/link-local, which cannot route to the IPv6 internet)",
  "addresses": [],
  "mode": "auto",
  "checked_at": "2026-12-17T09:00:00",
  "measurements_allowed": false,
  "recheck_interval": 900
}
```

To check again now, and regenerate the configuration if the verdict flips:

```bash
curl -X POST -H "Authorization: Bearer $CONFIG_API_TOKEN" \
  http://localhost:5000/ipv6-status/refresh
```

While IPv6 targets are left out, a comment near the top of the generated
`Targets` file gives the reason.

## Alerts

The alerter's `ipv6_down` rule fires when every IPv6 target is at 100% loss
while IPv4 is healthy. With gating, it means that IPv6 worked and then
broke. A host that never had IPv6 writes no IPv6 points, so the rule does
not fire there. When IPv6 breaks, the next recheck drops the targets, and
the incident clears once their last points leave the rule's window, three
steps or 15 minutes as shipped.
