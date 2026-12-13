"""Synthetic decisions only. No transport, network, or database."""

import json
import os

import pytest

import incident_feed
from incident_feed import page


NOW = 1704067500


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    state.write_text('{"episodes": {}}')
    os.utime(state, (NOW, NOW))
    monkeypatch.setattr(incident_feed.time, "time", lambda: NOW)
    monkeypatch.setenv("ALERT_STATE_FILE", str(state))
    return tmp_path / "ledger.jsonl"


def decision(n, **fields):
    return dict(
        {
            "id": f"{n:016x}",
            "key": "episode:7",
            "rule": "episode",
            "severity": "warning",
            "kind": "alert",
            "outcome": "sent",
            "decided_at": 1704067200,
            "text": "private message",
            "targets": ["example.invalid"],
            "message_id": "private",
            "diagnosis": {"cause": "private"},
        },
        **fields,
    )


def write(ledger, *rows):
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_snapshot_and_replay_with_tied_times(ledger):
    write(ledger, decision(1, affected=4, reporting=8, loss_pct=12.5))
    assert page(None)["events"] == []
    cursor = page(None)["next_cursor"]
    (event,) = page("start")["events"]
    assert event == {
        "event_id": "0000000000000001",
        "episode_id": "episode:7",
        "kind": "alert",
        "severity": "warning",
        "decided_at": "2024-01-01T00:00:00+00:00",
        "silent": False,
        "affected": 4,
        "reporting": 8,
        "loss_pct": 12.5,
    }
    write(
        ledger,
        decision(1),
        decision(2, kind="update"),
        decision(3, kind="recovery", severity="info"),
    )
    result = page(cursor)
    assert result == page(cursor)
    assert [e["kind"] for e in result["events"]] == ["update", "recovery"]
    assert all(e["silent"] and e["episode_id"] == "episode:7" for e in result["events"])
    assert not page(result["next_cursor"])["events"]


def test_outbox_and_receipts_do_not_repeat_decisions(ledger):
    write(
        ledger,
        decision(1, outcome="failed"),
        decision(2, outcome="held"),
        decision(3, outcome="queued"),
        decision(4, kind="monitor", severity="info"),
        decision(5, kind="update", severity="critical", outcome="handed"),
        decision(6, outcome="skipped-duplicate"),
        decision(7, kind="episode"),
        decision(8, outcome="recorded"),
        decision(9, rule="other"),
        decision(10, kind="weekly"),
        {"id": decision(1)["id"], "update": {"outcome": "sent"}},
    )
    events = page("start")["events"]
    assert [e["silent"] for e in events] == [False, True, False, True, False]
    assert [e["event_id"] for e in events] == [decision(i)["id"] for i in range(1, 6)]


def test_clock_rollback_does_not_hide_a_new_decision(ledger):
    opening = decision(1, decided_at=NOW)
    write(ledger, opening)
    cursor = page(None)["next_cursor"]
    update = decision(2, kind="update", decided_at=NOW - 300)
    write(ledger, opening, update)
    assert [e["event_id"] for e in page(cursor)["events"]] == [update["id"]]
    assert page(None)["next_cursor"] == update["id"]


def test_replay_expires_old_entries_without_another_write(ledger):
    cutoff = NOW - 30 * 86400
    old = decision(1, decided_at=cutoff - 1)
    write(ledger, old)
    assert page(None)["next_cursor"] == "start"
    assert page("start")["events"] == []
    assert page(old["id"])["reason"] == "cursor_not_found"
    boundary = decision(2, decided_at=cutoff)
    write(ledger, old, boundary)
    assert [e["event_id"] for e in page("start")["events"]] == [boundary["id"]]


def test_bounded_pages_and_gaps(ledger):
    assert page(None)["next_cursor"] == "start"
    write(ledger, *(decision(i) for i in range(51)))
    first = page("start")
    assert len(first["events"]) == 50 and first["has_more"]
    last = page(first["next_cursor"])
    assert len(last["events"]) == 1 and not last["has_more"]
    assert last["next_cursor"] == page(None)["next_cursor"]
    write(ledger, decision(50))
    assert page(first["next_cursor"])["reason"] == "cursor_not_found"


def test_stale_and_incomplete_records(ledger):
    state = ledger.with_name("state.json")
    os.utime(state, (1, 1))
    assert page(None)["detector"] == "stale"
    write(ledger, decision(1))
    with ledger.open("a") as stream:
        stream.write('{"id":')
    result = page("start")
    assert result["unreadable_lines"] == 1
    assert len(result["events"]) == 1
    write(ledger, decision(1), decision(2))
    assert page(result["next_cursor"])["events"][0]["event_id"] == decision(2)["id"]


@pytest.mark.parametrize("field", ["id", "key", "severity", "decided_at"])
def test_reject_unexpected_free_text(ledger, field):
    write(ledger, decision(1, **{field: "untrusted-value"}))
    with pytest.raises(ValueError):
        page("start")


def test_invalid_measurements_are_omitted(ledger):
    write(ledger, decision(1, affected="private", reporting=True, loss_pct=101))
    (event,) = page("start")["events"]
    assert {"affected", "reporting", "loss_pct"}.isdisjoint(event)


def test_http_feed_needs_auth_even_if_enabled(monkeypatch):
    import server

    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("MCP_INCIDENT_FEED", "true")
    assert not server._incident_feed_enabled()
    monkeypatch.setenv("MCP_API_TOKEN", "example")
    assert server._incident_feed_enabled()
    monkeypatch.delenv("MCP_INCIDENT_FEED")
    assert not server._incident_feed_enabled()


def test_guide_example_matches_a_real_page(ledger):
    import re
    from pathlib import Path

    guide = (
        Path(__file__).resolve().parents[4] / "docs/external-agents.md"
    ).read_text()
    example = json.loads(re.search(r"```json\n(.*?)\n```", guide, re.S).group(1))
    write(
        ledger,
        decision(1),
        decision(
            2,
            kind="update",
            severity="critical",
            decided_at=1704067500,
            affected=8,
            reporting=8,
            loss_pct=100.0,
        ),
    )
    assert page(decision(1)["id"]) == example
