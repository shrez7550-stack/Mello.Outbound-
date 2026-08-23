"""Telephony provider abstraction — keeps the dialer independent of Twilio/Exotel.

The dialer talks to this interface only, so swapping the real carrier in later (Twilio now, Exotel
later) changes nothing above it. ``SimulatedProvider`` is "practice mode": it places no real call
and returns a fixed, configurable outcome, so the whole dialer + accounting + state machine can be
built and tested with no accounts and no risk of ringing a real phone.

Simulated and real calls differ in ONE important way, and ``DialResult.completed`` carries it:

- a simulated call is **synchronous** — the outcome is known the instant we "dial";
- a real call is **asynchronous** — ``place_call`` only starts it ringing. Whether a human answered,
  what the bot achieved, and how long it ran are known 30-120s later, and arrive via the bot's
  disposition or the carrier's status webhook (see ``dialer.complete_attempt``).

So a real provider returns ``completed=False`` with nothing but the carrier's call id, and the
dialer leaves the contact in-flight until that outcome lands.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Protocol

import httpx

from app.config import settings
from app.db.models import AMD_HUMAN, AMD_UNKNOWN, DISPOSITION_CONFIRMED


@dataclass
class DialResult:
    """What one placed call produced (real or simulated).

    When ``completed`` is False the call is merely *ringing*: every outcome field below is a
    placeholder and must be ignored until the real outcome arrives.
    """

    provider_call_sid: str
    answered: bool
    amd_result: str       # human | voicemail | ivr | unknown
    disposition: str      # confirmed | no_answer | busy | voicemail | ...
    duration_s: int
    cost_inr: float
    completed: bool = True  # False = outcome still pending (real carrier)


class TelephonyProvider(Protocol):
    def place_call(
        self,
        to: str,
        context: dict | None = None,
        *,
        contact_id: int | None = None,
        campaign_id: int | None = None,
    ) -> DialResult: ...


class SimulatedProvider:
    """Practice-mode carrier: no dialing. Returns a fixed outcome you configure per test/run."""

    def __init__(
        self,
        *,
        answered: bool = True,
        amd_result: str = AMD_HUMAN,
        disposition: str = DISPOSITION_CONFIRMED,
        duration_s: int = 35,
        cost_inr: float = 1.5,
    ):
        self._answered = answered
        self._amd = amd_result
        self._disposition = disposition
        self._duration = duration_s
        self._cost = cost_inr

    def place_call(
        self,
        to: str,
        context: dict | None = None,
        *,
        contact_id: int | None = None,
        campaign_id: int | None = None,
    ) -> DialResult:
        return DialResult(
            provider_call_sid=f"SIM-{uuid.uuid4().hex[:12]}",
            answered=self._answered,
            amd_result=self._amd,
            disposition=self._disposition,
            duration_s=self._duration,
            cost_inr=self._cost,
        )


class TelephonyError(RuntimeError):
    """The carrier refused the call (bad credentials, unverified number, no balance...)."""


class TwilioProvider:
    """Real carrier. Starts the call and returns immediately — the outcome lands later.

    The call is bridged to our Pipecat bot by pointing Twilio at ``/twiml/outbound``, which opens
    the media-stream WebSocket. ``status_callback`` gives us the carrier's own verdict for calls a
    human never answered (no-answer / busy / failed), which the bot can't report because it never
    ran. Both paths converge on ``dialer.complete_attempt``.
    """

    def __init__(self, *, status_callback: bool = True, timeout: float = 20.0):
        self._status_callback = status_callback
        self._timeout = timeout

    @staticmethod
    def is_configured() -> bool:
        return bool(
            settings.twilio_account_sid
            and settings.twilio_auth_token
            and settings.twilio_from_number
            and settings.public_base_url
        )

    def place_call(
        self,
        to: str,
        context: dict | None = None,
        *,
        contact_id: int | None = None,
        campaign_id: int | None = None,
    ) -> DialResult:
        if not self.is_configured():
            raise TelephonyError("Twilio not configured (set TWILIO_* + PUBLIC_BASE_URL in .env)")

        base = settings.public_base_url.rstrip("/")
        url = f"{base}/twiml/outbound?contact_id={contact_id}&campaign_id={campaign_id}"
        form = {"To": to, "From": settings.twilio_from_number, "Url": url}
        if self._status_callback:
            # Terminal call states only — we care what the carrier concluded, not every ring.
            form["StatusCallback"] = f"{base}/twilio/status"
            form["StatusCallbackEvent"] = "completed"
            form["StatusCallbackMethod"] = "POST"

        sid, token = settings.twilio_account_sid, settings.twilio_auth_token
        resp = httpx.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json",
            data=form,
            auth=(sid, token),
            timeout=self._timeout,
        )
        if resp.status_code >= 300:
            raise TelephonyError(f"Twilio error {resp.status_code}: {resp.text[:300]}")

        return DialResult(
            provider_call_sid=resp.json().get("sid", ""),
            answered=False,          # unknown yet — the phone is only ringing
            amd_result=AMD_UNKNOWN,
            disposition="",
            duration_s=0,
            cost_inr=0.0,
            completed=False,         # the outcome arrives via complete_attempt()
        )
