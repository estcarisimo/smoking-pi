# Alerting engine (`alerter`)

The alerter is a Pro service that reads the measurements every minute. It
tells you when the home's Internet is down, when packet loss is broad enough
to matter, when either ends, and when this Pi could not measure for a quarter
of an hour. Its rules are plain thresholds with no language model, so the same
measurements always give the same message.

## Turn alerts on {#notifier-modes-notify_mode}

Choose where alerts go:

```bash
sudo smoking-pi alerts --telegram                          # a Telegram bot of your own
sudo smoking-pi alerts --openclaw --to telegram:<chat id>  # an OpenClaw gateway on this Pi
sudo smoking-pi alerts --webhook                           # any URL that takes a JSON POST
sudo smoking-pi alerts --off                               # evaluate and log, send nothing
```

With no option, the command asks. Each choice sets `NOTIFY_MODE` and its
keys, turns on the `alerts` profile, recreates the alerter, and prints the
alerter's delivery check. A healthy check reads like this:

```text
INFO alerter.notifier: Delivery preflight: http://127.0.0.1:18789/tools/invoke reachable, 'message' tool permitted (HTTP 200)
```

Any other line says what is wrong, and `smoking-pi logs alerter` shows the
rest. Add `--test` to send one labeled message. The check shows that the
receiver would accept a message, and only a message that arrives proves that
the recipient is right.

`sudo smoking-pi alerts status` shows where alerts go, when the weekly summary
goes, the quiet hours, and the dead man's switch.
`sudo smoking-pi enable alerts` turns the alerter on without delivery. It logs
every episode and sends nothing.

### Telegram, with a bot of your own

`sudo smoking-pi alerts --telegram` explains how to make a bot (in Telegram,
`@BotFather`, then `/newbot`) and asks for its token, hidden as you type. It
then asks you to send the bot any message, reads your chat id from it, and asks
before it uses that chat. A bot can write only to someone who wrote to it first,
so `chat not found` usually means that nobody has messaged the bot yet.

If OpenClaw or another program already uses the bot, give the chat with
`--to CHAT_ID`. Finding the chat marks the bot's incoming messages read, so
the other program could lose one. With OpenClaw set up, `OPENCLAW_TO` is
`telegram:CHAT_ID`. Alerts through a shared bot do not enter OpenClaw's
conversation, so the assistant does not know about them.

`sudo smoking-pi config set TELEGRAM_BOT_TOKEN` replaces the token, read from a
prompt or stdin. The alerter never logs it. A send that got no answer is
retried, so the same alert can arrive twice.

### OpenClaw

`sudo smoking-pi alerts --openclaw --to telegram:<chat id>` takes the gateway
token from your `~/.openclaw/openclaw.json` when there is one, or asks for it.
The recipient is in OpenClaw's address form, `telegram:123456789`, and a bare
chat id is not delivered. To find yours, run
`openclaw gateway call sessions-list` and read `deliveryContext.to`.

The alerter calls the gateway's `message` tool at
`POST {OPENCLAW_URL}/tools/invoke`, so `tools.allow` in `openclaw.json` must
permit `message`. The delivery check tells a filtered tool
(`Tool not available: message`) from a rejected token (401) and an unreachable
gateway. A send that reached the gateway is never sent again, even when the
gateway answered with a failure, because the gateway replays it from its own
queue.

With `OPENCLAW_PUSH=agent` (`smoking-pi openclaw --push agent`), the agent
writes an opening message in the conversation where you reply. See
[Push through the agent](openclaw-integration.md#push-through-the-agent) and
the full [OpenClaw integration](openclaw-integration.md).

### A webhook

`sudo smoking-pi alerts --webhook` reads the URL at a prompt or from stdin,
because the URL is often the credential itself. For a bearer token, run
`sudo smoking-pi config set ALERT_WEBHOOK_TOKEN`. The alerter POSTs JSON, with
a 10 s timeout and three attempts:

```json
{
  "type": "alert",
  "rule": "episode",
  "kind": "degradation",
  "severity": "warning",
  "target": null,
  "message": "🟡 Internet with packet loss since 19:30 (15 min)\nProbable cause: your provider, beyond the modem (high confidence).\n...",
  "episode": {"key": "episode:12", "class": "upstream", "cause": "...",
              "confidence": "high", "start": 0, "end": 0, "material": true},
  "state": {"first_seen": 0, "notified_count": 1},
  "ts": "2026-01-01T00:00:00+00:00"
}
```

`type` is `alert`, `recovery`, `report`, `weekly`, `held` or `undelivered`.
An episode's message adds `kind` (`down`, `degradation`, `update`,
`recovery`, `monitor`, `night`) and its `episode` record. `message` is plain
text.

### Times in messages

```bash
sudo smoking-pi alerts --digest-tz America/Chicago
```

Every time a message prints is in `DIGEST_TZ`, then `TZ`, then UTC. The same
zone sets the weekly summary's schedule and the quiet hours. A time today
reads `20:40`, and another day's carries its date, `28 Oct 20:40`. With no
zone set, the time names the zone in use (`01:40 UTC`).

