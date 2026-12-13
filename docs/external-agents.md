# An incident journal for external agents

One incident can produce three messages. An agent can use
`get_incident_events` to send a private alert, revise it when conditions
change, and close the same journal entry on recovery. Smoking Pi makes
the alert decision. The agent runs the schedule and owns the chat and
journal connections.

**Pro · Experimental · Off by default.** This is a read-only MCP tool on
the existing server. It adds no listening port and requires authentication
over HTTP. Use it on a host that runs both the alerter and MCP server.
It reads that host's local
[notification ledger](alerting.md#the-notification-ledger-what-it-told-you).
It does not combine ledgers from other fleet members.

!!! warning "Check access before pairing"
    The feed omits target names, hostnames, IP addresses, links, chat IDs,
    and message text. The **connector** still grants access to other read
    tools, including target lists and full notification history. Only pair
    an agent you trust with those measurements. Anyone who sees a journal
    can still infer when incidents occurred and how broad they were.

## What access does the agent need?

Check network access, service access, and journal access separately.
A bot that can reach two machines can still be paired with only one of
their MCP servers.

| Layer | What to configure | How to verify it |
| --- | --- | --- |
| Private network | Connect the bot computer to Tailscale. Limit access to the required hosts and ports. | From the bot computer, use each host's full MagicDNS name and check the intended service. |
| Existing private HTTP adapter | Follow the adapter's own authentication policy. An adapter can restrict requests to the bot's tailnet device. | Check the response body and the server's request log for the expected device. |
| Smoking Pi MCP | Pair a read-only client separately on each Pi that the routine will query. | Call the tool and check the last call on that Pi. |
| Journal | Grant the client access to a dedicated database. | Write a labeled test entry and confirm the same event updates only one row. |

**Do I need a Tailscale key for each Pi?** If the bot computer and the
Pis are already connected, no additional [Tailscale auth key](https://tailscale.com/docs/features/access-control/auth-keys)
is needed for polling. An auth key enrolls a device. Keep it out of chat,
request headers, example files, and Git. A device restriction applies to
all bots sharing that computer. Use separate application credentials when
you need to distinguish them.

For [Grok Bot private networking](https://docs.grok.com/grok-bot/private-networks),
verify access from the computer running the routine. If its tailnet device
changes, check the new identity and any device restrictions before resuming.
A successful check from your laptop alone tells you nothing about that route.

### Check an existing HTTP setup

For example, a separately installed read-only adapter might offer these
two routes. Substitute the full hostnames and port from your private
configuration. **Smoking Pi does not install these routes.** The MCP tool
below has its own connection and cursor format.

| Environment | Example request | Expected result |
| --- | --- | --- |
| Production | `GET http://prod.example.invalid:8787/v1/events` | HTTP 200, expected source, detector status, and an events list. Poll on a schedule. |
| Staging | `GET http://stage.example.invalid:8787/v1/test` | HTTP 200 and a synthetic test marker. Run once, with no recurring staging job. |

Ask the agent to return only the environment, status code, detector
status or test marker, and check time. Confirm the staging test reached
the private chat and journal. Check successive production reads in the
server log to verify the schedule. An HTTP 200 from this adapter can
coexist with a broken MCP connector. Check the connector's hostname and
pairing separately. Keep a single sender active during any migration.

## Enable and verify MCP

1. Check which services are running with `sudo smoking-pi status`. On a
   Pro host that needs both services, run `sudo smoking-pi enable alerts mcp`.
   Keep your existing alert channel in place during validation.
2. Use an existing [read-only connector](remote-connector.md) or pair
   a separate client. For a private tailnet, keep MCP on loopback and use
   an HTTPS proxy such as [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)
   to forward the full origin to `http://127.0.0.1:8090`. Preserve the
   original Host header. Both the agent and the browser doing the pairing
   must reach that HTTPS name. Set `MCP_PUBLIC_URL` to the proxy's actual
   HTTPS origin, without `/mcp`, using `sudo smoking-pi config set MCP_PUBLIC_URL URL`.
   Check that the name matches the current device before issuing a pairing
   code. **Skip `connect --tailscale` for a private deployment.** That
   shortcut enables public Funnel. Check existing exposure separately.
3. Turn on the tool and reconnect the client to refresh its tool list.

    ```bash
    sudo smoking-pi config set MCP_INCIDENT_FEED true
    ```

4. Have the client call `get_incident_events()` once. Save the returned
   `next_cursor` for this source. The first call deliberately returns no
   events, even if the ledger has history. Check for `detector: fresh`.
   Use `sudo smoking-pi connect NAME --check` with the label you paired.
   Check the last tool name and time. A tool call proves contact only.
   Check the chat and journal separately.

## Read the next page

Pass the saved cursor, for example
`get_incident_events(cursor="0000000000000001")`. This fictional response
shows a change in severity during an open episode.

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

| Event | What the reader should do |
| --- | --- |
| `alert` | Open one entry. Send the first notice before writing the journal. |
| `update` | Append the change to that entry. A critical escalation can sound. |
| `recovery` | Mark the entry resolved. A recovery can be the first event seen after quiet hours. |
| `monitor` | Record a completed gap in measurements. Connectivity during that gap is unknown. |

`decided_at` is the UTC time of the decision. The actual onset or end can
be earlier. `affected` counts destinations affected, `reporting` counts
those reporting, and `loss_pct` is a percentage. All three may be absent,
especially on older entries. Missing values are unknown. Severity is
`info`, `warning`, or `critical`. Honor `silent` even on a critical event.

The feed includes decisions held for quiet hours, queued, or failed on
another transport. It excludes duplicate sends, summaries, receipts,
recurring pattern notices, and episodes recorded without a push decision.
An event does **not** confirm that any recipient saw a message.

## Example workflow with Grok Bot and Notion

This is a suggested workflow for a client that can call MCP on a schedule
and retain state. Validate those capabilities in your client before
depending on it. Neither service is required by Smoking Pi.

1. **Connect.** With HTTPS already configured, run
   `sudo smoking-pi connect grok-journal` on the intended Pi. Add the
   printed MCP URL in Grok Bot. Enter the single-use code only on the
   matching Smoking Pi pairing page. Keep the local MCP token on the Pi.
   Verify with `sudo smoking-pi connect grok-journal --check` after a call.
   Give the agent write access to a dedicated private Notion database.
   Keep journal credentials on the client. Choose a local source alias
   such as `lab` rather than copying a machine name into Notion.
2. **Poll.** Start with a five-minute interval if the client permits it.
   Allow one run at a time per source. Save each page to a durable queue
   before advancing its cursor. Drain `has_more` immediately. Pages hold
   up to 50 events. Detection and polling both take time, so keep an
   independent path for urgent alerts.
3. **Notify once.** Key work by `(source, event_id)`. Select one sender
   per recipient. Start in journal-only mode if the existing alert channel
   reaches the same person. For a new channel, send the notice first and
   save its receipt. Use the event ID as an idempotency key where supported.
   If a send times out, reconcile the chat before retrying. Defer a silent
   event if the channel cannot suppress sound.
4. **Update one page.** Find or create the row by `(source, episode_id)`.
   Keep the page ID, status, highest severity, and a timeline keyed by
   event ID. Upsert missing rows even on an update or recovery. If a
   Notion write fails after a successful send, retry only the write.
   Never reopen a resolved row on replay of an earlier event.

For example, one fictional row could evolve as follows.

| UTC | Decision | Chat | Journal key | Status |
| --- | --- | --- | --- | --- |
| 00:00 | Warning | First notice | `lab / episode:7` | Open |
| 00:05 | Critical update | Escalation | `lab / episode:7` | Open |
| 00:20 | Recovery | Silent notice | `lab / episode:7` | Resolved |

## Test before relying on it

- Replay the fictional sequence above in the client's test mode twice.
  Expect three distinct events in one row. Label any test notice clearly.
  Do not interrupt a real connection to force an alert.
- Simulate a failed journal write after sending. The retry should add
  exactly one timeline entry without sending again.
- Check a quiet poll. An empty page means there are no new eligible
  decisions after that cursor. It says nothing about network availability.
- If the detector is stale or polling fails twice in a row, report loss
  of visibility once and report restoration once. Keep the last good
  cursor on error. A positive `unreadable_lines` count means some ledger
  lines could not be parsed. Process the valid decisions and check for a
  gap if the count persists. `fresh` only describes the state file. It becomes
  `stale` after five minutes or three evaluation intervals, whichever
  is longer, or when its clock is over a minute ahead.
- If a cursor expires, the tool returns `cursor_not_found`. Flag the gap.
  To reconcile, use `cursor="start"` to read retained events, deduplicating
  against saved IDs with chat delivery paused. The feed filters out
  decisions older than 30 days on every read. Size limits can shorten
  that window. Follow the cursor in write order even if a clock adjustment
  moves a decision's timestamp backward. Use a new source alias after resetting
  the alerter's state because episode numbers can repeat.

## Turn it off

Pause the client's routine, then run
`sudo smoking-pi config unset MCP_INCIDENT_FEED`. This removes the tool
for all clients. To revoke only the example client, run
`sudo smoking-pi disconnect grok-journal`. Review access to the journal
separately. Existing messages and rows remain in their destinations.
