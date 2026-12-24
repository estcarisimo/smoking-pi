# Web admin assistant

The web admin has an assistant chat at `/ai/chat`. It answers questions from
the Pi's measurements, and it adds, removes or pauses targets after you
confirm. It is optional: without `ANTHROPIC_API_KEY` the page says the chat is
off, and everything else works. For an assistant in your own chat, with charts
and alerts, use [OpenClaw](openclaw-integration.md) or
[any MCP client](remote-connector.md).

## Turn it on

1. Get an API key from <https://console.anthropic.com/>.
2. Set it on the Pi. The command asks for the key at a prompt and recreates
   only the services that read it:

   ```bash
   sudo smoking-pi config set ANTHROPIC_API_KEY
   ```

The chat is part of the web admin, so there is no service to enable. The
default model is `claude-haiku-4-5-20251001`. To use another one, run
`sudo smoking-pi config set AI_MODEL <model>`.

## What it can do

The chat runs its read tools without asking: `list_targets`, `system_status`,
`get_latency_stats`, `get_loss_events`, `get_microcut_stats`,
`diagnose_loss`, `get_incident_history` and `get_notification_history`.
`add_target`, `remove_target` and `toggle_target` never run directly. The
page shows a confirmation card, and the change runs only after you approve
it. The configuration is regenerated after each change, so there is no
`apply_config` tool.

The chat answers the way every other assistant does. It gets the same
answering guide (`shared/modules/common/guide.py`), runs the MCP server's own
code for `diagnose_loss`, `get_incident_history` and
`get_notification_history`, and uses the alerter's thresholds and
[loss definitions](detection-reliability.md). The chat and OpenClaw say the
same thing about the same night.

It does not have `get_chart`, `get_wifi_stats`, `get_updates_since`,
`get_weekly_summary`, or the mute and ack tools. When the guide calls for one
of them, the chat says what it would show and points to Grafana. Its answers
carry no links: it names the dashboard and the time instead. On a fleet probe
with no store, the tools that read the record say that the measurements are on
the lead.

Answers are not streamed. The conversation lives in the browser tab, so
reloading the page starts a new one.

## Cost

Claude Haiku 4.5 costs about $1 per million input tokens and $5 per million
output tokens. Each model round resends the guide and the tool list, about
4,600 input tokens. A question that calls two or three tools takes three or
four rounds, so expect one to two cents per question. A week-long
`diagnose_loss` costs more, because it returns up to 50 incidents with their
evidence. Nothing is spent until someone asks.

The old `ai-insights` daily report is retired. `smoking-pi upgrade` removes
its container and image, and its `reports` volume stays until
`smoking-pi purge`.
