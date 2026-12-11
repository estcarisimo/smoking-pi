"""AI routes: the in-UI assistant chat.

- GET  /ai/reports       the page it replaced, for old bookmarks: to the chat
- GET  /ai/chat          assistant chat page
- POST /ai/chat          run one assistant turn (Anthropic tool-use loop)
- POST /ai/chat/execute  execute (or decline) a confirmed mutating action

Design notes:
- Responses are non-streaming: Haiku answers small tool-augmented prompts
  in a couple of seconds, so SSE plumbing isn't worth the complexity.
- The client owns the conversation history and sends the full ``messages``
  array each turn; the server is stateless.
- Mutating tools (add/remove/toggle target) are never executed inside the
  chat loop. The loop stops and returns a ``pending_action``; the UI shows
  a confirm card and, on approval, POSTs /ai/chat/execute which runs the
  tool and resumes the conversation.
- If ANTHROPIC_API_KEY is unset, the page renders a "not configured" state and
  the JSON endpoints return 503 -- never a 500.
"""

from __future__ import annotations

import json
import os

from app.errors import error_response
from flask import Blueprint, jsonify, redirect, render_template, request, url_for

from app.services import ai_tools, store
from common import guide

ai_bp = Blueprint('ai', __name__)

DEFAULT_MODEL = 'claude-haiku-4-5-20251001'
MAX_TOOL_ROUNDS = 6          # max model<->tool round-trips per POST
MAX_HISTORY_MESSAGES = 80    # bound prompt size / cost per request
MAX_OUTPUT_TOKENS = 2048     # the guide's report shape runs to several sections

# What only this chat needs; how to answer is the shared guide
# (common/guide.py), the same text every MCP client and the OpenClaw skill
# get. A prompt of its own here let the in-UI assistant drift from the others.
CHAT_HEADER = (
    "# Smoking Pi web admin assistant\n\n"
    "You are the assistant built into the Smoking Pi web admin: a Raspberry "
    "Pi that has been continuously measuring a home network (latency and "
    "loss to many destinations, DNS, HTTP and TCP, a 10-second probe of the "
    "ISP's first hop, and the Pi's own Wi-Fi). Answer from that record "
    "through your tools. Target changes (add, remove, toggle) only run "
    "after the person confirms an action card in the page; the "
    "configuration is regenerated automatically after them. The guide "
    "below is shared by every assistant and names some tools you were not "
    "given (get_chart, get_wifi_stats, the mute and ack tools, "
    "get_updates_since, get_weekly_summary): you cannot "
    "call those, so say what they would show and point to the Grafana "
    "dashboards instead. Your tool results carry no links: where the guide "
    "asks for a link, name the dashboard and the time instead, and never "
    "write a URL yourself. This chat shows plain text, not Markdown: write "
    "section headings as plain lines and bullets with a hyphen, no "
    "asterisks."
)


# On a probe that keeps no database (app/services/store.py) the record is not
# here, so the tools that read it answer that instead of numbers. Said up
# front as well, so the assistant does not try one tool after another and
# then report a string of failures.
NO_STORE_NOTE = (
    "This Pi keeps no database of its own: it is a fleet probe with no store "
    "(smoking-pi role probe --no-store), and everything it measures goes to "
    "its fleet's lead. So get_latency_stats, get_loss_events, diagnose_loss, "
    "get_incident_history and get_microcut_stats have nothing to read here and "
    "say so; do not retry them, and never answer a question about the record "
    "from your own knowledge. Say that the measurements are on the lead and "
    "that this page links to this node on the lead's Grafana (Fleet - Node "
    "overview). The configuration tools (list_targets, add_target, "
    "remove_target, toggle_target, system_status) work as everywhere else: "
    "this host measures, it only stores nothing."
)


def _system_prompt() -> str:
    """CHAT_HEADER, this Pi's timezone and the shared answering guide,
    the way the MCP server builds its instructions. On a probe with no
    store, what cannot be answered from here."""
    tz = (os.environ.get('TZ') or '').strip()
    zone = (f"This Pi's clock is set to {tz}; it may not be where the reader "
            "is -- ask or infer the reader's zone, and name it."
            if tz and tz != 'UTC' else
            "This Pi's clock is UTC; give times in the reader's zone and name it.")
    parts = [CHAT_HEADER, zone]
    if store.no_store():
        parts.append(NO_STORE_NOTE)
    parts.append(guide.GUIDE)
    return '\n\n'.join(parts)


def _ai_configured() -> bool:
    return bool(os.environ.get('ANTHROPIC_API_KEY'))


def _model() -> str:
    return os.environ.get('AI_MODEL', DEFAULT_MODEL)


@ai_bp.route('/reports')
def reports():
    """The retired reports page's URL: the nav and old bookmarks land on it."""
    return redirect(url_for('ai.chat_page'))


@ai_bp.route('/chat')
def chat_page():
    return render_template('ai/index.html', ai_configured=_ai_configured())


# ---------------------------------------------------------------------------
# Assistant chat (Anthropic tool-use loop)
# ---------------------------------------------------------------------------


def _serialize_content(blocks) -> list:
    """Convert SDK content blocks to plain JSON-safe dicts."""
    out = []
    for block in blocks:
        if isinstance(block, dict):
            if block.get('type') in ('text', 'tool_use'):
                out.append(block)
            continue
        btype = getattr(block, 'type', None)
        if btype == 'text':
            out.append({'type': 'text', 'text': block.text})
        elif btype == 'tool_use':
            out.append(
                {
                    'type': 'tool_use',
                    'id': block.id,
                    'name': block.name,
                    'input': block.input,
                }
            )
        # other block types (e.g. thinking) are dropped from the history
    return out


