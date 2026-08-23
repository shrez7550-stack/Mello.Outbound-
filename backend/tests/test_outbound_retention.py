"""Data retention and deletion.

The client asked two things: delete our list when the trial ends, and confirm it in writing. The
trap is deleting so thoroughly that the do-not-call list goes with it — which would mean ringing
the exact people who asked us to stop. These tests hold both ends.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select

from app.db.models import (
    AMD_HUMAN,
    CONTACT_PENDING,
    DISPOSITION_CONFIRMED,
    OBJECTIVE_PROMO_OFFER,
    CallAttempt,
    Campaign,
    OptOut,
    OutboundContact,
)
from app.voice import retention as R

NOW = dt.datetime(2030, 7, 3, 12, 0)
OLD = NOW - dt.timedelta(days=90)
RECENT = NOW - dt.timedelta(days=2)


def _campaign(session, cid):
    c = Campaign(
        client_id=cid, name="Plej trial", objective_type=OBJECTIVE_PROMO_OFFER,
        window_start=dt.time(18, 0), window_end=dt.time(21, 0), timezone="Asia/Kolkata",
    )
    session.add(c)
    session.flush()
    return c


def _contact(session, cid, camp, phone, created):
    c = OutboundContact(
        client_id=cid, campaign_id=camp.id, phone=phone, name="X",
        consent_basis="existing_enquiry", state=CONTACT_PENDING, created_at=created,
    )
    session.add(c)
    session.flush()
    return c


def _attempt(session, cid, camp, contact, when):
    session.add(CallAttempt(
        client_id=cid, campaign_id=camp.id, contact_id=contact.id, placed_at=when,
        answered=True, amd_result=AMD_HUMAN, disposition=DISPOSITION_CONFIRMED,
    ))
    session.flush()


def _counts(session, cid):
    return (
        session.scalar(select(func.count()).select_from(OutboundContact).where(OutboundContact.client_id == cid)),
        session.scalar(select(func.count()).select_from(CallAttempt).where(CallAttempt.client_id == cid)),
    )


# --- expiry purge ----------------------------------------------------------

def test_old_records_go_and_recent_ones_stay(session, world):
    cid = world.client_id
    camp = _campaign(session, cid)
    old = _contact(session, cid, camp, "+918976019902", OLD)
    fresh = _contact(session, cid, camp, "+919653679703", RECENT)
    _attempt(session, cid, camp, old, OLD)
    _attempt(session, cid, camp, fresh, RECENT)

    receipt = R.purge_expired(session, cid, retention_days=30, now=NOW)

    assert receipt.call_attempts_deleted == 1
    contacts, attempts = _counts(session, cid)
    assert attempts == 1            # only the recent call survives
    assert contacts == 1


def test_a_contact_with_recent_activity_is_kept(session, world):
    """Deleting them would strip the names off a report that is still inside retention."""
    cid = world.client_id
    camp = _campaign(session, cid)
    long_standing = _contact(session, cid, camp, "+918976019902", OLD)
    _attempt(session, cid, camp, long_standing, OLD)
    _attempt(session, cid, camp, long_standing, RECENT)

    R.purge_expired(session, cid, retention_days=30, now=NOW)

    contacts, attempts = _counts(session, cid)
    assert contacts == 1
    assert attempts == 1


def test_dry_run_reports_without_deleting(session, world):
    cid = world.client_id
    camp = _campaign(session, cid)
    old = _contact(session, cid, camp, "+918976019902", OLD)
    _attempt(session, cid, camp, old, OLD)

    receipt = R.purge_expired(session, cid, retention_days=30, now=NOW, dry_run=True)

    assert receipt.call_attempts_deleted == 1
    assert _counts(session, cid) == (1, 1)      # nothing actually removed
    assert any("Dry run" in n for n in receipt.notes)


# --- full deletion ---------------------------------------------------------

def test_full_deletion_removes_all_personal_data(session, world):
    cid = world.client_id
    camp = _campaign(session, cid)
    c = _contact(session, cid, camp, "+918976019902", RECENT)
    _attempt(session, cid, camp, c, RECENT)

    receipt = R.delete_client_data(session, cid, now=NOW)

    assert _counts(session, cid) == (0, 0)
    assert receipt.contacts_deleted == 1
    assert receipt.call_attempts_deleted == 1


def test_campaign_settings_survive_full_deletion(session, world):
    """The configuration and the audit of what was run are not the customer's personal data."""
    cid = world.client_id
    camp = _campaign(session, cid)
    _contact(session, cid, camp, "+918976019902", RECENT)

    R.delete_client_data(session, cid, now=NOW)

    assert session.get(Campaign, camp.id) is not None


def test_do_not_call_list_survives_deletion(session, world):
    """The one record that must NOT be deleted — losing it means calling people who opted out."""
    cid = world.client_id
    camp = _campaign(session, cid)
    _contact(session, cid, camp, "+918976019902", RECENT)
    session.add(OptOut(client_id=cid, phone="+918976019902", reason="asked to stop"))
    session.flush()

    receipt = R.delete_client_data(session, cid, now=NOW)

    surviving = session.scalar(select(func.count()).select_from(OptOut).where(OptOut.client_id == cid))
    assert surviving == 1
    assert receipt.opt_outs_retained == 1


def test_deleting_one_tenant_never_touches_another(session, world):
    a, b = world.client_id, world.client_b_id
    camp_a, camp_b = _campaign(session, a), _campaign(session, b)
    _contact(session, a, camp_a, "+918976019902", RECENT)
    _contact(session, b, camp_b, "+919653679703", RECENT)

    R.delete_client_data(session, a, now=NOW)

    assert _counts(session, a) == (0, 0)
    assert _counts(session, b)[0] == 1


# --- the written confirmation ----------------------------------------------

def test_receipt_reads_as_a_statement_for_the_client(session, world):
    cid = world.client_id
    camp = _campaign(session, cid)
    c = _contact(session, cid, camp, "+918976019902", RECENT)
    _attempt(session, cid, camp, c, RECENT)
    session.add(OptOut(client_id=cid, phone="+919999999999"))
    session.flush()

    text = R.delete_client_data(session, cid, now=NOW).as_text()

    assert "Deletion confirmation" in text
    assert "Contacts deleted: 1" in text
    assert "Do-not-call entries retained: 1" in text
