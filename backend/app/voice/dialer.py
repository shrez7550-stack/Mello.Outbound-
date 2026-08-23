"""Progressive outbound dialer — places ONE call at a time, only after the compliance gate.

Design rules (from the brief):
- PROGRESSIVE only — one live call per worker; never predictive/over-dial (a bot can't handle
  abandoned calls). Concurrency is achieved by running N workers, each doing one call at a time.
- The compliance gate runs before every dial; an ineligible contact is never dialed.
- Per-campaign ₹ budget cap is enforced — the dialer stops when the cap is hit.
- Idempotent: a contact is claimed (state -> in_flight + a short lease) before dialing, so it can't
  be picked twice. On Postgres, prod adds ``SELECT ... FOR UPDATE SKIP LOCKED``; the lease is the
  crash-safe backstop (a dead worker's lease expires and the contact becomes claimable again).

Disposition→retry scheduling is intentionally minimal here (terminal -> done, else pending or
exhausted); Stage 6 adds the backoff/next_attempt_at logic. Real carrier bridging + the goal-driven
bot are later stages — this stage runs end-to-end today via the SimulatedProvider.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import func, or_, select

from app.db.models import (
    AMD_HUMAN,
    AMD_UNKNOWN,
    AMD_VOICEMAIL,
    CONTACT_EXHAUSTED,
    CONTACT_IN_FLIGHT,
    CONTACT_PENDING,
    CONTACT_SKIPPED,
    DISPOSITION_FAILED,
    DISPOSITION_VOICEMAIL,
    CallAttempt,
    Campaign,
    OutboundContact,
)
from app.voice import amd, dispositions, outbox
from app.voice.compliance import (
    REASON_MAX_ATTEMPTS,
    REASON_NO_CONSENT,
    REASON_OPTED_OUT,
    is_dial_eligible,
)
from app.voice.telephony import DialResult, SimulatedProvider, TelephonyProvider

LEASE_SECONDS = 120
# Gate reasons that permanently disqualify THIS contact (mark it, move on).
_PERMANENT_SKIP = {REASON_OPTED_OUT, REASON_NO_CONSENT}


@dataclass
class DialerResult:
    # dialed | dialing | completed | already_completed | failed | skipped | blocked
    # | no_eligible | budget_exhausted | unknown_call
    status: str
    contact_id: int | None = None
    disposition: str | None = None
    reason: str | None = None


def _utcnow() -> dt.datetime:
    return dt.datetime.utcnow()  # naive UTC, matching CallAttempt.placed_at storage


def _next_candidate(session, campaign: Campaign, now: dt.datetime) -> OutboundContact | None:
    """The next pending contact whose retry time (if any) has arrived. Lowest id first (fair)."""
    return session.scalar(
        select(OutboundContact)
        .where(
            OutboundContact.campaign_id == campaign.id,
            OutboundContact.state == CONTACT_PENDING,
            or_(OutboundContact.next_attempt_at.is_(None), OutboundContact.next_attempt_at <= now),
        )
        .order_by(OutboundContact.id)
        .limit(1)
    )


def run_once(
    session,
    campaign: Campaign,
    provider: TelephonyProvider | None = None,
    now: dt.datetime | None = None,
    lease_seconds: int | None = None,
) -> DialerResult:
    """Try to place exactly one call for this campaign. Returns what happened.

    With a real carrier the returned status is ``dialing`` (outcome pending), not ``dialed``.
    """
    provider = provider or SimulatedProvider()
    now = now or _utcnow()

    cap = float(campaign.budget_cap_inr or 0)
    if cap and float(campaign.spent_inr or 0) >= cap:
        return DialerResult("budget_exhausted")

    contact = _next_candidate(session, campaign, now)
    if contact is None:
        return DialerResult("no_eligible")

    gate = is_dial_eligible(session, contact, campaign, now=now)  # contact still PENDING here
    if not gate.eligible:
        if gate.reason in _PERMANENT_SKIP:
            contact.state = CONTACT_SKIPPED
            contact.last_disposition = gate.reason
            session.commit()
            return DialerResult("skipped", contact.id, reason=gate.reason)
        if gate.reason == REASON_MAX_ATTEMPTS:
            contact.state = CONTACT_EXHAUSTED
            session.commit()
            return DialerResult("skipped", contact.id, reason=gate.reason)
        # Campaign-level / transient block (outside window, daily cap, DLT off): stop, leave pending.
        return DialerResult("blocked", contact.id, reason=gate.reason)

    # Claim the contact so no other worker can pick it (progressive + idempotent).
    contact.state = CONTACT_IN_FLIGHT
    contact.leased_until = now + dt.timedelta(seconds=lease_seconds or LEASE_SECONDS)
    session.flush()

    try:
        result = provider.place_call(
            to=contact.phone,
            context=contact.context_json or {},
            contact_id=contact.id,
            campaign_id=campaign.id,
        )
    except Exception as exc:  # carrier refused before the phone ever rang
        # Never leave a claimed contact stranded in-flight: bank it as a failed attempt so the
        # normal retry policy decides what happens next.
        failed = DialResult(
            provider_call_sid="", answered=False, amd_result=AMD_UNKNOWN,
            disposition=DISPOSITION_FAILED, duration_s=0, cost_inr=0.0,
        )
        _record_attempt(session, campaign, contact, failed, DISPOSITION_FAILED, now)
        _finalize_contact(session, campaign, contact, DISPOSITION_FAILED, now)
        session.commit()
        return DialerResult("failed", contact.id, disposition=DISPOSITION_FAILED, reason=str(exc)[:200])

    if not result.completed:
        # Real call: the phone is only ringing. Park a pending attempt and keep the contact
        # in-flight — complete_attempt() finishes it when the outcome actually lands.
        _record_attempt(session, campaign, contact, result, None, now)
        session.commit()
        return DialerResult("dialing", contact.id)

    disposition = _resolve_disposition(session, campaign, contact, result)
    _record_attempt(session, campaign, contact, result, disposition, now)
    _finalize_contact(session, campaign, contact, disposition, now)
    campaign.spent_inr = float(campaign.spent_inr or 0) + float(result.cost_inr)
    session.commit()
    return DialerResult("dialed", contact.id, disposition=disposition)


def run_campaign(session, campaign: Campaign, provider: TelephonyProvider | None = None, max_calls: int = 1000) -> list[DialerResult]:
    """Drive a campaign sequentially (one worker) until nothing's left, budget hit, or blocked."""
    provider = provider or SimulatedProvider()
    out: list[DialerResult] = []
    for _ in range(max_calls):
        r = run_once(session, campaign, provider)
        out.append(r)
        if r.status in ("no_eligible", "budget_exhausted", "blocked"):
            break
        if r.status == "dialing":
            break  # real call is live — progressive means we wait for it to complete
    return out


