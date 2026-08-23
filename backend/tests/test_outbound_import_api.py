"""The lead-import endpoint — how a client's export actually reaches a campaign.

Covers the upload path end to end (multipart file in, import report out), because the parsing unit
tests can't catch a broken route, a wrong content type, or a campaign that belongs to another tenant.
"""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.db.base import get_session
from app.db.models import OBJECTIVE_PROMO_OFFER, Campaign, OutboundContact
from app.main import app
from tests.factory import build_world, make_memory_engine

CSV = (
    "Name,Mobile No,Source\n"
    "Bitu,8976019902,Walk-in\n"
    "Manan,+91 96536 79703,Instagram\n"
    "Bad,12345,Google\n"
)


@pytest.fixture
def api():
    engine = make_memory_engine()
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    setup = Session()
    world = build_world(setup)
    campaign = Campaign(
        client_id=world.client_id, name="Plej trial", objective_type=OBJECTIVE_PROMO_OFFER,
        window_start=dt.time(18, 0), window_end=dt.time(21, 0), timezone="Asia/Kolkata",
    )
    setup.add(campaign)
    setup.commit()
    ids = (world.client_id, campaign.id)
    setup.close()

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


def _upload(api, *, dry_run=False, name="leads.csv", body=CSV):
    client_id, campaign_id = api.ids
    return api.post(
        f"/clients/{client_id}/campaigns/{campaign_id}/contacts/import",
        params={"dry_run": dry_run},
        files={"file": (name, body.encode(), "text/csv")},
    )


def test_upload_imports_valid_leads_and_reports_the_rest(api):
    r = _upload(api)

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["imported"] == 2          # the invalid number is not one of them
    assert body["rows_read"] == 3
    assert body["skipped"]["invalid_phone"] == 1

    s = api.Session()
    assert s.scalar(select(func.count()).select_from(OutboundContact)) == 2
    s.close()


def test_dry_run_reports_without_writing(api):
    r = _upload(api, dry_run=True)

    assert r.json()["imported"] == 2
    s = api.Session()
    assert s.scalar(select(func.count()).select_from(OutboundContact)) == 0
    s.close()


def test_file_without_a_phone_column_is_a_400(api):
    r = _upload(api, body="Name,Email\nBitu,b@x.com\n")

    assert r.status_code == 400
    assert "phone column" in r.json()["detail"].lower()


def test_campaign_of_another_tenant_is_rejected(api):
    """Tenant isolation: importing into someone else's campaign must never work."""
    _, campaign_id = api.ids
    r = api.post(
        f"/clients/9999/campaigns/{campaign_id}/contacts/import",
        files={"file": ("leads.csv", CSV.encode(), "text/csv")},
    )

    assert r.status_code >= 400
