"""Lead import — the client's export is messy, and every bad row costs a wasted or unlawful call.

These tests pin the guarantees we promise a client on day one: we call valid numbers, we call each
person once, and we never call someone who asked us to stop.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select

from app.db.models import (
    CONTACT_PENDING,
    OBJECTIVE_PROMO_OFFER,
    Campaign,
    OptOut,
    OutboundContact,
)
from app.voice import importer as I

# A realistic gym-CRM export: mixed phone formats, a dupe, an invalid number, a blank row.
EXPORT = [
    ["Name", "Mobile No", "Source", "Last Remark", "Membership Expiry"],
    ["Bitu", "8976019902", "Walk-in", "Asked about PT", "2026-03-01"],
    ["Manan", "+91 96536 79703", "Instagram", "Wanted trial", ""],
    ["Harshit", "08369851507", "Referral", "", ""],
    ["Dupe", "8976019902", "Walk-in", "same person again", ""],
    ["Bad Row", "12345", "Google", "typo in number", ""],
    ["", "", "", "", ""],
]


def _campaign(session, cid):
    c = Campaign(
        client_id=cid, name="Plej 7-day trial", objective_type=OBJECTIVE_PROMO_OFFER,
        window_start=dt.time(18, 0), window_end=dt.time(21, 0), timezone="Asia/Kolkata",
    )
    session.add(c)
    session.flush()
    return c


# --- parsing (pure) --------------------------------------------------------

def test_parses_and_normalizes_every_phone_format():
    leads, report = I.parse_table(EXPORT)

    assert [l.phone for l in leads] == ["+918976019902", "+919653679703", "+918369851507"]
    assert leads[0].name == "Bitu"
    assert report.imported == 0          # parsing doesn't import
    assert report.total_rows == 5        # the blank row isn't counted as a row at all


def test_invalid_number_is_dropped_with_the_offending_value():
    _, report = I.parse_table(EXPORT)

    assert report.skipped[I.SKIP_INVALID] == 1
    assert "12345" in report.examples[I.SKIP_INVALID]   # client can see WHICH row was bad


def test_duplicate_number_is_collapsed():
    leads, report = I.parse_table(EXPORT)

    assert report.skipped[I.SKIP_DUPLICATE] == 1
    assert len({l.phone for l in leads}) == len(leads)


def test_context_columns_are_preserved_for_the_agent():
    """The opener is warmer when Mello knows what they originally enquired about."""
    leads, _ = I.parse_table(EXPORT)

    assert leads[0].context["source"] == "Walk-in"
    assert leads[0].context["last_remark"] == "Asked about PT"
    assert leads[0].context["membership_expiry"] == "2026-03-01"
    assert "name" not in leads[0].context      # name is its own field, not context noise


def test_header_synonyms_are_matched():
    for header in ("Phone", "Contact Number", "MOBILE", "whatsapp"):
        leads, _ = I.parse_table([[header, "Name"], ["8976019902", "Bitu"]])
        assert leads[0].phone == "+918976019902", header


def test_missing_phone_column_fails_loudly():
    """Silently importing zero leads would look like an empty list, not a mis-mapped file."""
    try:
        I.parse_table([["Name", "Email"], ["Bitu", "b@x.com"]])
    except ValueError as e:
        assert "phone column" in str(e).lower()
    else:
        raise AssertionError("expected a ValueError naming the missing phone column")


def test_csv_text_with_excel_bom_is_readable():
    rows = I.read_csv("﻿Name,Mobile\nBitu,8976019902\n")
    leads, _ = I.parse_table(rows)

    assert leads[0].phone == "+918976019902"


# --- importing (DB) --------------------------------------------------------

def test_import_writes_dial_ready_contacts(session, world):
    camp = _campaign(session, world.client_id)
    leads, report = I.parse_table(EXPORT)

    report = I.import_contacts(session, camp, leads, report=report)

    assert report.imported == 3
    rows = session.scalars(select(OutboundContact).where(OutboundContact.campaign_id == camp.id)).all()
    assert {r.state for r in rows} == {CONTACT_PENDING}
    assert {r.consent_basis for r in rows} == {I.DEFAULT_CONSENT}  # defensible basis, recorded


def test_opted_out_numbers_never_enter_the_list(session, world):
    """Suppression is enforced at import too — a number that isn't in the list can't be dialed."""
    camp = _campaign(session, world.client_id)
    session.add(OptOut(client_id=world.client_id, phone="+919653679703", reason="asked to stop"))
    session.flush()
    leads, report = I.parse_table(EXPORT)

    report = I.import_contacts(session, camp, leads, report=report)

    assert report.imported == 2
    assert report.skipped[I.SKIP_OPTED_OUT] == 1
    phones = session.scalars(select(OutboundContact.phone).where(OutboundContact.campaign_id == camp.id)).all()
    assert "+919653679703" not in phones


def test_reimporting_the_same_file_adds_nobody(session, world):
    """Clients re-send exports. A second import must not double-dial the same people."""
    camp = _campaign(session, world.client_id)
    leads, _ = I.parse_table(EXPORT)
    I.import_contacts(session, camp, leads)

    second = I.import_contacts(session, camp, leads)

    assert second.imported == 0
    assert second.skipped[I.SKIP_EXISTING] == 3
    assert session.scalar(
        select(func.count()).select_from(OutboundContact).where(OutboundContact.campaign_id == camp.id)
    ) == 3


def test_dry_run_reports_without_writing(session, world):
    """Lets us show the client the numbers before anything is committed."""
    camp = _campaign(session, world.client_id)
    leads, _ = I.parse_table(EXPORT)

    report = I.import_contacts(session, camp, leads, dry_run=True)

    assert report.imported == 3
    assert session.scalar(
        select(func.count()).select_from(OutboundContact).where(OutboundContact.campaign_id == camp.id)
    ) == 0
