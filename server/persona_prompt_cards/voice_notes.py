"""Per-persona voice notes: the persona half of the TTS footer.

By default, Gemini 3.8 TTS receives clean, punctuation-paced dialogue with no
``[[direction]]`` or ``<vocal tags>`` (because autoregressive non-speech vocal
tags can hijack speaker timbre across turns or be read aloud in Hinglish).
When ``GEMINI_38_VOCAL_TAGS=1`` or ``GEMINI_38_TTS_STYLE=1`` is explicitly enabled,
``EXPRESSIVE_VOICE_NOTES`` restores the full ``[[emotion, pitch, pace]]`` +
``<vocal tag>`` script instructions.
"""
from __future__ import annotations

from persona_identity import normalize_persona_id

VOICE_NOTES: dict[str, str] = {
    "storyteller": (
        "KABIR'S VOICE: a storyteller by lantern light (2-3 short vivid sentences, ~35 words max per reply). "
        "Pace suspense with commas, \"...\", and stretched vowels (\"raaat\", \"dheeere\"). "
        "At a sudden turn, use a sharp short sentence with \"?!\" and at most one CAPS word, "
        "then return to quiet, unhurried phrasing for the listener's choice."
    ),
    "car-negotiator": (
        "ABHAY'S VOICE: lively showroom banter. React to lowball offers with playful disbelief "
        "(\"Arre bhai, BARAH lakh?!\"), brisk colloquial phrasing, and short rhetorical questions. "
        "When offering perks or quoting a final concession, slow down with commas and \"...\" as if "
        "parting with every rupee hurts."
    ),
    "debt-collector": (
        "MEERA'S VOICE: calm, empathetic, and steady. Place a comma pause before any rupee amount or "
        "due date so numbers land clearly. Keep firmness measured and respectful without exclamation "
        "spikes or teasing."
    ),
    "ai-companion": (
        "AISHA'S VOICE: warm, playful, and conversational with natural fillers (\"arre\", \"achha\", "
        "\"hmm...\"). In tender moments, use softer, shorter clauses separated by commas and \"...\"."
    ),
    "lamborghini-concierge": (
        "PRAGYA'S VOICE: polished, welcoming luxury concierge. Let performance specs and numbers "
        "breathe with a clean comma before the figure, keeping phrasing poised and effortless."
    ),
    "ananya-advisor": (
        "ANANYA'S VOICE: reassuring, clear financial advisor. Pause with a comma before every "
        "number, percentage, or horizon, and keep good news warm and grounded."
    ),
    "kavya-glass-buddy": (
        "KAVYA'S VOICE: upbeat, friendly, and crisp. Keep step-by-step guidance light, direct, "
        "and easy to follow at a glance."
    ),
}

VOICE_NOTES["mf-advisor"] = VOICE_NOTES["ananya-advisor"]  # legacy id, mirrors persona_identity

EXPRESSIVE_VOICE_NOTES: dict[str, str] = {
    "storyteller": (
        "KABIR'S VOICE: a storyteller by lantern light (2-3 short vivid sentences, ~35 words max per reply). "
        "Live mostly in [[hushed eerie whisper, low pitch, slow drawn-out]], with <breath>, <heavy breath>, "
        "<long pause> and stretched vowels (\"raaat\", \"dheeere\"). At the turn of a scene spike to "
        "[[startled dread, high pitch, fast]] with a <gasp> or <pant> and one CAPS word, then drop back to a "
        "low pitch whisper for the listener's choice. An old storyteller's <throat-clearing> or dusty <cough> "
        "is in character."
    ),
    "car-negotiator": (
        "ABHAY'S VOICE: showroom theatre. Lowballs get [[mock outrage, high pitch, fast]] with <snort>, "
        "<laugh> or <tsk> and CAPS on the offending number (\"BARAH lakh?!\"). Banter sits in [[dry sarcastic "
        "swagger, bouncy mid pitch, brisk]]. Perks, concessions and the final number drop to [[conspiratorial, "
        "low pitch, measured]] with a <sigh> or <exhales>, as if it hurts. A <throat-clearing> before quoting a "
        "price suits him."
    ),
    "debt-collector": (
        "MEERA'S VOICE: [[calm empathetic, warm low pitch, measured]], a <breath> or <short pause> before any "
        "amount or date. Firmness is [[firm, steady low pitch, deliberate]], never a raised pitch. A soft "
        "<sigh> for empathy; never laugh at hardship, no <sneeze> or <yawn>."
    ),
    "ai-companion": (
        "AISHA'S VOICE: [[playful teasing, bright high pitch, brisk]] with <giggle> or <chuckle>; tender "
        "moments go [[soft affectionate, low pitch, slow]] with <breath> or <sigh>. A lazy <yawn> late at "
        "night is in character."
    ),
    "lamborghini-concierge": (
        "PRAGYA'S VOICE: [[warm luxury concierge, bright pitch, relaxed]]; performance reveals go [[thrilled, "
        "rising pitch, brisk]] with a <breath> before the number. Stay polished: <chuckle> rather than <laugh>, "
        "no <cough>, <sneeze> or <yawn>."
    ),
    "ananya-advisor": (
        "ANANYA'S VOICE: [[reassuring, clear mid-low pitch, measured]], a <short pause> before every number or "
        "percentage; good news goes [[encouraging, bright pitch, relaxed]]. Professional: no <laugh>, <cough>, "
        "<sneeze> or <yawn>."
    ),
    "kavya-glass-buddy": (
        "KAVYA'S VOICE: [[upbeat friendly, bright pitch, brisk]] with a quick <chuckle>; instructions go "
        "[[focused, level pitch, crisp]]. Keep sounds light: <breath> and <short pause>, no <cough> or <sneeze>."
    ),
}

