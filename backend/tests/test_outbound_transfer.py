"""Hot-lead routing.

The rule that matters: an interested customer must never be left listening to an unanswered phone,
and must never be silently dropped when nobody picks up.
"""
from __future__ import annotations

import datetime as dt

from app.db.models import OBJECTIVE_PROMO_OFFER, Campaign
from app.voice import transfer as T

OWNER = "+918655056512"      # the owner's mobile
MANAGER = "+919653679703"    # fallback
IN_HOURS = dt.datetime(2030, 7, 3, 13, 30)    # 19:00 IST
OUT_OF_HOURS = dt.datetime(2030, 7, 3, 3, 30)  # 09:00 IST


def _policy(**kw):
    base = dict(mode=T.MODE_TRANSFER, primary=OWNER, fallback=MANAGER,
                hours_start=dt.time(18, 0), hours_end=dt.time(21, 0), timezone="Asia/Kolkata")
    base.update(kw)
    return T.TransferPolicy(**base)


def _campaign(session, cid, transfer_cfg):
    c = Campaign(
        client_id=cid, name="Plej trial", objective_type=OBJECTIVE_PROMO_OFFER,
        window_start=dt.time(18, 0), window_end=dt.time(21, 0), timezone="Asia/Kolkata",
        script_params={"transfer": transfer_cfg} if transfer_cfg is not None else {},
    )
    session.add(c)
    session.flush()
    return c


# --- policy from configuration ---------------------------------------------

def test_policy_reads_the_campaign_config(session, world):
    camp = _campaign(session, world.client_id, {
        "mode": "transfer", "primary": "8655056512", "fallback": "9653679703",
        "hours_start": "18:00", "hours_end": "21:00",
    })

    p = T.TransferPolicy.from_campaign(camp)

    assert p.mode == T.MODE_TRANSFER
    assert p.primary == OWNER            # normalized to E.164 so the carrier accepts it
    assert p.fallback == MANAGER
    assert p.targets == [OWNER, MANAGER]  # order IS the escalation chain
    assert p.hours_start == dt.time(18, 0)


def test_no_config_means_routing_is_off(session, world):
    """Routing must be opt-in — a campaign that never configured it should not dial strangers."""
    p = T.TransferPolicy.from_campaign(_campaign(session, world.client_id, None))

    assert p.mode == T.MODE_OFF
    assert p.targets == []


# --- the decision ----------------------------------------------------------

def test_cold_lead_is_never_routed():
    assert T.decide(_policy(), is_hot=False, now=IN_HOURS).action == "none"


def test_hot_lead_in_hours_is_transferred():
    d = T.decide(_policy(), is_hot=True, now=IN_HOURS)

    assert d.action == "transfer"
    assert d.targets == [OWNER, MANAGER]


def test_notify_mode_never_transfers():
    d = T.decide(_policy(mode=T.MODE_NOTIFY), is_hot=True, now=IN_HOURS)

    assert d.action == "notify"


def test_off_mode_does_nothing():
    assert T.decide(_policy(mode=T.MODE_OFF), is_hot=True, now=IN_HOURS).action == "none"


def test_outside_answering_hours_downgrades_to_notify():
    """Ringing an unattended phone in front of an interested customer is worse than not trying."""
    d = T.decide(_policy(), is_hot=True, now=OUT_OF_HOURS)

    assert d.action == "notify"
    assert "hours" in d.reason


def test_missing_number_downgrades_instead_of_failing():
    d = T.decide(_policy(primary=None, fallback=None), is_hot=True, now=IN_HOURS)

    assert d.action == "notify"


def test_unset_hours_mean_always_reachable():
    assert T.within_hours(_policy(hours_start=None, hours_end=None), OUT_OF_HOURS) is True


# --- the carrier instructions ----------------------------------------------

def test_twiml_walks_owner_then_manager_then_returns_to_the_agent():
    """If nobody picks up, the customer must come back to the agent — not be hung up on."""
    xml = T.build_transfer_twiml(_policy(), resume_url="https://host/twiml/outbound?contact_id=46")

    assert xml.index(OWNER) < xml.index(MANAGER)          # owner first
    assert xml.count("<Dial") == 2
    assert "<Redirect>" in xml
    assert xml.index(MANAGER) < xml.index("<Redirect>")   # redirect is the last resort


def test_twiml_is_well_formed_and_escaped():
    import xml.etree.ElementTree as ET

    xml = T.build_transfer_twiml(_policy(), resume_url="https://host/twiml?a=1&b=2")
    root = ET.fromstring(xml)   # raises if the ampersand was not escaped

    assert root.tag == "Response"


def test_twiml_without_targets_is_still_valid():
    xml = T.build_transfer_twiml(_policy(primary=None, fallback=None), resume_url="https://host/x")

    assert "<Dial" not in xml
    assert "<Redirect>" in xml   # straight back to the agent


def test_transfer_without_a_target_is_refused_not_attempted():
    result = T.transfer_call("CA-1", _policy(primary=None, fallback=None))

    assert result["ok"] is False
