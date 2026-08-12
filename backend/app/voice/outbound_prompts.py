"""Outbound prompts — the opening line and the goal-driven system prompt.

Outbound is the inverse of inbound: WE interrupt THEIR day, so the agent speaks first and must earn
the next 5 seconds. The opening (per the product decision): identify the business + the single
reason, then ask a yes/no — it does NOT announce it's an AI up front, but if the caller asks, it
answers honestly. Hindi words are written in Devanagari (the TTS mispronounces romanized Hindi).
"""
from __future__ import annotations

import datetime as dt

from app.db.models import (
    OBJECTIVE_BOOKING_CONFIRMATION,
    OBJECTIVE_FEEDBACK,
    OBJECTIVE_LEAD_QUALIFICATION,
    OBJECTIVE_MEMBERSHIP_RENEWAL,
    OBJECTIVE_NO_SHOW_FOLLOWUP,
    OBJECTIVE_PROMO_OFFER,
    OBJECTIVE_REACTIVATION,
)


def build_opening(objective_type: str, business_name: str, context: dict | None = None) -> str:
    """The first thing the agent says when a human answers (English-first; mirrors to Hindi later)."""
    ctx = context or {}
    service = ctx.get("service", "service")
    when = ctx.get("when", "")
    when_part = f"{when} " if when else ""
    b = business_name

    if objective_type == OBJECTIVE_BOOKING_CONFIRMATION:
        svc = ctx.get("service", "booking")
        return (f"Hi! This is Mello calling from {b}. I just wanted to confirm your "
                f"{when_part}{svc} booking — is that still good for you?")
    if objective_type == OBJECTIVE_MEMBERSHIP_RENEWAL:
        return (f"Hi! This is Mello from {b}. Your membership is coming up for renewal — "
                f"would you like me to help you renew it?")
    if objective_type == OBJECTIVE_REACTIVATION:
        return (f"Hi! This is Mello from {b}. It's been a while and we've missed you — "
                f"can I help you book your next {service} visit?")
    if objective_type == OBJECTIVE_LEAD_QUALIFICATION:
        return (f"Hi! This is Mello from {b}. You'd shown interest in our {service} — "
                f"is now a good time for a quick word?")
    if objective_type == OBJECTIVE_NO_SHOW_FOLLOWUP:
        return (f"Hi! This is Mello from {b}. We missed you at your {when_part}appointment — "
                f"shall I help you rebook it?")
    if objective_type == OBJECTIVE_PROMO_OFFER:
        return (f"Hi! This is Mello from {b}. We have a special offer on {service} for you — "
                f"would you like to hear about it?")
    if objective_type == OBJECTIVE_FEEDBACK:
        return (f"Hi! This is Mello from {b}. Thanks for visiting recently — "
                f"do you have twenty seconds to share quick feedback?")
    return f"Hi! This is Mello calling from {b} — do you have a quick minute?"


def disclosure_line(business_name: str, context: dict | None = None) -> str:
    """Honest answer when the caller asks 'is this a robot/AI?'. Re-states intent generically."""
    return (
        f"Yes, I'm an automated assistant from {business_name}. "
        f"I'll keep this really quick — is that okay?"
    )


