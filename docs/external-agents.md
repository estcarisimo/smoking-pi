# An incident journal for external agents

`get_incident_events` is an MCP tool for an agent that keeps a private
incident journal. The agent polls it, sends an alert, revises it when the
incident changes, and closes the same journal entry on recovery. Smoking Pi
decides what is an alert. The agent owns the schedule, the chat and the
journal.

It is Pro, experimental and off by default. It is a read-only tool on the
existing MCP server, adds no listening port, and needs authentication over
HTTP. Use it on a host that runs both the alerter and the MCP server: it
reads that host's own notification ledger ([Alerting](alerting.md)), not the
ledgers of other fleet members.

!!! warning "Check access before pairing"
    The feed omits target names, hostnames, IP addresses, links, chat IDs,
    and message text. The connector still grants access to the other read
    tools, including target lists and the full notification history. Pair
    only an agent you trust with those measurements. Anyone who sees the
    journal can still infer when incidents happened and how broad they were.

## Turn it on

1. Check what runs with `sudo smoking-pi status`. If the host needs both
   services, run `sudo smoking-pi enable alerts mcp`. Keep your existing alert
   channel in place while you validate.
2. Pair a read-only client, or use one you already paired
   ([Connecting any assistant](remote-connector.md)). On a private tailnet,
   keep the MCP server on loopback and put an HTTPS proxy such as
   [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) in
   front of `http://127.0.0.1:8090`. The proxy forwards every path and keeps
   the original `Host` header. The agent and the browser that types the
   pairing code must both reach that HTTPS name. Set its origin, without
   `/mcp`, with `sudo smoking-pi config set MCP_PUBLIC_URL URL`, and check that
   the name belongs to the current device before you make a pairing code.
   **Do not use `connect --tailscale` for a private deployment: it turns on
   public Funnel.**
3. Turn on the tool, then reconnect the client so it refreshes its tool list:

    ```bash
    sudo smoking-pi config set MCP_INCIDENT_FEED true
    ```

4. Have the client call `get_incident_events()` once, and save the
   `next_cursor` it returns for this source. The first call returns no events
   on purpose, even when the ledger has history. Check that it says
   `detector: fresh`.
5. Run `sudo smoking-pi connect NAME --check` with the label you paired. It
   shows the last tool call and its time. A tool call proves contact only, so
   check the chat and the journal separately.

### Check each layer of access

Check the network, the MCP pairing and the journal separately. A bot that
reaches two machines can still be paired with only one of their MCP servers.

- Network: put the bot's computer on the tailnet, limited to the hosts and
  ports it needs, and test from that computer with each host's full MagicDNS
  name. Polling needs no extra
  [Tailscale auth key](https://tailscale.com/docs/features/access-control/auth-keys).
  An auth key enrolls a device: keep it out of chat, request headers, example
  files and Git.
- MCP: pair a read-only client on each Pi the routine queries.
- Journal: give the client a dedicated database, and confirm that one test
  event updates only one row.

An HTTP adapter you installed separately is not the MCP connector, and its
HTTP 200 says nothing about the connector. Keep one sender active during any
migration.

## Read the next page

Pass the saved cursor, for example
`get_incident_events(cursor="0000000000000001")`. This made-up response shows
a change in severity during an open episode:

```json
{
  "detector": "fresh",
  "unreadable_lines": 0,
  "events": [
    {
      "event_id": "0000000000000002",
      "episode_id": "episode:7",
      "kind": "update",
      "severity": "critical",
      "decided_at": "2024-01-01T00:05:00+00:00",
      "silent": false,
      "affected": 8,
      "reporting": 8,
      "loss_pct": 100.0
    }
  ],
  "next_cursor": "0000000000000002",
  "has_more": false
}
```

| Event | What the reader does |
| --- | --- |
| `alert` | Opens one entry. Sends the first notice before writing the journal. |
| `update` | Appends the change to that entry. A critical escalation can sound. |
| `recovery` | Marks the entry resolved. It can be the first event after quiet hours. |
| `monitor` | Records a finished gap in measurements. Connectivity during it is unknown. |

`decided_at` is the UTC time of the decision. The actual start or end can be
earlier. `affected` counts the destinations affected, `reporting` counts those
reporting, and `loss_pct` is a percentage. All three can be absent, mostly on
older entries, and a missing value is unknown. `severity` is `info`,
`warning` or `critical`. Honor `silent`, even on a critical event.

The feed includes decisions held for quiet hours, queued, or failed on
another transport. It leaves out duplicate sends, summaries, receipts,
recurring pattern notices, and episodes recorded without a push decision. An
event does not confirm that anyone saw a message.

## Example: Grok Bot and a Notion journal

This works with any client that can call MCP on a schedule and keep state.
Smoking Pi needs neither service.

1. Run `sudo smoking-pi connect grok-journal` on the Pi, add the
   printed URL in Grok Bot, and type the one-time code only on the matching
   Smoking Pi page. After a call, check with
   `sudo smoking-pi connect grok-journal --check`. Give the agent a dedicated
   private Notion database, and keep its credentials on the client. Name the
   source with a local alias such as `lab`, not the machine's name.
2. Poll every five minutes if the client allows it, one run at a time per
   source. Save each page to a durable queue before you advance the cursor,
   and drain `has_more` at once. A page holds up to 50 events. Keep another
   path for urgent alerts: detection and polling both take time.
3. Send each notice once. Key work by `(source, event_id)`, with one sender per
   recipient. If your alert channel already reaches the same person, start in
   journal-only mode. Send the notice before the journal write, and use the
   event ID as an idempotency key where the channel supports one. If a send
   times out, check the chat before you retry. Hold a silent event if the
   channel cannot send without sound.
4. Keep one journal row per episode. Find or create it by `(source, episode_id)`, even
   on an update or a recovery. Keep the status, the highest severity and a
   timeline keyed by event ID. If the write fails after a send, retry only the
   write. Never reopen a resolved row when you replay an earlier event.

## Test before relying on it

- In the client's test mode, replay a made-up alert, update and recovery
  twice. Expect three events in one row. Label every test notice, and do not
  break a real connection to force an alert.
- Make a journal write fail after the send. The retry adds exactly one
  timeline entry and sends nothing again.
- An empty page means no new decisions after that cursor. It says nothing
  about the network.
- If the detector is `stale` or polling fails twice in a row, report the loss
  of visibility once and its return once. Keep the last good cursor on an
  error. `fresh` describes only the alerter's state file: it turns `stale`
  after five minutes or three evaluation intervals, whichever is longer, or
  when the file's clock is more than a minute ahead.
- A positive `unreadable_lines` means some ledger lines could not be parsed.
  Process the valid decisions, and look for a gap if the count stays.
- An expired cursor returns `cursor_not_found`. Flag the gap. To reconcile,
  read again with `cursor="start"`, pause chat delivery, and skip the IDs you
  already saved. The feed drops decisions older than 30 days on every read,
  and size limits can shorten that. Follow the cursor in write order, even if
  a clock change moves a decision's time backward.
- After you reset the alerter's state, use a new source alias: episode
  numbers can repeat.

## Turn it off

Pause the client's routine, then run
`sudo smoking-pi config unset MCP_INCIDENT_FEED`. That removes the tool for
every client. To cut off only the example client, run
`sudo smoking-pi disconnect grok-journal`. Review access to the journal
separately. Messages and rows already sent stay where they are.
