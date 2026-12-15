"""Initial prompt for Whisper, built from WHISPER_PROMPT and WHISPER_PROMPT_EXTRA (stdlib only).

Whisper copies the style of its prompt. For Hindi-English meetings, a prompt written in Latin
script ("Hinglish") steers it to write Hindi words in Latin letters and English words as normal
English, instead of turning English terms into mangled Devanagari. Spelling a few names and terms
in the prompt also makes Whisper spell them right.
"""

HINGLISH = (
    "Haan toh aaj hum is meeting mein product, customers aur next steps ke baare mein baat karenge. "
    "Theek hai, main apni screen share karta hoon. Yeh feature launch karne se pehle hume testing "
    "complete karni hai, phir rollout plan final karenge."
)
MAX_CHARS = 600  # Whisper only looks at the last ~224 tokens of a prompt


def build(env) -> "str | None":
    base = (env.get("WHISPER_PROMPT") or "").strip()
    if base.lower() == "hinglish":
        base = HINGLISH
    extra = (env.get("WHISPER_PROMPT_EXTRA") or "").strip().strip(",")
    parts = [p for p in (base, f"Names and terms: {extra}." if extra else "") if p]
    return " ".join(parts)[-MAX_CHARS:] if parts else None
