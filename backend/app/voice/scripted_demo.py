"""Scripted demo responses — zero-latency, perfect-grammar call flows for client demos/recordings.

When a contact has `"script_mode": true` in context_json, the agent uses these pre-written
responses instead of calling the LLM. Eliminates latency, grammar errors, and repetition.

Add new scripts here as verticals expand (real-estate, clinics, salons, etc.).
"""

# E Gym — membership offer flow. Match caller input (lowercase, stripped) against keys.
SCRIPT_E_GYM = {
    "opening": (
        "Hi! This is Mello from E Gym. We have a special offer on gym membership for you — "
        "would you like to hear about it?"
    ),
    # Caller says one of these → Mello responds with the pitch
    "pitch_triggers": {"yes", "tell me", "yeah", "sure", "ok", "okay", "go ahead", "hello"},
    "pitch": (
        "हमारा नया offer है E Gym में Kandivali East — शून्य joining fee, annual plan पर एक extra "
        "महीना free, एक complimentary personal-training session, और इस हफ़्ते एक free trial workout। "
        "क्या आप इसे try करना चाहेंगी?"
    ),
    # Caller agrees → close & confirm
    "close_triggers": {
        "sounds good", "okay", "yes", "sure", "done", "lets do it", "we will do it", "book it",
        "haan", "ji", "theek hai", "chalega", "kar do",
    },
    "close": (
        "Perfect — आपकी interest note कर दी गई है। WhatsApp पर confirmation आ जाएगा। Dhanyavaad!"
    ),
    # If caller declines
    "decline_triggers": {"no", "not interested", "pass", "nahi", "mat karo"},
    "decline": "No problem! If you change your mind, feel free to reach out. Thanks!",
    # Fallback for unexpected input
    "fallback": (
        "Sorry, I didn't catch that. Would you like to hear about our E Gym membership offer, "
        "or should I send you more details on WhatsApp?"
    ),
}

# Add more verticals here as needed:
# SCRIPT_REAL_ESTATE = {...}
# SCRIPT_SALON = {...}


def get_scripted_response(objective: str, user_input: str, context: dict) -> str | None:
    """
    Match user input against a script and return the next response, or None if no script applies.

    Args:
        objective: e.g. OBJECTIVE_PROMO_OFFER
        user_input: the caller's last line (transcript)
        context: the contact's context dict (may have script_mode flag)

    Returns:
        The scripted response text, or None (fall back to LLM)
    """
    if not context.get("script_mode"):
        return None

    # Currently only E Gym has a script; add other verticals' script detection here
    if context.get("business") == "E Gym" or "e gym" in context.get("service", "").lower():
        return _match_script(SCRIPT_E_GYM, user_input)

    return None


def _match_script(script: dict, user_input: str) -> str:
    """Match user input against script triggers and return appropriate response."""
    inp = user_input.lower().strip()

    # Check if caller is declining
    if any(t in inp for t in script["decline_triggers"]):
        return script["decline"]

    # Check if caller is agreeing/ready to close
    if any(t in inp for t in script["close_triggers"]):
        return script["close"]

    # Check if caller is asking for the pitch
    if any(t in inp for t in script["pitch_triggers"]):
        return script["pitch"]

    # Unknown input
    return script["fallback"]