def _text_of(content: list) -> str:
    return '\n'.join(
        b.get('text', '') for b in content if b.get('type') == 'text'
    ).strip()


def _validate_messages(payload):
    messages = payload.get('messages') if isinstance(payload, dict) else None
    if not isinstance(messages, list) or not messages:
        return None
    if len(messages) > MAX_HISTORY_MESSAGES:
        messages = messages[-MAX_HISTORY_MESSAGES:]
        # never start the trimmed window on an orphaned tool_result turn
        while messages and messages[0].get('role') != 'user':
            messages.pop(0)
    for m in messages:
        if not isinstance(m, dict) or m.get('role') not in ('user', 'assistant'):
            return None
    return messages


def _tool_result_message(tool_use_id: str, result: dict) -> dict:
    return {
        'role': 'user',
        'content': [
            {
                'type': 'tool_result',
                'tool_use_id': tool_use_id,
                'content': json.dumps(result, default=str),
            }
        ],
    }


def _run_chat_loop(messages: list) -> dict:
    """Drive the model<->tools loop until final text or a pending action.

    Mutating tools stop the loop and are surfaced as ``pending_action`` for
    the user to confirm; read-only tools execute inline. At most one tool
    per response (disable_parallel_tool_use) keeps the confirm flow simple.
    """
    import anthropic

    client = anthropic.Anthropic()
    for _ in range(MAX_TOOL_ROUNDS):
        response = client.messages.create(
            model=_model(),
            max_tokens=MAX_OUTPUT_TOKENS,
            system=_system_prompt(),
            tools=ai_tools.TOOLS,
            tool_choice={'type': 'auto', 'disable_parallel_tool_use': True},
            messages=messages,
        )
        content = _serialize_content(response.content)
        messages.append({'role': 'assistant', 'content': content})

        if response.stop_reason != 'tool_use':
            return {'reply': _text_of(content), 'messages': messages}

        tool_use = next((b for b in content if b.get('type') == 'tool_use'), None)
        if tool_use is None:  # defensive: stop_reason said tool_use
            return {'reply': _text_of(content), 'messages': messages}

        if tool_use['name'] in ai_tools.MUTATING_TOOLS:
            return {
                'reply': _text_of(content),
                'messages': messages,
                'pending_action': {
                    'id': tool_use['id'],
                    'name': tool_use['name'],
                    'input': tool_use['input'],
                },
            }

        result = ai_tools.execute_tool(tool_use['name'], tool_use['input'])
        messages.append(_tool_result_message(tool_use['id'], result))

    return {
        'reply': (
            'I hit the per-message tool limit before finishing. '
            'Please ask a more specific question.'
        ),
        'messages': messages,
    }


def _chat_error(exc: Exception):
    # The exception text can carry the upstream API's message, which has
    # been known to echo request fragments; the log gets it, not the page.
    return error_response(502, 'Assistant request failed', exc)


@ai_bp.route('/chat', methods=['POST'])
def chat():
    if not _ai_configured():
        return jsonify({
            'error': 'AI assistant is not configured (ANTHROPIC_API_KEY is not set).'
        }), 503
    messages = _validate_messages(request.get_json(silent=True))
    if messages is None:
        return jsonify({
            'error': 'Request must include a non-empty "messages" array.'
        }), 400
    try:
        return jsonify(_run_chat_loop(messages))
    except Exception as exc:
        return _chat_error(exc)


@ai_bp.route('/chat/execute', methods=['POST'])
def chat_execute():
    """Execute (or decline) a confirmed mutating action, then resume."""
    if not _ai_configured():
        return jsonify({
            'error': 'AI assistant is not configured (ANTHROPIC_API_KEY is not set).'
        }), 503
    payload = request.get_json(silent=True) or {}
    messages = _validate_messages(payload)
    action = payload.get('action')
    approved = bool(payload.get('approved'))
    if messages is None or not isinstance(action, dict):
        return jsonify({'error': 'Request must include "messages" and "action".'}), 400
    name = action.get('name')
    tool_use_id = action.get('id')
    if name not in ai_tools.MUTATING_TOOLS or not tool_use_id:
        return jsonify({'error': f'Invalid action {name!r}.'}), 400

    # The action must correspond to the trailing assistant tool_use turn.
    last = messages[-1]
    tool_use_ids = []
    if last.get('role') == 'assistant' and isinstance(last.get('content'), list):
        tool_use_ids = [
            b.get('id')
            for b in last['content']
            if isinstance(b, dict) and b.get('type') == 'tool_use'
        ]
    if tool_use_id not in tool_use_ids:
        return jsonify({
            'error': 'Action does not match the pending tool call in the conversation.'
        }), 400

    if approved:
        result = ai_tools.execute_tool(name, action.get('input') or {})
        executed = True
    else:
        result = {
            'cancelled': True,
            'message': (
                'The user declined this action. Do not retry it unless asked again.'
            ),
        }
        executed = False
    messages.append(_tool_result_message(tool_use_id, result))

    try:
        out = _run_chat_loop(messages)
    except Exception as exc:
        return _chat_error(exc)
    out['executed'] = executed
    out['result'] = result
    return jsonify(out)
