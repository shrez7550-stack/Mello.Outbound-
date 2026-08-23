"""The async dial bridge — a REAL call's outcome arrives long after the phone starts ringing.

A simulated call is synchronous (outcome known instantly); a real one is not. These tests pin the
difference: ``run_once`` must park the contact in-flight and wait, and ``complete_attempt`` must be
the single place an outcome lands — safely, exactly once, from either reporter (bot or carrier).
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select

from app.db.models import (
    AMD_HUMAN,
    AMD_UNKNOWN,
    CONTACT_DONE,
    CONTACT_IN_FLIGHT,
    CONTACT_PENDING,
    DISPOSITION_CONFIRMED,
    DISPOSITION_FAILED,
    DISPOSITION_NO_ANSWER,
    OBJECTIVE_PROMO_OFFER,
    CallAttempt,
    Campaign,
    OutboundContact,
)
from app.voice import compliance as C
from app.voice import dialer as D
from app.voice.telephony import DialResult

INSIDE = dt.datetime(2030, 7, 3, 6, 30)  # 12:00 IST — inside a 10:00-19:00 window


class PendingProvider:
    """Stands in for a real carrier: starts the call, reports no outcome."""

    def __init__(self, sid="CA-test-1"):
        self.sid = sid
        self.calls: list[tuple] = []

    def place_call(self, to, context=None, *, contact_id=None, campaign_id=None):
        self.calls.append((to, contact_id, campaign_id))
        return DialResult(self.sid, False, AMD_UNKNOWN, "", 0, 0.0, completed=False)


class RefusingProvider:
    """Carrier rejects the call outright (unverified number, no balance, bad creds)."""

    def place_call(self, to, context=None, *, contact_id=None, campaign_id=None):
        raise RuntimeError("Twilio error 400: unverified number")


def _campaign(session, cid, **kw):
    c = Campaign(
        client_id=cid, name="Plej trial", objective_type=OBJECTIVE_PROMO_OFFER,
        window_start=dt.time(10, 0), window_end=dt.time(19, 0), timezone="Asia/Kolkata",
        max_attempts=kw.get("max_attempts", 2), budget_cap_inr=kw.get("budget_cap_inr", 0),
    )
    session.add(c)
    session.flush()
    return c


def _contact(session, cid, camp, phone="+919876500001"):
    c = OutboundContact(
        client_id=cid, campaign_id=camp.id, phone=phone,
        consent_basis="existing_enquiry", state=CONTACT_PENDING,
    )
    session.add(c)
    session.flush()
    return c


def _dlt_on(monkeypatch):
    monkeypatch.setattr(C.settings, "outbound_dlt_registered", True)


# --- placing ---------------------------------------------------------------

def test_pending_call_parks_contact_in_flight(session, world, monkeypatch):
    """The outcome isn't known yet, so nothing may be concluded: no disposition, no attempt count."""
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    contact = _contact(session, world.client_id, camp)

    res = D.run_once(session, camp, PendingProvider(), now=INSIDE)

    assert res.status == "dialing"
    assert contact.state == CONTACT_IN_FLIGHT
    assert contact.leased_until is not None       # claimed, so no other worker takes it
    assert contact.attempt_count == 0             # only counted once the call actually resolves
    attempt = session.scalar(select(CallAttempt).where(CallAttempt.contact_id == contact.id))
    assert attempt is not None and attempt.disposition is None  # parked, awaiting the outcome


def test_place_call_receives_routing_ids(session, world, monkeypatch):
    """The carrier needs contact/campaign ids to bridge the call back to the right bot context."""
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    contact = _contact(session, world.client_id, camp)
    provider = PendingProvider()

    D.run_once(session, camp, provider, now=INSIDE)

    assert provider.calls == [(contact.phone, contact.id, camp.id)]


# --- completing ------------------------------------------------------------

def test_complete_attempt_lands_outcome(session, world, monkeypatch):
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    contact = _contact(session, world.client_id, camp)
    D.run_once(session, camp, PendingProvider("CA-9"), now=INSIDE)

    res = D.complete_attempt(
        session, "CA-9", disposition=DISPOSITION_CONFIRMED, answered=True,
        amd_result=AMD_HUMAN, duration_s=47, cost_inr=2.5, now=INSIDE,
    )

    assert res.status == "completed"
    assert contact.state == CONTACT_DONE            # confirmed is terminal
    assert contact.attempt_count == 1               # counted exactly once, at completion
    attempt = session.scalar(select(CallAttempt).where(CallAttempt.contact_id == contact.id))
    assert attempt.disposition == DISPOSITION_CONFIRMED
    assert attempt.duration_s == 47
    assert float(camp.spent_inr) == 2.5             # cost banked only when the call really ran


