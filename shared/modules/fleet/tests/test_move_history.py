"""Whose history a lead holds after the role moved (docs/fleet.md, "Probes
with no store"). A probe with no store sends every point once, to the lead
of that moment: what it sent to the lead that handed over stays there, and
no lead may say otherwise. Driven with the real agent and two real leads
(tests/movekit.py)."""

import pytest
from leadkit import LEAD_URL
from movekit import Home
from test_standby import STANDBY_URL

from fleet import directory, protocol


def ts(text: str) -> int:
    return int(protocol.parse_time(text).timestamp())


@pytest.fixture
def moved(tmp_path):
    """48 hours on the first lead, then 30 on the one the role moved to."""
    home = Home(tmp_path)
    home.measure(hours=48)
    home.moved_at = int(home.clock())
    home.move(STANDBY_URL)
    home.measure(hours=30)
    # The premise: nothing from before the move is on the new lead.
    old, new = home.stored(LEAD_URL), home.stored(STANDBY_URL)
    assert min(old) == home.joined_at and max(old) <= home.moved_at <= min(new)
    return home


def test_the_new_lead_does_not_leave_an_unanswered_request_for_history(moved):
    """A probe with no store answers ``start_seed`` with ``ignored``."""
    row = moved.leads[STANDBY_URL].registry.node_store(moved.node_id)
    assert row["seed_result"] != "ignored"


def test_the_new_lead_says_the_history_here_starts_at_the_move(moved):
    view = moved.view(STANDBY_URL)
    assert view["data"]["state"] == "replicating"
    assert directory.data_text(view) != "replicating"
    assert ts(view["reconcile"]["since"]) >= moved.moved_at


def test_the_probe_does_not_call_the_copy_complete_from_before_the_move(moved):
    assert ts(moved.agent.data_report()["reconcile"]["since"]) >= moved.moved_at
