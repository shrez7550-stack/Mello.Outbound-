"""The daily report — the one artefact the client judges the trial on.

It must be built from the same rows we bill against, count only the client's own day, and never
inflate the "interested" list, because an owner who catches one wrong number stops trusting all of
them.
"""
from __future__ import annotations

import datetime as dt

from app.db.models import (
    AMD_HUMAN,
    DISPOSITION_CALLBACK_REQUESTED,
    DISPOSITION_CONFIRMED,
    DISPOSITION_NO_ANSWER,
    DISPOSITION_REFUSED,
    OBJECTIVE_PROMO_OFFER,
    CallAttempt,
    Campaign,
    OutboundContact,
)
from app.voice import reporting as R

DAY = dt.date(2030, 7, 3)
# 19:00 IST on that day, as the naive-UTC instant attempts are stored against.
EVENING_UTC = dt.datetime(2030, 7, 3, 13, 30)


def _campaign(session, cid):
    c = Campaign(
        client_id=cid, name="Plej — Membership & Trial Drive", objective_type=OBJECTIVE_PROMO_OFFER,
        window_start=dt.time(18, 0), window_end=dt.time(21, 0), timezone="Asia/Kolkata",
    )
    session.add(c)
    session.flush()
    return c


def _called(session, cid, camp, *, name, phone, disposition, answered=True,
            when=EVENING_UTC, duration=60, context=None):
    contact = OutboundContact(
        client_id=cid, campaign_id=camp.id, phone=phone, name=name,
        consent_basis="existing_enquiry", context_json=context or {},
    )
    session.add(contact)
    session.flush()
    session.add(CallAttempt(
        client_id=cid, campaign_id=camp.id, contact_id=contact.id, placed_at=when,
        answered=answered, amd_result=AMD_HUMAN, disposition=disposition, duration_s=duration,
    ))
    session.flush()
    return contact


def test_counts_volume_and_answer_rate(session, world):
    camp = _campaign(session, world.client_id)
    _called(session, world.client_id, camp, name="Bitu", phone="+918976019902",
            disposition=DISPOSITION_CONFIRMED)
    _called(session, world.client_id, camp, name="Manan", phone="+919653679703",
            disposition=DISPOSITION_NO_ANSWER, answered=False, duration=0)

    report = R.daily_report(session, camp, DAY)

    assert report.calls_placed == 2
    assert report.answered == 1
    assert report.answer_rate == 0.5
    assert report.outcomes == {DISPOSITION_CONFIRMED: 1, DISPOSITION_NO_ANSWER: 1}


def test_interested_list_carries_name_and_number(session, world):
    """This IS the deliverable — the owner rings these people back."""
    camp = _campaign(session, world.client_id)
    _called(session, world.client_id, camp, name="Bitu", phone="+918976019902",
            disposition=DISPOSITION_CONFIRMED, context={"last_remark": "Asked about PT"})

    report = R.daily_report(session, camp, DAY)

    assert report.interested_count == 1
    lead = report.interested[0]
    assert (lead.name, lead.phone) == ("Bitu", "+918976019902")
    assert lead.note == "Asked about PT"      # context from the import, not a transcript


def test_callback_request_counts_as_interested(session, world):
    camp = _campaign(session, world.client_id)
    _called(session, world.client_id, camp, name="Kush", phone="+918479641500",
            disposition=DISPOSITION_CALLBACK_REQUESTED)

    assert R.daily_report(session, camp, DAY).interested_count == 1


def test_refusal_never_reaches_the_hot_list(session, world):
    camp = _campaign(session, world.client_id)
    _called(session, world.client_id, camp, name="Krit", phone="+918937504721",
            disposition=DISPOSITION_REFUSED)

    report = R.daily_report(session, camp, DAY)

    assert report.interested_count == 0
    assert report.outcomes[DISPOSITION_REFUSED] == 1


def test_live_call_is_pending_not_interested(session, world):
    """A call still in progress has no outcome yet — counting it either way would be a lie."""
    camp = _campaign(session, world.client_id)
    _called(session, world.client_id, camp, name="Live", phone="+918369851507", disposition=None)

    report = R.daily_report(session, camp, DAY)

    assert report.in_progress == 1
    assert report.interested_count == 0
    assert report.outcomes == {}


def test_yesterday_is_not_todays_number(session, world):
    camp = _campaign(session, world.client_id)
    _called(session, world.client_id, camp, name="Old", phone="+918976019902",
            disposition=DISPOSITION_CONFIRMED, when=EVENING_UTC - dt.timedelta(days=1))

    assert R.daily_report(session, camp, DAY).calls_placed == 0


def test_late_evening_call_belongs_to_the_local_day(session, world):
    """20:30 IST is still the same day for the client, though it is already tomorrow in UTC terms
    for some hours — the boundary must follow the client's clock, not the server's."""
    camp = _campaign(session, world.client_id)
    _called(session, world.client_id, camp, name="Late", phone="+918976019902",
            disposition=DISPOSITION_CONFIRMED, when=dt.datetime(2030, 7, 3, 15, 0))  # 20:30 IST

    assert R.daily_report(session, camp, DAY).calls_placed == 1


def test_talk_time_is_reported_in_minutes(session, world):
    camp = _campaign(session, world.client_id)
    _called(session, world.client_id, camp, name="A", phone="+918976019902",
            disposition=DISPOSITION_CONFIRMED, duration=90)

    assert R.daily_report(session, camp, DAY).as_dict()["talk_time_minutes"] == 1.5


def test_csv_has_a_header_and_one_row_per_lead(session, world):
    camp = _campaign(session, world.client_id)
    _called(session, world.client_id, camp, name="Bitu", phone="+918976019902",
            disposition=DISPOSITION_CONFIRMED)
    _called(session, world.client_id, camp, name="No", phone="+919653679703",
            disposition=DISPOSITION_REFUSED)

    csv = R.interested_csv(R.daily_report(session, camp, DAY))
    lines = csv.strip().splitlines()

    assert lines[0] == "name,phone,outcome,called_at,note"
    assert len(lines) == 2                      # header + the single interested lead
    assert "+918976019902" in lines[1]
