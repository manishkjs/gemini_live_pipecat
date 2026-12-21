"""Persona Prompt Cards & System Instructions Registry.

Houses the phase cards, monolithic instructions, and lean root instructions for
all personas across Gemini Live duplex and Cascade architectures.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from persona_identity import normalize_persona_id

from persona_prompt_cards.types import PhaseCard, format_phase_card, render_state_summary
from persona_prompt_cards.pragya_cards import (
    SupercarPhaseCard,
    PRAGYA_SUPERCAR_CARDS,
    get_pragya_phase_card,
    format_supercar_prompt_card,
    get_pragya_root_system_instruction,
    get_pragya_monolithic_system_instruction,
)
from persona_prompt_cards.ananya_cards import (
    AnanyaMFPhaseCard,
    ANANYA_MF_CARDS,
    get_ananya_phase_card,
    format_ananya_prompt_card,
    get_ananya_root_system_instruction,
    get_ananya_monolithic_system_instruction,
)
from persona_prompt_cards.kavya_cards import (
    KavyaGlassBuddyPhaseCard,
    KAVYA_GLASS_BUDDY_CARDS,
    get_kavya_phase_card,
    format_kavya_prompt_card,
    get_kavya_root_system_instruction,
    get_kavya_monolithic_system_instruction,
)
from persona_prompt_cards.tara_cards import (
    TaraTravelPhaseCard,
    TARA_TRAVEL_CARDS,
    get_tara_phase_card,
    format_tara_prompt_card,
    get_tara_root_system_instruction,
    get_tara_monolithic_system_instruction,
)
from persona_prompt_cards.airjet_cards import (
    AirJetPhaseCard,
    AIRJET_AIRWAYS_CARDS,
    AIRJET_CARD_BY_ID,
    get_airjet_phase_card,
    format_airjet_prompt_card,
    get_airjet_root_system_instruction,
    get_airjet_monolithic_system_instruction,
    get_airjet_cached_system_instruction,
)
from persona_prompt_cards.abhay_cards import (
    get_abhay_system_instruction,
    get_abhay_signature_instruction,
)
from persona_prompt_cards.meera_cards import (
    get_meera_system_instruction,
    get_meera_signature_instruction,
)
from persona_prompt_cards.kabir_cards import (
    get_kabir_system_instruction,
    get_kabir_signature_instruction,
)
from persona_prompt_cards.aisha_cards import (
    get_aisha_system_instruction,
    get_aisha_signature_instruction,
)

__all__ = [
    "PhaseCard",
    "format_phase_card",
    "render_state_summary",
    # Pragya
    "SupercarPhaseCard",
    "PRAGYA_SUPERCAR_CARDS",
    "get_pragya_phase_card",
    "format_supercar_prompt_card",
    "get_pragya_root_system_instruction",
    "get_pragya_monolithic_system_instruction",
    # Ananya
    "AnanyaMFPhaseCard",
    "ANANYA_MF_CARDS",
    "get_ananya_phase_card",
    "format_ananya_prompt_card",
    "get_ananya_root_system_instruction",
    "get_ananya_monolithic_system_instruction",
    # Kavya
    "KavyaGlassBuddyPhaseCard",
    "KAVYA_GLASS_BUDDY_CARDS",
    "get_kavya_phase_card",
    "format_kavya_prompt_card",
    "get_kavya_root_system_instruction",
    "get_kavya_monolithic_system_instruction",
    # Tara
    "TaraTravelPhaseCard",
    "TARA_TRAVEL_CARDS",
    "get_tara_phase_card",
    "format_tara_prompt_card",
    "get_tara_root_system_instruction",
    "get_tara_monolithic_system_instruction",
    # AirJet Airways
    "AirJetPhaseCard",
    "AIRJET_AIRWAYS_CARDS",
    "AIRJET_CARD_BY_ID",
    "get_airjet_phase_card",
    "format_airjet_prompt_card",
    "get_airjet_root_system_instruction",
    "get_airjet_monolithic_system_instruction",
    "get_airjet_cached_system_instruction",
    # Other personas
    "get_abhay_system_instruction",
    "get_abhay_signature_instruction",
    "get_meera_system_instruction",
    "get_meera_signature_instruction",
    "get_kabir_system_instruction",
    "get_kabir_signature_instruction",
    "get_aisha_system_instruction",
    "get_aisha_signature_instruction",
    # Unified API
    "get_persona_card",
    "get_persona_all_cards",
    "format_persona_prompt_card",
    "get_persona_system_instruction",
]


_PHASED = {
    "lamborghini-concierge": (PRAGYA_SUPERCAR_CARDS, get_pragya_phase_card, format_supercar_prompt_card,
               get_pragya_root_system_instruction, get_pragya_monolithic_system_instruction),
    "ananya-advisor": (ANANYA_MF_CARDS, get_ananya_phase_card, format_ananya_prompt_card,
              get_ananya_root_system_instruction, get_ananya_monolithic_system_instruction),
    "kavya-glass-buddy": (KAVYA_GLASS_BUDDY_CARDS, get_kavya_phase_card, format_kavya_prompt_card,
              get_kavya_root_system_instruction, get_kavya_monolithic_system_instruction),
    "travel-concierge": (TARA_TRAVEL_CARDS, get_tara_phase_card, format_tara_prompt_card,
              get_tara_root_system_instruction, get_tara_monolithic_system_instruction),
    "airjet-airways": (AIRJET_CARD_BY_ID, get_airjet_phase_card, format_airjet_prompt_card,
              get_airjet_root_system_instruction, get_airjet_monolithic_system_instruction),
}
_STATIC = {
    "car-negotiator": (get_abhay_system_instruction, get_abhay_signature_instruction),
    "debt-collector": (get_meera_system_instruction, get_meera_signature_instruction),
    "storyteller": (get_kabir_system_instruction, get_kabir_signature_instruction),
    "ai-companion": (get_aisha_system_instruction, get_aisha_signature_instruction),
}


def get_persona_card(persona_id: str, phase_id: str) -> Optional[PhaseCard]:
    entry = _PHASED.get(normalize_persona_id(persona_id))
    return entry[1](phase_id) if entry else None


def get_persona_all_cards(persona_id: str) -> Dict[str, PhaseCard]:
    entry = _PHASED.get(normalize_persona_id(persona_id))
    return dict(entry[0]) if entry else {}


def format_persona_prompt_card(persona_id: str, card: Any,
                               state: Optional[Mapping[str, Any]] = None, context: str = "") -> str:
    entry = _PHASED.get(normalize_persona_id(persona_id))
    return entry[2](card, context=context, state=state) if entry else format_phase_card(card, context=context)


def get_persona_system_instruction(persona_id: str, engine: str = "live", tone: str = "professional") -> Optional[str]:
    key = normalize_persona_id(persona_id)
    phased = _PHASED.get(key)
    if phased:
        return phased[4 if engine == "cascade" else 3]()
    static = _STATIC.get(key)
    return static[1 if tone == "signature" else 0]() if static else None


_LANGUAGE_NAMES = {
    "hi-IN": "Hindi", "en-IN": "Indian English", "en-US": "American English", "bn-IN": "Bengali",
    "te-IN": "Telugu", "mr-IN": "Marathi", "ta-IN": "Tamil", "gu-IN": "Gujarati",
    "kn-IN": "Kannada", "ml-IN": "Malayalam", "pa-IN": "Punjabi", "ur-IN": "Urdu",
    "es-ES": "Spanish", "fr-FR": "French", "de-DE": "German", "ja-JP": "Japanese",
}


# Appended to static persona presets; the studio appends the same sentence to custom prompts.
PRESET_LANGUAGE_RULE = (
    "Start in {language}. If the caller speaks a whole turn in another language, or asks for one, "
    "switch to it from your next sentence without announcing it, and stay there until they switch again."
)


def get_session_preset(persona_id: str, engine="live", tone="professional", language="en-US"):
    """One runtime/preview source. Custom instructions bypass preset resolution."""
    prompt = get_persona_system_instruction(persona_id, engine=engine, tone=tone)
    if prompt and normalize_persona_id(persona_id) in _STATIC:
        name = _LANGUAGE_NAMES.get(language)
        if not name:
            raise ValueError("Unsupported preset language")
        prompt += f" {PRESET_LANGUAGE_RULE.format(language=name)}"
    return prompt