def test_second_report_is_a_no_op(session, world, monkeypatch):
    """Bot and carrier webhook both report. The first wins; the second must not double-count."""
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    contact = _contact(session, world.client_id, camp)
    D.run_once(session, camp, PendingProvider("CA-dup"), now=INSIDE)
    D.complete_attempt(session, "CA-dup", disposition=DISPOSITION_CONFIRMED, cost_inr=2.0, now=INSIDE)

    res = D.complete_attempt(session, "CA-dup", disposition=DISPOSITION_NO_ANSWER, cost_inr=9.0, now=INSIDE)

    assert res.status == "already_completed"
    assert contact.attempt_count == 1
    assert float(camp.spent_inr) == 2.0             # the loser's cost is not added
    assert session.scalar(
        select(func.count()).select_from(CallAttempt).where(CallAttempt.contact_id == contact.id)
    ) == 1


def test_unknown_sid_is_reported_not_raised(session, world, monkeypatch):
    _dlt_on(monkeypatch)
    _campaign(session, world.client_id)

    res = D.complete_attempt(session, "CA-never-placed", disposition=DISPOSITION_CONFIRMED, now=INSIDE)

    assert res.status == "unknown_call"


def test_no_answer_keeps_contact_retryable(session, world, monkeypatch):
    """A carrier-reported no-answer is not terminal — the contact comes back for its next attempt."""
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id, max_attempts=2)
    contact = _contact(session, world.client_id, camp)
    D.run_once(session, camp, PendingProvider("CA-na"), now=INSIDE)

    D.complete_attempt(
        session, "CA-na", disposition=DISPOSITION_NO_ANSWER,
        answered=False, amd_result=AMD_UNKNOWN, now=INSIDE,
    )

    assert contact.state == CONTACT_PENDING
    assert contact.attempt_count == 1
    assert contact.next_attempt_at is not None      # backoff scheduled, not dialed immediately


# --- failure & recovery ----------------------------------------------------

def test_carrier_refusal_never_strands_the_contact(session, world, monkeypatch):
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    contact = _contact(session, world.client_id, camp)

    res = D.run_once(session, camp, RefusingProvider(), now=INSIDE)

    assert res.status == "failed"
    assert contact.state != CONTACT_IN_FLIGHT       # released, not stuck
    assert contact.attempt_count == 1
    attempt = session.scalar(select(CallAttempt).where(CallAttempt.contact_id == contact.id))
    assert attempt.disposition == DISPOSITION_FAILED


def test_expired_lease_is_reclaimed(session, world, monkeypatch):
    """An outcome that never arrives would pin the contact forever and stall the campaign."""
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    contact = _contact(session, world.client_id, camp)
    D.run_once(session, camp, PendingProvider("CA-lost"), now=INSIDE, lease_seconds=60)
    assert contact.state == CONTACT_IN_FLIGHT

    rescued = D.reclaim_expired_leases(session, now=INSIDE + dt.timedelta(seconds=61))

    assert rescued == [contact.id]
    assert contact.state != CONTACT_IN_FLIGHT
    attempt = session.scalar(select(CallAttempt).where(CallAttempt.contact_id == contact.id))
    assert attempt.disposition == DISPOSITION_FAILED  # banked, so retry policy can act on it


def test_live_lease_is_left_alone(session, world, monkeypatch):
    """A call still in progress must never be reclaimed out from under itself."""
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    contact = _contact(session, world.client_id, camp)
    D.run_once(session, camp, PendingProvider("CA-live"), now=INSIDE, lease_seconds=300)

    assert D.reclaim_expired_leases(session, now=INSIDE + dt.timedelta(seconds=30)) == []
    assert contact.state == CONTACT_IN_FLIGHT


# --- progressive pacing ----------------------------------------------------

def test_run_campaign_waits_for_the_live_call(session, world, monkeypatch):
    """Progressive means one live call at a time — never fire the whole list at the carrier."""
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    for i in range(4):
        _contact(session, world.client_id, camp, phone=f"+91987650100{i}")
    provider = PendingProvider()

    results = D.run_campaign(session, camp, provider)

    assert [r.status for r in results] == ["dialing"]
    assert len(provider.calls) == 1
