"""Campaign runner — turns a list of contacts into a *paced* stream of calls.

The dialer knows how to place one call. The runner decides whether a call should happen at all
right now, and how many may be live at once. Those are different jobs, and keeping them apart is
what lets the trial run unattended:

- **Pace.** ``concurrency`` live calls at most. Progressive only — we never dial more people than
  we have bots to talk to them, because an abandoned call is worse than no call.
- **Volume.** A per-day call cap, because a client buys minutes ("100 minutes a day"), not a
  best-effort blast. Overshooting spends their money and their goodwill.
- **Recovery.** Every tick first reclaims calls whose outcome never arrived, so one lost webhook
  can't wedge the campaign forever.

*When* it is legal/agreed to call — the hours, the weekdays, the per-contact caps, the opt-out list
— is NOT decided here. That lives in the compliance gate, which the dialer consults for every single
contact, so there is exactly one place a "may we call?" answer can come from.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.db.models import (
    CAMPAIGN_ACTIVE,
    CONTACT_IN_FLIGHT,
    CallAttempt,
    Campaign,
    OutboundContact,
)
from app.voice import dialer
from app.voice.telephony import TelephonyProvider

# Statuses that mean "nothing more will happen this tick" — stop asking the dialer.
_STOP = {"no_eligible", "blocked", "budget_exhausted"}


@dataclass
class TickResult:
    """What one pass of the runner did for one campaign."""

    campaign_id: int
    status: str  # ran | not_active | at_capacity | daily_cap | no_eligible | blocked | budget_exhausted
    placed: int = 0
    reclaimed: int = 0
    reason: str | None = None
    dispositions: list[str] = field(default_factory=list)


def _utcnow() -> dt.datetime:
    return dt.datetime.utcnow()


def _local_midnight_utc(campaign: Campaign, now: dt.datetime) -> dt.datetime:
    """Start of the campaign-local day, as the naive-UTC instant attempts are stored against."""
    tz = ZoneInfo(campaign.timezone or "Asia/Kolkata")
    now_local = now.replace(tzinfo=dt.timezone.utc).astimezone(tz)
    start_local = dt.datetime.combine(now_local.date(), dt.time(0, 0), tzinfo=tz)
    return start_local.astimezone(dt.timezone.utc).replace(tzinfo=None)


def calls_today(session, campaign: Campaign, now: dt.datetime | None = None) -> int:
    """Calls placed for this campaign since local midnight (the client's billable volume)."""
    now = now or _utcnow()
    return session.scalar(
        select(func.count())
        .select_from(CallAttempt)
        .where(
            CallAttempt.campaign_id == campaign.id,
            CallAttempt.placed_at >= _local_midnight_utc(campaign, now),
        )
    ) or 0


def in_flight(session, campaign: Campaign) -> int:
    """Contacts with a live call right now."""
    return session.scalar(
        select(func.count())
        .select_from(OutboundContact)
        .where(
            OutboundContact.campaign_id == campaign.id,
            OutboundContact.state == CONTACT_IN_FLIGHT,
        )
    ) or 0


def daily_call_cap(campaign: Campaign) -> int | None:
    """Per-day call ceiling from ``script_params['daily_call_cap']``; None = uncapped."""
    raw = (campaign.script_params or {}).get("daily_call_cap")
    if raw in (None, "", 0):
        return None
    try:
        cap = int(raw)
    except (TypeError, ValueError):
        return None
    return cap if cap > 0 else None


def tick(
    session,
    campaign: Campaign,
    provider: TelephonyProvider | None = None,
    now: dt.datetime | None = None,
    lease_seconds: int | None = None,
) -> TickResult:
    """Advance one campaign by one step: recover stragglers, then top up to concurrency."""
    now = now or _utcnow()

    # Recovery runs even for a paused campaign — a stranded contact should never stay stranded.
    reclaimed = len(dialer.reclaim_expired_leases(session, now=now))
    result = TickResult(campaign_id=campaign.id, status="ran", reclaimed=reclaimed)

    if campaign.status != CAMPAIGN_ACTIVE:
        result.status = "not_active"
        result.reason = campaign.status
        return result

    free = max(0, int(campaign.concurrency or 1) - in_flight(session, campaign))
    if free == 0:
        result.status = "at_capacity"
        return result

    cap = daily_call_cap(campaign)
    if cap is not None:
        remaining = cap - calls_today(session, campaign, now)
        if remaining <= 0:
            result.status = "daily_cap"
            return result
        free = min(free, remaining)

    for _ in range(free):
        r = dialer.run_once(session, campaign, provider, now=now, lease_seconds=lease_seconds)
        if r.status in _STOP:
            result.status = r.status
            result.reason = r.reason
            break
        result.placed += 1
        if r.disposition:
            result.dispositions.append(r.disposition)

    return result


def tick_all(
    session,
    client_id: int | None = None,
    provider: TelephonyProvider | None = None,
    now: dt.datetime | None = None,
) -> list[TickResult]:
    """Advance every active campaign once (optionally scoped to one tenant)."""
    stmt = select(Campaign).where(Campaign.status == CAMPAIGN_ACTIVE)
    if client_id is not None:
        stmt = stmt.where(Campaign.client_id == client_id)
    return [tick(session, c, provider, now=now) for c in session.scalars(stmt.order_by(Campaign.id)).all()]
