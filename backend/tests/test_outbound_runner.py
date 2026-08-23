"""The campaign runner — pacing, volume, and recovery.

Modelled on the real Plej trial: Monday-Thursday, after 6 PM, a fixed number of minutes a day.
Overshooting any of those spends a client's money and their trust, so each one is pinned here.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select

from app.db.models import (
    AMD_UNKNOWN,
    CAMPAIGN_ACTIVE,
    CAMPAIGN_PAUSED,
    CONTACT_IN_FLIGHT,
    CONTACT_PENDING,
    DISPOSITION_FAILED,
    OBJECTIVE_PROMO_OFFER,
    CallAttempt,
    Campaign,
    OutboundContact,
)
from app.voice import compliance as C
from app.voice import runner as R
from app.voice.telephony import DialResult, SimulatedProvider

# 19:00 IST on each day of that week — inside an 18:00-21:00 window.
WED_7PM = dt.datetime(2030, 7, 3, 13, 30)   # Wednesday — a Plej calling day
SAT_7PM = dt.datetime(2030, 7, 6, 13, 30)   # Saturday — NOT a calling day
WED_2PM = dt.datetime(2030, 7, 3, 8, 30)    # 14:00 IST — a calling day, but before 6 PM

PLEJ_DAYS = ["mon", "tue", "wed", "thu"]


class PendingProvider:
    """A real carrier: the call starts and stays live until an outcome arrives."""

    def __init__(self):
        self.calls = []

    def place_call(self, to, context=None, *, contact_id=None, campaign_id=None):
        self.calls.append(to)
        return DialResult(f"CA-{len(self.calls)}", False, AMD_UNKNOWN, "", 0, 0.0, completed=False)


def _campaign(session, cid, **kw):
    c = Campaign(
        client_id=cid, name="Plej trial", objective_type=OBJECTIVE_PROMO_OFFER,
        window_start=kw.get("window_start", dt.time(18, 0)),
        window_end=kw.get("window_end", dt.time(21, 0)),
        timezone="Asia/Kolkata",
        max_attempts=kw.get("max_attempts", 2),
        concurrency=kw.get("concurrency", 1),
        status=kw.get("status", CAMPAIGN_ACTIVE),
        script_params=kw.get("script_params", {"calling_days": PLEJ_DAYS}),
    )
    session.add(c)
    session.flush()
    return c


def _contacts(session, cid, camp, n=5):
    made = []
    for i in range(n):
        c = OutboundContact(
            client_id=cid, campaign_id=camp.id, phone=f"+9198765010{i:02d}",
            consent_basis="existing_enquiry", state=CONTACT_PENDING,
        )
        session.add(c)
        made.append(c)
    session.flush()
    return made


def _dlt_on(monkeypatch):
    monkeypatch.setattr(C.settings, "outbound_dlt_registered", True)


# --- calling days ----------------------------------------------------------

def test_parse_calling_days_accepts_client_wording():
    assert C.parse_calling_days(["Monday", "tue", "WED", "thurs"]) == {0, 1, 2, 3}
    assert C.parse_calling_days([0, 1]) == {0, 1}
    assert C.parse_calling_days(None) is None          # unset = every day


def test_typo_never_silently_widens_the_schedule():
    """A misspelled day must not fall back to 'call any day' — that would call on a Sunday."""
    assert C.parse_calling_days(["Munday"]) == set()


def test_saturday_is_not_dialed(session, world, monkeypatch):
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    _contacts(session, world.client_id, camp, 3)

    result = R.tick(session, camp, PendingProvider(), now=SAT_7PM)

    assert result.placed == 0
    assert result.status == "blocked"
    assert result.reason == C.REASON_OUTSIDE_DAYS


def test_before_six_pm_is_not_dialed(session, world, monkeypatch):
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    _contacts(session, world.client_id, camp, 3)

    result = R.tick(session, camp, PendingProvider(), now=WED_2PM)

    assert result.placed == 0
    assert result.reason == C.REASON_OUTSIDE_WINDOW


# --- pacing ----------------------------------------------------------------

def test_places_up_to_concurrency_and_no_more(session, world, monkeypatch):
    """Progressive: never hand the carrier more live calls than we have bots for."""
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id, concurrency=3)
    _contacts(session, world.client_id, camp, 10)
    provider = PendingProvider()

    result = R.tick(session, camp, provider, now=WED_7PM)

    assert result.placed == 3
    assert len(provider.calls) == 3
    assert R.in_flight(session, camp) == 3


def test_full_capacity_places_nothing(session, world, monkeypatch):
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id, concurrency=2)
    _contacts(session, world.client_id, camp, 6)
    R.tick(session, camp, PendingProvider(), now=WED_7PM)   # fills both slots

    second = R.tick(session, camp, PendingProvider(), now=WED_7PM)

    assert second.status == "at_capacity"
    assert second.placed == 0


def test_paused_campaign_places_nothing(session, world, monkeypatch):
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id, status=CAMPAIGN_PAUSED)
    _contacts(session, world.client_id, camp, 3)

    result = R.tick(session, camp, PendingProvider(), now=WED_7PM)

    assert result.status == "not_active"
    assert result.placed == 0


# --- daily volume ----------------------------------------------------------

def test_daily_call_cap_stops_the_day(session, world, monkeypatch):
    """The client buys minutes per day. Spending more than that is not a nice surprise."""
    _dlt_on(monkeypatch)
    camp = _campaign(
        session, world.client_id, concurrency=1,
        script_params={"calling_days": PLEJ_DAYS, "daily_call_cap": 2},
    )
    _contacts(session, world.client_id, camp, 6)

    placed = 0
    for _ in range(6):
        r = R.tick(session, camp, SimulatedProvider(), now=WED_7PM)  # completes instantly
        placed += r.placed
        if r.status == "daily_cap":
            break

    assert placed == 2
    assert R.calls_today(session, camp, WED_7PM) == 2


def test_cap_counts_only_today(session, world, monkeypatch):
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id)
    contacts = _contacts(session, world.client_id, camp, 2)
    session.add(CallAttempt(  # yesterday's call must not eat today's budget
        client_id=world.client_id, campaign_id=camp.id, contact_id=contacts[0].id,
        placed_at=WED_7PM - dt.timedelta(days=1), answered=True, disposition=DISPOSITION_FAILED,
    ))
    session.flush()

    assert R.calls_today(session, camp, WED_7PM) == 0


# --- recovery --------------------------------------------------------------

def test_tick_reclaims_a_stranded_call(session, world, monkeypatch):
    """A lost outcome would otherwise hold the only concurrency slot forever."""
    _dlt_on(monkeypatch)
    camp = _campaign(session, world.client_id, concurrency=1)
    _contacts(session, world.client_id, camp, 3)
    R.tick(session, camp, PendingProvider(), now=WED_7PM, lease_seconds=60)
    assert R.in_flight(session, camp) == 1

    later = R.tick(session, camp, PendingProvider(), now=WED_7PM + dt.timedelta(seconds=90))

    assert later.reclaimed == 1
    assert later.placed == 1          # the freed slot is immediately reused


def test_tick_all_skips_inactive_campaigns(session, world, monkeypatch):
    _dlt_on(monkeypatch)
    active = _campaign(session, world.client_id)
    paused = _campaign(session, world.client_id, status=CAMPAIGN_PAUSED)
    _contacts(session, world.client_id, active, 2)
    _contacts(session, world.client_id, paused, 2)

    results = R.tick_all(session, client_id=world.client_id, provider=PendingProvider(), now=WED_7PM)

    assert [r.campaign_id for r in results] == [active.id]
    assert session.scalar(
        select(func.count()).select_from(OutboundContact).where(
            OutboundContact.campaign_id == paused.id, OutboundContact.state == CONTACT_IN_FLIGHT
        )
    ) == 0
