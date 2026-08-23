"""Failure alerting — notice a broken campaign before the client does.

A 7-day trial runs unattended, in the evening, while nobody is watching a dashboard. The failure
modes that matter are quiet ones: the carrier starts rejecting every call, the caller ID gets
flagged so nobody answers, the key runs dry, the budget is gone by Tuesday. In every case the
campaign keeps "running" and produces nothing, and the first person to notice is the client.

So this checks the few conditions that mean "the trial is silently failing", and it deliberately
does NOT alert on ordinary bad news (a single refusal, one no-answer) — an alert channel that cries
wolf gets muted, and then the real alert is missed too.

``evaluate`` is a PURE function of a stats snapshot (trivially testable); ``gather`` collects those
facts from the database; ``deliver`` sends them somewhere and never raises.
"""
from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.config import settings
from app.db.models import (
    CAMPAIGN_ACTIVE,
    CONTACT_PENDING,
    DISPOSITION_BUSY,
    DISPOSITION_FAILED,
    DISPOSITION_NO_ANSWER,
    CallAttempt,
    Campaign,
    OutboundContact,
)

logger = logging.getLogger("mello.outbound.alerts")

INFO, WARN, CRITICAL = "info", "warn", "critical"

# Alert codes (stable strings — for logs, tests, and any downstream router).
CARRIER_FAILING = "carrier_failing"
NOBODY_ANSWERING = "nobody_answering"
BUDGET_NEARLY_GONE = "budget_nearly_gone"
BUDGET_EXHAUSTED = "budget_exhausted"
CAMPAIGN_STALLED = "campaign_stalled"
LIST_EXHAUSTED = "list_exhausted"

# Never judge a campaign on a handful of calls — early noise is not a trend.
MIN_SAMPLE = 10
CARRIER_FAILURE_RATE = 0.5   # more than half never reached a person at all
NO_ANSWER_RATE = 0.9         # almost nobody picking up => caller-ID / list-quality problem
BUDGET_WARN_FRACTION = 0.8
STALL_MINUTES = 15


@dataclass
class Alert:
    level: str
    code: str
    message: str
    campaign_id: int | None = None

    def as_dict(self) -> dict:
        return {
            "level": self.level,
            "code": self.code,
            "message": self.message,
            "campaign_id": self.campaign_id,
        }


@dataclass
class CampaignStats:
    """Everything the rules need, so the rules themselves stay pure and testable."""

    campaign_id: int
    campaign_name: str = ""
    is_active: bool = True
    recent_calls: int = 0
    recent_answered: int = 0
    recent_failed: int = 0          # carrier-level failures (never reached a person)
    recent_no_answer: int = 0
    pending_contacts: int = 0
    budget_cap: float = 0.0
    spent: float = 0.0
    minutes_since_last_call: float | None = None
    in_calling_window: bool = False


def evaluate(stats: CampaignStats) -> list[Alert]:
    """The rules. Most urgent first; an idle or finished campaign is not a failure."""
    alerts: list[Alert] = []
    if not stats.is_active:
        return alerts

    cap, spent = float(stats.budget_cap or 0), float(stats.spent or 0)
    if cap:
        if spent >= cap:
            alerts.append(Alert(
                CRITICAL, BUDGET_EXHAUSTED,
                f"Budget spent (rs {spent:.0f} of {cap:.0f}) - no further calls will be placed.",
                stats.campaign_id,
            ))
        elif spent >= cap * BUDGET_WARN_FRACTION:
            alerts.append(Alert(
                WARN, BUDGET_NEARLY_GONE,
                f"Budget {spent:.0f} of {cap:.0f} used.", stats.campaign_id,
            ))

    if stats.recent_calls >= MIN_SAMPLE:
        if stats.recent_failed / stats.recent_calls > CARRIER_FAILURE_RATE:
            alerts.append(Alert(
                CRITICAL, CARRIER_FAILING,
                f"{stats.recent_failed} of the last {stats.recent_calls} calls failed at the carrier "
                "- check credentials, account balance and number verification.",
                stats.campaign_id,
            ))
        elif stats.recent_answered == 0 and stats.recent_no_answer / stats.recent_calls >= NO_ANSWER_RATE:
            alerts.append(Alert(
                WARN, NOBODY_ANSWERING,
                f"Nobody answered any of the last {stats.recent_calls} calls - the caller ID may be "
                "flagged, or the list may be stale.",
                stats.campaign_id,
            ))

    # Stalled: it should be calling right now, it has people left to call, and nothing is happening.
    if (
        stats.in_calling_window
        and stats.pending_contacts > 0
        and stats.minutes_since_last_call is not None
        and stats.minutes_since_last_call >= STALL_MINUTES
    ):
        alerts.append(Alert(
            CRITICAL, CAMPAIGN_STALLED,
            f"No call placed for {stats.minutes_since_last_call:.0f} minutes during calling hours, "
            f"with {stats.pending_contacts} contacts still to call.",
            stats.campaign_id,
        ))

    if stats.in_calling_window and stats.pending_contacts == 0:
        alerts.append(Alert(
            INFO, LIST_EXHAUSTED,
            "Every contact on this campaign has been worked - the list needs topping up.",
            stats.campaign_id,
        ))
    return alerts


