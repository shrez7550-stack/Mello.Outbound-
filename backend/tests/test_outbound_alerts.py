"""Failure alerting.

Two opposite mistakes are both fatal here: staying silent while a trial quietly produces nothing,
and crying wolf until the client mutes the channel. These tests pin both edges.
"""
from __future__ import annotations

import datetime as dt

from app.db.models import (
    AMD_HUMAN,
    CAMPAIGN_ACTIVE,
    CAMPAIGN_PAUSED,
    CONTACT_PENDING,
    DISPOSITION_CONFIRMED,
    DISPOSITION_FAILED,
    DISPOSITION_NO_ANSWER,
    OBJECTIVE_PROMO_OFFER,
    CallAttempt,
    Campaign,
    OutboundContact,
)
from app.voice import alerts as A

WED_7PM = dt.datetime(2030, 7, 3, 13, 30)   # 19:00 IST Wednesday — inside the window
SAT_7PM = dt.datetime(2030, 7, 6, 13, 30)   # Saturday — outside the calling days
PLEJ_DAYS = ["mon", "tue", "wed", "thu"]


def _stats(**kw):
    base = dict(campaign_id=1, is_active=True, in_calling_window=True, pending_contacts=100)
    base.update(kw)
    return A.CampaignStats(**base)


def _codes(alerts):
    return {a.code for a in alerts}


# --- staying quiet when it should ------------------------------------------

def test_healthy_campaign_is_silent(session=None):
    alerts = A.evaluate(_stats(recent_calls=20, recent_answered=12, minutes_since_last_call=2))

    assert alerts == []


def test_a_few_bad_calls_are_not_a_trend():
    """Three failures at the start of a run is noise; alerting on it trains the client to ignore us."""
    alerts = A.evaluate(_stats(recent_calls=3, recent_failed=3, minutes_since_last_call=1))

    assert _codes(alerts) == set()


def test_paused_campaign_raises_nothing():
    alerts = A.evaluate(_stats(is_active=False, recent_calls=20, recent_failed=20))

    assert alerts == []


def test_quiet_outside_calling_hours_is_not_a_stall():
    """Placing no calls at 3am is correct behaviour, not a failure."""
    alerts = A.evaluate(_stats(in_calling_window=False, minutes_since_last_call=600))

    assert A.CAMPAIGN_STALLED not in _codes(alerts)


# --- speaking up when it must ----------------------------------------------

def test_carrier_failing_is_critical():
    alerts = A.evaluate(_stats(recent_calls=20, recent_failed=15, minutes_since_last_call=1))

    assert A.CARRIER_FAILING in _codes(alerts)
    assert [a.level for a in alerts if a.code == A.CARRIER_FAILING] == [A.CRITICAL]


def test_nobody_answering_is_flagged():
    """Every call ringing out usually means the caller ID is flagged — invisible without an alert."""
    alerts = A.evaluate(_stats(recent_calls=20, recent_answered=0, recent_no_answer=20,
                               minutes_since_last_call=1))

    assert A.NOBODY_ANSWERING in _codes(alerts)


def test_stall_during_calling_hours_is_critical():
    alerts = A.evaluate(_stats(recent_calls=20, recent_answered=10, minutes_since_last_call=40))

    assert A.CAMPAIGN_STALLED in _codes(alerts)


def test_budget_warns_then_criticals():
    warn = A.evaluate(_stats(budget_cap=1000, spent=850, minutes_since_last_call=1))
    gone = A.evaluate(_stats(budget_cap=1000, spent=1000, minutes_since_last_call=1))

    assert A.BUDGET_NEARLY_GONE in _codes(warn)
    assert A.BUDGET_EXHAUSTED in _codes(gone)


