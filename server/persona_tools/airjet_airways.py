"""AirJet Airways airline customer-support backend: tools, zero-trust state, and mock engine.

Pairs with ``persona_prompt_cards/airjet_cards.py``:
* The 3 pre-call lookups (``fetch_customer_profile``, ``fetch_active_bookings``,
  ``fetch_loyalty_profile``) are server-side helpers run once before the call — never declared as
  in-call LLM tools.
* The 12 active in-call tools (``TOOL_NAMES``, sorted alphabetically) use deterministic,
  recursively sorted schemas for both ``wire_declarations()`` (``LiveToolSwapper`` /
  ``context_update``) and ``function_schemas()`` (Pipecat ``FunctionSchema``).
* All booking-scoped tools enforce a server-side zero-trust gate (``_require_verified_booking``).
  Pre-verification routing flags (international, partner-operated, premium product, special-service
  codes) are checked before surname verification or any data disclosure.
* ``verify_booking`` accepts an optional ``intent`` and returns single-language spoken
  ``spoken_text`` directly for all five specialist intents (``booking_status``, ``terminal_info``,
  ``flight_status``, ``refund_status``, and ``baggage_info``), auto-handling deterministic
  transfers, disruption notices, and WhatsApp fallbacks to save extra tool round trips.
* All handlers are synchronous and deterministic (zero ``sleep``).
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from persona_prompt_cards.airjet_cards import (
    AIRJET_CARD_BY_NUMBER,
    DEFAULT_AIRLINE_NAME,
    format_airjet_prompt_card,
    format_pre_call_tail_context,
)

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_SCENARIO = "single_booking"
PHONETIC_THRESHOLD = 0.80
MAX_PNR_ATTEMPTS = 2
MAX_SURNAME_ATTEMPTS = 2

INTENT_NAMES: Tuple[str, ...] = (
    "baggage_info",
    "booking_status",
    "flight_status",
    "refund_status",
    "terminal_info",
    "triage",
)

SPECIALIST_INTENTS: Tuple[str, ...] = (
    "baggage_info",
    "booking_status",
    "flight_status",
    "refund_status",
    "terminal_info",
)

#: All 12 active in-call tool names, sorted alphabetically for deterministic prefix caching.
TOOL_NAMES: Tuple[str, ...] = (
    "end_call",
    "get_baggage_allowance",
    "get_booking",
    "get_flight_status",
    "get_refund_status",
    "search_policy_kb",
    "send_disruption_notice",
    "send_selfserve_link",
    "send_whatsapp_reference_request",
    "set_intent",
    "transfer_to_human",
    "verify_booking",
)

#: Booking-scoped tools that must never be exposed on verification-locked cards.
PRIVILEGED_BOOKING_TOOLS: frozenset[str] = frozenset(
    {
        "get_baggage_allowance",
        "get_booking",
        "get_refund_status",
        "send_disruption_notice",
    }
)

#: Minimal toolset per card (1..8) for 3.8 Live ``context_update``.
#: Cards 1 (triage), 2 (verify), and 8 (wrap-up) are verification-locked and never expose
#: privileged booking tools. For strict per-card zero-trust on mixed cards (3, 4, 7) when the
#: caller is not yet verified, call ``tools_for_card(card, is_verified=...)`` (or
#: ``engine.active_tools()``).
TOOL_GROUP_BY_CARD: Dict[int, Tuple[str, ...]] = {
    1: ("end_call", "search_policy_kb", "send_selfserve_link", "set_intent", "transfer_to_human"),
    2: (
        "end_call",
        "send_whatsapp_reference_request",
        "set_intent",
        "transfer_to_human",
        "verify_booking",
    ),
    3: (
        "end_call",
        "get_flight_status",
        "send_disruption_notice",
        "send_whatsapp_reference_request",
        "set_intent",
        "transfer_to_human",
        "verify_booking",
    ),
    4: (
        "end_call",
        "get_booking",
        "get_flight_status",
        "send_whatsapp_reference_request",
        "set_intent",
        "transfer_to_human",
        "verify_booking",
    ),
    5: ("end_call", "get_booking", "send_selfserve_link", "set_intent", "transfer_to_human"),
    6: (
        "end_call",
        "get_refund_status",
        "send_disruption_notice",
        "set_intent",
        "transfer_to_human",
    ),
    7: (
        "end_call",
        "get_baggage_allowance",
        "search_policy_kb",
        "send_whatsapp_reference_request",
        "set_intent",
        "transfer_to_human",
        "verify_booking",
    ),
    8: ("end_call", "send_selfserve_link", "set_intent", "transfer_to_human"),
}


def tools_for_card(card: int, *, is_verified: bool = False) -> Tuple[str, ...]:
    """Return the verification-aware, sorted tool tuple for ``card`` (1..8).

    When ``is_verified`` is ``False``, strips every tool in ``PRIVILEGED_BOOKING_TOOLS`` so the
    model cannot even see booking-scoped tools before verification succeeds. When ``True``,
    strips ``verify_booking`` and ``send_whatsapp_reference_request`` to save schema tokens.
    """
    base = TOOL_GROUP_BY_CARD.get(card, TOOL_GROUP_BY_CARD[1])
    if is_verified:
        return tuple(
            n for n in base if n not in ("verify_booking", "send_whatsapp_reference_request")
        )
    return tuple(n for n in base if n not in PRIVILEGED_BOOKING_TOOLS)


#: Consolidated 7-tool static set for caching Live models (``gemini-live-1`` / ``4-live``).
#: Drops ``get_booking``, ``get_refund_status``, ``get_baggage_allowance``,
#: ``send_whatsapp_reference_request``, and ``send_disruption_notice`` because
#: ``verify_booking`` and verified ``set_intent`` inline all of them in 1 hop.
LIVE_CACHED_TOOL_NAMES: Tuple[str, ...] = (
    "end_call",
    "get_flight_status",
    "search_policy_kb",
    "send_selfserve_link",
    "set_intent",
    "transfer_to_human",
    "verify_booking",
)


def micro_tools_for_state(
    intent: str,
    *,
    is_verified: bool = False,
    want_selfserve: bool = False,
    want_policy: bool = False,
) -> Tuple[str, ...]:
    """Return the minimal sorted tool tuple for externally orchestrated ``gemini-3.8-live``.

    Before verification, omits ``set_intent``, ``end_call``, and every privileged tool; after
    verification, uses ``set_intent`` as the single-hop lookup for all 5 specialist intents.
    """
    clean = (intent or "triage").strip().lower()
    if is_verified:
        tools = ["end_call", "search_policy_kb", "set_intent", "transfer_to_human"]
    elif clean in ("booking_status", "refund_status"):
        tools = ["transfer_to_human", "verify_booking"]
    elif clean in ("flight_status", "terminal_info"):
        tools = ["get_flight_status", "transfer_to_human", "verify_booking"]
    elif clean == "baggage_info":
        tools = ["search_policy_kb", "transfer_to_human", "verify_booking"]
    elif clean == "policy":
        tools = ["search_policy_kb", "transfer_to_human"]
    else:
        tools = ["get_flight_status", "search_policy_kb", "transfer_to_human", "verify_booking"]
    if want_policy and "search_policy_kb" not in tools:
        tools.append("search_policy_kb")
    if want_selfserve and "send_selfserve_link" not in tools:
        tools.append("send_selfserve_link")
    if not is_verified:
        tools = [n for n in tools if n not in PRIVILEGED_BOOKING_TOOLS]
    return tuple(sorted(set(tools)))


_INTENT_REFUND_RE = re.compile(
    r"\b(refund|refunds|cancellation|money back|reimburse)\b|रिफंड|रद्द|कैंसिल|पैसा वापस"
)
_INTENT_BAGGAGE_RE = re.compile(
    r"\b(baggage|luggage|bag|bags|suitcase|kilo|kg|weight|cabin bag|check[- ]?in bag)\b|बैग|बैगेज|सामान|वजन"
)
_INTENT_TERMINAL_RE = re.compile(r"\b(terminal|terminals|gate)\b|टर्मिनल|गेट")
_INTENT_FLIGHT_RE = re.compile(
    r"\b(flight status|on time|delayed|delay|departure|arrival|depart|arrive|status of (?:my )?flight)\b"
    r"|फ़्लाइट स्टेटस|फ्लाइट स्टेटस|उड़ान|ले[टट]|देरी|समय"
)
_INTENT_POLICY_RE = re.compile(
    r"\b(visa|passport|power bank|liquid|liquids|allowed|prohibited|restricted|pet|policy|rules|check[- ]?in time|carry on|id proof)\b"
    r"|वीज़ा|पावर बैंक|अनुमति|नियम|पॉलिसी"
)
_INTENT_BOOKING_RE = re.compile(
    r"\b(booking status|booking|pnr|ticket|confirm|confirmed|reservation|itinerary)\b|बुकिंग|पीएनआर|टिकट|कन्फर्म"
)
_SELFSERVE_RE = re.compile(
    r"\b(link|sms|whatsapp|send me|text me|message me)\b|लिंक|मैसेज|व्हाट्सऐप"
)


def classify_intent_hint(text: str) -> Optional[str]:
    """Deterministic EN/HI/Hinglish intent router for zero-tool-hop external orchestration."""
    low = (text or "").strip().lower()
    if not low:
        return None
    if _INTENT_REFUND_RE.search(low):
        return "refund_status"
    if _INTENT_BAGGAGE_RE.search(low):
        return "baggage_info"
    if _INTENT_TERMINAL_RE.search(low):
        return "terminal_info"
    if _INTENT_FLIGHT_RE.search(low):
        return "flight_status"
    if _INTENT_POLICY_RE.search(low):
        return "policy"
    if _INTENT_BOOKING_RE.search(low):
        return "booking_status"
    return None


def wants_selfserve_link(text: str) -> bool:
    """Return True when the utterance asks for an SMS/WhatsApp self-service link."""
    return bool(_SELFSERVE_RE.search((text or "").strip().lower()))


def wants_policy_kb(text: str) -> bool:
    """Return True when the utterance is a general airline policy question."""
    return classify_intent_hint(text) == "policy"


# ---------------------------------------------------------------------------
# Tool declarations (canonical wire form: camelCase, uppercase schema types)
# ---------------------------------------------------------------------------

_LANG_PROP: Dict[str, Any] = {
    "description": "Active language ('en' or 'hi').",
    "enum": ["en", "hi"],
    "type": "STRING",
}

_RAW_TOOL_DECLARATIONS: List[Dict[str, Any]] = [
    {
        "description": (
            "Terminal action: logs the call outcome and ends the call after goodbye. "
            "Invoke only after the caller confirms they need nothing else."
        ),
        "name": "end_call",
        "parameters": {
            "properties": {
                "farewell_text": {
                    "description": "Optional brief goodbye line.",
                    "type": "STRING",
                },
                "reason": {
                    "description": "Short outcome summary.",
                    "type": "STRING",
                },
            },
            "required": ["reason"],
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Fetches checked and cabin baggage weight allowance for a verified booking. "
            "Invoke only after verification."
        ),
        "name": "get_baggage_allowance",
        "parameters": {
            "properties": {
                "booking_reference": {
                    "description": "Verified 6-character PNR.",
                    "type": "STRING",
                },
                "language": _LANG_PROP,
            },
            "required": ["booking_reference"],
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Fetches verified booking or terminal summary as verbatim spoken_text. "
            "Invoke only after verification."
        ),
        "name": "get_booking",
        "parameters": {
            "properties": {
                "booking_reference": {
                    "description": "Verified 6-character PNR.",
                    "type": "STRING",
                },
                "language": _LANG_PROP,
            },
            "required": ["booking_reference"],
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Checks disruption eligibility (for verified PNRs) and returns live flight or "
            "terminal status as verbatim spoken_text. Invoke with flight_number (no verification) "
            "or a verified booking_reference."
        ),
        "name": "get_flight_status",
        "parameters": {
            "properties": {
                "booking_reference": {
                    "description": "Verified 6-character PNR (returns all segments).",
                    "type": "STRING",
                },
                "flight_number": {
                    "description": "Flight number (e.g. 'AJ-101').",
                    "type": "STRING",
                },
                "language": _LANG_PROP,
            },
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Checks disruption eligibility first, then returns verified refund status as verbatim "
            "spoken_text. Invoke only after verification."
        ),
        "name": "get_refund_status",
        "parameters": {
            "properties": {
                "booking_reference": {
                    "description": "Verified 6-character PNR.",
                    "type": "STRING",
                },
                "language": _LANG_PROP,
            },
            "required": ["booking_reference"],
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Searches the airline policy KB for allowed/restricted items, standard allowances, "
            "visa/ID, and check-in rules. Returns matching excerpts or found=false."
        ),
        "name": "search_policy_kb",
        "parameters": {
            "properties": {
                "question": {
                    "description": "Short English policy query.",
                    "type": "STRING",
                },
                "travel_type": {
                    "description": "Trip type when known.",
                    "enum": ["domestic", "general", "international"],
                    "type": "STRING",
                },
            },
            "required": ["question"],
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Sends SMS/WhatsApp disruption and alternate flight details to the caller's "
            "registered mobile. Invoke immediately when disruption_eligible is true, right "
            "before transfer_to_human."
        ),
        "name": "send_disruption_notice",
        "parameters": {
            "properties": {
                "booking_reference": {
                    "description": "Verified 6-character PNR.",
                    "type": "STRING",
                },
                "flight_number": {
                    "description": "Disrupted flight number.",
                    "type": "STRING",
                },
            },
            "required": ["booking_reference", "flight_number"],
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Sends an SMS/WhatsApp self-service link (e.g. web check-in, manage booking, flight "
            "status, or policy) to the caller's registered mobile."
        ),
        "name": "send_selfserve_link",
        "parameters": {
            "properties": {
                "flight_number": {
                    "description": "Optional flight number.",
                    "type": "STRING",
                },
                "intent": {
                    "description": "Self-service link topic.",
                    "type": "STRING",
                },
            },
            "required": ["intent"],
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Sends a WhatsApp prompt asking the caller for their PNR. NOTE: verify_booking "
            "already auto-sends WhatsApp on the 2nd failed PNR (whatsapp_sent=true); only "
            "invoke this if verify_booking did not already send it."
        ),
        "name": "send_whatsapp_reference_request",
        "parameters": {
            "properties": {
                "reason": {
                    "description": "Brief fallback reason.",
                    "type": "STRING",
                },
            },
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Switches the active intent playbook and toolset. When the caller is already verified, "
            "immediately returns verbatim spoken_text for the requested intent in one call."
        ),
        "name": "set_intent",
        "parameters": {
            "properties": {
                "booking_reference": {
                    "description": "Optional alternate 6-char PNR on the same surname.",
                    "type": "STRING",
                },
                "intent": {
                    "description": "Target intent.",
                    "enum": list(INTENT_NAMES),
                    "type": "STRING",
                },
                "language": _LANG_PROP,
                "queued_intents": {
                    "description": "Additional intents mentioned in the same utterance.",
                    "items": {
                        "enum": list(SPECIALIST_INTENTS),
                        "type": "STRING",
                    },
                    "type": "ARRAY",
                },
            },
            "required": ["intent"],
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Terminal action: transfers the caller to a human specialist queue. Invoke "
            "immediately whenever a mandatory transfer trigger fires."
        ),
        "name": "transfer_to_human",
        "parameters": {
            "properties": {
                "booking_reference": {
                    "description": "Optional verified 6-character PNR.",
                    "type": "STRING",
                },
                "intent": {
                    "description": "Optional active intent.",
                    "type": "STRING",
                },
                "language": _LANG_PROP,
                "reason": {
                    "description": "Mandatory transfer reason.",
                    "type": "STRING",
                },
            },
            "required": ["reason"],
            "type": "OBJECT",
        },
    },
    {
        "description": (
            "Verifies a confirmed 6-character PNR and passenger surname (80% phonetic match), "
            "checking pre-verification routing flags first. Optionally accepts intent and returns "
            "verbatim spoken_text directly for booking_status, terminal_info, flight_status, "
            "refund_status, and baggage_info (and auto-handles routing/disruption transfers and "
            "WhatsApp fallback)."
        ),
        "name": "verify_booking",
        "parameters": {
            "properties": {
                "booking_reference": {
                    "description": "Confirmed 6-character PNR.",
                    "type": "STRING",
                },
                "intent": {
                    "description": "Optional target specialist intent.",
                    "enum": list(SPECIALIST_INTENTS),
                    "type": "STRING",
                },
                "language": _LANG_PROP,
                "spoken_surname": {
                    "description": "Passenger last name.",
                    "type": "STRING",
                },
            },
            "required": ["booking_reference", "spoken_surname"],
            "type": "OBJECT",
        },
    },
]


def _canonicalize_wire(node: Any) -> Any:
    """Recursively sort dict keys, ``required`` arrays, and ``enum`` arrays for wire stability."""
    if isinstance(node, dict):
        out: Dict[str, Any] = {}
        for key in sorted(node.keys()):
            val = node[key]
            if key == "required" and isinstance(val, list):
                out[key] = sorted(str(x) for x in val)
            elif key == "enum" and isinstance(val, list):
                out[key] = sorted(val, key=str)
            elif key == "type" and isinstance(val, str):
                out[key] = val.upper()
            else:
                out[key] = _canonicalize_wire(val)
        return out
    if isinstance(node, list):
        return [_canonicalize_wire(item) for item in node]
    return node


def _to_json_schema(node: Any) -> Any:
    """Recursively convert uppercase wire schema types to lowercase JSON-schema types."""
    if isinstance(node, dict):
        out: Dict[str, Any] = {}
        for key in sorted(node.keys()):
            val = node[key]
            if key == "type" and isinstance(val, str):
                out[key] = val.lower()
            elif key == "required" and isinstance(val, list):
                out[key] = sorted(str(x) for x in val)
            elif key == "enum" and isinstance(val, list):
                out[key] = sorted(val, key=str)
            else:
                out[key] = _to_json_schema(val)
        return out
    if isinstance(node, list):
        return [_to_json_schema(item) for item in node]
    return node


_WIRE_BY_NAME: Dict[str, Dict[str, Any]] = {
    d["name"]: _canonicalize_wire(d) for d in _RAW_TOOL_DECLARATIONS
}


_TERSE_TOOL_DESCRIPTIONS: Dict[str, str] = {
    "end_call": "End call after caller confirms done.",
    "get_baggage_allowance": "Verified booking baggage allowance.",
    "get_booking": "Verified booking details.",
    "get_flight_status": "Live flight status by flight_number (or verified PNR).",
    "get_refund_status": "Verified booking refund status.",
    "search_policy_kb": "Search airline policy KB.",
    "send_disruption_notice": "Send disruption notice (if not auto-sent).",
    "send_selfserve_link": "Send SMS/WhatsApp self-serve link.",
    "send_whatsapp_reference_request": "Send WhatsApp PNR prompt (if not auto-sent).",
    "set_intent": "Switch intent; if verified, returns answer directly.",
    "transfer_to_human": "Transfer caller to human specialist.",
    "verify_booking": "Verify 6-char PNR + surname; pass intent to return answer directly.",
}

_TERSE_PROP_DESCRIPTIONS: Dict[str, str] = {
    "booking_reference": "6-char PNR.",
    "farewell_text": "Goodbye line.",
    "flight_number": "Flight code.",
    "intent": "Topic/intent.",
    "language": "en or hi.",
    "question": "Short English query.",
    "queued_intents": "Extra intents.",
    "reason": "Short reason.",
    "spoken_surname": "Last name.",
    "travel_type": "domestic/international.",
}


def wire_declaration(name: str, *, terse: bool = False) -> Dict[str, Any]:
    """Return a deep-copied, recursively sorted wire declaration for ``name``."""
    if name not in _WIRE_BY_NAME:
        raise KeyError(f"Unknown AirJet tool '{name}'.")
    decl = _canonicalize_wire(_WIRE_BY_NAME[name])
    if terse:
        decl["description"] = _TERSE_TOOL_DESCRIPTIONS.get(name, decl["description"])
        props = (decl.get("parameters") or {}).get("properties") or {}
        for pname, pspec in props.items():
            if isinstance(pspec, dict) and pname in _TERSE_PROP_DESCRIPTIONS:
                pspec["description"] = _TERSE_PROP_DESCRIPTIONS[pname]
        decl = _canonicalize_wire(decl)
    return decl


def wire_declarations(
    names: Optional[Sequence[str]] = None,
    *,
    terse: bool = False,
) -> List[Dict[str, Any]]:
    """Return canonical camelCase wire dicts in alphabetical ``TOOL_NAMES`` order."""
    wanted = set(TOOL_NAMES if names is None else names)
    return [wire_declaration(name, terse=terse) for name in TOOL_NAMES if name in wanted]


def function_schemas(
    names: Optional[Sequence[str]] = None,
    *,
    terse: bool = False,
) -> List[Any]:
    """Return Pipecat ``FunctionSchema`` objects with sorted ``properties`` and ``required``."""
    try:
        from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
    except ImportError:  # pragma: no cover - legacy Pipecat <1.14 path
        from pipecat.adapters.schemas.function_schema import FunctionSchema  # type: ignore[no-redef]

    wanted = set(TOOL_NAMES if names is None else names)
    schemas: List[Any] = []
    for name in TOOL_NAMES:
        if name not in wanted:
            continue
        decl = wire_declaration(name, terse=terse)
        params = _to_json_schema(decl.get("parameters") or {})
        schemas.append(
            FunctionSchema(
                name=name,
                description=decl["description"],
                properties=params.get("properties", {}),
                required=sorted(params.get("required", [])),
            )
        )
    return schemas


# ---------------------------------------------------------------------------
# Pre-call context & server-side parallel lookup helpers (NOT LLM tools)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AirJetPreCallContext:
    """Results of the 3 server-side pre-call lookups plus telephony flags.

    Private fields (last_name, member_id, account_id, masked_mobile, booking references,
    flight numbers) stay on the server for verification and post-call CRM logging — never
    serialized into unverified prompts.
    """

    airline_name: str
    scenario: str
    current_date_ist: str
    current_time_ist: str
    telephony_flag: str  # "none" | "vip" | "known_disruption" | "repeat_caller" | "escalation_risk"
    customer_profile: Dict[str, Any]
    active_bookings: List[Dict[str, Any]]
    loyalty_profile: Optional[Dict[str, Any]]

    def to_safe_summary(self) -> Dict[str, Any]:
        """Return only non-secret pre-call fields safe for tail-context injection."""
        return {
            "airline_name": self.airline_name,
            "current_date_ist": self.current_date_ist,
            "first_name": self.customer_profile.get("first_name", ""),
            "preferred_language": self.customer_profile.get("preferred_language", "English"),
            "loyalty_tier": self.loyalty_profile["tier"] if self.loyalty_profile else None,
            "telephony_flag": self.telephony_flag,
            "active_booking_count": len(self.active_bookings),
        }


def _split_name(caller_name: Optional[str], default_first: str, default_last: str) -> Tuple[str, str]:
    override = (caller_name or "").strip()
    if not override:
        return default_first, default_last
    parts = override.split(None, 1)
    return parts[0], (parts[1] if len(parts) > 1 else default_last)


def _human_date(now: datetime, days: int = 0) -> str:
    return (now + timedelta(days=days)).strftime("%d %B %Y")


def _normalize_scenario(scenario: Optional[str]) -> str:
    key = (scenario or DEFAULT_SCENARIO).strip().lower()
    if key in ("single_booking", "connecting_booking", "disrupted_flight", "no_booking", "vip_caller"):
        return key
    return DEFAULT_SCENARIO


_SCENARIO_TELEPHONY_FLAG: Dict[str, str] = {
    "single_booking": "none",
    "connecting_booking": "none",
    "disrupted_flight": "known_disruption",
    "no_booking": "none",
    "vip_caller": "vip",
}


def fetch_customer_profile(
    scenario: str = DEFAULT_SCENARIO,
    *,
    caller_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Server-side pre-call lookup #1: customer profile (NOT registered as an LLM tool)."""
    key = _normalize_scenario(scenario)
    profiles = {
        "connecting_booking": ("Priya", "Nair", "ACC-749201", "+91 ••••••4820"),
        "disrupted_flight": ("Rohan", "Kulkarni", "ACC-318455", "+91 ••••••7319"),
        "no_booking": ("Neha", "Kapoor", "ACC-501928", "+91 ••••••2190"),
        "vip_caller": ("Vikram", "Singhania", "ACC-009128", "+91 ••••••9001"),
        "single_booking": ("Aarav", "Mehta", "ACC-882410", "+91 ••••••6412"),
    }
    def_first, def_last, acc_id, masked = profiles[key]
    first, last = _split_name(caller_name, def_first, def_last)
    return {
        "first_name": first,
        "last_name": last,
        "preferred_language": "English",
        "account_id": acc_id,
        "masked_mobile": masked,
    }


