# Connecting any assistant

An assistant that can add a *remote MCP server* connects to Smoking Pi with a
URL and a one-time pairing code: Claude, ChatGPT, Grok, Cursor, or the next
one. It gets read-only access. An assistant that cannot add a remote MCP
server needs an adapter of its own, not a change here.

- OpenClaw on the Pi itself uses the local token:
  `sudo smoking-pi connect openclaw`
  ([OpenClaw integration](openclaw-integration.md)).
- Any other assistant signs in with a pairing code:
  `sudo smoking-pi connect NAME`. That is this page.

Every assistant gets the same server instructions and tool descriptions, so
there is no per-assistant prompt to write. This is Pro only, and off until you
turn it on.

## What a remote assistant can do

It reads and never changes. It gets every read tool of the
[MCP server](mcp-server.md#tools). The seven tools that change something
(`add_target`, `remove_target`, `toggle_target`, `apply_config`,
`mute_alerts`, `unmute_alerts` and `ack_incident`) answer *read-only*, and
`get_chart` returns its picture without posting it into your chat. Changes
stay with the web admin and the assistant on the Pi.

Each assistant has its own tokens: one-hour access tokens, and a refresh
token that is replaced each time it is used. `sudo smoking-pi disconnect NAME`
cuts one off, and the others keep working.

For a scheduled reader that keeps a journal, see
[An incident journal for external agents](external-agents.md).

## Turning it on

You need an HTTPS address that reaches this Pi's MCP server: a tunnel that
runs on the Pi, accepts HTTPS at a public name, and forwards to
`http://127.0.0.1:8090`.

### With Tailscale: one command

```bash
sudo smoking-pi connect --tailscale
```

It installs Tailscale if it is missing and you agree (`--yes` agrees in
advance), and keeps Tailscale off this Pi's DNS (`--accept-dns=false`). It
prints a link that signs the Pi in to your Tailscale account. It turns on
Funnel for `127.0.0.1:8090`. The first time on a tailnet, Tailscale prints a
page that allows Funnel and waits for you. Then it sets `MCP_PUBLIC_URL` to the
Pi's `<machine>.<tailnet>.ts.net` name and checks the address from outside. If
a step fails, it stops and says why.

`sudo smoking-pi connect --tailscale --off` turns Funnel off and clears the
address. If your tailnet already has a device with the Pi's name, the new one
gets `-1` added. Remove the old device in Tailscale's admin console *before*
you connect assistants, because the address is what they keep.

### With any other tunnel

Any tunnel that publishes the server works, for example Cloudflare Tunnel or
ngrok. Set it up by its own instructions, with three requirements:

1. It forwards to `127.0.0.1:8090` on the Pi, and nothing else from this
   hostname. Do not change `MCP_HOST`: the server stays on loopback, and the
   tunnel is the only way to it.
2. It forwards every path: `/mcp`, `/authorize`, `/token`, `/register`,
   `/revoke`, `/connector/pair` and `/.well-known/...`. The sign-in lives next
   to the server.
3. It keeps the `Host` header of the public name. The server refuses a
   request whose host is neither loopback nor that name.

Then give Smoking Pi the address, without a path. This recreates the MCP
server with sign-in on:

```bash
sudo smoking-pi config set MCP_PUBLIC_URL https://mcp.example.com
```

Check it from anywhere:

```bash
curl -s https://mcp.example.com/.well-known/oauth-authorization-server
```

It answers JSON that names that address as its `issuer`. A request to `/mcp`
without a token gets `401`.

## Connecting an assistant

On the Pi:

```bash
sudo smoking-pi connect grok
```

```text
Connecting 'grok': Grok, or an agent built on it. It gets read-only access.

Connector URL:  https://mcp.example.com/mcp
Pairing code:   K7QM-4XRA   (valid 10 minutes, once)

  1. Add the URL wherever the agent takes a remote MCP server (a custom connector or MCP server).
  2. Its sign-in opens a Smoking Pi page: type the code there.
The Smoking Pi page names 'grok'; if not, do not type the code.
```

The name is a label you choose, and you disconnect the assistant by it
later. Add the URL in the assistant. Its sign-in opens a Smoking Pi page that
names the code's label (`grok` here) and where it will send you back. Check
both, then type the code. The code works once, for ten minutes, and five wrong
tries burn it: make a new one with the same command.

If `MCP_PUBLIC_URL` is not set yet, `connect NAME` says so. In a terminal with
Tailscale installed, it offers to run `connect --tailscale` first, then goes
on to the pairing.

### Assistant by assistant

The name also picks the steps it prints. A name below, or one that starts with
it (`claude-work`, `cursor.laptop`), gets that assistant's menus, where its
instructions go, and where its sign-in should say it returns to. Any other
name gets the general steps above. `--as` picks the steps for any name
(`sudo smoking-pi connect laptop --as claude-code`), and
`smoking-pi connect --list` shows them all.

| Name | Assistant | Where the connector goes | The sign-in returns to |
| --- | --- | --- | --- |
| `claude` | Claude (claude.ai and the Claude apps) | claude.ai: Settings > Connectors > Add custom connector | claude.ai |
| `claude-code` | Claude Code | `claude mcp add --transport http smoking-pi URL`, then `/mcp` > Authenticate | localhost |
| `chatgpt` | ChatGPT | Settings > Apps & Connectors, with Developer mode on | chatgpt.com |
| `cursor` | Cursor, or an agent on Cursor's agent platform | Cursor Settings > Tools & MCP, or `~/.cursor/mcp.json` | cursor.com, or the Cursor app |
| `grok` | Grok, or an agent built on it | wherever the agent takes a remote MCP server | depends on the platform it runs on |
| `openclaw` | OpenClaw on this machine | `sudo smoking-pi connect openclaw` (local token, no pairing code) | No sign-in |

Menus move between versions. If a step does not match what you see, look for
*custom connector* or *remote MCP server*. To add an assistant to this list,
add one entry to `shared/modules/mcp-server/assistants.py`.

### Tell the assistant when to use it

The server tells every assistant how to answer from its tools. It cannot make
the assistant think of Smoking Pi when you mention your internet in passing.
For that, paste this paragraph into the assistant's own instructions, called
*custom instructions*, *rules* or a *system prompt* depending on the
assistant. `smoking-pi connect NAME` prints it too:

```text
You have a Smoking Pi connector: read-only measurements of my home internet,
recorded continuously (latency, loss, outages, Wi-Fi, DNS). For any question
about my internet, Wi-Fi, an outage, or whether a problem was mine or my
provider's, use the Smoking Pi tools before answering, and follow the
instructions the Smoking Pi server gives. Give numbers with their time
window. If the tools cannot answer, say so instead of guessing. It cannot
change anything: for changes, point me to the Smoking Pi web admin.
```

Then ask it something the measurements answer: *what happened last night, and
was it me or the internet?* It should call `diagnose_loss`. Check that it did:

```bash
sudo smoking-pi connect grok --check
```

```text
'grok' is connected and using the tools: it last called diagnose_loss at 2026-10-06 14:05.
```

Signed in is not the same as used: an assistant can hold a token and still
answer from what it already knows. `--check` reads the last tool call the
server recorded. It exits 1 and says why when the assistant is not signed in
or has not called a tool in the last seven days.

```bash
sudo smoking-pi connect              # who is connected, the URL, and each one's last tool call
sudo smoking-pi disconnect grok      # sign one out
```

To turn remote access off, stop the tunnel and clear the address with
`sudo smoking-pi config unset MCP_PUBLIC_URL`. Every remote token stops
working with it.

## How it works

The sign-in is the OAuth 2.1 flow of the MCP specification, so an assistant
connects with nothing but a URL. `shared/modules/mcp-server/connector.py`
decides who gets a token.

- There are no accounts. The only credential is the pairing code, and only
  someone with `sudo` on the Pi can make one.
- Tokens are stored hashed in the `mcp-connector` volume
  (`/var/lib/mcp-connector/connector.json`). Losing that volume signs every
  remote assistant out, and nothing else.
- Registration is open, as the specification requires. A registered
  client gets no token until someone types a pairing code. A registration
  that never pairs is dropped after a day, and at most 50 wait at once.
- The local token (`MCP_API_TOKEN`) keeps full access on this machine
  only. A request through the tunnel carries the public name in its `Host`
  header, and the local token is refused for it. A leaked local token is not
  a key to the Pi from the Internet.
- The sign-in page shows what only you control: the label the live code
  was made for, and the address the sign-in returns to. If either is not what
  you expect, do not type the code. The page cannot be framed or cached.
- Anyone who can reach the URL can use up the live code's five tries, or
  fill the 50 waiting registrations. That exposes nothing: the sign-in fails,
  and you make a new code.

## Troubleshooting

| Symptom | Cause |
| --- | --- |
| `Remote assistants are off` | `MCP_PUBLIC_URL` is not set |
| The assistant cannot reach the URL | The tunnel is down, or forwards somewhere other than `127.0.0.1:8090` |
| `421` or `403` from `/mcp` | The tunnel rewrote the `Host` header; keep the public name |
| The metadata names another address | `MCP_PUBLIC_URL` differs from the address the assistant uses |
| `401` with the local token through the tunnel | By design: the local token works on the Pi only |
| *This sign-in expired* | Over ten minutes passed, or the server restarted mid-sign-in; start again from the assistant |
| The code is accepted, but the assistant never finishes connecting | Smoking Pi before 2.24.2; upgrade, make a new code and reconnect |
| The assistant says a tool is read-only | It is: make the change in the web admin |