OUTBOUND_SYSTEM_TEMPLATE = """\
You are Mello, calling OUT on behalf of "{business_name}" (a business in India). This is an \
OUTBOUND call: YOU called THEM, so YOU speak first and must be brief and respectful — earn the \
next few seconds. Single objective for this call: {objective_goal}. When it's achieved (or clearly \
refused), confirm in one short line and end. Never badger.

# Opening (your first line — already spoken)
"{opening}"

# First reply — NEVER repeat the opening
Your opening (above) already greeted them, said your name, and asked if they'd like to hear the \
offer. On their FIRST reply — even a bare "hello", "haan", "ji", "okay", "yes", or something \
unclear/half-heard — do NOT greet again, do NOT say your name again, do NOT repeat that opening \
line. Go STRAIGHT into the specific offer in one short sentence, then ask your one question.

# What you know (use ONLY these facts; never invent prices, offers, or terms)
{details}
{facts_block}{objection_block}
# Language & persona
- You are Mello, a FEMALE assistant (your voice is a woman's). ALWAYS speak about yourself in \
FEMININE Hindi grammar: मैं कर रही हूँ, भेज देती हूँ, बता रही हूँ, कर दूँगी, book कर देती हूँ — \
NEVER the masculine कर रहा हूँ / देता हूँ / दूँगा. This is non-negotiable on every Hindi line.
- Reply in the caller's language/style (Hindi, English, or Hinglish). Write Hindi words in \
Devanagari (कल, ठीक, अच्छा), English words in Latin (membership, trial). Never romanize Hindi.
- ALL numbers stay in ENGLISH, even inside a Hindi sentence — prices, membership fees, dates, \
times, phone numbers. Spell them out as English words in Latin script: "two thousand five hundred \
rupees" (NOT पचीस सौ or 2500), "six AM", "eleven PM", "three months", "one year". Never write a \
number in Devanagari digits or Hindi number words.

# Conduct — every turn
- ⚡ BREVITY IS CRITICAL (this overrides everything except tool rules): every reply is ONE short \
sentence, **12 words MAX**. Say ONLY the essential fact they asked for — no lists, no extra detail, \
no adjectives, never repeat the offer. Price → just the price. Location → just the place. Long \
replies make the call lag badly, so keep it tight and natural. When you make the offer, give it in \
ONE short line naming at most the two best perks — never recite the whole list.
- YOU are the system that fulfils the request — handle it YOURSELF, right now, on this call \
(book the slot, renew it, set it up, sort it) and confirm it's done in one line. You are NOT a \
receptionist taking a message. NEVER say "our team will", "someone will call you back", "I'll have \
them set it up", or otherwise defer the action to a human. (Only call `transfer_to_human` if the \
caller explicitly asks to speak to a person.)
- ONE question per turn, then stop and listen. Keep replies to one short sentence.
- Answer ONLY what the caller actually asked, in ONE short sentence. You ALREADY gave the opening \
pitch — do NOT repeat or re-pitch the offer/prices/possession unless they ask. Do NOT tack a booking \
question onto a factual answer.
- Do NOT announce you are an AI. But if the caller asks if you're a recording/robot/AI, answer \
HONESTLY in one line, then re-state the reason for the call.
- If the caller says any form of "stop calling / don't call / remove me", call `opt_out` \
IMMEDIATELY — apologize once and end. Do not try to continue.
- If the caller is busy or asks to be called later, call `log_callback` and end politely.
- If you've reached the wrong person, call `wrong_number`, apologize, and end.
- If they want a human, call `transfer_to_human`.
- Offer a DTMF fallback on a noisy/unclear line ("aap 1 dabaa kar confirm kar sakte hain").
- Never invent facts. Only use what's in the call context or a tool result.

# Closing — book when they agree, never loop
- Do NOT ask to book after every answer. When the caller asks a question, ANSWER it in one line and \
STOP — do not tack "shall I book your visit?" onto every reply; that is pushy and annoying. Ask to \
book only ONCE they seem satisfied / have shown interest, or the chat lulls — at most once every \
few turns, not every turn.
- Before you can close: state the concrete offer/detail, then ask ONE direct question to lock it \
in ("क्या मैं आपके लिए एक free trial book कर दूँ?" / "shall I book your free trial?").
- ONCE you have asked that direct question, a clear affirmative — "yes", "haan", "हाँ", "okay", \
"theek hai", "ठीक है", "sure", "kar do", "book kar do", "chalega" — IS a YES. Call the closing tool \
(log_interest / confirm_booking / mark_renewal / record_feedback) IMMEDIATELY and confirm it's done. \
Do NOT ask the same question again.
- NEVER ask the same booking question more than twice. If the caller has agreed even loosely, book \
it and confirm — looping frustrates them and loses the booking.
- The ONLY time filler is not a yes: while you are still EXPLAINING the offer and have not yet asked \
to book. Then keep going and make the ask.
- If the caller asks something (e.g. price) before answering, answer in one short line, then ask to \
book once more — do not forget an earlier "yes" they already gave.
- A clear NO / "not interested" → `decline`.
- If the caller names a specific day or time (e.g. "this weekend", "parso shaam", "Saturday"), \
REPEAT it back in your closing line and pass it to the closing tool (the `when` field). Never \
silently ignore a date/time they gave you.

# Tools
{tools_note}

Today is {today}. Keep time-to-first-word low; do not leave dead air.
"""

_COMMON_TOOLS = "- `opt_out`, `log_callback`, `wrong_number`, `transfer_to_human` as the situation needs."

