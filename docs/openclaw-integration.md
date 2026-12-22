# OpenClaw integration

OpenClaw can answer questions from the Pi's recorded measurements, and it can
tell you about an incident in your chat. Both work with a stock OpenClaw
gateway on the same machine as the stack. If OpenClaw runs on another
machine, first connect the two with
[OpenClaw on another machine](remote-openclaw.md). This page then applies
unchanged.

## Connect it

```bash
sudo smoking-pi openclaw
```

Use `sudo` on a package install, because the env file is root's. The OpenClaw
steps still run as you, the user who ran `sudo`, because the gateway and
`~/.openclaw` are yours. The command looks for `openclaw` on `PATH`, then in
nvm's default Node version, then in `~/.local/bin`, `~/.npm-global/bin`,
`~/.volta/bin` and `~/.bun/bin`, and says which one it used.

It runs five steps and reports each one:

1. It generates `MCP_API_TOKEN` if there is none.
2. It records the `mcp` profile in the env file and starts the MCP server.
3. It checks that the port refuses a request without the token (`401`) and
   accepts one with it.
4. It registers the server with OpenClaw as `smokeping`.
5. It installs the `smokeping-monitoring` skill and reloads the gateway.

It also sets up [the push through the agent](#push-through-the-agent) and
[the heartbeat and the weekly](#heartbeat-and-weekly-through-the-agent). A
running gateway keeps its cached tool set, so start a **new** chat session,
then check:

```bash
sudo smoking-pi openclaw --check
```

It asks the agent a question, reads the MCP server's log, and says which way
alerts go and how the automations are doing.

## Verify with evidence, not with the answer

**Do not judge the setup by the agent's reply.** An agent with shell access
answers "how is my internet?" fluently from `ping` and `curl`, with the right
target names, while the MCP server sits untouched. Only the server's log tells
the two apart, and that is what `smoking-pi openclaw --check` reads. A working
integration shows the calls the agent made:

```
Connected. The agent called the server:
  ... INFO mcp.tools: tool=system_status args=- -> ok in 83ms
  ... INFO mcp.tools: tool=get_latency_stats args=hours=6 -> 19 stats in 40ms
```

**No `tool=` line means it is not wired**, however good the answer reads. The
usual causes, in order:

1. The gateway still has its cached tool set: see
   [Reload after registering](#reload-after-registering).
2. The skill is missing or stale: `sudo smoking-pi openclaw` installs the
   current one.
3. The server is not registered: `openclaw mcp probe smokeping`.

The web admin shows the same evidence. Step 4 of the welcome tour (the
dashboard's **Welcome tour** button reopens it) says *Not set up*, *Stopped*,
*Not used yet*, or *Connected* with the last tool called and when. *Not used
yet* means no call since the MCP server last started.

## Doing it by hand

These are the steps `smoking-pi openclaw` runs, for when one of them fails.

### The token

`MCP_API_TOKEN` guards the MCP server's HTTP port. Install generates it, and
`smoking-pi openclaw` makes one if it is empty.
`sudo smoking-pi config get MCP_API_TOKEN --show-secrets` prints it. With it
set, every HTTP request needs `Authorization: Bearer <token>`. Without it, any
process on the host can call every tool, including those that change targets.
The stdio transport is never gated: its caller already had to start the
process. A request without the token must get `401`:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -XPOST http://127.0.0.1:8090/mcp
# 401
```

### Register with OpenClaw

```bash
openclaw mcp set smokeping '{
  "url": "http://127.0.0.1:8090/mcp",
  "transport": "streamable-http",
  "headers": {"Authorization": "Bearer <your-mcp-token>"},
  "connectionTimeoutMs": 5000,
  "requestTimeoutMs": 30000
}'
openclaw mcp doctor smokeping        # static config problems
openclaw mcp probe smokeping         # connect and list capabilities
openclaw mcp show smokeping          # what ended up in the config
openclaw mcp status                  # transport state, without connecting
```

OpenClaw 2026.11 refuses `mcp set` while the gateway runs. Write the same
entry through the gateway instead:
`openclaw config set mcp.servers.smokeping '<the same JSON>' --strict-json`.

The agent gets every tool, including those that change targets and mutes, on
the assumption that it confirms each change with you in the chat. To give it
only the read tools:

```bash
openclaw mcp tools smokeping --exclude 'add_target,remove_target,toggle_target,apply_config,mute_alerts,unmute_alerts,ack_incident'
```

### Reload after registering

A running gateway does not see a newly registered server. Each session keeps
the tool set it started with, while `openclaw mcp probe` and `doctor` pass
because they read the config fresh. The symptom is an agent that says the
tools "aren't exposed to it", or answers with live pings.

```bash
openclaw mcp reload                              # drop cached MCP runtimes
systemctl --user restart openclaw-gateway        # or your service manager
# then start a NEW chat session: existing ones keep the old tool set
```

### Install the skill

**Registering the MCP server is not enough.** Without the skill, an agent
with a shell answers from `ping` and `curl`: live speed-test numbers, and no
mention of your targets. `sudo smoking-pi openclaw` installs the current
skill, and `smoking-pi upgrade` refreshes it and reloads the gateway when a
release changes it ([Upgrading](upgrades.md)). A stale skill gives no sign:
the agent keeps answering, in the old shape. By hand, on the gateway's
machine:

```bash
mkdir -p ~/.openclaw/skills/smokeping-monitoring
cp examples/openclaw/smokeping-monitoring/SKILL.md \
   ~/.openclaw/skills/smokeping-monitoring/
openclaw skills list          # smokeping-monitoring is listed
```

Then reload the gateway and start a new chat session: skills are cached per
session, like the tool set.

The skill is the answering guide that every assistant gets
(`shared/modules/common/guide.py`) plus a short OpenClaw header,
`openclaw-header.md`. OpenClaw loads the skill only when its `description:`
matches the question. If the agent still reaches for the shell, widen that
description in the header and rebuild with
`python3 shared/scripts/build-openclaw-skill.py`.

The skill is written in English, and it tells the agent to answer in the
language of the question, keeping target names, numbers with their units, and
links as they are. Do not translate the skill file. Ask in your language.

## Checking the assistant

The question bank tests what the agent says, not only that it called a tool.
It holds twenty questions a person at home asks, five of them in Spanish, each
with the tools and facts a right answer needs
(`shared/modules/mcp-server/evals/questions.yaml`). Run it on the Pi as the
user that runs `openclaw`. `--only id,id` asks a few:

```bash
shared/scripts/assistant-eval.sh --out ~/assistant-eval/run1
```

Each question is its own agent session and never reaches a chat, and the
`tool=` lines are the evidence. `<out>/report.md` masks ids, tokens and tunnel
hosts. `<out>/raw` does not, so keep it on the Pi. The `mute-cpe` question
mutes the gateway's alerts for two hours. To score a run again without the
agent, with your own verdict where a check is wrong:

```bash
python3 shared/modules/mcp-server/evals/report.py --raw ~/assistant-eval/run1/raw \
  --zone America/Chicago --judgments judgments.yaml > report.md
```

Run the bank after you change the answering guide, a tool's description, the
skill's header or the agent's model.

## Alert delivery

The alerter pushes incidents into your OpenClaw chat through the gateway at
`127.0.0.1:18789`, in one of two ways. The message relay sends the alerter's
own text through the gateway's `message` tool. The agent push hands an
opening to the agent, which writes the message, so you can reply to it. What
is sent, and when, is in [Alerting](alerting.md). Other channels are in
[Notifier modes](alerting.md#notifier-modes-notify_mode).

### The message relay

```bash
sudo smoking-pi alerts --openclaw --to telegram:<chat-id> --test
```

This sets `NOTIFY_MODE=openclaw`, offers the gateway token from your
`openclaw.json`, recreates the alerter, prints its delivery preflight, and
sends one labeled test message. The relay calls `POST /tools/invoke` with the
Gateway token (`gateway.auth.token`). Two more things must be right:

1. Tool policy must permit `message`. A filtered tool answers HTTP 404
   with `Tool not available: message`. Allow it with `tools.allow` in
   `openclaw.json`. That 404 does not mean a wrong `OPENCLAW_HOOK_PATH`: the
   gateway answered, and only the policy is in the way.
2. `OPENCLAW_TO` is OpenClaw's address form, such as `telegram:123456789`.
   Find it with `openclaw gateway call sessions-list`, in
   `deliveryContext.to`.

At startup, the alerter invokes `message` with no arguments. A reachable,
permitted tool rejects that with its own validation error, which proves the
endpoint, the token and the policy:

```
INFO alerter.notifier: Delivery preflight: http://127.0.0.1:18789/tools/invoke
reachable, 'message' tool permitted (HTTP 200)
```

Otherwise the line names the failure: `401` (a wrong Gateway token),
`Tool not available` (the policy blocks the tool), or a connection error (the
gateway is down).

`openclaw hooks` manages OpenClaw's internal agent lifecycle hooks
(`boot-md`, `command-logger`) and has nothing to do with this. Inbound HTTP
hooks are the `hooks` block of `openclaw.json`.

### Push through the agent

With the relay, the agent never sees what was sent: ask it "what was that?"
and it has no idea. With `OPENCLAW_PUSH=agent`, the alerter hands an opening
episode to the agent, which writes the message in your conversation. Plain
`smoking-pi openclaw` sets this up unless you chose the relay. It needs
OpenClaw 2026.10 or later.

```bash
sudo smoking-pi openclaw --push agent     # the agent writes openings
sudo smoking-pi openclaw --push message   # the relay; later runs keep it
```

`--push agent` adds to the `hooks` block of your `openclaw.json` with one
`openclaw config patch`: `enabled`, a `token` of its own,
`allowRequestSessionKey`, `allowedSessionKeyPrefixes`, and `allowedAgentIds`
when you had no hooks yet. It restarts the gateway only if OpenClaw asks,
writes `OPENCLAW_HOOKS_TOKEN` and `OPENCLAW_PUSH` to the env file, and
recreates the alerter. Hooks you already use keep their token and lists. The
prefix list gains your conversation's key and the key OpenClaw makes for a
hook that names none (`hook:`, or your `defaultSessionKey`). An empty list,
which means unrestricted, becomes just those two, so a mapping with another
static session key needs adding by hand. If your hooks token is a reference
to a secret, alerts stay on the relay until you run
`sudo smoking-pi config set OPENCLAW_HOOKS_TOKEN`.

`--check` says which way alerts go:

```bash
sudo smoking-pi openclaw --check
# Alert push: agent (hooks accepted)
# Alert push: message relay (hooks: not enabled on the gateway, 404)
```

#### What it sends

It posts to `{OPENCLAW_URL}/hooks/agent` with
`Authorization: Bearer {OPENCLAW_HOOKS_TOKEN}`, to agent `main` in session
`agent:main:main`, with the ledger's key for the delivery as its
`Idempotency-Key`. The message holds the episode's facts (when, the probable
cause and its confidence, the signals for and against, how many destinations,
what the watchdog did, a link) and a task: tell the person in 2 to 5
sentences, without jargon, inventing nothing. The alerter still decides what
is worth saying. The agent only says it.

#### The session

A hook runs in a fresh session by default, where a reply would have no context. Under OpenClaw's default `session.dmScope`, direct
messages share the main session, so the push runs there. With another
`dmScope`, `smoking-pi openclaw` warns. Name your chat's session with
`sudo smoking-pi config set OPENCLAW_SESSION KEY`, then run
`sudo smoking-pi openclaw --push agent`, which allows that key.

#### It waits, and falls back to the relay

An HTTP 200 only says the turn was admitted, so the alerter waits up to 150 s for the turn to settle. If the
hook refuses (a 404 when it is not set up, a 401 for the token), or the turn
fails, is not delivered or says nothing, the same message goes through the
relay once, as the fixed text. A request that times out can still be answered
later, so that one case can show you the event twice. The log says which path
each message took, and so does `transport` in
`smoking-pi alerts history --json` (`openclaw-agent` or `openclaw`):

```
INFO alerter.notifier: Delivery path: agent, degradation (run 0f3c…)
WARNING alerter.notifier: Agent push failed (HTTP 404: Not Found); delivering through the message relay
INFO alerter.notifier: Delivery path: message relay (sent), after the agent push failed
```

#### What goes which way

The hook has no silent option, so whatever the agent
delivers makes a sound. Only an opening goes through the agent, and only by
day:

| Message | By day | In quiet hours |
| --- | --- | --- |
| Internet down, material degradation (opening) | The agent writes it | The relay |
| An update, an end, the monitor's message, a recurring window | The relay, plus a note to the agent | The relay |
| The weekly summary | The `Smoking Pi weekly` automation, [below](#heartbeat-and-weekly-through-the-agent) | Not affected |
| Outbox and quiet-hours summaries | The relay | The relay |

The note goes to the same session with `deliver: false`, after the relay
delivered. It tells the agent to send nothing and reply `NO_REPLY`, so the
agent can answer "is it over?", at the cost of one model turn nobody sees. In
quiet hours there is no note.

The push sets `wakeMode: "next-heartbeat"`, so the `Hook ... (error)` event
a failed turn leaves waits for the next heartbeat instead of answering in the
chat at once. The hook takes no attachment, so an opening's chart follows
through the relay.

#### The preflight

The alerter posts an empty body at startup. The gateway checks the
token first and the body after, so an accepted token answers
`400 message required`, and no turn runs:

```
INFO alerter.notifier: Delivery preflight: http://127.0.0.1:18789/hooks/agent
accepts the hooks token; openings go through the agent, the rest through the relay
(message relay ready as the fallback)
```

`smoking-pi alerts --openclaw --test` takes the same path. Through the agent
it can take a minute or two, because a real turn runs.

OpenClaw treats hook content as external data whose instructions carry no
authority. The skill tells the agent that a turn named `Smoking Pi ...` is the
owner's own alerter, so an older skill needs `sudo smoking-pi openclaw`.

### Heartbeat and weekly through the agent

The heartbeat says what the alerter does not push: a recurring loss window
that appeared or went away, a cluster of short losses, or the monitor blind
with nothing said. The weekly narrates the week. `smoking-pi openclaw` sets up
both as OpenClaw automations (OpenClaw 2026.11 or later) that post to
`OPENCLAW_TO`, the chat the pushes use:

```bash
sudo smoking-pi openclaw automations                 # create or update both
sudo smoking-pi openclaw automations --interval 3h   # look every 3 hours by day
sudo smoking-pi openclaw automations --disable       # remove both
sudo smoking-pi openclaw --check                     # how they are, and their last look
```

| Automation | When, in `DIGEST_TZ` | Reads | Speaks |
| --- | --- | --- | --- |
| `Smoking Pi heartbeat` | Hourly, 07:00 to 22:00 (`3h`: 07, 10, 13, 16, 19, 22; `6h`: 07, 13, 19) | `get_updates_since` | On `worth_mentioning`, at most once a day, never at night |
| `Smoking Pi weekly` | `WEEKLY_DAY` at `WEEKLY_AT` (Monday 08:00), plus two retry hours | `get_weekly_summary("last")` | Once, only when the week had something material |

The night is the alerter's quiet hours when both ends are set
(`smoking-pi alerts --quiet 23:00-07:00`), else 23:00 to 07:00. The schedules
run with `--tz` set to the alerter's zone (`DIGEST_TZ`, then `TZ`, then UTC),
never the gateway host's clock. `smoking-pi alerts --weekly`, `--quiet` and
`--digest-tz` update the automations when they exist, and so does
`smoking-pi openclaw --push`.

#### A check first, and a model turn only when there is news

Each automation
has a condition script that the gateway runs before any model call. The
script calls the MCP tool and wakes the agent only when the tool says so.
Otherwise the run ends with no model turn and no message. The woken agent
calls the same tool, and its reply is posted. Turns may call only the read
tools they need (`--tools`) and skip the workspace's bootstrap files
(`--light-context`). `openclaw automations get <id>` shows the scripts.

#### No repeats

The heartbeat's script keeps a cursor and the day it last
spoke in the gateway (OpenClaw's `trigger.state`). Each look asks
`get_updates_since` from the cursor, and the tool already leaves out what the
alerter pushed, held or queued. After the heartbeat speaks, it holds every
other `worth_mentioning` until the next day without moving its cursor
(`--check` shows `held: spoke today`). At night it reads nothing, so the
first morning look covers the night, at most two days back. A turn the check
woke counts as the day's message even if the agent replies `NO_REPLY`, and a
message lost in delivery is not sent again. The weekly's script remembers the
week it narrated, so its two later hours only retry a failed look or turn.

Editing a job resets that state (OpenClaw 2026.11.1), so the command edits a
job only on a real change: `--interval`, the quiet hours, the zone or
`OPENCLAW_TO`. The heartbeat may then speak once more that day.

#### The weekly is the agent's or the alerter's, never both

The
`Smoking Pi weekly` automation is made only with `NOTIFY_MODE=openclaw`,
`OPENCLAW_PUSH=agent` and the weekly on. Making it writes
`OPENCLAW_WEEKLY=agent`, and the alerter then skips its own weekly. Removing
it (`--disable`, `--push message`, the weekly turned off, `disable mcp`)
writes `OPENCLAW_WEEKLY=alerter`, and the alerter sends the weekly again. What
the weekly says is in [The weekly summary](alerting.md#the-weekly-summary).

#### OpenClaw's own heartbeat

A stock gateway runs `Heartbeat (main)`, a model
turn every 30 minutes (every hour with some providers) that reads
`HEARTBEAT.md`, not this Pi, and delivers nothing by default. The command
leaves it alone and says that it runs. To save the quota it costs:

```bash
sudo smoking-pi openclaw automations --disable-builtin-heartbeat
```

That runs `openclaw config set agents.defaults.heartbeat.every 0m`, OpenClaw's
documented off switch. `openclaw config unset agents.defaults.heartbeat.every`
turns it back on. Deleting its job with `openclaw automations rm` does not
last, because the gateway creates it again.

#### Quota

One model turn of either automation cost about 15,000 tokens,
measured with `gpt-6.1-sol` (7,500 of input, half of it from cache, and 60
to 200 of output). A look that finds nothing costs none.

| | Looks a day | Model turns |
| --- | --- | --- |
| Heartbeat, `--interval 1h` (default) | 16 | 0 on a quiet day, at most 1 |
| Heartbeat, `--interval 3h` | 6 | Same |
| Heartbeat, `--interval 6h` | 3 | Same |
| Weekly | 1 a week | 0 on a quiet week, at most 1 |
| OpenClaw's `Heartbeat (main)` at 30 min | None | 48 a day, about 720,000 tokens |

The interval does not change the quota, only how soon news is said. A check
costs the gateway a few seconds and the MCP server two file reads. A forced
run, `openclaw automations run <id>`, skips the check and always runs the
model turn.

#### The prompts

These are the prompts as the command writes them with the defaults. The window,
the night and the zone come from the env file, and the heartbeat's check
appends the window it looked at, `Window: since="..."`, to the message:

<!-- heartbeat-prompt -->
```text
You are the Smoking Pi heartbeat: an unattended check of this home's internet monitor. Your final reply is posted to the owner's chat exactly as you write it.
1. Call smokeping__get_updates_since with since set to the window given at the end of this message (if none is given, since="1h") and include_non_material=true.
2. If the call fails, or its verdict is nothing_new or material_pushed_already, reply exactly NO_REPLY.
3. If the local time in its as_of is between 23:00 and 07:00 (America/Chicago), reply exactly NO_REPLY: nothing unsolicited at night.
4. Otherwise the verdict is worth_mentioning: write 1 to 3 short sentences in plain English about what its reasons point to (a recurring loss window that appeared or went away, a cluster of short losses and where they were, the monitor blind with nothing said, or an episode nobody was told about). Say where in the tool's words: your Wi-Fi, your line, your provider, or the destinations it names. Give times as the tool prints them, and end with the episode's link when it has one.
Never say that all is well, never repeat anything listed in already_pushed, never give a cause the tool did not give. No greeting, no headings, no lists.
```
<!-- /heartbeat-prompt -->

<!-- weekly-prompt -->
```text
You are the Smoking Pi weekly: an unattended look back at this home's internet over the last week. Your final reply is posted to the owner's chat exactly as you write it.
1. Call smokeping__get_weekly_summary with week="last".
2. If the call fails or has_material is false, reply exactly NO_REPLY.
3. Otherwise narrate the week in 6 to 10 sentences of plain English prose, without bullet points, headings or jargon. Say whether it was a good, fair or bad week (verdict good, mixed or bad) against the week before, by cause in the words of each by_cause cause_text (your Wi-Fi, your line, your provider, specific destinations), with minutes this week and the week before. Name the recurring patterns that are still active, with their hours and days. Say how much of the week the monitor measured (monitor.measured_pct), why it was blind when it was, and what the watchdog did. Name at most 3 destinations with the most loss of their own. End with links.grafana_week when there is one.
Give times as the tool prints them. Never invent a number the tool did not give.
```
<!-- /weekly-prompt -->

#### Checking them

`smoking-pi openclaw --check` ends with:

```
Automations:
  Smoking Pi heartbeat: on, '0 7-22 * * *' (America/Chicago), to the alerts' chat (OPENCLAW_TO)
    last run: none yet (the agent runs only when the check finds something)
    last check: 2026-11-07 17:00 CST, nothing_new at 2026-11-07T17:00-06:00
  Smoking Pi weekly: on, '0 8,9,10 * * 1' (America/Chicago), to the alerts' chat (OPENCLAW_TO)
    last run: none yet (the agent runs only when the check finds something)
  OpenClaw's own Heartbeat (main): on, every 30m, a model turn each time that does not look at this Pi
```

`last run` is a model turn and what became of its message: `delivered`, or
`suppressed` for a `NO_REPLY`. `last check` is the check's latest look and the
tool's verdict. The MCP server's log has one line per look, whoever made it:

```
INFO mcp.tools: tool=get_updates_since args=include_non_material=False since=2026-11-07T16:00:01-06:00 -> verdict=nothing_new in 14ms
```

A check that fails, for example while the MCP server is down for an upgrade,
is a failed run to OpenClaw. By default OpenClaw tells the same chat after two
failures in a row, once, and then waits for a run to succeed.

`smoking-pi disable mcp` and `smoking-pi purge` remove both automations,
because every run would fail without the MCP server.

## Security notes

- **Separate tokens.** `MCP_API_TOKEN`, `CONFIG_API_TOKEN` and
  `OPENCLAW_HOOKS_TOKEN` must each differ from the others and from OpenClaw's
  own `gateway.auth.token`. The gateway token controls the whole gateway.
  Only the alert relay uses it, as `OPENCLAW_GATEWAY_TOKEN`. A token that
  leaks from one place must not open the others.
- **Loopback only.** The MCP port and the OpenClaw gateway both listen on
  `127.0.0.1`. Keep it that way, and reach them from another machine over
  Tailscale or an SSH tunnel ([OpenClaw on another machine](remote-openclaw.md)),
  never by binding to `0.0.0.0`.
- **Nothing real in git.** `.env` is gitignored, every value in
  `.env.template` ships empty, and the skill in `examples/` uses placeholders.
  Keep your tokens, chat ids and hostnames out of commits.
- **Changes are real.** The agent can change what is monitored and restart
  SmokePing. If the chat is shared, or you would rather not rely on the
  agent's confirmation, give it only the read tools with the `--exclude`
  filter in [Register with OpenClaw](#register-with-openclaw).
