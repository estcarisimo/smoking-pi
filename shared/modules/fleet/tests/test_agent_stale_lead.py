"""A lead that is not the one the probe's list names as current cannot stop
the probe (staging of #507, 2026-12-03): the probe's certificate was
renewed by the new lead; the new lead missed one heartbeat; the old lead,
back and serving, did not know that certificate and answered
'unauthenticated'; the agent then sent nothing, heartbeats and data, for
STOP_RETRY_SECONDS (6 h), though its lead answered again seconds later.

Driven through the real agent (its heartbeat loop and its forwarder's
route) against fake leads (tests/fakelead.py)."""

import json

from fakelead import LEAD, LEAD2, enrolled, error
from test_agent_pins import directive, make, paths, two_leads  # noqa: F401  (paths: fixture)

from fleet import agent
from fleet.forwarder import Nowhere


def _holding_two_leads(paths):
    """A probe holding a list whose current lead is LEAD, LEAD2 the other."""
    lead = enrolled(paths, None, LEAD, LEAD2)
    lead.directives.append([directive(two_leads())])
    a = make(paths, lead)
    a.step()
    a.next_attempt = 0
    a.step()
    held = json.loads(paths.enrollment.read_text())["lead_endpoints"]
    assert held["current"] == LEAD and held["urls"] == [LEAD, LEAD2]
    return lead, a


def test_the_staging_timeline_a_stale_leads_unauthenticated_stops_nothing(paths):
    """LEAD (current) misses one heartbeat; LEAD2, a lead back from away that
    does not know this certificate, answers 'unauthenticated'. The probe is
    not stopped: it stays enrolled, its forwarder is not told the lead
    stopped it, and its next heartbeat, on the normal backoff, goes to LEAD
    first and is answered: everything resumes at once."""
    lead, a = _holding_two_leads(paths)
    lead.down.add(LEAD)
    code, body = error("unauthenticated")
    lead.answer("POST", LEAD2 + "/fleet/heartbeat", code, body)
    a.next_attempt = 0
    a.step()
    assert [c.url for c in lead.calls[-2:]] == [LEAD + "/fleet/heartbeat",
                                                LEAD2 + "/fleet/heartbeat"]
    report = a.report()
    assert report["state"] == "enrolled" and a.stopped_until is None
    assert "not the lead its list names as current" in report["last_error"]
    assert not (isinstance(a._route, Nowhere) and "stopped" in a._route.why)
    # The next try is the ordinary backoff, minutes at most, never hours.
    assert a.next_attempt - a.clock() < agent.STOP_RETRY_SECONDS / 10
    lead.down.discard(LEAD)
    a.next_attempt = 0
    a.step()
    assert lead.calls[-1].url == LEAD + "/fleet/heartbeat"
    assert a.report()["state"] == "enrolled" and a.failures == 0


def test_a_revocation_answered_by_a_lead_not_current_stops_nothing_either(paths):
    lead, a = _holding_two_leads(paths)
    lead.down.add(LEAD)
    code, body = error("revoked")
    lead.answer("POST", LEAD2 + "/fleet/heartbeat", code, body)
    a.next_attempt = 0
    a.step()
    assert a.report()["state"] == "enrolled"
    assert not paths.enrollment.read_text().count('"revoked_at"')


def test_unauthenticated_from_the_current_lead_still_stops_for_hours(paths):
    """The current lead itself refuses this node: that is its lead's word
    (a certificate it no longer accepts), and the node stops as before."""
    lead, a = _holding_two_leads(paths)
    code, body = error("unauthenticated")
    lead.answer("POST", LEAD + "/fleet/heartbeat", code, body)
    a.next_attempt = 0
    a.step()
    assert a.stopped_until is not None
    assert a.stopped_until - a.clock() == agent.STOP_RETRY_SECONDS
    assert a.report()["state"] == "stopped"


def test_revoked_by_the_current_lead_still_stops_for_good(paths):
    lead, a = _holding_two_leads(paths)
    code, body = error("revoked")
    lead.answer("POST", LEAD + "/fleet/heartbeat", code, body)
    a.next_attempt = 0
    a.step()
    assert a.report()["state"] == "revoked"