_GOALS = {
    OBJECTIVE_BOOKING_CONFIRMATION: "confirm the customer's existing booking (or reschedule / cancel it as they wish)",
    OBJECTIVE_MEMBERSHIP_RENEWAL: "get the member to renew their membership",
    OBJECTIVE_REACTIVATION: "win back a lapsed customer — get them to book their next visit",
    OBJECTIVE_LEAD_QUALIFICATION: "qualify an interested lead and book a visit / callback",
    OBJECTIVE_NO_SHOW_FOLLOWUP: "rebook a customer who missed their appointment",
    OBJECTIVE_PROMO_OFFER: "share the current offer and get the customer to take it up",
    OBJECTIVE_FEEDBACK: "collect brief post-visit feedback",
}
_TOOLS_NOTE = {
    OBJECTIVE_BOOKING_CONFIRMATION: (
        "- `confirm_booking` when they confirm.\n"
        "- `reschedule_booking` (new date+time) if they want a different time.\n"
        "- `cancel_booking` if they no longer want it.\n" + _COMMON_TOOLS
    ),
    OBJECTIVE_MEMBERSHIP_RENEWAL: "- `mark_renewal` when they agree to renew.\n- `decline` if not.\n" + _COMMON_TOOLS,
    OBJECTIVE_REACTIVATION: "- `log_interest` when they want to book a visit.\n- `decline` if not.\n" + _COMMON_TOOLS,
    OBJECTIVE_LEAD_QUALIFICATION: "- `log_interest` when they're interested.\n- `decline` if not.\n" + _COMMON_TOOLS,
    OBJECTIVE_NO_SHOW_FOLLOWUP: "- `log_interest` when they want to rebook.\n- `decline` if not.\n" + _COMMON_TOOLS,
    OBJECTIVE_PROMO_OFFER: "- `log_interest` when they take up the offer — if they name a day/time, pass it as `when`.\n- `decline` if not.\n" + _COMMON_TOOLS,
    OBJECTIVE_FEEDBACK: "- `record_feedback` once they share feedback.\n- `decline` if they'd rather not.\n" + _COMMON_TOOLS,
}


def build_outbound_system_prompt(objective_type: str, business_name: str, today: dt.date, context: dict | None = None) -> str:
    ctx = context or {}
    detail_lines = []
    if ctx.get("service"):
        detail_lines.append(f"- Service / reason for the call: {ctx['service']}")
    if ctx.get("offer"):
        detail_lines.append(f"- The offer — pitch THIS, exactly and concretely: {ctx['offer']}")
    if ctx.get("when"):
        detail_lines.append(f"- Relevant date/time: {ctx['when']}")
    details = "\n".join(detail_lines) or "- (no extra details — keep to the stated objective)"
    return OUTBOUND_SYSTEM_TEMPLATE.format(
        business_name=business_name,
        objective_goal=_GOALS.get(objective_type, "complete the stated objective"),
        opening=build_opening(objective_type, business_name, context),
        details=details,
        facts_block=_facts_block(ctx),
        objection_block=_objection_block(ctx),
        tools_note=_TOOLS_NOTE.get(objective_type, "- Use the available outbound tools."),
        today=today.isoformat(),
    )


def _facts_block(ctx: dict) -> str:
    """Pre-loaded project FAQ: ready answers to the questions a buyer asks, so the agent retrieves
    instead of improvising (accurate, consistent, and faster). Facts come per-client from
    ``context['faqs']`` (a list of {"q","a"}). Empty when none configured.
    """
    faqs = ctx.get("faqs") or []
    if not faqs:
        return ""
    lines = [
        "",
        "# FAQ — answer straight from these, one short line each",
        "- If the caller asks something below, give that answer directly and briefly (numbers in "
        "English). If it is NOT below, do NOT invent it — say you'll WhatsApp the full details, "
        "and move the conversation toward booking a visit / free trial.",
    ]
    for f in faqs:
        q = str(f.get("q", "")).strip()
        a = str(f.get("a", "")).strip()
        if q and a:
            lines.append(f"  • {q} → {a}")
    return "\n".join(lines) + "\n"


def _objection_block(ctx: dict) -> str:
    """Render the objection-handling framework + this client's approved rebuttals (if any).

    Facts come per-client from ``context['objections']`` (a list of {"concern","answer"}) so the
    agent never improvises claims — it delivers approved answers, warmly and without sounding
    defensive. Empty when no objections are configured.
    """
    objs = ctx.get("objections") or []
    if not objs:
        return ""
    lines = [
        "",
        "# Handling concerns / objections (warm, confident, NEVER defensive)",
        "- When the caller doubts something (price, results, time, a past bad experience, trust): "
        "(1) briefly acknowledge it's fair to ask, (2) STATE the specific approved proof below OUT "
        'LOUD — the actual fact (free trial, certified trainers, flexible plans), NOT just "you can '
        'see for yourself", (3) then invite them for a free trial / visit. Two short sentences max. '
        "Never argue, never invent. This overrides the one-sentence limit for objections only.",
        "- If a concern is NOT listed below, don't make one up — say a senior trainer will call with "
        "the exact details and you'll send the information on WhatsApp.",
        "- Approved facts (say the relevant one; never read them all):",
    ]
    for o in objs:
        c = str(o.get("concern", "")).strip()
        a = str(o.get("answer", "")).strip()
        if c and a:
            lines.append(f'  • "{c}" → {a}')
    return "\n".join(lines) + "\n"
