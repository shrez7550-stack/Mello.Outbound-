"""Vendor-agnostic confirmation outbox.

On a positive outcome (booked / interested) the agent fires a WhatsApp confirmation here.
With WHATSAPP_PROVIDER=meta it sends via the Meta WhatsApp Cloud API; otherwise it logs a stub
(graceful, exactly like before). One function so the channel can be swapped without touching the caller.
"""
from __future__ import annotations

import logging

import httpx

from app.config import settings
from app.db.models import Client

logger = logging.getLogger("mello.outbound.outbox")


def send_confirmation(session, contact, campaign, channel: str = "whatsapp") -> dict:
    if (
        settings.whatsapp_provider.lower() == "meta"
        and settings.whatsapp_access_token
        and settings.whatsapp_phone_number_id
    ):
        return _send_meta(session, contact, campaign)
    payload = {"channel": channel, "to": contact.phone, "objective": campaign.objective_type,
               "sent": False, "stub": True}
    logger.info("outbox confirmation (stub): %s", payload)
    return payload


def _confirmation_text(session, contact, campaign) -> str:
    ctx = contact.context_json or {}
    client = session.get(Client, contact.client_id)
    biz = (client.business_name if client else None) or "Mello"
    offer = str(ctx.get("offer") or "").strip()
    when = str(ctx.get("when") or "").strip()
    when_part = f"{when} " if when else ""
    line2 = f"Aapki interest note kar li gayi hai — {offer}." if offer else "Aapki interest note kar li gayi hai."
    return (
        f"Namaste! Yeh {biz} ki taraf se Mello hai. "
        f"{line2} "
        f"{when_part}milte hain! Kuch bhi puchhna ho toh yahin reply karein. Dhanyavaad!"
    )


def _send_meta(session, contact, campaign) -> dict:
    to = (contact.phone or "").lstrip("+").strip()
    text = _confirmation_text(session, contact, campaign)
    url = f"https://graph.facebook.com/v21.0/{settings.whatsapp_phone_number_id}/messages"
    try:
        r = httpx.post(
            url,
            headers={"Authorization": f"Bearer {settings.whatsapp_access_token}"},
            json={"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}},
            timeout=15,
        )
        ok = r.status_code < 300
        payload = {"channel": "whatsapp", "to": to, "provider": "meta", "sent": ok, "status": r.status_code}
        if ok:
            logger.info("outbox meta sent to %s: %s", to, r.json().get("messages"))
        else:
            payload["error"] = r.text[:300]
            logger.warning("outbox meta send FAILED to %s: %s", to, r.text[:300])
        return payload
    except Exception as e:  # noqa: BLE001 — never let a WhatsApp hiccup break the call
        logger.error("outbox meta send error to %s: %s", to, e)
        return {"channel": "whatsapp", "to": to, "provider": "meta", "sent": False, "error": str(e)}