def test_empty_list_is_reported_as_info_not_failure():
    alerts = A.evaluate(_stats(pending_contacts=0, recent_calls=20, recent_answered=9,
                               minutes_since_last_call=1))

    assert A.LIST_EXHAUSTED in _codes(alerts)
    assert [a.level for a in alerts if a.code == A.LIST_EXHAUSTED] == [A.INFO]


# --- gathering from the database -------------------------------------------

def _campaign(session, cid, **kw):
    c = Campaign(
        client_id=cid, name="Plej trial", objective_type=OBJECTIVE_PROMO_OFFER,
        window_start=dt.time(18, 0), window_end=dt.time(21, 0), timezone="Asia/Kolkata",
        status=kw.get("status", CAMPAIGN_ACTIVE),
        script_params={"calling_days": PLEJ_DAYS},
        budget_cap_inr=kw.get("budget_cap_inr", 0), spent_inr=kw.get("spent_inr", 0),
    )
    session.add(c)
    session.flush()
    return c


def _attempt(session, cid, camp, contact, disposition, answered, when=WED_7PM):
    session.add(CallAttempt(
        client_id=cid, campaign_id=camp.id, contact_id=contact.id, placed_at=when,
        answered=answered, amd_result=AMD_HUMAN, disposition=disposition,
    ))
    session.flush()


def test_gather_reads_real_campaign_state(session, world):
    camp = _campaign(session, world.client_id)
    contact = OutboundContact(
        client_id=world.client_id, campaign_id=camp.id, phone="+918976019902",
        consent_basis="existing_enquiry", state=CONTACT_PENDING,
    )
    session.add(contact)
    session.flush()
    _attempt(session, world.client_id, camp, contact, DISPOSITION_CONFIRMED, True)
    _attempt(session, world.client_id, camp, contact, DISPOSITION_NO_ANSWER, False)

    stats = A.gather(session, camp, now=WED_7PM + dt.timedelta(minutes=3))

    assert stats.recent_calls == 2
    assert stats.recent_answered == 1
    assert stats.recent_no_answer == 1
    assert stats.pending_contacts == 1
    assert stats.in_calling_window is True
    assert 2 < stats.minutes_since_last_call < 5


def test_gather_knows_saturday_is_outside_the_window(session, world):
    camp = _campaign(session, world.client_id)

    assert A.gather(session, camp, now=SAT_7PM).in_calling_window is False


def test_carrier_failure_surfaces_end_to_end(session, world):
    camp = _campaign(session, world.client_id)
    contact = OutboundContact(
        client_id=world.client_id, campaign_id=camp.id, phone="+918976019902",
        consent_basis="existing_enquiry", state=CONTACT_PENDING,
    )
    session.add(contact)
    session.flush()
    for _ in range(12):
        _attempt(session, world.client_id, camp, contact, DISPOSITION_FAILED, False)

    assert A.CARRIER_FAILING in _codes(A.check_campaign(session, camp, now=WED_7PM + dt.timedelta(minutes=1)))


# --- delivery --------------------------------------------------------------

def test_delivery_without_a_webhook_is_a_no_op_not_a_crash(monkeypatch):
    monkeypatch.setattr(A.settings, "alert_webhook_url", "", raising=False)

    result = A.deliver([A.Alert(A.CRITICAL, A.CARRIER_FAILING, "boom", 1)])

    assert result["sent"] is False
    assert result["count"] == 1


def test_a_broken_webhook_never_breaks_the_campaign(monkeypatch):
    """Alerting sits in the dialer's path — it must fail silently, never raise."""
    monkeypatch.setattr(A.settings, "alert_webhook_url", "http://127.0.0.1:9/nope", raising=False)

    result = A.deliver([A.Alert(A.CRITICAL, A.CARRIER_FAILING, "boom", 1)])

    assert result["sent"] is False
    assert "error" in result


def test_nothing_to_report_sends_nothing(monkeypatch):
    monkeypatch.setattr(A.settings, "alert_webhook_url", "http://example.invalid", raising=False)

    assert A.deliver([])["count"] == 0
