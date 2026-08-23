"""Hot-lead routing — what happens the moment someone is actually interested.

The client asked for two different things in the same meeting: "can you transfer the call to the
branch immediately?" and, later, no live transfer. That contradiction is normal — they are really
asking "make sure a hot lead reaches a human fast", and the mechanism is negotiable. So both
mechanisms live here behind one setting, and switching between them is configuration, not a rewrite:

- ``transfer`` — bridge the live call to a human now.
- ``notify``   — finish the call ourselves (book / log interest) and alert the owner immediately.
- ``off``      — neither; the daily report is the only handoff.

The transfer chain follows what the client actually described: try the owner, then the fallback
person, and if neither picks up **do not drop the customer** — hand control back to the agent so it
books an appointment instead. That last step is the one people forget, and it is exactly the case
where a hot lead is otherwise lost in silence.

``build_transfer_twiml`` and ``decide`` are pure and testable; ``transfer_call`` performs the one
side effect (asking the carrier to re-route a live call).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import httpx

from app.config import settings
from app.voice.phone import normalize_phone

MODE_TRANSFER = "transfer"
MODE_NOTIFY = "notify"
MODE_OFF = "off"

# Ring each human for this long before moving down the chain. Much longer and the customer is
# listening to silence; much shorter and a human who is reaching for the phone never makes it.
DIAL_TIMEOUT_SECONDS = 20


@dataclass
class TransferPolicy:
    mode: str = MODE_OFF
    primary: str | None = None            # e.g. the owner's mobile
    fallback: str | None = None           # e.g. the branch manager
    hours_start: dt.time | None = None    # when a human is guaranteed to pick up
    hours_end: dt.time | None = None
    timezone: str = "Asia/Kolkata"

    @property
    def targets(self) -> list[str]:
        return [n for n in (self.primary, self.fallback) if n]

    @classmethod
    def from_campaign(cls, campaign) -> "TransferPolicy":
        """Read ``script_params['transfer']`` off a campaign; absent means routing is off."""
        raw = (campaign.script_params or {}).get("transfer") or {}
        if not raw:
            return cls(timezone=campaign.timezone or "Asia/Kolkata")

        def _time(value):
            if not value:
                return None
            try:
                hh, mm = str(value).split(":")[:2]
                return dt.time(int(hh), int(mm))
            except (ValueError, TypeError):
                return None

        return cls(
            mode=str(raw.get("mode") or MODE_OFF).strip().lower(),
            primary=normalize_phone(raw.get("primary")),
            fallback=normalize_phone(raw.get("fallback")),
            hours_start=_time(raw.get("hours_start")),
            hours_end=_time(raw.get("hours_end")),
            timezone=campaign.timezone or "Asia/Kolkata",
        )


@dataclass
class TransferDecision:
    action: str          # transfer | notify | none
    targets: list[str]
    reason: str


def within_hours(policy: TransferPolicy, now: dt.datetime | None = None) -> bool:
    """Is a human actually available to take a transfer right now?"""
    if policy.hours_start is None or policy.hours_end is None:
        return True  # unset = the client says they are always reachable
    now = now or dt.datetime.utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    t = now.astimezone(ZoneInfo(policy.timezone or "Asia/Kolkata")).time()
    s, e = policy.hours_start, policy.hours_end
    return s <= t <= e if s <= e else (t >= s or t <= e)


def decide(policy: TransferPolicy, *, is_hot: bool, now: dt.datetime | None = None) -> TransferDecision:
    """What to do with this lead, right now.

    A transfer outside answering hours is downgraded to a notification rather than attempted —
    ringing an unattended phone in front of an interested customer is worse than not trying.
    """
    if not is_hot:
        return TransferDecision("none", [], "lead is not hot")
    if policy.mode == MODE_OFF:
        return TransferDecision("none", [], "routing disabled")
    if policy.mode == MODE_NOTIFY:
        return TransferDecision("notify", [], "policy is notify-only")
    if policy.mode == MODE_TRANSFER:
        if not policy.targets:
            return TransferDecision("notify", [], "no transfer number configured")
        if not within_hours(policy, now):
            return TransferDecision("notify", [], "outside answering hours")
        return TransferDecision("transfer", policy.targets, "hot lead, human available")
    return TransferDecision("none", [], f"unknown mode {policy.mode!r}")


def build_transfer_twiml(policy: TransferPolicy, resume_url: str | None = None) -> str:
    """TwiML that walks the escalation chain and never abandons the customer.

    Twilio moves to the next verb when a ``<Dial>`` is not answered, so listing the targets in order
    gives us "owner, then manager"; the trailing redirect hands the call back to the agent so it can
    book an appointment when nobody picks up.
    """
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<Response>"]
    for number in policy.targets:
        parts.append(
            f'<Dial timeout="{DIAL_TIMEOUT_SECONDS}" answerOnBridge="true">'
            f"<Number>{escape(number)}</Number></Dial>"
        )
    if resume_url:
        parts.append(f"<Redirect>{escape(resume_url)}</Redirect>")
    parts.append("</Response>")
    return "".join(parts)


def transfer_call(call_sid: str, policy: TransferPolicy, resume_url: str | None = None) -> dict:
    """Re-route a live call to a human. Returns a result dict; never raises into the call path."""
    if not (settings.twilio_account_sid and settings.twilio_auth_token):
        return {"ok": False, "error": "Twilio not configured"}
    if not policy.targets:
        return {"ok": False, "error": "no transfer target configured"}

    twiml = build_transfer_twiml(policy, resume_url)
    sid, token = settings.twilio_account_sid, settings.twilio_auth_token
    try:
        r = httpx.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls/{call_sid}.json",
            data={"Twiml": twiml},
            auth=(sid, token),
            timeout=15,
        )
        return {"ok": r.status_code < 300, "status": r.status_code, "targets": policy.targets,
                "error": None if r.status_code < 300 else r.text[:300]}
    except Exception as e:  # noqa: BLE001 — a failed transfer must not kill the call
        return {"ok": False, "error": str(e)[:200], "targets": policy.targets}