def fetch_active_bookings(
    scenario: str = DEFAULT_SCENARIO,
    *,
    caller_name: Optional[str] = None,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Server-side pre-call lookup #2: active bookings (NOT registered as an LLM tool)."""
    key = _normalize_scenario(scenario)
    ts = now.astimezone(IST) if now else datetime.now(IST)
    today_human = _human_date(ts, 0)
    profile = fetch_customer_profile(key, caller_name=caller_name)
    full_name = f"{profile['first_name']} {profile['last_name']}"

    if key == "connecting_booking":
        return [
            {
                "booking_reference": "R4N8KP",
                "flight_numbers": ["AJ-210", "AJ-518", "AJ-519"],
                "passenger_names": [full_name],
                "route": "Mumbai -> Delhi -> Chandigarh (Round Trip)",
                "travel_date": today_human,
                "status": "Confirmed",
            },
            {
                "booking_reference": "M9T3VX",
                "flight_numbers": ["AJ-614"],
                "passenger_names": [full_name],
                "route": "Mumbai -> Goa",
                "travel_date": _human_date(ts, -4),
                "status": "Cancelled (Refund Processed)",
            },
        ]
    if key == "disrupted_flight":
        return [
            {
                "booking_reference": "D6W9PL",
                "flight_numbers": ["AJ-305"],
                "passenger_names": [full_name],
                "route": "Delhi -> Mumbai",
                "travel_date": today_human,
                "status": "Disrupted (Cancelled · Alternate AJ-309)",
            }
        ]
    if key == "no_booking":
        return []
    if key == "vip_caller":
        return [
            {
                "booking_reference": "V2P6HJ",
                "flight_numbers": ["AJ-801"],
                "passenger_names": [full_name],
                "route": "Delhi -> Dubai (International Business)",
                "travel_date": _human_date(ts, 1),
                "status": "Confirmed",
            }
        ]
    return [
        {
            "booking_reference": "K7M2QD",
            "flight_numbers": ["AJ-402"],
            "passenger_names": [full_name],
            "route": "Delhi -> Bengaluru",
            "travel_date": today_human,
            "status": "Confirmed",
        }
    ]


def fetch_loyalty_profile(
    scenario: str = DEFAULT_SCENARIO,
    *,
    caller_name: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Server-side pre-call lookup #3: loyalty profile (NOT registered as an LLM tool)."""
    key = _normalize_scenario(scenario)
    tiers = {
        "connecting_booking": ("Silver", "AJ-441092"),
        "disrupted_flight": ("Blue", "AJ-192044"),
        "vip_caller": ("Platinum", "AJ-009128"),
        "single_booking": ("Gold", "AJ-882410"),
    }
    entry = tiers.get(key)
    if entry is None:
        return None
    profile = fetch_customer_profile(key, caller_name=caller_name)
    return {
        "name": f"{profile['first_name']} {profile['last_name']}",
        "tier": entry[0],
        "member_id": entry[1],
    }


def build_pre_call_context(
    scenario: str = DEFAULT_SCENARIO,
    *,
    caller_name: Optional[str] = None,
    airline_name: str = DEFAULT_AIRLINE_NAME,
    now: Optional[datetime] = None,
) -> AirJetPreCallContext:
    """Assemble the 3 simulated pre-call lookups into an immutable ``AirJetPreCallContext``."""
    key = _normalize_scenario(scenario)
    ts = now.astimezone(IST) if now else datetime.now(IST)
    brand = (airline_name or DEFAULT_AIRLINE_NAME).strip() or DEFAULT_AIRLINE_NAME
    return AirJetPreCallContext(
        airline_name=brand,
        scenario=key,
        current_date_ist=ts.strftime("%Y-%m-%d"),
        current_time_ist=ts.strftime("%H:%M IST"),
        telephony_flag=_SCENARIO_TELEPHONY_FLAG[key],
        customer_profile=fetch_customer_profile(key, caller_name=caller_name),
        active_bookings=fetch_active_bookings(key, caller_name=caller_name, now=ts),
        loyalty_profile=fetch_loyalty_profile(key, caller_name=caller_name),
    )


# ---------------------------------------------------------------------------
# Session state (zero-trust snapshot)
# ---------------------------------------------------------------------------

@dataclass
class AirJetSessionState:
    """Mutable live session state; ``snapshot()`` never exposes unverified secrets."""

    active_intent: str = "triage"
    active_card: int = 1
    language: str = "en"
    queued_intents: List[str] = field(default_factory=list)
    completed_intents: List[str] = field(default_factory=list)
    is_verified: bool = False
    verified_booking_ref: Optional[str] = None
    verified_passenger_name: Optional[str] = None
    verified_surname: Optional[str] = None
    failed_pnr_attempts: int = 0
    failed_surname_attempts: int = 0
    last_verification_note: Optional[str] = None
    whatsapp_fallback_sent: bool = False
    disruption_found: bool = False
    disruption_notice_sent: bool = False
    transferred: bool = False
    transfer_reason: Optional[str] = None
    transfer_queue: Optional[str] = None
    call_ended: bool = False
    call_outcome: Optional[str] = None

    def snapshot(self, pre_call_ctx: Optional[AirJetPreCallContext] = None) -> Dict[str, Any]:
        """Return a safe, compact dict for prompt-card rendering (zero unverified secrets)."""
        snap: Dict[str, Any] = {
            "intent": self.active_intent,
            "card": self.active_card,
            "language": self.language,
            "is_verified": self.is_verified,
            "queued_intents": list(self.queued_intents),
            "completed_intents": list(self.completed_intents),
            "failed_pnr_attempts": self.failed_pnr_attempts,
            "failed_surname_attempts": self.failed_surname_attempts,
            "whatsapp_fallback_sent": self.whatsapp_fallback_sent,
            "disruption_found": self.disruption_found,
            "transferred": self.transferred,
            "call_ended": self.call_ended,
        }
        if self.is_verified:
            snap["verified_booking_ref"] = self.verified_booking_ref
            snap["verified_passenger_name"] = self.verified_passenger_name
        if pre_call_ctx is not None:
            snap["caller_first_name"] = pre_call_ctx.customer_profile.get("first_name")
            snap["loyalty_tier"] = (
                pre_call_ctx.loyalty_profile["tier"] if pre_call_ctx.loyalty_profile else None
            )
            snap["telephony_flag"] = pre_call_ctx.telephony_flag
            snap["active_booking_count"] = len(pre_call_ctx.active_bookings)
        return snap

    def one_line(self) -> str:
        """Compact single-line status string attached as ``call_state`` on tool responses."""
        parts = [f"intent={self.active_intent}", f"card={self.active_card}", f"lang={self.language}"]
        if self.is_verified and self.verified_booking_ref:
            parts.append(f"verified={self.verified_booking_ref}")
        else:
            parts.append("verified=false")
        if self.queued_intents:
            parts.append(f"queued={','.join(self.queued_intents)}")
        if self.disruption_found:
            parts.append("disruption=true")
        if self.transferred:
            parts.append("transferred=true")
        elif self.call_ended:
            parts.append("ended=true")
        return " | ".join(parts)


# ---------------------------------------------------------------------------
# Spoken formatters, NATO mapping, phonetic matching, and policy KB
# ---------------------------------------------------------------------------

_NATO_MAP: Dict[str, str] = {
    "A": "Alpha", "B": "Bravo", "C": "Charlie", "D": "Delta", "E": "Echo",
    "F": "Foxtrot", "G": "Golf", "H": "Hotel", "I": "India", "J": "Juliett",
    "K": "Kilo", "L": "Lima", "M": "Mike", "N": "November", "O": "Oscar",
    "P": "Papa", "Q": "Quebec", "R": "Romeo", "S": "Sierra", "T": "Tango",
    "U": "Uniform", "V": "Victor", "W": "Whiskey", "X": "X-ray", "Y": "Yankee",
    "Z": "Zulu",
}

_AIRLINE_POLICY_KB: List[Dict[str, Any]] = [
    {
        "id": "KB-BAG-ITEMS",
        "travel_type": "general",
        "keywords": [
            "power bank", "battery", "lithium", "liquid", "liquids", "laptop", "knife",
            "scissors", "lighter", "vape", "e-cigarette", "items", "restricted", "prohibited",
            "carry", "cabin", "allowed", "medicine", "perfume",
        ],
        "answer": (
            "Power banks and spare lithium batteries (up to 100 Wh) are allowed ONLY in cabin hand "
            "baggage — never in checked bags. Liquids, gels, and aerosols in cabin baggage must be "
            "in containers of 100 ml or less inside one clear 1-litre zip bag. Sharp items like "
            "scissors or knives are permitted only in checked baggage, while e-cigarettes, vapes, "
            "and loose lighters are prohibited in both cabin and checked baggage on flights in India."
        ),
    },
    {
        "id": "KB-BAG-DOMESTIC",
        "travel_type": "domestic",
        "keywords": [
            "domestic", "allowance", "weight", "kg", "kilo", "baggage", "luggage", "checked",
            "cabin", "hand", "how much", "excess",
        ],
        "answer": (
            "For standard domestic Economy tickets, the free allowance is 15 kg checked baggage "
            "(1 piece) plus 7 kg cabin hand baggage (up to 55 x 35 x 25 cm) and one small personal "
            "item such as a laptop bag or handbag. Business class domestic tickets include 25 kg "
            "checked baggage and 7 kg cabin baggage."
        ),
    },
    {
        "id": "KB-BAG-INTL",
        "travel_type": "international",
        "keywords": [
            "international", "allowance", "weight", "kg", "kilo", "baggage", "luggage", "checked",
            "cabin", "hand", "how much", "dubai", "singapore", "abroad",
        ],
        "answer": (
            "For standard international Economy tickets, the free allowance is 30 kg checked "
            "baggage plus 7 kg cabin hand baggage. International Business tickets include 40 kg "
            "checked baggage and two 7 kg cabin bags. Excess baggage can be pre-booked online at "
            "discounted rates."
        ),
    },
    {
        "id": "KB-VISA-ID",
        "travel_type": "general",
        "keywords": [
            "visa", "passport", "id", "identity", "aadhaar", "pan", "digiyatra", "document",
            "documents", "driving", "voter",
        ],
        "answer": (
            "For domestic flights, passengers must carry a valid government-issued photo ID such "
            "as Aadhaar, Passport, PAN card, Voter ID, or Driving Licence (digital copies via "
            "DigiLocker or DigiYatra are accepted). For international flights, a valid passport "
            "with at least 6 months remaining validity and the destination country's visa or entry "
            "permit are mandatory."
        ),
    },
    {
        "id": "KB-CHECKIN",
        "travel_type": "general",
        "keywords": [
            "check-in", "checkin", "web check", "boarding", "gate", "counter", "bag drop",
            "early", "airport", "arrive", "close",
        ],
        "answer": (
            "Web check-in opens 48 hours and closes 60 minutes before scheduled departure. "
            "Airport check-in and bag-drop counters close 60 minutes prior for domestic flights "
            "and 75 minutes prior for international flights. Boarding gates close strictly "
            "30 minutes before departure."
        ),
    },
]


def pnr_to_nato(pnr: str) -> str:
    """Convert an alphanumeric PNR into NATO words and spoken digits."""
    tokens: List[str] = []
    for ch in (pnr or "").upper():
        if ch in _NATO_MAP:
            tokens.append(_NATO_MAP[ch])
        elif ch.isdigit():
            tokens.append(ch)
    return ", ".join(tokens)


def _format_booking_status_templates(booking: Mapping[str, Any]) -> Tuple[str, str]:
    """Spoken Booking Status sentences (English & Hindi)."""
    nato_ref = pnr_to_nato(booking["booking_reference"])
    name = booking["passengers"][0] if booking.get("passengers") else "the passenger"
    status = booking["status"]
    j = booking["journey_summary"]
    origin, dest, date, dep_time = j["origin"], j["destination"], j["date"], j.get("time")

    time_en = f" at {dep_time}" if dep_time else ""
    en = (
        f"Your booking {nato_ref}, in the name of {name}, is {status}. "
        f"You are travelling from {origin} to {dest} on {date}{time_en}."
    )
    time_hi = f"{dep_time} बजे " if dep_time else ""
    hi = (
        f"आपकी बुकिंग {nato_ref}, {name} के नाम पर, {status} है। "
        f"आप {date} को {time_hi}{origin} से {dest} की यात्रा कर रहे हैं।"
    )
    return en, hi


def _segment_prefix(
    seg_pos: int,
    total_segs: int,
    journey: Optional[str],
    prev_journey: Optional[str],
    has_multi_journey: bool,
) -> Tuple[str, str]:
    """Connecting & round-trip prefixes without restarting segment labels."""
    en_parts: List[str] = []
    hi_parts: List[str] = []
    if has_multi_journey and journey != prev_journey:
        if journey == "onward":
            en_parts.append("For your onward journey —")
            hi_parts.append("आपकी जाने की यात्रा के लिए —")
        elif journey == "return":
            en_parts.append("For your return journey —")
            hi_parts.append("आपकी वापसी की यात्रा के लिए —")
        else:
            en_parts.append("For the next leg —")
            hi_parts.append("अगले चरण के लिए —")
    if total_segs > 1:
        if seg_pos == 0:
            en_parts.append("For your first flight —")
            hi_parts.append("आपकी पहली फ़्लाइट के लिए —")
        elif seg_pos == 1:
            en_parts.append("For your connecting flight —")
            hi_parts.append("आपकी कनेक्टिंग फ़्लाइट के लिए —")
        else:
            en_parts.append("For your second connecting flight —")
            hi_parts.append("आपकी दूसरी कनेक्टिंग फ़्लाइट के लिए —")
    return (
        (" ".join(en_parts) + " ") if en_parts else "",
        (" ".join(hi_parts) + " ") if hi_parts else "",
    )


def _clean_terminal(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("null", "none", "n/a", "unknown"):
        return None
    return s


def _format_flight_status_templates(segments: Sequence[Mapping[str, Any]]) -> Tuple[str, str]:
    """Spoken Flight Status sentences (EN & HI). Never speaks a gate number or null."""
    journeys = {s.get("journey") for s in segments if s.get("journey")}
    has_multi_journey = len(journeys) > 1
    en_list: List[str] = []
    hi_list: List[str] = []
    prev_journey: Optional[str] = None

    for idx, seg in enumerate(segments):
        p_en, p_hi = _segment_prefix(
            idx, len(segments), seg.get("journey"), prev_journey, has_multi_journey
        )
        prev_journey = seg.get("journey")

        fn = seg["flight_number"]
        orig, dest, dt, status = seg["origin"], seg["destination"], seg["date"], seg["status"]
        std, sta = seg["scheduled_departure"], seg["scheduled_arrival"]
        etd, eta = seg.get("estimated_departure"), seg.get("estimated_arrival")
        dep_t = _clean_terminal(seg.get("departure_terminal"))
        arr_t = _clean_terminal(seg.get("arrival_terminal"))

        est_en = ""
        est_hi = ""
        if etd and etd != std:
            est_en += f" Estimated departure is {etd}."
            est_hi += f" अनुमानित प्रस्थान {etd} है।"
        if eta and eta != sta:
            est_en += f" Estimated arrival is {eta}."
            est_hi += f" अनुमानित आगमन {eta} है।"

        if dep_t and arr_t:
            term_en = (
                f"You depart from Terminal {dep_t} and arrive at Terminal {arr_t}; "
                "the gate is not yet published."
            )
            term_hi = (
                f"आप टर्मिनल {dep_t} से प्रस्थान करेंगे और टर्मिनल {arr_t} पर पहुँचेंगे; "
                "गेट की जानकारी अभी प्रकाशित नहीं हुई है।"
            )
        elif dep_t:
            term_en = (
                f"You depart from Terminal {dep_t}; "
                "the arrival terminal and gate are not yet published."
            )
            term_hi = (
                f"आप टर्मिनल {dep_t} से प्रस्थान करेंगे; "
                "आगमन टर्मिनल और गेट की जानकारी अभी प्रकाशित नहीं हुई है।"
            )
        elif arr_t:
            term_en = (
                f"You arrive at Terminal {arr_t}; "
                "the departure terminal and gate are not yet published."
            )
            term_hi = (
                f"आप टर्मिनल {arr_t} पर पहुँचेंगे; "
                "प्रस्थान टर्मिनल और गेट की जानकारी अभी प्रकाशित नहीं हुई है।"
            )
        else:
            term_en = "Terminal and gate details are not yet published."
            term_hi = "टर्मिनल और गेट की जानकारी अभी प्रकाशित नहीं हुई है।"

        en_list.append(
            f"{p_en}Flight {fn} from {orig} to {dest} on {dt} is {status}. "
            f"It is scheduled to depart at {std} and arrive at {sta}.{est_en} {term_en} "
            "Please be at the gate at least 30 minutes before departure."
        )
        hi_list.append(
            f"{p_hi}फ़्लाइट {fn}, {dt} को {orig} से {dest}, {status} है। "
            f"इसका निर्धारित प्रस्थान {std} और निर्धारित आगमन {sta} है।{est_hi} {term_hi} "
            "कृपया प्रस्थान से कम से कम 30 मिनट पहले गेट पर पहुँचें।"
        )

    return " ".join(en_list), " ".join(hi_list)


def _format_terminal_info_templates(segments: Sequence[Mapping[str, Any]]) -> Tuple[str, str]:
    """Spoken Terminal Information sentences (EN & HI). Never speaks gate or null."""
    journeys = {s.get("journey") for s in segments if s.get("journey")}
    has_multi_journey = len(journeys) > 1
    en_list: List[str] = []
    hi_list: List[str] = []
    prev_journey: Optional[str] = None

    for idx, seg in enumerate(segments):
        p_en, p_hi = _segment_prefix(
            idx, len(segments), seg.get("journey"), prev_journey, has_multi_journey
        )
        prev_journey = seg.get("journey")

        fn = seg["flight_number"]
        dep_c, arr_c = seg["origin"], seg["destination"]
        dep_time = seg["scheduled_departure"]
        dep_t = _clean_terminal(seg.get("departure_terminal"))
        arr_t = _clean_terminal(seg.get("arrival_terminal"))

        if dep_t and arr_t:
            en = (
                f"{p_en}Flight {fn} leaves {dep_c} from Terminal {dep_t} at {dep_time} "
                f"and lands at {arr_c} Terminal {arr_t}. Boarding closes 30 minutes before departure."
            )
            hi = (
                f"{p_hi}फ़्लाइट {fn} {dep_time} बजे {dep_c} के टर्मिनल {dep_t} से रवाना होगी "
                f"और {arr_c} के टर्मिनल {arr_t} पर उतरेगी। बोर्डिंग प्रस्थान से 30 मिनट पहले बंद हो जाती है।"
            )
        elif dep_t:
            en = (
                f"{p_en}Flight {fn} leaves {dep_c} from Terminal {dep_t} at {dep_time} "
                f"and lands at {arr_c}; the arrival terminal is not yet published. "
                "Boarding closes 30 minutes before departure."
            )
            hi = (
                f"{p_hi}फ़्लाइट {fn} {dep_time} बजे {dep_c} के टर्मिनल {dep_t} से रवाना होगी "
                f"और {arr_c} पर उतरेगी; आगमन टर्मिनल की जानकारी अभी प्रकाशित नहीं हुई है। "
                "बोर्डिंग प्रस्थान से 30 मिनट पहले बंद हो जाती है।"
            )
        elif arr_t:
            en = (
                f"{p_en}Flight {fn} leaves {dep_c} at {dep_time} and lands at {arr_c} Terminal {arr_t}; "
                "the departure terminal is not yet published. Boarding closes 30 minutes before departure."
            )
            hi = (
                f"{p_hi}फ़्लाइट {fn} {dep_time} बजे {dep_c} से रवाना होगी और {arr_c} के टर्मिनल {arr_t} पर उतरेगी; "
                "प्रस्थान टर्मिनल की जानकारी अभी प्रकाशित नहीं हुई है। बोर्डिंग प्रस्थान से 30 मिनट पहले बंद हो जाती है।"
            )
        else:
            en = (
                f"{p_en}Terminal details for flight {fn} are not yet published. "
                "Boarding closes 30 minutes before departure."
            )
            hi = (
                f"{p_hi}फ़्लाइट {fn} के टर्मिनल की जानकारी अभी प्रकाशित नहीं हुई है। "
                "बोर्डिंग प्रस्थान से 30 मिनट पहले बंद हो जाती है।"
            )

        en_list.append(en)
        hi_list.append(hi)

    return " ".join(en_list), " ".join(hi_list)


def _normalize_pnr(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", (raw or "").upper())


def _normalize_flight(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]", "", (raw or "").upper())
    match = re.match(r"^([A-Z]{2})(\d{2,4})$", cleaned)
    if match:
        return f"{match.group(1)}-{match.group(2)}"
    return cleaned


def _looks_like_flight_number(raw: str, known_flights: Mapping[str, Any]) -> bool:
    cleaned = re.sub(r"[^A-Za-z0-9]", "", (raw or "").upper())
    if not re.match(r"^[A-Z]{2}\d{2,4}$", cleaned):
        return False
    normalized = _normalize_flight(cleaned)
    return normalized in known_flights or cleaned.startswith("AJ") or "-" in (raw or "")


def _phonetic_key(word: str) -> str:
    """Indian-and-English phonetic normalizer for surname verification."""
    s = re.sub(r"[^a-z]", "", (word or "").lower())
    if not s:
        return ""
    replacements = [
        ("ph", "f"), ("bh", "b"), ("dh", "d"), ("gh", "g"), ("kh", "k"),
        ("th", "t"), ("sh", "s"), ("ch", "c"), ("ck", "k"), ("q", "k"),
        ("v", "w"), ("z", "s"), ("ee", "i"), ("oo", "u"), ("aa", "a"),
        ("ay", "ai"), ("ey", "ai"), ("y", "i"),
    ]
    for old, new in replacements:
        s = s.replace(old, new)
    return re.sub(r"(.)\1+", r"\1", s)


_DEVA_VOWELS: Dict[str, str] = {
    "अ": "a", "आ": "aa", "इ": "i", "ई": "i", "उ": "u", "ऊ": "u",
    "ऋ": "ri", "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au",
}
_DEVA_MATRAS: Dict[str, str] = {
    "ा": "a", "ि": "i", "ी": "i", "ु": "u", "ू": "u", "ृ": "ri",
    "े": "e", "ै": "ai", "ो": "o", "ौ": "au", "ॅ": "e", "ॉ": "o",
}
_DEVA_CONSONANTS: Dict[str, str] = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "n",
    "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "n",
    "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n",
    "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n",
    "प": "p", "फ": "ph", "ब": "b", "भ": "bh", "म": "m",
    "य": "y", "र": "r", "ल": "l", "व": "v", "श": "sh",
    "ष": "sh", "स": "s", "ह": "h", "ळ": "l",
}
_DEVA_NUKTA: Dict[str, str] = {
    "क": "q", "ख": "kh", "ग": "g", "ज": "z", "ड": "r", "ढ": "rh", "फ": "f",
}


def _devanagari_to_latin(text: str) -> str:
    """Lightweight Hindi/Devanagari -> Latin transliterator for surname matching."""
    if not text or not any("\u0900" <= ch <= "\u097f" for ch in text):
        return text
    out: List[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in _DEVA_CONSONANTS:
            base = _DEVA_CONSONANTS[ch]
            if i + 1 < n and text[i + 1] == "़":
                base = _DEVA_NUKTA.get(ch, base)
                i += 1
            if i + 1 < n and text[i + 1] == "्":
                out.append(base)
                i += 2
            elif i + 1 < n and text[i + 1] in _DEVA_MATRAS:
                out.append(base + _DEVA_MATRAS[text[i + 1]])
                i += 2
            else:
                # Drop trailing inherent schwa at word end (e.g. देशमुख -> deshmukh; मेहता -> mehata, matches Mehta).
                at_end = (i + 1 == n) or not ("\u0900" <= text[i + 1] <= "\u097f")
                out.append(base if at_end else base + "a")
                i += 1
        elif ch in _DEVA_VOWELS:
            out.append(_DEVA_VOWELS[ch])
            i += 1
        elif ch in ("ं", "ँ"):
            out.append("n")
            i += 1
        elif ch == "ः":
            out.append("h")
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _phonetic_similarity(spoken: str, target_surname: str) -> float:
    raw_a = re.sub(r"[^a-z]", "", _devanagari_to_latin(spoken or "").lower())
    raw_b = re.sub(r"[^a-z]", "", _devanagari_to_latin(target_surname or "").lower())
    if not raw_a or not raw_b:
        return 0.0
    if raw_a == raw_b:
        return 1.0
    raw_ratio = SequenceMatcher(None, raw_a, raw_b).ratio()
    phon_ratio = SequenceMatcher(None, _phonetic_key(raw_a), _phonetic_key(raw_b)).ratio()
    return round(max(raw_ratio, phon_ratio), 3)


def _search_policy_kb(question: str, travel_type: Optional[str] = None) -> List[Dict[str, Any]]:
    q = (question or "").lower()
    t = (travel_type or "").lower()
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for entry in _AIRLINE_POLICY_KB:
        score = sum(2 for kw in entry["keywords"] if kw in q)
        if score == 0:
            continue
        if t and entry["travel_type"] == t:
            score += 3
        elif t and entry["travel_type"] not in (t, "general"):
            score -= 1
        if score >= 2:
            scored.append((score, entry))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [
        {"id": item["id"], "travel_type": item["travel_type"], "policy_text": item["answer"]}
        for _, item in scored[:2]
    ]


def _build_mock_database(
    ctx: AirJetPreCallContext,
    now: datetime,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Build deterministic mock bookings (5 scenarios + P8C4ZR) and standalone flights."""
    today_iso = now.strftime("%Y-%m-%d")
    today_human = _human_date(now, 0)
    tomorrow_human = _human_date(now, 1)
    plus2_human = _human_date(now, 2)
    minus4_human = _human_date(now, -4)

    caller_full = f"{ctx.customer_profile['first_name']} {ctx.customer_profile['last_name']}"
    k7_pax = [caller_full] if ctx.scenario == "single_booking" else ["Aarav Mehta"]
    r4_pax = [caller_full] if ctx.scenario == "connecting_booking" else ["Priya Nair"]
    m9_pax = [caller_full] if ctx.scenario == "connecting_booking" else ["Priya Nair"]
    d6_pax = [caller_full] if ctx.scenario == "disrupted_flight" else ["Rohan Kulkarni"]
    v2_pax = [caller_full] if ctx.scenario == "vip_caller" else ["Vikram Singhania"]

    flights: Dict[str, Dict[str, Any]] = {
        "AJ-402": {
            "flight_number": "AJ-402",
            "origin": "Delhi",
            "destination": "Bengaluru",
            "date": today_human,
            "date_iso": today_iso,
            "status": "On Time",
            "scheduled_departure": "6:30 PM",
            "scheduled_arrival": "9:15 PM",
            "estimated_departure": "6:30 PM",
            "estimated_arrival": "9:15 PM",
            "departure_terminal": "3",
            "arrival_terminal": "2",
            "gate": None,
        },
        "AJ-210": {
            "flight_number": "AJ-210",
            "origin": "Mumbai",
            "destination": "Delhi",
            "date": today_human,
            "date_iso": today_iso,
            "status": "On Time",
            "scheduled_departure": "9:40 AM",
            "scheduled_arrival": "11:55 AM",
            "estimated_departure": "9:40 AM",
            "estimated_arrival": "11:55 AM",
            "departure_terminal": "2",
            "arrival_terminal": "3",
            "gate": None,
        },
        "AJ-518": {
            "flight_number": "AJ-518",
            "origin": "Delhi",
            "destination": "Chandigarh",
            "date": today_human,
            "date_iso": today_iso,
            "status": "Delayed",
            "scheduled_departure": "1:30 PM",
            "scheduled_arrival": "2:35 PM",
            "estimated_departure": "2:05 PM",
            "estimated_arrival": "3:10 PM",
            "departure_terminal": "3",
            "arrival_terminal": None,
            "gate": None,
        },
        "AJ-519": {
            "flight_number": "AJ-519",
            "origin": "Chandigarh",
            "destination": "Delhi",
            "date": plus2_human,
            "date_iso": (now + timedelta(days=2)).strftime("%Y-%m-%d"),
            "status": "Scheduled",
            "scheduled_departure": "4:00 PM",
            "scheduled_arrival": "5:10 PM",
            "estimated_departure": "4:00 PM",
            "estimated_arrival": "5:10 PM",
            "departure_terminal": None,
            "arrival_terminal": "3",
            "gate": None,
        },
        "AJ-305": {
            "flight_number": "AJ-305",
            "origin": "Delhi",
            "destination": "Mumbai",
            "date": today_human,
            "date_iso": today_iso,
            "status": "Cancelled",
            "scheduled_departure": "5:15 PM",
            "scheduled_arrival": "7:30 PM",
            "estimated_departure": None,
            "estimated_arrival": None,
            "departure_terminal": "3",
            "arrival_terminal": "2",
            "gate": None,
        },
        "AJ-309": {
            "flight_number": "AJ-309",
            "origin": "Delhi",
            "destination": "Mumbai",
            "date": today_human,
            "date_iso": today_iso,
            "status": "On Time",
            "scheduled_departure": "9:00 PM",
            "scheduled_arrival": "11:15 PM",
            "estimated_departure": "9:00 PM",
            "estimated_arrival": "11:15 PM",
            "departure_terminal": "3",
            "arrival_terminal": "2",
            "gate": None,
        },
        "AJ-712": {
            "flight_number": "AJ-712",
            "origin": "Bengaluru",
            "destination": "Hyderabad",
            "date": today_human,
            "date_iso": today_iso,
            "status": "On Time",
            "scheduled_departure": "3:45 PM",
            "scheduled_arrival": "5:00 PM",
            "estimated_departure": "3:45 PM",
            "estimated_arrival": "5:00 PM",
            "departure_terminal": None,
            "arrival_terminal": None,
            "gate": None,
        },
        "AJ-801": {
            "flight_number": "AJ-801",
            "origin": "Delhi",
            "destination": "Dubai",
            "date": tomorrow_human,
            "date_iso": (now + timedelta(days=1)).strftime("%Y-%m-%d"),
            "status": "Scheduled",
            "scheduled_departure": "2:15 AM",
            "scheduled_arrival": "4:45 AM",
            "estimated_departure": "2:15 AM",
            "estimated_arrival": "4:45 AM",
            "departure_terminal": "3",
            "arrival_terminal": "1",
            "gate": None,
        },
    }

    bookings: Dict[str, Dict[str, Any]] = {
        "K7M2QD": {
            "booking_reference": "K7M2QD",
            "status": "Confirmed",
            "travel_type": "domestic",
            "cabin_class": "Economy",
            "passengers": k7_pax,
            "journey_summary": {
                "origin": "Delhi",
                "destination": "Bengaluru",
                "date": today_human,
                "time": "6:30 PM",
            },
            "segments": [{"journey": "onward", "segment_index": 0, **flights["AJ-402"]}],
            "routing_flags": {
                "international": False,
                "partner_operated": False,
                "premium_product": False,
                "special_service_codes": [],
            },
            "disruption": {"eligible": False},
            "baggage": {
                "travel_type": "domestic",
                "checked_allowance": "15 kg (1 piece)",
                "cabin_allowance": "7 kg (1 hand bag + 1 small personal item)",
            },
            "refund": {
                "has_refund": True,
                "amount_inr": 4850,
                "status": "IN_PROGRESS",
                "status_sentence": (
                    "Your partial seat-upgrade refund of 4,850 rupees for booking "
                    "Kilo, 7, Mike, 2, Quebec, Delta was approved on 15 December and is currently "
                    "being processed to your original payment method within 3 to 5 working days."
                ),
                "status_sentence_hi": (
                    "बुकिंग Kilo, 7, Mike, 2, Quebec, Delta के लिए आपका 4,850 रुपये का आंशिक "
                    "रिफंड 15 दिसंबर को स्वीकृत हो गया है और 3 से 5 कार्य दिवसों में आपके मूल "
                    "भुगतान माध्यम में जमा हो जाएगा।"
                ),
            },
        },
        "R4N8KP": {
            "booking_reference": "R4N8KP",
            "status": "Confirmed",
            "travel_type": "domestic",
            "cabin_class": "Economy",
            "passengers": r4_pax,
            "journey_summary": {
                "origin": "Mumbai",
                "destination": "Chandigarh",
                "date": today_human,
                "time": "9:40 AM",
            },
            "segments": [
                {"journey": "onward", "segment_index": 0, **flights["AJ-210"]},
                {"journey": "onward", "segment_index": 1, **flights["AJ-518"]},
                {"journey": "return", "segment_index": 0, **flights["AJ-519"]},
            ],
            "routing_flags": {
                "international": False,
                "partner_operated": False,
                "premium_product": False,
                "special_service_codes": [],
            },
            "disruption": {"eligible": False},
            "baggage": {
                "travel_type": "domestic",
                "checked_allowance": "15 kg (1 piece, checked through on connecting flights)",
                "cabin_allowance": "7 kg",
            },
            "refund": {
                "has_refund": False,
                "amount_inr": 0,
                "status": "NONE",
                "status_sentence": (
                    "There is no refund request currently on file for booking "
                    "Romeo, 4, November, 8, Kilo, Papa."
                ),
                "status_sentence_hi": (
                    "बुकिंग Romeo, 4, November, 8, Kilo, Papa के लिए अभी कोई रिफंड अनुरोध दर्ज नहीं है।"
                ),
            },
        },
        "M9T3VX": {
            "booking_reference": "M9T3VX",
            "status": "Cancelled",
            "travel_type": "domestic",
            "cabin_class": "Economy",
            "passengers": m9_pax,
            "journey_summary": {
                "origin": "Mumbai",
                "destination": "Goa",
                "date": minus4_human,
                "time": "11:20 AM",
            },
            "segments": [],
            "routing_flags": {
                "international": False,
                "partner_operated": False,
                "premium_product": False,
                "special_service_codes": [],
            },
            "disruption": {"eligible": False},
            "baggage": {
                "travel_type": "domestic",
                "checked_allowance": "15 kg",
                "cabin_allowance": "7 kg",
            },
            "refund": {
                "has_refund": True,
                "amount_inr": 6200,
                "status": "CREDITED",
                "status_sentence": (
                    "Your refund of 6,200 rupees for booking Mike, 9, Tango, 3, Victor, X-ray "
                    "has been completed and credited to your original payment method."
                ),
                "status_sentence_hi": (
                    "बुकिंग Mike, 9, Tango, 3, Victor, X-ray के लिए आपका 6,200 रुपये का रिफंड "
                    "पूरा हो गया है और आपके मूल भुगतान माध्यम में जमा कर दिया गया है।"
                ),
            },
        },
        "D6W9PL": {
            "booking_reference": "D6W9PL",
            "status": "Disrupted",
            "travel_type": "domestic",
            "cabin_class": "Economy",
            "passengers": d6_pax,
            "journey_summary": {
                "origin": "Delhi",
                "destination": "Mumbai",
                "date": today_human,
                "time": "5:15 PM",
            },
            "segments": [{"journey": "onward", "segment_index": 0, **flights["AJ-305"]}],
            "routing_flags": {
                "international": False,
                "partner_operated": False,
                "premium_product": False,
                "special_service_codes": [],
            },
            "disruption": {
                "eligible": True,
                "reason": "Weather disruption at Mumbai",
                "old_flight": "AJ-305 (5:15 PM, Cancelled)",
                "new_flight": "AJ-309 (9:00 PM, Terminal 3)",
            },
            "baggage": {
                "travel_type": "domestic",
                "checked_allowance": "15 kg",
                "cabin_allowance": "7 kg",
            },
            "refund": {
                "has_refund": False,
                "amount_inr": 0,
                "status": "DISRUPTION_WAIVER_ELIGIBLE",
                "status_sentence": (
                    "Booking Delta, 6, Whiskey, 9, Papa, Lima is covered by an active disruption "
                    "waiver; a specialist can process a full refund or free rebooking."
                ),
                "status_sentence_hi": (
                    "बुकिंग Delta, 6, Whiskey, 9, Papa, Lima सक्रिय डिसरप्शन वेवर के अंतर्गत है; "
                    "हमारे विशेषज्ञ आपका पूरा रिफंड या निःशुल्क रीबुकिंग कर सकते हैं।"
                ),
            },
        },
        "V2P6HJ": {
            "booking_reference": "V2P6HJ",
            "status": "Confirmed",
            "travel_type": "international",
            "cabin_class": "Business",
            "passengers": v2_pax,
            "journey_summary": {
                "origin": "Delhi",
                "destination": "Dubai",
                "date": tomorrow_human,
                "time": "2:15 AM",
            },
            "segments": [{"journey": "onward", "segment_index": 0, **flights["AJ-801"]}],
            "routing_flags": {
                "international": True,
                "partner_operated": False,
                "premium_product": True,
                "special_service_codes": [],
            },
            "disruption": {"eligible": False},
            "baggage": {
                "travel_type": "international",
                "checked_allowance": "40 kg",
                "cabin_allowance": "14 kg (2 pieces x 7 kg)",
            },
            "refund": {
                "has_refund": False,
                "amount_inr": 0,
                "status": "NONE",
                "status_sentence": "No refund request is on file for this booking.",
                "status_sentence_hi": "इस बुकिंग के लिए कोई रिफंड अनुरोध दर्ज नहीं है।",
            },
        },
        "P8C4ZR": {
            "booking_reference": "P8C4ZR",
            "status": "Confirmed",
            "travel_type": "domestic",
            "cabin_class": "Economy",
            "passengers": ["Kavita Deshmukh"],
            "journey_summary": {
                "origin": "Delhi",
                "destination": "Bengaluru",
                "date": today_human,
                "time": "6:30 PM",
            },
            "segments": [{"journey": "onward", "segment_index": 0, **flights["AJ-402"]}],
            "routing_flags": {
                "international": False,
                "partner_operated": True,
                "premium_product": False,
                "special_service_codes": ["WCHR"],
            },
            "disruption": {"eligible": False},
            "baggage": {
                "travel_type": "domestic",
                "checked_allowance": "15 kg",
                "cabin_allowance": "7 kg",
            },
            "refund": {
                "has_refund": False,
                "amount_inr": 0,
                "status": "NONE",
                "status_sentence": "No refund request is on file for this booking.",
                "status_sentence_hi": "इस बुकिंग के लिए कोई रिफंड अनुरोध दर्ज नहीं है।",
            },
        },
    }
    return bookings, flights


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

def _card_for_intent(intent: str, is_verified: bool) -> int:
    if intent == "triage":
        return 1
    if intent == "flight_status":
        return 3
    if intent == "terminal_info":
        return 4
    if intent == "booking_status":
        return 5 if is_verified else 2
    if intent == "refund_status":
        return 6 if is_verified else 2
    if intent == "baggage_info":
        return 7
    if intent == "wrapup":
        return 8
    return 1


class AirJetAirwaysEngine:
    """Synchronous, deterministic airline customer-support tool & state engine."""

    def __init__(
        self,
        *,
        scenario: str = DEFAULT_SCENARIO,
        caller_name: Optional[str] = None,
        airline_name: str = DEFAULT_AIRLINE_NAME,
        vocal_tone: str = "",
        static_manual_mode: bool = False,
        compact_responses: bool = False,
        now: Optional[datetime] = None,
    ) -> None:
        self._now = now.astimezone(IST) if now else datetime.now(IST)
        self.pre_call_ctx = build_pre_call_context(
            scenario=scenario,
            caller_name=caller_name,
            airline_name=airline_name,
            now=self._now,
        )
        self.state = AirJetSessionState()
        self.active_card: int = 1
        self.vocal_tone = vocal_tone
        self.static_manual_mode = static_manual_mode
        self.compact_responses = compact_responses
        self.last_card_text: str = ""
        self.attach_card_to_next_response: bool = False
        self._bookings, self._flights = _build_mock_database(self.pre_call_ctx, self._now)
        self._intent_history: List[str] = [self.state.active_intent]

    # -- card & state helpers ------------------------------------------------

    def build_card(
        self,
        number: Optional[int] = None,
        *,
        resend: Optional[str] = None,
        for_instruction: bool = False,
    ) -> str:
        """Render the current (or specified) prompt card with the safe session snapshot."""
        card_num = number or self.active_card
        card = AIRJET_CARD_BY_NUMBER[card_num]
        text = format_airjet_prompt_card(
            card,
            state=self.state.snapshot(self.pre_call_ctx),
            resend=resend,
            for_instruction=for_instruction,
            airline_name=self.pre_call_ctx.airline_name,
        )
        if not for_instruction:
            self.last_card_text = text
        return text

    def opening_card(self) -> str:
        """Card 1 with initial safe pre-call state."""
        return self.build_card(1)

    def opening_tail_context(self, *, include_date_ist: bool = True) -> str:
        """Dynamic tail context for caching models' ``opening_messages()``."""
        return format_pre_call_tail_context(
            self.pre_call_ctx.to_safe_summary(),
            include_date_ist=include_date_ist,
        )

    def active_tools(self) -> Tuple[str, ...]:
        """Verification-aware, sorted tool names for the current card."""
        return tools_for_card(self.active_card, is_verified=self.state.is_verified)

    def slots(self) -> Dict[str, Any]:
        """Safe slot dictionary for UI ``call_state`` / ``phase_transition`` events."""
        return self.state.snapshot(self.pre_call_ctx)

    @property
    def intent_history(self) -> List[str]:
        return list(self._intent_history)

    def _resolve_language(self, language: Optional[str]) -> str:
        if language is not None and str(language).strip():
            lang = "hi" if str(language).strip().lower().startswith("hi") else "en"
            self.state.language = lang
            return lang
        return self.state.language

    def _pick_lang(self, en_text: str, hi_text: str, language: Optional[str]) -> str:
        return hi_text if self._resolve_language(language) == "hi" else en_text

    def _respond(
        self,
        payload: Dict[str, Any],
        *,
        card: Optional[int] = None,
        resend_current: bool = False,
    ) -> Dict[str, Any]:
        response = dict(payload)
        card_changed = False
        if card is not None and card != self.active_card:
            self.active_card = card
            self.state.active_card = card
            card_changed = True
        if self.compact_responses:
            self.attach_card_to_next_response = False
            return response
        if not self.static_manual_mode and (
            card_changed or resend_current or self.attach_card_to_next_response
        ):
            response["prompt_card"] = self.build_card(for_instruction=False)
            self.attach_card_to_next_response = False
        elif self.static_manual_mode and self.attach_card_to_next_response:
            self.attach_card_to_next_response = False
        response["call_state"] = self.state.one_line()
        if self.vocal_tone:
            response["vocal_tone"] = self.vocal_tone
        return response

    def failure(self, name: str) -> Dict[str, Any]:
        """Fallback result when a tool execution raises unexpectedly."""
        return self._respond(
            {
                "success": False,
                "error": f"{name} could not be completed.",
                "next_action": (
                    "Apologise briefly in one short sentence and ask the caller to repeat or "
                    "offer to retry; do not claim the action succeeded."
                ),
            }
        )

    # -- dispatch ------------------------------------------------------------

    def handle(self, name: str, args: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Synchronously dispatch a tool call by name and return a compact response dict."""
        params = dict(args or {})
        if name == "load_skill":
            params = {
                "intent": params.get("skill_name") or params.get("skill") or params.get("intent"),
                "queued_intents": params.get("queued_intents"),
            }
            name = "set_intent"

        handlers = {
            "set_intent": self._set_intent,
            "verify_booking": self._verify_booking,
            "get_booking": self._get_booking,
            "get_flight_status": self._get_flight_status,
            "get_refund_status": self._get_refund_status,
            "get_baggage_allowance": self._get_baggage_allowance,
            "search_policy_kb": self._search_policy_kb,
            "send_whatsapp_reference_request": self._send_whatsapp_reference_request,
            "send_selfserve_link": self._send_selfserve_link,
            "send_disruption_notice": self._send_disruption_notice,
            "transfer_to_human": self._transfer_to_human,
            "end_call": self._end_call,
        }
        fn = handlers.get(name)
        if fn is None:
            return self._respond(
                {
                    "success": False,
                    "error": f"Unknown tool '{name}'.",
                    "next_action": "Continue from session state using only declared tools.",
                }
            )
        return fn(params)

    # -- verification & zero-trust helpers -----------------------------------

    def _lookup_booking(self, pnr: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Look up a normalized PNR with O/0 confusion fallback (bounded for 6-char PNRs)."""
        booking = self._bookings.get(pnr)
        if booking is not None:
            return pnr, booking
        if ("O" in pnr or "0" in pnr) and len(pnr) <= 8:
            # Prefer all-0, then all-O, then mixed combinations.
            for alt in (pnr.replace("O", "0"), pnr.replace("0", "O")):
                if alt != pnr and alt in self._bookings:
                    return alt, self._bookings[alt]
            positions = [i for i, ch in enumerate(pnr) if ch in ("O", "0")]
            if len(positions) <= 6:
                chars = list(pnr)
                for combo in itertools.product(("0", "O"), repeat=len(positions)):
                    for pos, replacement in zip(positions, combo):
                        chars[pos] = replacement
                    candidate = "".join(chars)
                    if candidate in self._bookings:
                        return candidate, self._bookings[candidate]
        return pnr, None

    def _require_verified_booking(
        self, booking_reference: str
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        if not self.state.is_verified or not self.state.verified_surname:
            return None, None, {
                "success": False,
                "error": "Caller is not verified yet. Complete verify_booking before accessing booking details.",
                "next_action": "Ask for the 6-character PNR and surname, NATO-confirm the PNR, and call verify_booking.",
            }

        pnr = _normalize_pnr(booking_reference) or (self.state.verified_booking_ref or "")
        pnr, booking = self._lookup_booking(pnr)
        if not booking:
            return None, None, {
                "success": False,
                "error": f"Unknown booking reference '{pnr}'.",
            }

        if pnr != self.state.verified_booking_ref:
            matches_caller = any(
                _phonetic_similarity(self.state.verified_surname, full_name.strip().split()[-1])
                >= PHONETIC_THRESHOLD
                for full_name in booking["passengers"]
                if full_name.strip()
            )
            if not matches_caller:
                return None, None, {
                    "success": False,
                    "error": (
                        f"Booking '{pnr}' belongs to a different passenger and cannot be accessed "
                        "under the current verification."
                    ),
                }

        return pnr, booking, None

    def _disruption_response(
        self,
        pnr: str,
        booking: Mapping[str, Any],
        *,
        lang: Optional[str] = None,
        active_intent: str = "flight_status",
    ) -> Optional[Dict[str, Any]]:
        disruption = booking["disruption"]
        if not disruption.get("eligible"):
            return None
        self.state.disruption_found = True
        flight_no = booking["segments"][0]["flight_number"] if booking.get("segments") else ""
        base: Dict[str, Any] = {
            "disruption_eligible": True,
            "booking_reference": pnr,
            "flight_number": flight_no,
            "reason": disruption["reason"],
            "old_flight": disruption["old_flight"],
            "new_flight": disruption["new_flight"],
            "next_action": "Disruption detected. Call send_disruption_notice then transfer_to_human immediately.",
        }
        if self.static_manual_mode or self.compact_responses:
            resolved_lang = lang or self.state.language
            if not self.state.transferred and not self.state.call_ended:
                self.state.disruption_notice_sent = True
                self.state.transferred = True
                self.state.transfer_reason = f"disruption:{flight_no}"
                self.state.transfer_queue = "Disruption Recovery Desk"
                self.state.call_outcome = f"transferred:disruption:{flight_no}"
            if active_intent == "refund_status":
                en_msg = (
                    f"Your flight {flight_no} is affected by a disruption waiver. "
                    "I have sent the details to your registered mobile and am transferring you "
                    "to our Disruption Recovery Desk for your refund."
                )
                hi_msg = (
                    f"आपकी फ़्लाइट {flight_no} डिसरप्शन वेवर के अंतर्गत है। मैंने जानकारी आपके रजिस्टर्ड "
                    "मोबाइल पर भेज दी है और रिफंड के लिए आपको अभी डिसरप्शन रिकवरी डेस्क से जोड़ रही हूँ।"
                )
            else:
                en_msg = (
                    f"Your flight {flight_no} is affected by a disruption. I have sent the "
                    "alternate flight details to your registered mobile and am transferring you "
                    "to our Disruption Recovery Desk right now."
                )
                hi_msg = (
                    f"आपकी फ़्लाइट {flight_no} डिसरप्शन से प्रभावित है। मैंने वैकल्पिक फ़्लाइट की जानकारी "
                    "आपके रजिस्टर्ड मोबाइल पर भेज दी है और आपको अभी डिसरप्शन रिकवरी डेस्क से जोड़ रही हूँ।"
                )
            base.update(
                {
                    "disruption_notice_sent": True,
                    "destination_masked": self.pre_call_ctx.customer_profile["masked_mobile"],
                    "transferred": True,
                    "queue": "Disruption Recovery Desk",
                    "spoken_text": self._pick_lang(en_msg, hi_msg, resolved_lang),
                    "next_action": (
                        "Transfer initiated. Read spoken_text verbatim. "
                        "Do NOT call any transfer or notice tool again."
                    ),
                }
            )
        return base

    # -- tool implementations ------------------------------------------------

    def _set_intent(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        raw_intent = str(args.get("intent") or "").strip().lower()
        if raw_intent not in INTENT_NAMES and raw_intent != "wrapup":
            return self._respond(
                {
                    "success": False,
                    "error": f"Unknown intent '{args.get('intent')}'. Valid intents: {list(INTENT_NAMES)}",
                }
            )

        previous = self.state.active_intent
        if (
            previous not in ("triage", "wrapup")
            and previous != raw_intent
            and previous not in self.state.completed_intents
        ):
            self.state.completed_intents.append(previous)

        self.state.active_intent = raw_intent
        self._intent_history.append(raw_intent)

        queued = args.get("queued_intents") or []
        if isinstance(queued, list):
            for qi in queued:
                clean = str(qi).strip().lower()
                if (
                    clean in SPECIALIST_INTENTS
                    and clean != raw_intent
                    and clean not in self.state.queued_intents
                ):
                    self.state.queued_intents.append(clean)
        if raw_intent in self.state.queued_intents:
            self.state.queued_intents.remove(raw_intent)

        target_card = _card_for_intent(raw_intent, self.state.is_verified)
        lang = self._resolve_language(args.get("language"))
        base_payload: Dict[str, Any] = {
            "active_intent": raw_intent,
            "active_card": target_card,
            "is_verified": self.state.is_verified,
            "queued_intents": list(self.state.queued_intents),
        }
        # When already verified, inline the specialist answer right inside set_intent so
        # follow-up intents cost 1 tool hop instead of 2 (e.g. set_intent -> get_flight_status).
        if self.state.is_verified and raw_intent in SPECIALIST_INTENTS:
            req_ref = str(args.get("booking_reference") or "").strip()
            pnr, booking, err = self._require_verified_booking(req_ref)
            if err or not booking or not pnr:
                base_payload.update(err or {"success": False, "error": "Booking not found."})
                return self._respond(base_payload, card=target_card)
            override_card = self._populate_verified_intent(
                base_payload, raw_intent, pnr, booking, lang
            )
            return self._respond(base_payload, card=override_card or target_card)

        if raw_intent in ("booking_status", "refund_status") and not self.state.is_verified:
            next_action = "Ask for the 6-char PNR and surname, NATO-confirm the PNR, then call verify_booking."
        elif raw_intent == "baggage_info":
            next_action = "Ask domestic or international first if unstated; use search_policy_kb for items/general weight or verify_booking for booking weight."
        elif raw_intent in ("flight_status", "terminal_info"):
            next_action = "If flight_number was given, call get_flight_status(flight_number=...) now; else ask for flight number or 6-char PNR + surname."
        else:
            next_action = "Proceed with the active step."

        base_payload["next_action"] = next_action
        return self._respond(base_payload, card=target_card)

    def _populate_verified_intent(
        self,
        payload: Dict[str, Any],
        active_intent: str,
        pnr: str,
        booking: Mapping[str, Any],
        lang: str,
    ) -> Optional[int]:
        """Populate ``payload`` with verbatim ``spoken_text`` for a verified specialist intent.

        Returns ``8`` when a disruption triggers an immediate auto-transfer, else ``None``.
        """
        if active_intent == "booking_status":
            bk_en, bk_hi = _format_booking_status_templates(booking)
            payload["spoken_text"] = self._pick_lang(bk_en, bk_hi, lang)
            payload["next_action"] = "Read spoken_text verbatim."
            return None
        if active_intent == "terminal_info":
            term_en, term_hi = (
                _format_terminal_info_templates(booking["segments"])
                if booking["segments"]
                else (
                    f"Booking {pnr_to_nato(pnr)} currently has no active flight segments.",
                    f"बुकिंग {pnr_to_nato(pnr)} में अभी कोई सक्रिय फ़्लाइट सेगमेंट नहीं है।",
                )
            )
            payload["spoken_text"] = self._pick_lang(term_en, term_hi, lang)
            payload["next_action"] = "Read spoken_text verbatim."
            return None
        if active_intent in ("flight_status", "refund_status"):
            disruption = self._disruption_response(pnr, booking)
            if disruption is not None:
                flight_no = disruption.get("flight_number") or ""
                if not self.state.transferred and not self.state.call_ended:
                    self.state.disruption_notice_sent = True
                    self.state.transferred = True
                    self.state.transfer_reason = f"disruption:{flight_no}"
                    self.state.transfer_queue = "Disruption Recovery Desk"
                    self.state.call_outcome = f"transferred:disruption:{flight_no}"
                if active_intent == "refund_status":
                    en_msg = f"Your flight {flight_no} is affected by a disruption waiver. I have sent the details to your registered mobile and am transferring you to our Disruption Recovery Desk for your refund."
                    hi_msg = f"आपकी फ़्लाइट {flight_no} डिसरप्शन वेवर के अंतर्गत है। मैंने जानकारी आपके रजिस्टर्ड मोबाइल पर भेज दी है और रिफंड के लिए आपको अभी डिसरप्शन रिकवरी डेस्क से जोड़ रही हूँ।"
                else:
                    en_msg = f"Your flight {flight_no} is affected by a disruption. I have sent the alternate flight details to your registered mobile and am transferring you to our Disruption Recovery Desk right now."
                    hi_msg = f"आपकी फ़्लाइट {flight_no} डिसरप्शन से प्रभावित है। मैंने वैकल्पिक फ़्लाइट की जानकारी आपके रजिस्टर्ड मोबाइल पर भेज दी है और आपको अभी डिसरप्शन रिकवरी डेस्क से जोड़ रही हूँ।"
                payload.update(
                    {
                        **disruption,
                        "disruption_notice_sent": True,
                        "destination_masked": self.pre_call_ctx.customer_profile["masked_mobile"],
                        "transferred": True,
                        "queue": "Disruption Recovery Desk",
                        "spoken_text": self._pick_lang(en_msg, hi_msg, lang),
                        "next_action": "Transfer initiated. Read spoken_text verbatim. Do NOT call any transfer or notice tool again.",
                    }
                )
                return 8
            if active_intent == "flight_status":
                segments = booking.get("segments") or []
                if segments:
                    en_text, hi_text = _format_flight_status_templates(segments)
                else:
                    en_text = f"Booking {pnr_to_nato(pnr)} currently has no active flight segments."
                    hi_text = f"बुकिंग {pnr_to_nato(pnr)} में अभी कोई सक्रिय फ़्लाइट सेगमेंट नहीं है।"
                payload["disruption_eligible"] = False
                payload["spoken_text"] = self._pick_lang(en_text, hi_text, lang)
                payload["next_action"] = "Read spoken_text verbatim. Do NOT call get_flight_status again."
                return None
            refund = booking["refund"]
            payload["disruption_eligible"] = False
            payload["refund_status"] = refund["status"]
            payload["spoken_text"] = self._pick_lang(refund["status_sentence"], refund["status_sentence_hi"], lang)
            payload["next_action"] = "Read spoken_text verbatim. Do NOT call get_refund_status again."
            return None
        if active_intent == "baggage_info":
            bag = booking["baggage"]
            payload["cabin_class"] = booking["cabin_class"]
            payload.update(bag)
            payload["spoken_text"] = self._pick_lang(
                f"For your {booking['cabin_class']} {bag['travel_type']} booking, your free baggage allowance is {bag['checked_allowance']} checked and {bag['cabin_allowance']} cabin baggage.",
                f"आपकी {booking['cabin_class']} {bag['travel_type']} बुकिंग के लिए निःशुल्क बैगेज सीमा {bag['checked_allowance']} चेक्ड और {bag['cabin_allowance']} केबिन बैगेज है।",
                lang,
            )
            payload["next_action"] = "Read spoken_text verbatim. Do NOT call get_baggage_allowance again."
            return None
        payload["next_action"] = "Verified. Proceed with the caller's request."
        return None

    def _verify_booking(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        # Hard lockout BEFORE mutating active_intent/history: block after 2 failed
        # surnames, or once the call has already been transferred or ended.
        if (
            self.state.failed_surname_attempts >= MAX_SURNAME_ATTEMPTS
            or self.state.transferred
            or self.state.call_ended
        ):
            reason = (
                "verification_locked"
                if self.state.failed_surname_attempts >= MAX_SURNAME_ATTEMPTS
                else ("call_already_ended" if self.state.call_ended else "call_already_transferred")
            )
            if not self.state.transferred and not self.state.call_ended:
                self.state.transferred = True
                self.state.transfer_reason = "surname_verification_failed"
                self.state.transfer_queue = "Customer Care Specialist"
                self.state.call_outcome = "transferred:surname_verification_failed"
            return self._respond(
                {
                    "verified": False,
                    "reason": reason,
                    "attempts_remaining": max(
                        0, MAX_SURNAME_ATTEMPTS - self.state.failed_surname_attempts
                    ),
                    "must_transfer": self.state.failed_surname_attempts >= MAX_SURNAME_ATTEMPTS,
                    "transferred": self.state.transferred,
                    "queue": self.state.transfer_queue or "Customer Care Specialist",
                    "next_action": (
                        "Verification is closed (locked, transferred, or ended). "
                        "Do NOT retry verification or call transfer_to_human again."
                    ),
                },
                card=8,
            )

        raw_ref = str(args.get("booking_reference") or "")
        spoken_surname = str(args.get("spoken_surname") or "")
        lang = self._resolve_language(args.get("language"))
        opt_intent = str(args.get("intent") or "").strip().lower()
        if opt_intent in SPECIALIST_INTENTS:
            self.state.active_intent = opt_intent
            if opt_intent not in self._intent_history[-1:]:
                self._intent_history.append(opt_intent)
            if opt_intent in self.state.queued_intents:
                self.state.queued_intents.remove(opt_intent)

        pnr = _normalize_pnr(raw_ref)

        # Distinguish flight number from a 6-char PNR without burning a PNR attempt.
        if _looks_like_flight_number(raw_ref, self._flights) and pnr not in self._bookings:
            flight_code = _normalize_flight(raw_ref)
            return self._respond(
                {
                    "verified": False,
                    "reason": "flight_number_not_pnr",
                    "flight_number": flight_code,
                    "attempts_remaining": max(0, MAX_PNR_ATTEMPTS - self.state.failed_pnr_attempts),
                    "next_action": (
                        f"'{flight_code}' looks like a flight number, not a 6-character PNR. "
                        "For flight/terminal status call get_flight_status(flight_number=...) "
                        "directly; otherwise ask for the 6-character alphanumeric PNR."
                    ),
                }
            )

        pnr, booking = self._lookup_booking(pnr)
        if booking is None:
            self.state.failed_pnr_attempts += 1
            whatsapp_fallback = self.state.failed_pnr_attempts >= MAX_PNR_ATTEMPTS
            self.state.last_verification_note = (
                f"PNR not found ({self.state.failed_pnr_attempts}/{MAX_PNR_ATTEMPTS})"
            )
            fail_payload: Dict[str, Any] = {
                "verified": False,
                "reason": "pnr_not_found",
                "attempts_remaining": max(0, MAX_PNR_ATTEMPTS - self.state.failed_pnr_attempts),
                "trigger_whatsapp_fallback": whatsapp_fallback,
            }
            if whatsapp_fallback:
                masked = self.pre_call_ctx.customer_profile["masked_mobile"]
                if self.state.whatsapp_fallback_sent:
                    fail_payload.update(
                        {
                            "whatsapp_sent": False,
                            "already_sent": True,
                            "channel": "WhatsApp",
                            "destination_masked": masked,
                            "next_action": "WhatsApp prompt was already sent earlier. Briefly remind the caller to reply there. Do NOT call send_whatsapp_reference_request again.",
                        }
                    )
                else:
                    self.state.whatsapp_fallback_sent = True
                    fail_payload.update(
                        {
                            "whatsapp_sent": True,
                            "channel": "WhatsApp",
                            "destination_masked": masked,
                            "spoken_text": self._pick_lang(
                                "I still could not match that booking reference, so I have sent a WhatsApp prompt to your registered mobile. Please reply there and let me know once sent.",
                                "मुझे वह बुकिंग रेफरेंस अभी भी नहीं मिल पाया, इसलिए मैंने आपके रजिस्टर्ड मोबाइल पर एक व्हाट्सऐप मैसेज भेज दिया है। कृपया वहाँ अपना पीएनआर भेजें।",
                                lang,
                            ),
                            "next_action": "WhatsApp fallback already sent. Read spoken_text briefly and wait. Do NOT call send_whatsapp_reference_request again.",
                        }
                    )
            else:
                fail_payload["next_action"] = (
                    "No booking matched. Politely ask the caller to spell their 6-character PNR once more."
                )
            return self._respond(fail_payload)

        # Pre-verification routing flags check (before surname verification or ANY data disclosure).
        flags = booking["routing_flags"]
        forced_reasons: List[str] = []
        if flags["international"]:
            forced_reasons.append("international_booking")
        if flags["partner_operated"]:
            forced_reasons.append("partner_operated_flight")
        if flags["premium_product"]:
            forced_reasons.append("premium_product")
        if flags["special_service_codes"]:
            forced_reasons.append(
                f"special_service_codes:{','.join(flags['special_service_codes'])}"
            )
        if forced_reasons:
            reason_str = ",".join(forced_reasons)
            self.state.last_verification_note = f"Routing flag transfer: {reason_str}"
            if not self.state.transferred and not self.state.call_ended:
                self.state.transferred = True
                self.state.transfer_reason = reason_str
                self.state.transfer_queue = "Customer Care Specialist"
                self.state.call_outcome = f"transferred:{reason_str}"
            return self._respond(
                {
                    "verified": False,
                    "requires_transfer": True,
                    "transferred": True,
                    "queue": "Customer Care Specialist",
                    "transfer_reasons": forced_reasons,
                    "spoken_text": self._pick_lang(
                        "Your booking requires specialist handling, so I am transferring you to a customer care specialist right now.",
                        "आपकी बुकिंग के लिए हमारे विशेषज्ञ की सहायता आवश्यक है, इसलिए मैं आपको अभी कस्टमर केयर स्पेशलिस्ट से जोड़ रही हूँ।",
                        lang,
                    ),
                    "next_action": (
                        "Transfer already initiated. Read spoken_text verbatim in one short sentence "
                        "without disclosing any booking details. Do NOT call transfer_to_human again."
                    ),
                },
                card=8,
            )

        # 80% phonetic surname verification.
        best_score = 0.0
        matched_passenger: Optional[str] = None
        for full_name in booking["passengers"]:
            parts = full_name.strip().split()
            target_surname = parts[-1] if parts else full_name
            score = _phonetic_similarity(spoken_surname, target_surname)
            if score > best_score:
                best_score = score
                matched_passenger = full_name

        if best_score < PHONETIC_THRESHOLD or not matched_passenger:
            self.state.failed_surname_attempts += 1
            must_transfer = self.state.failed_surname_attempts >= MAX_SURNAME_ATTEMPTS
            self.state.last_verification_note = (
                f"Surname mismatch ({self.state.failed_surname_attempts}/{MAX_SURNAME_ATTEMPTS})"
            )
            sm_payload: Dict[str, Any] = {
                "verified": False,
                "reason": "surname_mismatch",
                "attempts_remaining": max(
                    0, MAX_SURNAME_ATTEMPTS - self.state.failed_surname_attempts
                ),
                "must_transfer": must_transfer,
            }
            if must_transfer:
                if not self.state.transferred and not self.state.call_ended:
                    self.state.transferred = True
                    self.state.transfer_reason = "surname_verification_failed"
                    self.state.transfer_queue = "Customer Care Specialist"
                    self.state.call_outcome = "transferred:surname_verification_failed"
                sm_payload.update(
                    {
                        "transferred": True,
                        "queue": "Customer Care Specialist",
                        "spoken_text": self._pick_lang(
                            "I was unable to verify the passenger's surname, so I am transferring you to a customer care specialist to help you further.",
                            "मैं यात्री का उपनाम सत्यापित नहीं कर पाई, इसलिए आपकी आगे की सहायता के लिए मैं आपको कस्टमर केयर स्पेशलिस्ट से जोड़ रही हूँ।",
                            lang,
                        ),
                        "next_action": "Transfer already initiated. Read spoken_text verbatim now. Do NOT call transfer_to_human again.",
                    }
                )
                return self._respond(sm_payload, card=8)
            sm_payload["next_action"] = (
                "Surname did not match. Ask the caller to spell the passenger's last name once more."
            )
            return self._respond(sm_payload)

        # Verification succeeded.
        self.state.is_verified = True
        self.state.verified_booking_ref = pnr
        self.state.verified_passenger_name = matched_passenger
        self.state.verified_surname = matched_passenger.strip().split()[-1]
        self.state.last_verification_note = None

        active_intent = self.state.active_intent
        target_card = _card_for_intent(active_intent, is_verified=True)
        payload: Dict[str, Any] = {
            "verified": True,
            "booking_reference": pnr,
            "passenger_name": matched_passenger,
            "status": booking["status"],
        }
        if active_intent in SPECIALIST_INTENTS:
            override_card = self._populate_verified_intent(
                payload, active_intent, pnr, booking, lang
            )
            if override_card is not None:
                return self._respond(payload, card=override_card)
        else:
            payload["next_action"] = "Verified. Proceed with the caller's request."

        return self._respond(payload, card=target_card)

    def _get_booking(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        lang = self._resolve_language(args.get("language"))
        pnr, booking, err = self._require_verified_booking(str(args.get("booking_reference") or ""))
        if err or not booking or not pnr:
            return self._respond(err or {"success": False, "error": "Booking verification required."})

        if self.state.active_intent == "terminal_info":
            if booking["segments"]:
                term_en, term_hi = _format_terminal_info_templates(booking["segments"])
            else:
                term_en = f"Booking {pnr_to_nato(pnr)} currently has no active flight segments."
                term_hi = f"बुकिंग {pnr_to_nato(pnr)} में अभी कोई सक्रिय फ़्लाइट सेगमेंट नहीं है।"
            return self._respond(
                {
                    "booking_reference": pnr,
                    "spoken_text": self._pick_lang(term_en, term_hi, lang),
                    "next_action": "Read spoken_text verbatim now.",
                }
            )

        bk_en, bk_hi = _format_booking_status_templates(booking)
        return self._respond(
            {
                "booking_reference": pnr,
                "status": booking["status"],
                "travel_type": booking["travel_type"],
                "spoken_text": self._pick_lang(bk_en, bk_hi, lang),
                "next_action": "Read spoken_text verbatim now.",
            }
        )

    def _get_flight_status(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        lang = self._resolve_language(args.get("language"))
        booking_reference = args.get("booking_reference")
        flight_number = args.get("flight_number")

        # Path A: Verified booking lookup (runs disruption check internally).
        if booking_reference or (not flight_number and self.state.is_verified):
            pnr, booking, err = self._require_verified_booking(
                str(booking_reference or self.state.verified_booking_ref or "")
            )
            if err or not booking or not pnr:
                return self._respond(
                    err or {"success": False, "error": "Booking verification required."}
                )

            disruption_resp = self._disruption_response(pnr, booking, lang=lang)
            if disruption_resp is not None:
                return self._respond(disruption_resp, card=8 if disruption_resp.get("transferred") else None)

            segments = booking.get("segments") or []
            if not segments:
                en_empty = f"Booking {pnr_to_nato(pnr)} currently has no active flight segments."
                hi_empty = f"बुकिंग {pnr_to_nato(pnr)} में अभी कोई सक्रिय फ़्लाइट सेगमेंट नहीं है।"
                return self._respond(
                    {
                        "booking_reference": pnr,
                        "disruption_eligible": False,
                        "spoken_text": self._pick_lang(en_empty, hi_empty, lang),
                        "next_action": "Read spoken_text verbatim now.",
                    }
                )

            if self.state.active_intent == "terminal_info":
                en_text, hi_text = _format_terminal_info_templates(segments)
            else:
                en_text, hi_text = _format_flight_status_templates(segments)
            return self._respond(
                {
                    "booking_reference": pnr,
                    "disruption_eligible": False,
                    "spoken_text": self._pick_lang(en_text, hi_text, lang),
                    "next_action": "Read spoken_text verbatim now.",
                }
            )

        # Path B: Standalone flight number lookup (no verification needed).
        if not flight_number:
            return self._respond(
                {
                    "found": False,
                    "error": "Provide a flight_number or complete verification for a booking lookup.",
                }
            )

        code = _normalize_flight(str(flight_number))
        if self.state.is_verified and self.state.verified_booking_ref:
            verified_booking = self._bookings.get(self.state.verified_booking_ref)
            if verified_booking and any(
                seg.get("flight_number") == code for seg in verified_booking.get("segments", [])
            ):
                disruption_resp = self._disruption_response(
                    self.state.verified_booking_ref, verified_booking, lang=lang
                )
                if disruption_resp is not None:
                    return self._respond(disruption_resp, card=8 if disruption_resp.get("transferred") else None)

        flight = self._flights.get(code)
        if not flight:
            return self._respond(
                {
                    "found": False,
                    "flight_number": code,
                    "next_action": (
                        f"No flight found for '{code}'. Ask the caller to confirm the flight "
                        "number or check by 6-character PNR."
                    ),
                }
            )

        if self.state.active_intent == "terminal_info":
            en_text, hi_text = _format_terminal_info_templates([flight])
        else:
            en_text, hi_text = _format_flight_status_templates([flight])
        return self._respond(
            {
                "flight_number": code,
                "status": flight["status"],
                "disruption_eligible": False,
                "spoken_text": self._pick_lang(en_text, hi_text, lang),
                "next_action": "Read spoken_text verbatim now.",
            }
        )

    def _get_refund_status(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        lang = self._resolve_language(args.get("language"))
        pnr, booking, err = self._require_verified_booking(str(args.get("booking_reference") or ""))
        if err or not booking or not pnr:
            return self._respond(err or {"success": False, "error": "Booking verification required."})

        disruption_resp = self._disruption_response(
            pnr, booking, lang=lang, active_intent="refund_status"
        )
        if disruption_resp is not None:
            return self._respond(
                disruption_resp, card=8 if disruption_resp.get("transferred") else None
            )

        refund = booking["refund"]
        return self._respond(
            {
                "booking_reference": pnr,
                "disruption_eligible": False,
                "status": refund["status"],
                "amount_inr": refund["amount_inr"],
                "spoken_text": self._pick_lang(
                    refund["status_sentence"], refund["status_sentence_hi"], lang
                ),
                "next_action": "Read spoken_text verbatim now.",
            }
        )

    def _get_baggage_allowance(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        lang = self._resolve_language(args.get("language"))
        pnr, booking, err = self._require_verified_booking(str(args.get("booking_reference") or ""))
        if err or not booking or not pnr:
            return self._respond(err or {"success": False, "error": "Booking verification required."})

        bag = booking["baggage"]
        en_text = (
            f"For booking {pnr_to_nato(pnr)} ({bag['travel_type']} {booking['cabin_class']}), "
            f"your checked baggage allowance is {bag['checked_allowance']} and your cabin baggage "
            f"allowance is {bag['cabin_allowance']}."
        )
        hi_text = (
            f"बुकिंग {pnr_to_nato(pnr)} ({bag['travel_type']} {booking['cabin_class']}) के लिए "
            f"आपकी चेक-इन बैगेज सीमा {bag['checked_allowance']} और केबिन बैगेज सीमा "
            f"{bag['cabin_allowance']} है।"
        )
        return self._respond(
            {
                "booking_reference": pnr,
                "cabin_class": booking["cabin_class"],
                **bag,
                "spoken_text": self._pick_lang(en_text, hi_text, lang),
                "next_action": "Share the allowance clearly (or read spoken_text).",
            }
        )

    def _search_policy_kb(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        question = str(args.get("question") or "")
        travel_type = args.get("travel_type")
        matches = _search_policy_kb(question, travel_type=str(travel_type) if travel_type else None)
        if not matches:
            return self._respond(
                {
                    "success": True,
                    "found": False,
                    "results": [],
                    "requires_transfer": True,
                    "next_action": (
                        "No policy entry found in the knowledge base. Tell the caller this "
                        "specific detail is not available and call transfer_to_human."
                    ),
                }
            )
        return self._respond(
            {
                "success": True,
                "found": True,
                "results": matches,
                "next_action": "Answer concisely using ONLY policy_text above.",
            }
        )

    def _send_whatsapp_reference_request(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        reason = str(args.get("reason") or "voice_capture_failed")
        masked = self.pre_call_ctx.customer_profile["masked_mobile"]
        if self.state.whatsapp_fallback_sent:
            return self._respond(
                {
                    "success": True,
                    "sent": False,
                    "already_sent": True,
                    "channel": "WhatsApp",
                    "destination_masked": masked,
                    "reason": reason,
                    "next_action": "WhatsApp prompt was already sent earlier. Do NOT send again; ask the caller to reply there.",
                }
            )
        self.state.whatsapp_fallback_sent = True
        return self._respond(
            {
                "success": True,
                "sent": True,
                "channel": "WhatsApp",
                "destination_masked": masked,
                "reason": reason,
                "next_action": "Inform the caller briefly that a WhatsApp prompt was sent and wait for their PNR.",
            }
        )

    def _send_selfserve_link(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        intent = str(args.get("intent") or "").strip() or "manage_booking"
        flight_number = args.get("flight_number")
        return self._respond(
            {
                "success": True,
                "sent": True,
                "intent": intent,
                "flight_number": _normalize_flight(str(flight_number)) if flight_number else None,
                "destination_masked": self.pre_call_ctx.customer_profile["masked_mobile"],
                "next_action": "Confirm the self-service link was sent to their registered mobile.",
            }
        )

    def _send_disruption_notice(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        pnr, _, err = self._require_verified_booking(str(args.get("booking_reference") or ""))
        if err or not pnr:
            return self._respond(err or {"success": False, "error": "Booking verification required."})
        flight_number = _normalize_flight(str(args.get("flight_number") or ""))
        masked = self.pre_call_ctx.customer_profile["masked_mobile"]
        if self.state.disruption_notice_sent:
            return self._respond(
                {
                    "success": True,
                    "sent": False,
                    "already_sent": True,
                    "booking_reference": pnr,
                    "flight_number": flight_number,
                    "destination_masked": masked,
                    "next_action": (
                        "Disruption notice was already sent. Do NOT send again."
                        if self.state.transferred
                        else "Disruption notice was already sent. Call transfer_to_human now."
                    ),
                }
            )
        self.state.disruption_notice_sent = True
        return self._respond(
            {
                "success": True,
                "sent": True,
                "booking_reference": pnr,
                "flight_number": flight_number,
                "destination_masked": masked,
                "next_action": "Disruption notice sent. Call transfer_to_human now.",
            }
        )

    def _transfer_to_human(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        if self.state.transferred or self.state.call_ended:
            return self._respond(
                {"success": False, "error": "Call transfer or closure already initiated."}
            )
        reason = str(args.get("reason") or "caller_requested_human").strip()
        self._resolve_language(args.get("language"))
        low = reason.lower()
        if "security" in low or "bomb" in low or "threat" in low or "hijack" in low:
            queue = "Security & Safety Desk"
        elif "loyalty" in low:
            queue = "Loyalty Specialist Desk"
        elif "disruption" in low:
            queue = "Disruption Recovery Desk"
        else:
            queue = "Customer Care Specialist"

        self.state.transferred = True
        self.state.transfer_reason = reason
        self.state.transfer_queue = queue
        self.state.call_outcome = f"transferred:{reason}"
        return self._respond(
            {
                "transferred": True,
                "queue": queue,
                "reason": reason,
                "next_action": f"Tell the caller in one short sentence they are being transferred to {queue}.",
            },
            card=8,
        )

    def _end_call(self, args: Mapping[str, Any]) -> Dict[str, Any]:
        if self.state.call_ended or self.state.transferred:
            return self._respond({"success": False, "error": "Call already ending."})
        reason = str(args.get("reason") or "resolved").strip()
        self.state.call_ended = True
        self.state.call_outcome = f"resolved:{reason}"
        return self._respond(
            {
                "end_call": True,
                "reason": reason,
                "next_action": "Call logged. Say a brief, warm goodbye.",
            },
            card=8,
        )

    # -- post-call CRM payload -----------------------------------------------

    def build_post_call_crm_case(self, transcript_turns: int = 0) -> Dict[str, Any]:
        """Build the simulated post-call ``update_crm_case`` payload (17 structured case/account fields)."""
        p = self.pre_call_ctx.customer_profile
        return {
            "case_id": f"AJ-{self._now.strftime('%y%m%d%H%M')}",
            "airline_name": self.pre_call_ctx.airline_name,
            "scenario": self.pre_call_ctx.scenario,
            "account_id": p["account_id"],
            "caller_name": f"{p['first_name']} {p['last_name']}",
            "masked_mobile": p["masked_mobile"],
            "language": self.state.language,
            "loyalty_tier": (
                self.pre_call_ctx.loyalty_profile["tier"]
                if self.pre_call_ctx.loyalty_profile
                else None
            ),
            "telephony_flag": self.pre_call_ctx.telephony_flag,
            "intent_history": self.intent_history,
            "completed_intents": list(self.state.completed_intents),
            "booking_reference": self.state.verified_booking_ref,
            "is_verified": self.state.is_verified,
            "disruption_found": self.state.disruption_found,
            "disruption_notice_sent": self.state.disruption_notice_sent,
            "transferred": self.state.transferred,
            "transfer_reason": self.state.transfer_reason,
            "transfer_queue": self.state.transfer_queue,
            "call_outcome": self.state.call_outcome or "caller_disconnected",
            "transcript_turns": transcript_turns,
        }