### When this host goes silent: the dead man's switch

Every alert comes from the Pi being watched, so when it hangs or loses power,
silence reads as "all well". A check-in service outside the house closes that
gap. The alerter checks in every 5 minutes, and the service alerts you when the
check-ins stop.

1. On [healthchecks.io](https://healthchecks.io), free, or a self-hosted
   Healthchecks, add a check with a period of 5 minutes and a grace of 10.
   Connect it to where you want the alert.
2. Give the alerter the check's ping URL. The URL is a credential, so the
   command reads it hidden or from stdin, then prints the first check-in:

    ```bash
    sudo smoking-pi alerts --deadman
    ```

3. Pause the check once in the service to see its alert reach you.

After 5 minutes unable to read InfluxDB, the alerter checks in at `URL/fail`,
and the service reports that at once. The check-ins use about 300 requests a
day, roughly a megabyte of the [usage budget](measurement-budget.md). The
switch covers the alerter being alive and judging, not delivery. With
`ALERT_INTERVAL` above 5 minutes, set the check's period to match.
`sudo smoking-pi alerts --deadman off` turns it off.

## One episode, one message

Every minute the rules read the last minutes of measurements and produce
signals. Signals about the same fact join one *episode*: an outage, the
exporter it stalls, the watchdog's driver reload, and the cut when the Wi-Fi
reconnects are one episode. At most one episode is open. You are told about
the episode, never about each rule.

An episode closes once no signal has had evidence for `ALERT_RESOLVE_AFTER`
(15 minutes, never under three probe cycles). It never closes while the
monitor is blind or while no destination reports.

The alerter first subtracts what the monitor could not hear: this Pi's deaf
radio, its lost default route, an upgrade, a watchdog action, its unreadable
database, its stalled exporter. Each blind span is widened by one probe cycle
on each side. An episode that is all blind is a *monitor* episode, never an
Internet one.

Each episode gets one cause, with a confidence:

| Class | The message says | When |
|---|---|---|
| `monitor` | *this Pi's radio*, *this Pi*, *an upgrade*, *this Pi's own DNS* | Nothing about the network was heard |
| `local_link` | *your line (the modem or the line to the ISP)* | Nearly everything lost, the first hop too |
| `upstream` | *your provider, beyond the modem* | Broad loss while the first hop answered |
| `destination` | *just Netflix*, *IPv6 only* | One or a few destinations, the rest fine |
| `undetermined` | *undetermined* | Below medium confidence, and the message does not guess |

The first hop is the ISP gateway, which the 10 s CPE probe measures.

### What is pushed, and what is recorded

Only these are pushed:

| What | Message | Sound |
|---|---|---|
| The home's Internet down | `🔴 Internet down since …` | Sounds |
| A [material](#what-is-material) degradation | `🟡 Internet with packet loss since …` | Sounds by day |
| The end of either | `✅ Internet back after …`, `✅ Packet loss over after …` | Silent |
| The monitor blind for 15 minutes or more | `🛠 This Pi could not measure the network from … to …` | Silent |
| A change of cause, or a jump in breadth | `🔁 Update on …`, at most two | Silent, unless the Internet goes down |

The Internet is down when nearly every destination (`WIDESPREAD_PCT`, 80 %)
lost everything for three heard probe cycles in a row. The end gives the real
duration, who was affected, and the final cause, and it says *This corrects
the first message* when the reading changed. A jump in breadth is 30 points or
more. The monitor's message (`MONITOR_BLIND_MIN_MINUTES`) goes once, when the
Pi can measure again. While the Pi is blind, only the
[dead man's switch](#when-this-host-goes-silent-the-dead-mans-switch) can tell
you.

Everything else is recorded and never pushed, its end included: loss at one or
two destinations, a cut of the line under a minute (`MICROCUT_MAX_S`), a
watchdog action resolved in under 15 minutes, upgrades, resolver changes, and
every consequence of an open episode. Nothing is repeated. A per-destination
signal active for six hours, such as a host that never answers ICMP, is that
destination's state and stops counting.

The record is `episodes` in `state.json`: the open one, and those closed in
the last 30 days, at most 500. Each has its class, cause, evidence, and, when
it was not material, the conditions it missed (`unmet`). The MCP
`list_alert_state` shows the open episode and those of the last day, so "why
was I not told?" has an answer.

### What a message says

A message opens with what happened and since when. Then come the probable
cause with its confidence, up to three supporting signals and the strongest
contrary one, each with its number, and one link to the episode's time range.
Destinations are named by their service (`smoking-pi taxonomy`), never by a
target or rule name. With OpenClaw connected, an opening message ends
*Reply "ack" to the assistant to silence this episode.*

```text
🟡 Internet with packet loss since 19:30 (15 min)
Probable cause: your provider, beyond the modem (high confidence).
• 16 of 23 destinations lost packets; never all at once
• your router answered normally (10%, its usual 10%)
• this Pi's Wi-Fi was stable (-50 dBm, no cuts)
See 19:25–19:45 → http://smoking-pi.local:3000/d/smoking-pi-overview-v1?from=…&to=…
```

A contrary signal reads `Against: Netflix alone lost 30%.` The end is silent:

```text
✅ Packet loss over after 3h 30m (19:30 to 23:00)
Cause: your provider, beyond the modem (high confidence).
Affected: 16 of 23 destinations.
```

The radio deaf, and the watchdog reloading its driver:

```text
🛠 This Pi could not measure the network from 14:05 to 14:27 (22 min)
Cause: this Pi's Wi-Fi radio stopped receiving (high confidence).
The watchdog reloaded the Wi-Fi driver at 14:22.
What the network did meanwhile is unknown.
```

Telegram gets HTML, directly or through OpenClaw's `telegram` channel. A
webhook and other OpenClaw channels get plain text, and `ALERT_MARKUP=plain`
turns HTML off everywhere. A message has 4096 characters, or 1024 as a chart's
caption. When it does not fit, the extra signals go first, then the contrary
one, then the link. The head, the cause and the first signal always stay.

### The chart

The opening message of a material episode carries one chart: the destination
that lost most, with the others of its category as context. Updates, ends and
the monitor's message carry none. No chart goes while the outbox holds
anything, and any failure sends the text alone.

![An incident chart for one target: latency triples and loss rises above the 20% threshold where the alert is marked](img/chart-alert.png)

Latency is on top, as the median with the spread of the pings shaded and the
same-category peers in gray. Loss is underneath, with `HIGH_LOSS_PCT` (20) as
a line, or `MICROCUT_LOSS_PCT` (50) on the ISP gateway's chart. A vertical line
marks when the episode opened. When a few windows peak far above the rest, a
note in the corner gives how many were clipped and the maximum.

`CHART_THEME=dark` draws the same chart on a dark page:

![The same chart with CHART_THEME=dark](img/chart-dark.png)

Contributors regenerate both images with `tools/chart-examples/render.py`.

### Links in a message {#the-links-row}

A message carries at most one link, on the home address that
`smoking-pi links` sets. An episode's link opens the Overview, or the Wi-Fi
link dashboard for this Pi's radio, over the episode's own minutes. The weekly
summary's opens the Connection quality dashboard over its week, and a
recurring window's opens its last occurrence. Without `smoking-pi links`,
messages carry no link.

Every link points at Grafana, and the reader signs in. There is no public
link. Grafana snapshots would make a permanent URL that anybody can open, so
the stack turns them off with `GF_SNAPSHOTS_ENABLED=false`. It also sets
`GF_SNAPSHOTS_EXTERNAL_ENABLED=false`, because Grafana turns external
snapshots on by default, and they publish to the third-party
`snapshots.raintank.io`.

### What is material

An episode is material when all five conditions hold on the minutes the
monitor could hear. The thresholds are constants in `common/definitions.py`,
shared with the weekly summary and the MCP tools:

| Condition | Threshold | Constants |
|---|---|---|
| Measurable | Something heard outside the blind spans | |
| Breadth | 30 % of reporting destinations, or half of each of 2 categories | `MATERIAL_BREADTH_PCT`, `MATERIAL_MIN_CATEGORIES`, `MATERIAL_CATEGORY_SHARE` |
| Persistence | 15 minutes of broad cycles, or 2 broad episodes in an hour | `MATERIAL_MIN_MINUTES`, `MATERIAL_MIN_EPISODES`, `MATERIAL_EPISODES_WINDOW_S` |
| Magnitude | Mean loss of 5 % or more over every reporting destination | `MATERIAL_LOSS_PCT` |
| Novelty | Not part of an open episode or a [recurring window](#recurring-patterns) | |

Breadth needs at least 3 destinations reporting. One site with a web server
and a name server in two categories is still one site. The gate also defines a
slowdown, median latency at twice the same hours a week before
(`MATERIAL_LATENCY_RATIO`), but no rule measures that yet.

### Recurring patterns

A loss window that comes back at the same hours is said once when it appears
and once when it is gone. The weekly summary counts it in between.

A pattern forms when closed episodes of the last 7 days, material in all but
novelty and of class `upstream`, `local_link` or `destination`, fall in the
same band of hours on at least 3 days (`RECURRING_MIN_DAYS`). The band is in
`DIGEST_TZ`, widened to the half hour. Only days the monitor heard count. A
day whose band was heard for less than half its length counts neither way.

Both messages are silent, at most one a day. The first goes on the third day,
at the minute it would have alerted:

```text
🔁 For the 3rd evening in a row, packet loss on most destinations from 19:30 to 23:00.
Probable cause: your provider, beyond the modem, at peak hour (high confidence).
• 3 of the last 3 evenings
• 14 of 18 destinations lost packets, 5–6%
This is evidence you can show your provider.
```

The second goes after 3 observed days in a row without it: *✅ The evening
packet loss (19:30 to 23:00) did not come back for 3 days; last seen
Tuesday.* In between, `smoking-pi alerts history` shows its episodes as
`recorded`, *part of a recurring loss window, already told*. The MCP
`list_alert_state` lists the patterns, so an assistant can answer "is this
normal for this hour?".

Only the usual evening is part of a pattern. More than twice its worst loss, or
5 points above it, or 30 points more breadth than usual, is alerted as any other
episode. An Internet down is always pushed. `mute_alerts(rule="pattern")`
silences the two messages. A known limitation is that a pattern has one class,
so evenings read alternately as *your provider* and *your line* make two
half-patterns that may never reach 3 days each.

## Quiet hours

```bash
sudo smoking-pi alerts --quiet 23:00-07:00
sudo smoking-pi alerts --quiet off
```

Between `QUIET_FROM` and `QUIET_UNTIL` nothing sounds, the Internet down
included. An episode still open when quiet hours end is alerted then, and it
sounds. An episode that began and ended in the night goes, if it was material,
into one silent message at the end:

```text
🌙 Quiet hours, 02:55 to 07:00 — held overnight:
🟢 Nothing open now.
🔴 Internet down · 02:00 → ✅ 02:40 — probable cause: your line, the modem or the line to your provider
```

A silent message, such as the end of an episode told by day, goes as it is.
The times are in `DIGEST_TZ`, and a span may cross midnight. Quiet hours are
off while either value is empty or unreadable, and the alerter logs a warning.
Turning them off sends what was held on the next cycle. The MCP
`list_alert_state` shows what waits (`held`), so an assistant asked at 4 a.m.
does not answer "all quiet".

## Muting alerts without losing them

You mute through the assistant, in plain words: "mute amazon for two hours,
I'm reflashing the router". The MCP tools are `mute_alerts`, `unmute_alerts`,
`ack_incident` and `list_alert_state`.

A mute keeps a *signal* out of every episode, so its loss neither opens nor
extends one. A mute by the key `episode:<id>` keeps one *episode* unsaid,
with no alert, update or end, while it is still recorded.

Muting is the one feature that can make you miss an outage, so it has limits:

- A mute lasts 24 hours at most. A longer request is clamped, and the answer
  says what was granted.
- `list_alert_state` lists the active mutes.
- An episode muted from its first message gets no end message, and one
  acknowledged after it was told (`ack_incident("episode:<id>")`) says nothing
  more. After a mute by target or rule, the episode's end is still told.
- An acknowledgment ends when its incident recovers. The same key opening
  again is a new problem, and it alerts.
- `unmute_alerts(all=True)` clears every mute.
- A missing or corrupt mutes file means everything alerts.
- Unmuting replays nothing that the mute kept out.

The MCP server writes the mutes file and the alerter mounts it read-only. The
alerter writes `state.json` and the MCP server mounts it read-only. Both write
a temporary file and `os.replace` it, so a reader never sees a torn file.
Contributors must never make either writer write in place.

## The weekly summary

Once a week the alerter says what the week added up to, only when the week is
news. It is off by default and needs `NOTIFY_MODE` set to deliver.

```bash
sudo smoking-pi alerts --weekly mon 08:00 --digest-tz America/Chicago
sudo smoking-pi alerts --no-weekly
```

`--weekly` takes a day (`mon` to `sun`, or the full name) and a 24-hour time,
and checks both before it writes anything. It also works with a delivery
mode: `--openclaw --to telegram:<id> --weekly mon 08:00`.

The week is the seven calendar days before 00:00 of the summary's day, against
the seven days before it. In this order, the summary gives:

1. A good, mixed or bad week by cause, then the three longest material
   episodes: when, how long, how many destinations, how much loss.
2. Recurring windows, each with its days this week, and a pattern gone
   that week once.
3. The monitor: the share of the week it could measure, what the watchdog
   did, and how many upgrades ran.
4. Destinations: at most three with loss of their own of 5 % or more.
5. One link to the Connection quality dashboard over exactly that week.

```text
🔴 Bad week, 26 Oct – 1 Nov: your line worse (31 min; the week before: none).

What happened
🟡 Wed 28 Oct 20:40, 31 min: your line — 18 of 30 destinations, 25 % loss.

The monitor
🟢 It measured 100.0 % of the week.
🟡 The watchdog reloaded the Wi-Fi driver once.

Destinations
🟡 Netflix: 7.2 % loss of its own.
http://192.168.1.10:3000/d/connectivity-quality-v1?from=1792990800000&to=1793599200000
```

### When it is not sent

A week with no [material](#what-is-material) episode, no recurring window this
week or the week before, and the monitor measuring at least 99 % of it sends
nothing. The alerter logs one line:

```text
INFO alerter.weekly: Weekly for 26 Oct – 1 Nov not sent: no material episode, no recurring window, the monitor measured 100.0 % of the week
```

It never claims a quiet week it did not check. When it cannot read the week,
it tries again 30 minutes later, three times, and then gives up that week with
`last_error` in its state. A Pi that was off at the scheduled time sends the
summary when it is back the same day. A summary more than a day late is
skipped. For a week the alerter's own record does not cover, such as the first
after an upgrade, the [incident history](#incident-history) stands in.

### Who sends it

With `NOTIFY_MODE=openclaw`, `OPENCLAW_PUSH=agent` and `OPENCLAW_WEEKLY=agent`,
the `Smoking Pi weekly` automation that `smoking-pi openclaw` sets up sends
it, through the agent
([Heartbeat and weekly through the agent](openclaw-integration.md#heartbeat-and-weekly-through-the-agent)).
Otherwise the alerter sends it. Both judge the week with the same code
(`common/weekly.py`).

## What it told you, and what happened

### The notification ledger: what it told you

Every notification the alerter decides on is one entry in a ledger, kept for
30 days.

```bash
smoking-pi alerts history
```

It prints one line per notification of the last seven days: the time, the
kind, the outcome, and the first line of the text. `--days N` (1 to 30),
`--kind KIND` and `--json` (every field) narrow or widen it. The alerter reads
its own ledger, so it must be running.

| Outcome | Meaning |
|---|---|
| `sent` | Delivered |
| `handed` | The OpenClaw gateway has it and delivers it from its own queue |
| `queued` | Joined the outbox without a try |
| `held` | Waiting for quiet hours to end |
| `failed` | Tried and not delivered. It waits in the outbox |
| `skipped-duplicate` | Already said, so not handed over again |
| `recorded` | The policy decided not to send it |

`queued→sent` or `held→sent` means that a later summary carried it. The kinds
are `alert`, `update`, `recovery`, `monitor`, `episode` (closed with nothing
pushed), `pattern`, `watchdog`, `outbox_summary`, `quiet_bundle`, `weekly`
and `report`.

An entry keeps the text exactly as handed to the transport. The ledger is
`ledger.jsonl` beside `state.json`, at most 5,000 entries. Assistants read it
through `get_notification_history` and the web admin's chat. For an external
journal, the optional [incident feed](external-agents.md) returns decisions
with stable event and episode IDs.

### Incident history

Every half hour, the alerter diagnoses the last `INCIDENT_HISTORY_HOURS` (12)
and writes down each loss incident that ended more than 30 minutes ago. A
longer incident is diagnosed again with the window doubled, up to a week. The
incidents go into InfluxDB as `loss_incident` and stay as long as the
measurements do.

Assistants read them through `get_incident_history`, up to a year back. The
*Smoking Pi Overview* and *Target Detail* dashboards draw each one as a red
region, with its class, confidence and summary on hover. The history needs
InfluxDB, so in ClickHouse mode nothing is written. `INCIDENT_HISTORY_HOURS=0`
turns it off.

### The diagnosis of the last hours

When an episode is alerted, the alerter also diagnoses the last
`ALERT_DIAGNOSIS_HOURS` (3) the way the assistants' `diagnose_loss` does. It
never replaces the episode's cause. When it points elsewhere at high or medium
confidence, it is the message's contrary signal: *Against: the last hours'
diagnosis points at …*. It gets 20 seconds, and on any failure the alert goes
without it. `ALERT_DIAGNOSIS_HOURS=0` turns it off.

## When delivery fails: the outbox

A notification that cannot be delivered waits in the outbox. While anything
waits there:

- New notifications join it, without a chart, instead of going into a dead
  link.
- The alerter checks whether delivery can leave the house, once a minute at
  first and then up to every 10 minutes. It connects to `api.telegram.org:443`,
  the webhook's host, or `1.1.1.1:443` for another OpenClaw channel.
- It then delivers one message: a single notification younger than 10 minutes
  as it was, or else a summary, type `undelivered`, of what is open now and
  each incident once.
- If the receiver refuses the summary three times while the network is up, a
  plain fallback with only counts goes instead.

The outbox holds at most 100 notifications, and the oldest go first.
`list_alert_state` shows what waits (`undelivered`). A message that was sent,
handed to the gateway, or told in a summary is never handed to a transport
again. A crash between a send and the end of that cycle
sends it again on restart.

## A fleet's lead alerts for probes that cannot

A [probe with no store](probe-no-store.md) (`MEASUREMENT_SINK=spool`) runs no
alerter. Its fleet agent says so in every heartbeat (`alerts_by_lead`), and a
lead with the `fleet-lead` profile and its alerter running alerts for it too.

- The same pipeline. Each such probe gets everything on this page, run on
  its own bucket with its own state in `nodes/<id>/` beside the lead's. Every
  message starts with `📍 Probe <name · site>`, a webhook body carries
  `node: {id, label}`, and links open the lead's Fleet dashboards.
- Late data is not news. A probe whose newest point is more than 15
  minutes old is not judged. Late loss is in its charts, not in an alert.
- A probe that stops sending is the alert. After 30 minutes with no new
  points, the lead says so once: `🟠 Probe …: no measurements since …`. When
  the points are current again, it says that once, quietly. Both read the
  probe's own clock. A clock more than 15 minutes off reads as behind, or never
  behind, and the fleet agent logs it.
- One lead alerts. A probe is alerted for only from a directory row that
  the serving lead wrote in the last 150 seconds, so a standby never alerts for
  one. After a failover, an episode open across the move is opened again by
  the new lead, once.
- The lead's own alerts never wait for a probe's run. Only the running
  service alerts for probes: `main.py --once` by hand judges the lead alone.
- It tells the probe to trace. While a shared loss episode lasts, the
  probe's path meter traces its destinations, if it is on
  ([Traces during a loss episode](probe-no-store.md#traces-during-a-loss-episode)).
- A probe's history stays apart. Its ledger, outbox and episodes are under
  `nodes/<id>/`, so the web admin and the MCP "what was I told" answer for the
  lead alone. `ALERT_MAX_PER_HOUR` counts per probe.

Not done yet: a probe's own weekly summary, incident history and mutes. Mutes
are by target name, so a mute on a target mutes it for every probe. A dedicated
lead (`role lead`) runs no alerter and alerts for no probe.

## Settings

The `smoking-pi alerts` options write most of these. To change one directly,
run `sudo smoking-pi config set KEY VALUE`. A secret is asked for, never taken
from the command line. `smoking-pi config describe KEY` explains one. An empty
key takes the default below.

### Delivery

| Variable | Default | Meaning |
|---|---|---|
| `NOTIFY_MODE` | `off` | `off`, `telegram`, `openclaw` or `webhook` |
| `TELEGRAM_BOT_TOKEN` | | Your bot's token from `@BotFather`. A secret |
| `TELEGRAM_CHAT_ID` | | The chat the bot writes to, `-100…` for a group |
| `OPENCLAW_URL` | `http://127.0.0.1:18789` | The OpenClaw gateway |
| `OPENCLAW_HOOK_PATH` | `/tools/invoke` | Appended to `OPENCLAW_URL`. Change it only for a proxy |
| `OPENCLAW_GATEWAY_TOKEN` | | `gateway.auth.token` in `openclaw.json` |
| `OPENCLAW_HOOK_TOKEN` | | Old name of the gateway token. `OPENCLAW_GATEWAY_TOKEN` wins |
| `OPENCLAW_CHANNEL` | `telegram` | The delivery channel |
| `OPENCLAW_TO` | | The recipient, such as `telegram:123456789` |
| `OPENCLAW_PUSH` | `message` | `message` relays the text. `agent` hands openings to the agent |
| `OPENCLAW_HOOKS_TOKEN` | | `hooks.token` in `openclaw.json`, made by `smoking-pi openclaw` |
| `OPENCLAW_SESSION` | `agent:main:main` | Where an agent push lands. Change it only for another `session.dmScope` |
| `OPENCLAW_WEEKLY` | | `agent` when the OpenClaw automation sends the weekly |
| `ALERT_WEBHOOK_URL` | | The webhook endpoint |
| `ALERT_WEBHOOK_TOKEN` | | Optional bearer token for the webhook |
| `ALERT_DEADMAN_URL` | | The check-in URL. Empty is off. A secret |

### Schedule

| Variable | Default | Meaning |
|---|---|---|
| `DIGEST_TZ` | | The zone of every time, then `TZ`, then UTC |
| `QUIET_FROM` | | `HH:MM` when quiet hours begin |
| `QUIET_UNTIL` | | `HH:MM` when they end and the held message goes |
| `WEEKLY_ENABLED` | `false` | Turns the weekly summary on |
| `WEEKLY_DAY` | `mon` | `mon` to `sun` |
| `WEEKLY_AT` | `08:00` | `HH:MM`. Anything else turns the weekly off with a warning |
| `WEEKLY_SILENT` | `true` | Deliver the weekly without a sound |
| `DIGEST_ENABLED`, `DIGEST_AT` | | Retired, [read once on upgrade](upgrades.md#settings-retired-or-renamed) |

### Detection

| Variable | Default | Meaning |
|---|---|---|
| `ALERT_INTERVAL` | `60` | Seconds between evaluations |
| `ALERT_RESOLVE_AFTER` | `900` | Seconds without evidence before an episode closes |
| `ALERT_MAX_PER_HOUR` | `6` | Ceiling on alerts and updates per rolling hour. `0` disables it |
| `DOWN_WINDOW` | `1200` | `target_down` window in seconds. See [Flap damping](#flap-damping) |
| `STALE_WINDOW` | `1200` | `exporter_stale` window in seconds |
| `HIGH_LOSS_PCT` | `20` | `high_loss` mean threshold, in percent |
| `HIGH_LOSS_MIN_POINTS` | `2` | Lossy cycles `high_loss` needs within its 15 minutes |
| `WIDESPREAD_PCT` | `80` | Share of reporting targets that makes loss widespread |
| `WIDESPREAD_LOSS_PCT` | `30` | Loss a point needs to count toward `outage` |
| `MICROCUT_BURST_N` | `3` | Possible cuts per hour that make a burst |
| `MICROCUT_LOSS_PCT` | `50` | Loss above which a 10 s gateway window is a cut window |
| `VERDICT_BROAD_PCT` | `60` | Share at which the diagnosis calls damage broad |
| `WIFI_WEAK_DBM` | `-75` | Signal below which a Wi-Fi sample is weak |
| `WIFI_WEAK_SAMPLES` | `6` | Weak samples before the diagnosis blames the Wi-Fi |
| `ALERT_DIAGNOSIS_HOURS` | `3` | Hours diagnosed when an episode is alerted. `0` is off |
| `INCIDENT_HISTORY_HOURS` | `12` | Window of the incident history. `0` is off |

`DOWN_WINDOW`, `STALE_WINDOW` and `ALERT_RESOLVE_AFTER` rise by themselves for
a slow probe ([Probe cadence](#probe-cadence)). `MICROCUT_LOSS_PCT` sits above
the gateway's loss floor, because gateways rate-limit ICMP. The cut windows
are about 30 s apart. If you change `CPE_PROBE_IDLE`, change `GAP_S` in
`common/microcuts.py` to match.

### Messages, charts and files

| Variable | Default | Meaning |
|---|---|---|
| `ALERT_MARKUP` | `html` | `html` for Telegram, or `plain` |
| `ALERT_SILENT` | `false` | Deliver every message without a sound |
| `ALERT_IMAGE_AS_DOCUMENT` | `false` | Send charts as files instead of inline photos |
| `CHART_THEME` | `light` | `light` or `dark` |
| `CHART_MAX_BYTES` | `700000` | Largest chart sent, to fit the gateway's 2 MB body |
| `ALERT_STATE_FILE` | `/var/lib/alerter/state.json` | Episodes, signals, outbox and held messages |
| `ALERT_MUTES_FILE` | `/var/lib/alerter-mutes/mutes.json` | Mutes, written by the MCP server |
| `ALERT_NODE_LABEL` | | Not a setting: a lead sets it on a probe's run |
| `INFLUX_URL` | `http://localhost:8086` | InfluxDB, on the host network |
| `INFLUX_TOKEN` | | InfluxDB token |
| `INFLUX_ORG`, `INFLUX_BUCKET` | `smokeping` | InfluxDB organization and bucket |

When `ALERT_STATE_FILE` cannot be written, the alerter uses
`/tmp/alerter-state.json`.

## How episodes work

Each minute is one pass: the rules find signals, the signals join the
episode, the blind spans are subtracted, the episode is classified
(`common/diagnosis.py`), the materiality gate and the policy decide
what is said, and delivery applies quiet hours and the outbox. The code is
in `shared/modules/alerter/`.

### Signals: the rules

Each rule reads the last minutes of measurements and produces a signal: its
kind, its targets, and the span of its evidence. A signal is never a message
of its own, and a muted signal stops here.

| Rule | Severity | Finds |
|---|---|---|
| `uplink_down` | critical | Nearly every target at 100 % for 3 cycles, the first hop lost too |
| `internet_down` | critical | The same total loss while the first hop answers |
| `monitor_dns` | critical | Named targets lost while the first hop and resolvers by address answer |
| `outage` | warning | Nearly every target lost `WIDESPREAD_LOSS_PCT` or more in the same cycle |
| `degradation` | warning | The [material](#what-is-material) breadth and loss in one of the last two cycles |
| `target_down` | critical | One target at 100 % on 3 or more points in `DOWN_WINDOW` |
| `high_loss` | warning | One target's 15-minute mean over `HIGH_LOSS_PCT`, in 2 or more cycles |
| `microcut_burst` | warning | A confirmed gateway cut in the last hour, or `MICROCUT_BURST_N` possible ones |
| `exporter_stale` | critical | No `latency` point in `STALE_WINDOW` |
| `measurement_stale` | warning | Another writer stopped, such as `dns_latency` or `wifi_link` |
| `influx_unreadable` | critical | InfluxDB unreadable for five minutes |
| `evaluation_failed` | critical | A bug in the rules stopped the evaluation |
| `watchdog` | info, warning | What [`smoking-pi watchdog`](watchdog.md) did, or could not do |
| `ipv6_down` | warning | Every IPv6 target at 100 % for 15 minutes while IPv4 answers |

"Nearly every" is `WIDESPREAD_PCT` (80 %) of the reporting targets. The first
hop never counts in that share, because it is evidence, not a destination. With no
first-hop measurement, `uplink_down` says that it cannot tell the uplink from
the Internet. `target_down` and `high_loss` are not raised while a widespread
rule is active.

- `microcut_burst` uses the cut definitions in
  [Microcuts](detection-reliability.md#microcuts) (`common/microcuts.py`),
  which the MCP tool and the weekly summary share.
- `measurement_stale` watches `dns_latency`, `http_latency`, `tcp_latency`,
  `cpe_latency` and `wifi_link`. A writer silent for more than 24 hours is
  taken as removed on purpose, and its signal ends without a recovery.
- `influx_unreadable` and `evaluation_failed` make the whole spell a blind
  span, until three good cycles in a row. `evaluation_failed` leaves its
  traceback in the alerter's log.
- `watchdog`: a driver reload, a reboot or a SmokePing restart makes the next
  probe cycle a blind span.

Loss is a 0 to 1 ratio in `latency` and `dns_latency`, and a percent in
`cpe_latency`.

### Which targets count

ICMP and DNS resolver targets count in the breadth and can raise their own
`target_down` or `high_loss`. HTTP and TCP probes and the DNS wizard's adopted
services count in the breadth only. They are in the share behind `outage`,
`uplink_down`, `internet_down` and `monitor_dns`, and in the diagnosis.

A breadth-only target counts in a window only when at least half of its points
there were clean. Otherwise a CDN that drops ICMP, or a path that blocks
HTTP/3 half the time, would sit in every cycle's share. A target on a slower
step than the rules' cycle does not count. An incident's `targets` and the
`destination` class hold the ICMP and resolver targets alone. The MCP
`diagnose_loss`, `get_loss_events` and the incident history count the same way
(`common/breadth.py`), over their own window, up to a week.
`breadth_only: false` in `diagnose_loss`'s `coverage` means that the breadth
was not counted: a window over a week, a failed query, or no target voting.

### Probe cadence

SmokePing sets the cycle per probe: its `step` (300 s as shipped) and its
`pings`. The shipped probes send 10 pings for FPing, 5 for DNS and TCP, and 3
for HTTP. The exporter writes both on every point, and the alerter reads each
target's latest before each evaluation (`common/cadence.py`). A target with
neither counts as 300 s and 10 pings.

- `DOWN_WINDOW` and `STALE_WINDOW` are never shorter than four steps of the
  slowest probe, and `ALERT_RESOLVE_AFTER` never shorter than three.
- The mean behind `high_loss` and `ipv6_down` covers three steps of the
  slowest probe, 15 minutes on the shipped step.
- `outage` and the total-loss rules group points by the slowest step, and
  average a faster target's points in one group.

A point is a loss event when it lost at least 1.5 pings' worth
(`common.cadence.EVENT_LOST_PINGS`): 15 % of 10 pings, 30 % of 5, 50 % of 3. A
single lost ping is never an event. The threshold is 1.5 and not 2 because the
RRD splits a cycle's lost pings over two steps. The `high_loss` persistence,
the `outage` floor, and the loss events of `get_loss_events` and the weekly
summary all use this rule. `HIGH_LOSS_PCT` stays a percent, because it is an
average.

The per-target latency panels in Grafana draw two overlays, each one
15-minute window wide:

- The red **Unreachable (nothing answered)** bar marks a window in which every
  point lost every ping.
- The orange **Lossy (≥ 1.5 pings lost in 15 min)** bar marks a window that
  lost 1.5 pings' worth in total.

A window with no measurements is blank in both, because no data is not
"nothing answered". The overlays use their own hidden scale, so they never
stretch the latency axis. The ClickHouse dashboards apply the same rules.

![One red block of 15-minute windows in which nothing answered, an orange lossy window at its edge](img/latency-overlay-after.png)

![An outage that answered something in every window is lossy, not unreachable, and the hours with no measurements stay blank](img/latency-overlay-nodata.png)

### Flap damping

- `DOWN_WINDOW` is 1200 s, four points where `target_down` needs three,
   so one point of slack absorbs jitter. At exactly three points the rule
   flaps. Keep `DOWN_WINDOW / 300` strictly greater than `DOWN_MIN_POINTS`. A
   compose default overrides a module default, so the doctor's
   `alerter-env-defaults-match` check fails CI when the two disagree.
- An episode closes only after `ALERT_RESOLVE_AFTER` (900 s) without
   evidence, so a signal that drops out on jitter and returns stays in the
   same episode.
- `ALERT_MAX_PER_HOUR` (6) caps alerts and updates across every episode.
   When the policy works, the cap is never reached.

### The verdict, retired

Alerts once carried a per-message *verdict* line. Each episode now has one
cause over all of its heard minutes, and the verdict's settings are ignored
([Settings retired or renamed](upgrades.md#settings-retired-or-renamed)).

### Dry run and tests

A one-shot evaluation, from a clone, which sends nothing with
`NOTIFY_MODE=off`:

```bash
cd editions/pro
COMPOSE_PROFILES=alerts docker compose run --rm alerter python main.py --once
```

The unit tests run in CI. `tests/test_october.py` replays a month of the
reference Pi's measurements through the whole cycle, and
`tests/test_messages.py` asserts the messages on this page.

```bash
cd shared/modules/alerter
pip install -r tests/requirements.txt
pytest -q
```