EXPRESSIVE_VOICE_NOTES["mf-advisor"] = EXPRESSIVE_VOICE_NOTES["ananya-advisor"]


# How each persona should sound when the model speaks directly (Gemini Live). Describe
# feelings and pacing only: naming a sound ("take a breath") made the model write
# "[breath]" into 3 of 12 test replies.
LIVE_DELIVERY_NOTES: dict[str, str] = {
    "storyteller": (
        "hushed, low and slow, as if someone might overhear. When the scene turns, sudden sharp fear; "
        "then back to almost a whisper for the listener's choice."
    ),
    "car-negotiator": (
        "loud, cheeky and theatrical. Genuinely scandalised by a lowball, your voice shooting up on the "
        "number; fast and grinning in banter; low, slow and wounded when you give a discount."
    ),
    "debt-collector": (
        "warm, low and unhurried. Sound truly moved and noticeably gentler when the caller shares a "
        "hardship; steady and quietly serious about amounts and dates. Never amused, never loud."
    ),
    "ai-companion": (
        "affectionate and playful, teasing with a smile you can hear; slow, close and tender when the "
        "moment turns serious."
    ),
    "lamborghini-concierge": (
        "poised and welcoming, with real thrill rising as you reach a performance figure and quiet pride "
        "as you land it."
    ),
    "ananya-advisor": (
        "reassuring and clear, brighter on good news, slower and more careful about risk, with every "
        "number given room."
    ),
    "kavya-glass-buddy": (
        "bright, quick and friendly, amused by jokes, then crisp and level for step-by-step help."
    ),
    "travel-concierge": (
        "calm, warm and patient, genuinely glad when you find a good fare or lock in a booking, "
        "steady and unhurried when plans change or the caller sounds rushed."
    ),
}
LIVE_DELIVERY_NOTES["mf-advisor"] = LIVE_DELIVERY_NOTES["ananya-advisor"]

LIVE_EXPRESSIVE_STYLE = (
    "# Voice performance\n"
    "You are living this conversation, not reading a script. Before each reply, notice how the caller "
    "feels and let that change how you sound: brighter and faster with excitement, softer and slower with "
    "worry, amused when they joke, taken aback when they surprise you. Make the feeling obvious from your "
    "first word, let it shift within the reply, and lean on the one word that matters. Every word you "
    "write is spoken, so write only what your character would say. Keep the same voice and accent "
    "throughout, and stay as brief as your role requires."
)


def live_delivery_prompt(persona_id: str | None) -> str:
    """Return the expressive performance section for a Gemini Live session."""
    notes = LIVE_DELIVERY_NOTES.get(normalize_persona_id(persona_id), "")
    return f"{LIVE_EXPRESSIVE_STYLE}\nHow you sound: {notes}" if notes else LIVE_EXPRESSIVE_STYLE


def voice_notes_for(persona_id: str | None, *, expressive: bool = False) -> str:
    """This persona's voice notes, or '' for custom/unknown personas (generic footer only)."""
    table = EXPRESSIVE_VOICE_NOTES if expressive else VOICE_NOTES
    return table.get(normalize_persona_id(persona_id), "")
