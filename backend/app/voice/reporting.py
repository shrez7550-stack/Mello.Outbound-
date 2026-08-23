"""Daily reporting — the artefact the client actually judges us on.

Plej's owner told us plainly why this matters: her staff claim 50-60 calls a day and log 5-6, and
she has no way to check. If our numbers aren't verifiable she will not believe them either, however
good the agent is. So the report is built from ``CallAttempt`` rows — the same rows the dialer
writes and bills against — never from a separate counter that could drift.

What she asked for, and therefore what this returns:

- **how many interested**, with name and contact number — that's the deliverable;
- the volume behind it (placed / answered / by outcome), so the interested count has context;
- **no transcripts and no recordings** — she declined both, so they are not gathered here.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.db.models import (
    DISPOSITION_CALLBACK_REQUESTED,
    DISPOSITION_CONFIRMED,
    DISPOSITION_OPT_OUT,
    DISPOSITION_REFUSED,
    DISPOSITION_RESCHEDULED,
    CallAttempt,
    Campaign,
    OutboundContact,
)

# Outcomes that are worth a human's time to follow up — the "hot" list.
INTERESTED_DISPOSITIONS = (
    DISPOSITION_CONFIRMED,
    DISPOSITION_RESCHEDULED,
    DISPOSITION_CALLBACK_REQUESTED,
)
# Outcomes that close the lead. Kept separate so "not interested" never inflates the hot list.
DECLINED_DISPOSITIONS = (DISPOSITION_REFUSED, DISPOSITION_OPT_OUT)


@dataclass
class Lead:
    """One person worth calling back, in the form the client wants to read it."""

    name: str | None
    phone: str
    outcome: str
    called_at: dt.datetime
    note: str | None = None      # what they asked about, from import context — not a transcript

    def as_dict(self) -> dict:
        return {
            "name": self.name or "",
            "phone": self.phone,
            "outcome": self.outcome,
            "called_at": self.called_at.isoformat(timespec="seconds"),
            "note": self.note or "",
        }


@dataclass
class DailyReport:
    campaign_id: int
    campaign_name: str
    date: dt.date
    calls_placed: int = 0
    answered: int = 0
    interested: list[Lead] = field(default_factory=list)
    outcomes: dict[str, int] = field(default_factory=dict)
    talk_time_seconds: int = 0
    in_progress: int = 0         # calls placed but not yet concluded when the report was run

    @property
    def interested_count(self) -> int:
        return len(self.interested)

    @property
    def answer_rate(self) -> float:
        return round(self.answered / self.calls_placed, 3) if self.calls_placed else 0.0

    def as_dict(self) -> dict:
        return {
            "campaign_id": self.campaign_id,
            "campaign": self.campaign_name,
            "date": self.date.isoformat(),
            "calls_placed": self.calls_placed,
            "answered": self.answered,
            "answer_rate": self.answer_rate,
            "interested_count": self.interested_count,
            "interested": [lead.as_dict() for lead in self.interested],
            "outcomes": self.outcomes,
            "talk_time_minutes": round(self.talk_time_seconds / 60, 1),
            "in_progress": self.in_progress,
        }


def day_bounds_utc(campaign: Campaign, day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """The client-local calendar day as the naive-UTC range attempts are stored in."""
    tz = ZoneInfo(campaign.timezone or "Asia/Kolkata")
    start_local = dt.datetime.combine(day, dt.time(0, 0), tzinfo=tz)
    end_local = start_local + dt.timedelta(days=1)
    to_utc = lambda d: d.astimezone(dt.timezone.utc).replace(tzinfo=None)  # noqa: E731
    return to_utc(start_local), to_utc(end_local)


def _note_from_context(contact: OutboundContact | None) -> str | None:
    """A short 'why they're worth calling' line, from the imported CRM columns."""
    if contact is None:
        return None
    ctx = contact.context_json or {}
    for key in ("last_remark", "remark", "remarks", "interest", "service", "source", "enquiry_source"):
        val = str(ctx.get(key) or "").strip()
        if val:
            return val
    return None


def daily_report(session, campaign: Campaign, day: dt.date | None = None) -> DailyReport:
    """Build one campaign's report for one client-local day."""
    tz = ZoneInfo(campaign.timezone or "Asia/Kolkata")
    day = day or dt.datetime.now(tz).date()
    start, end = day_bounds_utc(campaign, day)

    rows = session.execute(
        select(CallAttempt, OutboundContact)
        .join(OutboundContact, OutboundContact.id == CallAttempt.contact_id)
        .where(
            CallAttempt.campaign_id == campaign.id,
            CallAttempt.placed_at >= start,
            CallAttempt.placed_at < end,
        )
        .order_by(CallAttempt.placed_at)
    ).all()

    report = DailyReport(campaign_id=campaign.id, campaign_name=campaign.name, date=day)
    for attempt, contact in rows:
        report.calls_placed += 1
        if attempt.answered:
            report.answered += 1
        report.talk_time_seconds += int(attempt.duration_s or 0)

        if not attempt.disposition:
            report.in_progress += 1
            continue

        report.outcomes[attempt.disposition] = report.outcomes.get(attempt.disposition, 0) + 1
        if attempt.disposition in INTERESTED_DISPOSITIONS:
            report.interested.append(
                Lead(
                    name=contact.name,
                    phone=contact.phone,
                    outcome=attempt.disposition,
                    called_at=attempt.placed_at,
                    note=_note_from_context(contact),
                )
            )
    return report


def interested_csv(report: DailyReport) -> str:
    """The hot list as CSV — the format a gym owner can open and work through on a phone."""
    lines = ["name,phone,outcome,called_at,note"]
    for lead in report.interested:
        note = (lead.note or "").replace('"', "'")
        lines.append(
            f'"{lead.name or ""}","{lead.phone}","{lead.outcome}",'
            f'"{lead.called_at.isoformat(timespec="seconds")}","{note}"'
        )
    return "\n".join(lines) + "\n"