def complete_attempt(
    session,
    provider_call_sid: str,
    *,
    disposition: str,
    answered: bool = True,
    amd_result: str = AMD_HUMAN,
    duration_s: int = 0,
    cost_inr: float = 0.0,
    now: dt.datetime | None = None,
) -> DialerResult:
    """Land the outcome of a real call that ``run_once`` left pending.

    Two independent sources report an outcome: the bot (a conversational disposition) and the
    carrier's status webhook (no_answer / busy / failed, for calls the bot never got to run).
    Whichever arrives first wins — the loser is a no-op, so this is safe to call twice.
    """
    attempt = session.scalar(
        select(CallAttempt)
        .where(CallAttempt.provider_call_sid == provider_call_sid)
        .order_by(CallAttempt.id.desc())
        .limit(1)
    )
    if attempt is None:
        return DialerResult("unknown_call", reason=provider_call_sid)
    return _complete(
        session, attempt, disposition=disposition, answered=answered, amd_result=amd_result,
        duration_s=duration_s, cost_inr=cost_inr, now=now,
    )


def complete_pending_for_contact(
    session,
    contact_id: int,
    *,
    disposition: str,
    answered: bool = True,
    amd_result: str = AMD_HUMAN,
    duration_s: int = 0,
    cost_inr: float = 0.0,
    now: dt.datetime | None = None,
) -> DialerResult:
    """Complete the call the dialer placed for this contact, if there is one still open.

    The bot knows which *contact* it is talking to, not the carrier's call id. Routing its outcome
    through here means one placed call produces exactly one attempt row — otherwise the bot banks a
    second row and the campaign double-counts its volume, its spend and its daily cap.
    """
    attempt = session.scalar(
        select(CallAttempt)
        .where(CallAttempt.contact_id == contact_id, CallAttempt.disposition.is_(None))
        .order_by(CallAttempt.id.desc())
        .limit(1)
    )
    if attempt is None:
        return DialerResult("unknown_call", contact_id)
    return _complete(
        session, attempt, disposition=disposition, answered=answered, amd_result=amd_result,
        duration_s=duration_s, cost_inr=cost_inr, now=now,
    )


def _complete(
    session,
    attempt: CallAttempt,
    *,
    disposition: str,
    answered: bool,
    amd_result: str,
    duration_s: int,
    cost_inr: float,
    now: dt.datetime | None,
) -> DialerResult:
    """Shared completion body — one placed call resolves exactly once, whoever reports it."""
    now = now or _utcnow()
    if attempt.disposition:  # already landed by the other reporter
        return DialerResult("already_completed", attempt.contact_id, disposition=attempt.disposition)

    contact = session.get(OutboundContact, attempt.contact_id)
    campaign = session.get(Campaign, attempt.campaign_id)
    if contact is None or campaign is None:
        return DialerResult("unknown_call", reason=attempt.provider_call_sid)

    res = DialResult(
        provider_call_sid=attempt.provider_call_sid or "",
        answered=answered,
        amd_result=amd_result,
        disposition=disposition,
        duration_s=duration_s,
        cost_inr=cost_inr,
    )
    # Same ordering as the synchronous path: resolve, write the attempt, then finalize the contact.
    final = _resolve_disposition(session, campaign, contact, res)
    attempt.answered = answered
    attempt.amd_result = amd_result
    attempt.disposition = final
    attempt.duration_s = duration_s
    attempt.cost_inr = cost_inr
    _finalize_contact(session, campaign, contact, final, now)
    campaign.spent_inr = float(campaign.spent_inr or 0) + float(cost_inr)
    session.commit()
    return DialerResult("completed", contact.id, disposition=final)