def _inside_calling_window(campaign: Campaign, now: dt.datetime) -> bool:
    """Are we inside this campaign's agreed days AND hours right now?"""
    from app.voice import compliance

    tz = ZoneInfo(campaign.timezone or "Asia/Kolkata")
    now_local = now.replace(tzinfo=dt.timezone.utc).astimezone(tz)
    days = compliance.parse_calling_days((campaign.script_params or {}).get("calling_days"))
    if days is not None and now_local.weekday() not in days:
        return False
    start, end = campaign.window_start, campaign.window_end
    t = now_local.time()
    return start <= t <= end if start <= end else (t >= start or t <= end)


def gather(session, campaign: Campaign, now: dt.datetime | None = None, recent: int = 20) -> CampaignStats:
    """Collect the facts for one campaign. Separate from ``evaluate`` so the rules need no database."""
    now = now or dt.datetime.utcnow()
    attempts = session.scalars(
        select(CallAttempt)
        .where(CallAttempt.campaign_id == campaign.id)
        .order_by(CallAttempt.id.desc())
        .limit(recent)
    ).all()
    concluded = [a for a in attempts if a.disposition]

    pending = session.scalar(
        select(func.count()).select_from(OutboundContact).where(
            OutboundContact.campaign_id == campaign.id,
            OutboundContact.state == CONTACT_PENDING,
        )
    ) or 0

    last = attempts[0].placed_at if attempts else None
    since = (now - last).total_seconds() / 60 if last else None

    return CampaignStats(
        campaign_id=campaign.id,
        campaign_name=campaign.name,
        is_active=campaign.status == CAMPAIGN_ACTIVE,
        recent_calls=len(concluded),
        recent_answered=sum(1 for a in concluded if a.answered),
        recent_failed=sum(1 for a in concluded if a.disposition in (DISPOSITION_FAILED, DISPOSITION_BUSY)),
        recent_no_answer=sum(1 for a in concluded if a.disposition == DISPOSITION_NO_ANSWER),
        pending_contacts=pending,
        budget_cap=float(campaign.budget_cap_inr or 0),
        spent=float(campaign.spent_inr or 0),
        minutes_since_last_call=since,
        in_calling_window=_inside_calling_window(campaign, now),
    )


def check_campaign(session, campaign: Campaign, now: dt.datetime | None = None) -> list[Alert]:
    return evaluate(gather(session, campaign, now))


def check_all(session, client_id: int | None = None, now: dt.datetime | None = None) -> list[Alert]:
    """Every active campaign, optionally scoped to one tenant."""
    stmt = select(Campaign).where(Campaign.status == CAMPAIGN_ACTIVE)
    if client_id is not None:
        stmt = stmt.where(Campaign.client_id == client_id)
    out: list[Alert] = []
    for campaign in session.scalars(stmt.order_by(Campaign.id)).all():
        out.extend(check_campaign(session, campaign, now))
    return out


def deliver(alerts: list[Alert]) -> dict:
    """Log every alert, and POST them if a webhook is configured. Never raises.

    Alerting must not be able to break a running campaign: a missed notification is bad, a crashed
    dialer is worse. So every failure here is swallowed after being logged.
    """
    if not alerts:
        return {"sent": False, "count": 0}
    for a in alerts:
        logger.log(
            logging.ERROR if a.level == CRITICAL else logging.WARNING,
            "ALERT %s: %s", a.code, a.message,
        )

    url = (getattr(settings, "alert_webhook_url", "") or "").strip()
    if not url:
        return {"sent": False, "count": len(alerts), "reason": "no ALERT_WEBHOOK_URL configured"}
    try:
        import httpx

        r = httpx.post(url, json={"alerts": [a.as_dict() for a in alerts]}, timeout=10)
        return {"sent": r.status_code < 300, "count": len(alerts), "status": r.status_code}
    except Exception as e:  # noqa: BLE001 — never let alerting break the caller
        logger.error("alert delivery failed: %s", e)
        return {"sent": False, "count": len(alerts), "error": str(e)[:200]}
