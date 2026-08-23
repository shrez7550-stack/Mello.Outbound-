"""Operational endpoints: the daily report, permanent suppression, and the scheduler tick.

These are what a client and a cron job touch during a live trial, so the tests here care about the
promises attached to them: the report is tenant-scoped, "remove my number" takes effect at once, and
the dialer cannot place calls until it is explicitly armed.
"""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.db.base import get_session
from app.db.models import (
    AMD_HUMAN,
    CAMPAIGN_ACTIVE,
    CONTACT_PENDING,
    CONTACT_SKIPPED,
    DISPOSITION_CONFIRMED,
    OBJECTIVE_PROMO_OFFER,
    CallAttempt,
    Campaign,
    OptOut,
    OutboundContact,
)
from app.main import app
from tests.factory import build_world, make_memory_engine
from app.voice import telephony

DAY = dt.date(2030, 7, 3)
EVENING_UTC = dt.datetime(2030, 7, 3, 13, 30)   # 19:00 IST


@pytest.fixture
def api():
    engine = make_memory_engine()
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    s = Session()
    world = build_world(s)
    camp = Campaign(
        client_id=world.client_id, name="Plej trial", objective_type=OBJECTIVE_PROMO_OFFER,
        window_start=dt.time(18, 0), window_end=dt.time(21, 0), timezone="Asia/Kolkata",
        status=CAMPAIGN_ACTIVE, script_params={"calling_days": ["mon", "tue", "wed", "thu"]},
    )
    s.add(camp)
    s.flush()
    contact = OutboundContact(
        client_id=world.client_id, campaign_id=camp.id, phone="+918976019902", name="Bitu",
        consent_basis="existing_enquiry", state=CONTACT_PENDING,
        context_json={"last_remark": "Asked about PT"},
    )
    s.add(contact)
    s.flush()
    s.add(CallAttempt(
        client_id=world.client_id, campaign_id=camp.id, contact_id=contact.id,
        placed_at=EVENING_UTC, answered=True, amd_result=AMD_HUMAN,
        disposition=DISPOSITION_CONFIRMED, duration_s=47,
    ))
    s.commit()
    ids = (world.client_id, camp.id)
    s.close()

    def _override():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_session] = _override
    client = TestClient(app)
    client.ids = ids
    client.Session = Session
    yield client
    app.dependency_overrides.clear()
    engine.dispose()


# --- reporting -------------------------------------------------------------

def test_report_returns_the_hot_list(api):
    client_id, campaign_id = api.ids

    r = api.get(f"/clients/{client_id}/campaigns/{campaign_id}/report", params={"date": DAY.isoformat()})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["calls_placed"] == 1
    assert body["interested_count"] == 1
    assert body["interested"][0]["phone"] == "+918976019902"
    assert body["interested"][0]["name"] == "Bitu"
    assert body["talk_time_minutes"] == 0.8


def test_report_csv_downloads_as_a_file(api):
    client_id, campaign_id = api.ids

    r = api.get(f"/clients/{client_id}/campaigns/{campaign_id}/report.csv", params={"date": DAY.isoformat()})

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    assert "+918976019902" in r.text


def test_report_of_another_tenant_is_rejected(api):
    _, campaign_id = api.ids

    r = api.get(f"/clients/9999/campaigns/{campaign_id}/report")

    assert r.status_code >= 400


# --- suppression -----------------------------------------------------------

def test_opt_out_suppresses_immediately(api):
    """"Remove my number" must stop the campaign calling them, not just record an intention."""
    client_id, _ = api.ids

    r = api.post(f"/clients/{client_id}/opt-outs", json={"phone": "8976019902", "reason": "asked to stop"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["phone"] == "+918976019902"      # normalized, so the gate can match it
    assert body["contacts_suppressed"] == 1

    s = api.Session()
    contact = s.query(OutboundContact).filter_by(phone="+918976019902").one()
    assert contact.dnc is True
    assert contact.state == CONTACT_SKIPPED      # pulled out of the queue, not merely flagged
    assert s.query(OptOut).filter_by(phone="+918976019902").count() == 1
    s.close()


def test_opt_out_is_idempotent(api):
    client_id, _ = api.ids
    api.post(f"/clients/{client_id}/opt-outs", json={"phone": "+918976019902"})

    r = api.post(f"/clients/{client_id}/opt-outs", json={"phone": "+918976019902"})

    assert r.json()["already_listed"] is True
    s = api.Session()
    assert s.query(OptOut).filter_by(phone="+918976019902").count() == 1   # no duplicate row
    s.close()


def test_unparseable_number_is_refused(api):
    client_id, _ = api.ids

    r = api.post(f"/clients/{client_id}/opt-outs", json={"phone": "12345"})

    assert r.status_code == 400


# --- the tick --------------------------------------------------------------

def test_tick_is_disarmed_until_dlt_is_registered(api, monkeypatch):
    """The master safety switch: no compliance registration, no calls — whatever the cron does."""
    monkeypatch.setattr(telephony.TwilioProvider, "is_configured", staticmethod(lambda: False))
    client_id, campaign_id = api.ids

    r = api.post(f"/clients/{client_id}/campaigns/{campaign_id}/tick")

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["placed"] == 0
    assert body["live_provider"] is False
    assert body["reason"] == "dlt_unregistered"