def reclaim_expired_leases(session, now: dt.datetime | None = None) -> list[int]:
    """Rescue contacts stranded in-flight past their lease and return the ids rescued.

    A call whose outcome never arrives (worker died, webhook lost, carrier silent) would otherwise
    pin the contact in-flight forever and stall the campaign. We bank it as a failed attempt so the
    normal retry policy decides what happens next.
    """
    now = now or _utcnow()
    stranded = session.scalars(
        select(OutboundContact).where(
            OutboundContact.state == CONTACT_IN_FLIGHT,
            OutboundContact.leased_until.is_not(None),
            OutboundContact.leased_until <= now,
        )
    ).all()

    rescued: list[int] = []
    for contact in stranded:
        campaign = session.get(Campaign, contact.campaign_id)
        if campaign is None:
            continue
        pending = session.scalar(
            select(CallAttempt)
            .where(CallAttempt.contact_id == contact.id, CallAttempt.disposition.is_(None))
            .order_by(CallAttempt.id.desc())
            .limit(1)
        )
        if pending is not None:
            pending.disposition = DISPOSITION_FAILED
            pending.amd_result = AMD_UNKNOWN
        else:
            _record_attempt(
                session, campaign, contact,
                DialResult("", False, AMD_UNKNOWN, DISPOSITION_FAILED, 0, 0.0),
                DISPOSITION_FAILED, now,
            )
        _finalize_contact(session, campaign, contact, DISPOSITION_FAILED, now)
        rescued.append(contact.id)

    if rescued:
        session.commit()
    return rescued


def _resolve_disposition(session, campaign: Campaign, contact: OutboundContact, res: DialResult) -> str:
    """Decide the real disposition. A machine NEVER yields a conversational outcome (AMD policy)."""
    if not res.answered:
        return res.disposition  # no_answer / busy / failed (a call-status, not AMD)
    if res.amd_result == AMD_HUMAN:
        return res.disposition  # the bot's outcome (provider stands in for the bot until Stage 5)
    # Answered by a machine → ignore any conversational disposition; apply AMD policy.
    vm_count = session.scalar(
        select(func.count())
        .select_from(CallAttempt)
        .where(CallAttempt.contact_id == contact.id, CallAttempt.amd_result == AMD_VOICEMAIL)
    ) or 0
    vm_max = int((campaign.retry_policy or {}).get("voicemail_max", 1))
    return amd.decide(res.amd_result, voicemail_count=vm_count, voicemail_max=vm_max).disposition


def _record_attempt(
    session,
    campaign: Campaign,
    contact: OutboundContact,
    res: DialResult,
    disposition: str | None,
    now: dt.datetime | None = None,
) -> None:
    """Bank one attempt row. ``disposition=None`` = call placed, outcome still pending.

    ``placed_at`` is stamped from the dialer's clock rather than the database's, so the daily-volume
    and per-contact-per-day counts are computed against the same instant the gate used.
    """
    session.add(
        CallAttempt(
            client_id=contact.client_id,
            campaign_id=campaign.id,
            contact_id=contact.id,
            provider_call_sid=res.provider_call_sid,
            placed_at=now or _utcnow(),
            answered=res.answered,
            amd_result=res.amd_result,
            disposition=disposition,
            duration_s=res.duration_s,
            cost_inr=res.cost_inr,
        )
    )


def _finalize_contact(session, campaign: Campaign, contact: OutboundContact, disposition: str, now: dt.datetime) -> None:
    """Apply the disposition: terminal -> done; retryable -> schedule next attempt or exhaust."""
    contact.attempt_count += 1
    contact.last_disposition = disposition
    contact.leased_until = None

    vm_prior = session.scalar(
        select(func.count())
        .select_from(CallAttempt)
        .where(CallAttempt.contact_id == contact.id, CallAttempt.amd_result == AMD_VOICEMAIL)
    ) or 0
    vm_count = vm_prior + (1 if disposition == DISPOSITION_VOICEMAIL else 0)

    decision = dispositions.plan(
        disposition,
        attempt_count=contact.attempt_count,
        max_attempts=campaign.max_attempts,
        voicemail_count=vm_count,
        retry_policy=campaign.retry_policy or {},
        now=now,
    )
    contact.state = decision.state
    contact.next_attempt_at = decision.next_attempt_at
    if decision.fire_confirmation:
        outbox.send_confirmation(session, contact, campaign)
