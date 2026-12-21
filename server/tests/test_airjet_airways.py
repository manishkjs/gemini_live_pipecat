"""Comprehensive unit tests for AirJet Airways prompt cards and airline tool engine."""

from __future__ import annotations

import copy
import json
import unittest
from datetime import datetime, timedelta, timezone

from live_tool_swapper import LiveToolSwapper, context_update_frame
from persona_prompt_cards.airjet_cards import (
    AIRJET_AIRWAYS_CARDS,
    AIRJET_CARD_BY_NUMBER,
    AIRJET_PERSONA_ID,
    COMPLIANCE_GREETING_BARGE_IN_LOCK_SECS,
    COMPLIANCE_GREETING_EN,
    GREETING_STUB,
    INACTIVITY_HANGUP_SECS,
    INACTIVITY_PROMPT_SECS,
    STEP_MARKER,
    VOCAL_TONE,
    format_airjet_prompt_card,
    format_pre_call_tail_context,
    get_airjet_cached_system_instruction,
    get_airjet_live_system_instruction,
    get_airjet_monolithic_system_instruction,
    get_airjet_phase_card,
    get_airjet_root_system_instruction,
    render_session_state,
)
from persona_prompt_cards.types import PhaseCard
from persona_tools.airjet_airways import (
    PRIVILEGED_BOOKING_TOOLS,
    TOOL_GROUP_BY_CARD,
    TOOL_NAMES,
    AirJetAirwaysEngine,
    AirJetPreCallContext,
    AirJetSessionState,
    _format_booking_status_templates,
    _format_flight_status_templates,
    _format_terminal_info_templates,
    _phonetic_similarity,
    build_pre_call_context,
    fetch_active_bookings,
    fetch_customer_profile,
    fetch_loyalty_profile,
    function_schemas,
    pnr_to_nato,
    tools_for_card,
    wire_declarations,
)

IST = timezone(timedelta(hours=5, minutes=30))
FIXED_NOW = datetime(2026, 12, 18, 10, 30, tzinfo=IST)


def _engine(scenario: str = "single_booking", **kwargs) -> AirJetAirwaysEngine:
    return AirJetAirwaysEngine(scenario=scenario, vocal_tone=VOCAL_TONE, now=FIXED_NOW, **kwargs)


def _assert_keys_sorted(tc: unittest.TestCase, node) -> None:
    if isinstance(node, dict):
        keys = list(node.keys())
        tc.assertEqual(keys, sorted(keys), f"Unsorted dict keys: {keys}")
        for k, v in node.items():
            if k in ("required", "enum") and isinstance(v, list):
                tc.assertEqual(v, sorted(v, key=str), f"Unsorted '{k}' array: {v}")
            _assert_keys_sorted(tc, v)
    elif isinstance(node, list):
        for item in node:
            _assert_keys_sorted(tc, item)


class TestCardsAndStaticPrefix(unittest.TestCase):
    def test_constants_and_compliance_greeting(self):
        self.assertEqual(AIRJET_PERSONA_ID, "airjet-airways")
        self.assertEqual(GREETING_STUB, "[CALL_CONNECTED]")
        self.assertEqual(COMPLIANCE_GREETING_BARGE_IN_LOCK_SECS, 8.0)
        self.assertEqual(INACTIVITY_PROMPT_SECS, (15, 30))
        self.assertEqual(INACTIVITY_HANGUP_SECS, 45)
        self.assertEqual(STEP_MARKER, "### CURRENT STEP")
        self.assertIn("aap", VOCAL_TONE)
        self.assertTrue(COMPLIANCE_GREETING_EN.startswith("Welcome to AirJet Airways."))
        self.assertIn("एयरजेट एयरवेज़ में आपका स्वागत है।", COMPLIANCE_GREETING_EN)
        self.assertTrue(
            COMPLIANCE_GREETING_EN.endswith("www dot airjetairways dot com slash privacy.")
        )

    def test_eight_cards_and_lookup(self):
        self.assertEqual(len(AIRJET_AIRWAYS_CARDS), 8)
        self.assertEqual(set(AIRJET_CARD_BY_NUMBER.keys()), set(range(1, 9)))
        expected_ids = [
            "AIRJET_01_TRIAGE",
            "AIRJET_02_VERIFY",
            "AIRJET_03_FLIGHT_STATUS",
            "AIRJET_04_TERMINAL_INFO",
            "AIRJET_05_BOOKING_STATUS",
            "AIRJET_06_REFUND_STATUS",
            "AIRJET_07_BAGGAGE_INFO",
            "AIRJET_08_WRAPUP",
        ]
        for idx, pid in enumerate(expected_ids, start=1):
            card = AIRJET_CARD_BY_NUMBER[idx]
            self.assertIsInstance(card, PhaseCard)
            self.assertEqual(card.phase_id, pid)
            self.assertTrue(card.directive.startswith("Goal:"))
            self.assertIs(get_airjet_phase_card(idx), card)
            self.assertIs(get_airjet_phase_card(str(idx)), card)
            self.assertIs(get_airjet_phase_card(pid), card)
            self.assertIs(get_airjet_phase_card(f"card {idx}"), card)
        self.assertIs(get_airjet_phase_card("flight_status"), AIRJET_CARD_BY_NUMBER[3])
        self.assertIsNone(get_airjet_phase_card("nonexistent"))
        self.assertIsNone(get_airjet_phase_card(99))

    def test_live_and_root_system_instructions_have_single_tail(self):
        step_for_si = format_airjet_prompt_card(AIRJET_CARD_BY_NUMBER[2], for_instruction=True)
        si = get_airjet_live_system_instruction(step_for_si, greeting=False)
        self.assertIn(STEP_MARKER, si)
        self.assertEqual(si.count("Before you speak:"), 1)

        # Even if a caller passes a card formatted with for_instruction=False, tail is not doubled.
        step_with_footer = format_airjet_prompt_card(AIRJET_CARD_BY_NUMBER[2], for_instruction=False)
        si2 = get_airjet_live_system_instruction(step_with_footer, greeting=False)
        self.assertEqual(si2.count("Before you speak:"), 1)

        root = get_airjet_root_system_instruction()
        self.assertIn("START:", root)
        self.assertIn("AIRJET_01_TRIAGE" if "AIRJET_01_TRIAGE" in root else "Triage & Opening", root)
        self.assertEqual(root.count("Before you speak:"), 1)

    def test_static_laminated_manual_invariance_and_tiers(self):
        c1 = get_airjet_cached_system_instruction(tier="compact")
        c2 = get_airjet_cached_system_instruction(tier="compact")
        r1 = get_airjet_cached_system_instruction(tier="rich")
        r2 = get_airjet_cached_system_instruction(tier="rich")
        self.assertEqual(c1, c2)
        self.assertEqual(r1, r2)
        self.assertGreater(len(r1), len(c1) * 2)
        self.assertEqual(get_airjet_monolithic_system_instruction(), c1)

        # Compact tier target: ~1,000-1,600 tokens (char/4 estimate).
        est_compact_tok = len(c1) // 4
        self.assertGreaterEqual(est_compact_tok, 950)
        self.assertLessEqual(est_compact_tok, 1650)

        # Must NEVER contain dates, timestamps, real mock PNRs, surnames, or flight numbers.
        forbidden = [
            "2026-12-18", "18 December", "K7M2QD", "R4N8KP", "M9T3VX", "D6W9PL", "V2P6HJ", "P8C4ZR",
            "AJ-402", "AJ-210", "AJ-518", "AJ-519", "AJ-305", "AJ-309", "AJ-712", "AJ-801",
            "Aarav", "Mehta", "Priya", "Nair", "Rohan", "Kulkarni", "Neha", "Kapoor",
            "Vikram", "Singhania", "Kavita", "Deshmukh", "ACC-882410", "AJ-882410",
            "known_session_id",
        ]
        for manual in (c1, r1):
            for secret in forbidden:
                self.assertNotIn(secret, manual, f"Forbidden dynamic/mock token '{secret}' in manual")
            self.assertIn("tail", manual.lower())
            self.assertIn("5–6 Hindi words", manual)

        with self.assertRaises(ValueError):
            get_airjet_cached_system_instruction(tier="ultra")

    def test_render_session_state_and_tail_context_never_leak_secrets(self):
        poisoned = {
            "intent": "triage",
            "language": "en",
            "caller_first_name": "Aarav",
            "last_name": "Mehta",
            "surname": "Mehta",
            "loyalty_tier": "Gold",
            "member_id": "AJ-882410",
            "account_id": "ACC-882410",
            "telephony_flag": "vip",
            "active_booking_count": 1,
            "is_verified": False,
            "verified_booking_ref": "K7M2QD",
            "verified_passenger_name": "Aarav Mehta",
            "pnr": "K7M2QD",
            "booking_reference": "K7M2QD",
            "flight_number": "AJ-402",
            "session_id": "sess-999",
            "timestamp": "2026-12-18T10:30:00Z",
        }
        rendered = render_session_state(poisoned)
        for leak in ("K7M2QD", "Mehta", "AJ-402", "AJ-882410", "ACC-882410", "sess-999", "2026-12-18"):
            self.assertNotIn(leak, rendered)
        self.assertIn("bookings: 1 (locked)", rendered)
        self.assertIn("verified: false", rendered)

        tail = format_pre_call_tail_context(
            {
                "first_name": "Aarav Mehta",  # surname must be stripped
                "loyalty_tier": "Gold",
                "telephony_flag": "vip",
                "active_booking_count": 2,
                "current_date_ist": "2026-12-18",
                "pnr": "K7M2QD",
                "member_id": "AJ-882410",
            },
            include_date_ist=True,
        )
        self.assertIn("date_ist: 2026-12-18", tail)
        self.assertIn("caller_first_name: Aarav", tail)
        self.assertIn("bookings: 2 active (locked)", tail)
        for leak in ("Mehta", "K7M2QD", "AJ-882410"):
            self.assertNotIn(leak, tail)


class TestDeclarationsAndGroups(unittest.TestCase):
    def test_twelve_sorted_tools_and_sorted_wire_declarations(self):
        self.assertEqual(len(TOOL_NAMES), 12)
        self.assertEqual(list(TOOL_NAMES), sorted(TOOL_NAMES))
        # Pre-call and post-call tools must NOT be registered as in-call LLM tools.
        for excluded in (
            "fetch_customer_profile",
            "fetch_active_bookings",
            "fetch_loyalty_profile",
            "update_crm_case",
        ):
            self.assertNotIn(excluded, TOOL_NAMES)

        decls = wire_declarations()
        self.assertEqual([d["name"] for d in decls], list(TOOL_NAMES))
        _assert_keys_sorted(self, decls)
        for d in decls:
            self.assertEqual(d["parameters"]["type"], "OBJECT")
            self.assertNotIn("behavior", d)
        # Subset preserves alphabetical order.
        sub = wire_declarations(["verify_booking", "end_call"])
        self.assertEqual([d["name"] for d in sub], ["end_call", "verify_booking"])

    def test_function_schemas_pipecat_and_sorted(self):
        schemas = function_schemas()
        self.assertEqual([s.name for s in schemas], list(TOOL_NAMES))
        for s in schemas:
            _assert_keys_sorted(self, s.properties)
            self.assertEqual(s.required, sorted(s.required))
            self.assertNotIn("OBJECT", json.dumps(s.properties))
            self.assertNotIn("STRING", json.dumps(s.properties))

    def test_tool_groups_zero_trust_and_swapper_compat(self):
        self.assertEqual(
            TOOL_GROUP_BY_CARD[1],
            ("end_call", "search_policy_kb", "send_selfserve_link", "set_intent", "transfer_to_human"),
        )
        # Cards 1, 2, 8 never expose privileged booking tools.
        for locked_card in (1, 2, 8):
            self.assertTrue(
                set(TOOL_GROUP_BY_CARD[locked_card]).isdisjoint(PRIVILEGED_BOOKING_TOOLS)
            )
        # Every card's tools_for_card(..., is_verified=False) strictly hides privileged tools.
        for card_num in range(1, 9):
            locked = tools_for_card(card_num, is_verified=False)
            self.assertTrue(set(locked).isdisjoint(PRIVILEGED_BOOKING_TOOLS))
            self.assertEqual(list(locked), sorted(locked))
            unlocked = tools_for_card(card_num, is_verified=True)
            self.assertNotIn("verify_booking", unlocked)
            self.assertNotIn("send_whatsapp_reference_request", unlocked)

        # LiveToolSwapper / context_update_frame integration.
        frame = context_update_frame(wire_declarations(TOOL_GROUP_BY_CARD[1]), system_instruction="SI")
        self.assertEqual(set(frame["context_update"].keys()), {"tools", "systemInstruction"})
        swapper = LiveToolSwapper(wire_declarations, TOOL_GROUP_BY_CARD[1], label="AirJet/Test")
        self.assertEqual(set(swapper.desired), set(TOOL_GROUP_BY_CARD[1]))


class TestPreCallAndZeroTrust(unittest.TestCase):
    def test_all_five_scenarios_and_pre_call_helpers(self):
        for scen, expected_count, expected_flag in (
            ("single_booking", 1, "none"),
            ("connecting_booking", 2, "none"),
            ("disrupted_flight", 1, "known_disruption"),
            ("no_booking", 0, "none"),
            ("vip_caller", 1, "vip"),
        ):
            ctx = build_pre_call_context(scen, now=FIXED_NOW)
            self.assertIsInstance(ctx, AirJetPreCallContext)
            self.assertEqual(len(ctx.active_bookings), expected_count)
            self.assertEqual(ctx.telephony_flag, expected_flag)
            self.assertEqual(ctx.customer_profile, fetch_customer_profile(scen))
            self.assertEqual(ctx.active_bookings, fetch_active_bookings(scen, now=FIXED_NOW))
            self.assertEqual(ctx.loyalty_profile, fetch_loyalty_profile(scen))

        # Caller override preserves surname on single-word override.
        ctx_ov = build_pre_call_context("single_booking", caller_name="Manish", now=FIXED_NOW)
        self.assertEqual(ctx_ov.customer_profile["first_name"], "Manish")
        self.assertEqual(ctx_ov.customer_profile["last_name"], "Mehta")

    def test_zero_trust_gate_blocks_all_booking_tools_before_verification(self):
        e = _engine("single_booking")
        for tool, args in (
            ("get_booking", {"booking_reference": "K7M2QD"}),
            ("get_flight_status", {"booking_reference": "K7M2QD"}),
            ("get_refund_status", {"booking_reference": "K7M2QD"}),
            ("get_baggage_allowance", {"booking_reference": "K7M2QD"}),
            ("send_disruption_notice", {"booking_reference": "K7M2QD", "flight_number": "AJ-402"}),
        ):
            res = e.handle(tool, args)
            self.assertFalse(res.get("success", True), f"{tool} should be blocked unverified")
            self.assertIn("not verified", res["error"].lower())


class TestVerificationAndRoutingFlags(unittest.TestCase):
    def test_phonetic_surname_match_and_two_attempt_transfer(self):
        self.assertEqual(_phonetic_similarity("Mehta", "Mehta"), 1.0)
        self.assertGreaterEqual(_phonetic_similarity("Meta", "Mehta"), 0.80)
        self.assertLess(_phonetic_similarity("Sharma", "Mehta"), 0.80)

        e = _engine("single_booking")
        e.handle("set_intent", {"intent": "booking_status"})
        self.assertEqual(e.active_card, 2)

        r1 = e.handle("verify_booking", {"booking_reference": "K7M2QD", "spoken_surname": "Sharma"})
        self.assertFalse(r1["verified"])
        self.assertEqual(r1["reason"], "surname_mismatch")
        self.assertEqual(r1["attempts_remaining"], 1)
        self.assertFalse(r1["must_transfer"])

        r2 = e.handle("verify_booking", {"booking_reference": "K7M2QD", "spoken_surname": "Verma"})
        self.assertFalse(r2["verified"])
        self.assertEqual(r2["attempts_remaining"], 0)
        self.assertTrue(r2["must_transfer"])

        # 3rd attempt even with the right surname MUST stay locked and NOT mutate active_intent.
        r3 = e.handle(
            "verify_booking",
            {"booking_reference": "K7M2QD", "spoken_surname": "Mehta", "intent": "refund_status"},
        )
        self.assertFalse(r3["verified"])
        self.assertEqual(r3["reason"], "verification_locked")
        self.assertTrue(r3["must_transfer"])
        self.assertEqual(e.state.active_intent, "booking_status")

        # Phonetic match succeeds on fresh engine.
        e2 = _engine("single_booking")
        ok = e2.handle(
            "verify_booking",
            {"booking_reference": "K7M2QD", "spoken_surname": "Meta", "intent": "booking_status"},
        )
        self.assertTrue(ok["verified"])
        self.assertEqual(e2.active_card, 5)
        self.assertIn("Kilo, 7, Mike, 2, Quebec, Delta", ok["spoken_text"])

    def test_pnr_two_attempts_o0_confusion_flight_number_and_whatsapp(self):
        e = _engine("single_booking")
        # Flight number passed as PNR must not burn a PNR attempt.
        fn_res = e.handle("verify_booking", {"booking_reference": "AJ-402", "spoken_surname": "Mehta"})
        self.assertFalse(fn_res["verified"])
        self.assertEqual(fn_res["reason"], "flight_number_not_pnr")
        self.assertEqual(fn_res["attempts_remaining"], 2)

        r1 = e.handle("verify_booking", {"booking_reference": "ZZZZZ1", "spoken_surname": "Mehta"})
        self.assertEqual(r1["attempts_remaining"], 1)
        self.assertFalse(r1["trigger_whatsapp_fallback"])

        r2 = e.handle("verify_booking", {"booking_reference": "ZZZZZ2", "spoken_surname": "Mehta"})
        self.assertEqual(r2["attempts_remaining"], 0)
        self.assertTrue(r2["trigger_whatsapp_fallback"])

        # Calling send_whatsapp_reference_request after verify_booking auto-sent must be idempotent.
        wa = e.handle("send_whatsapp_reference_request", {"reason": "two_failed_pnr_attempts"})
        self.assertFalse(wa["sent"])
        self.assertTrue(wa["already_sent"])
        self.assertTrue(e.state.whatsapp_fallback_sent)

        # 3rd failed PNR must also report whatsapp_sent=False, already_sent=True.
        r3 = e.handle("verify_booking", {"booking_reference": "ZZZZZ3", "spoken_surname": "Mehta"})
        self.assertFalse(r3["whatsapp_sent"])
        self.assertTrue(r3["already_sent"])

        # O/0 confusion fallback (single and mixed O/0).
        e_o0 = _engine("single_booking")
        cloned = copy.deepcopy(e_o0._bookings["K7M2QD"])
        cloned["booking_reference"] = "K0M0QD"
        e_o0._bookings["K0M0QD"] = cloned
        mixed = copy.deepcopy(e_o0._bookings["K7M2QD"])
        mixed["booking_reference"] = "A0BO12"
        e_o0._bookings["A0BO12"] = mixed

        ok1 = e_o0.handle("verify_booking", {"booking_reference": "KOMOQD", "spoken_surname": "Mehta"})
        self.assertTrue(ok1["verified"])
        self.assertEqual(ok1["booking_reference"], "K0M0QD")

        e_mix = _engine("single_booking")
        e_mix._bookings["A0BO12"] = mixed
        ok2 = e_mix.handle("verify_booking", {"booking_reference": "AOB012", "spoken_surname": "Mehta"})
        self.assertTrue(ok2["verified"])
        self.assertEqual(ok2["booking_reference"], "A0BO12")

    def test_pre_verification_routing_flags_fire_before_surname_check(self):
        # V2P6HJ: international + premium (even with WRONG surname, routing flag fires first).
        e_vip = _engine("vip_caller")
        res_vip = e_vip.handle(
            "verify_booking", {"booking_reference": "V2P6HJ", "spoken_surname": "WrongName"}
        )
        self.assertFalse(res_vip["verified"])
        self.assertTrue(res_vip["requires_transfer"])
        self.assertIn("international_booking", res_vip["transfer_reasons"])
        self.assertIn("premium_product", res_vip["transfer_reasons"])
        self.assertNotIn("Dubai", json.dumps(res_vip))
        self.assertNotIn("Singhania", json.dumps(res_vip))

        # After routing-flag transfer, further verify_booking calls must be blocked.
        after_tx = e_vip.handle(
            "verify_booking", {"booking_reference": "K7M2QD", "spoken_surname": "Mehta"}
        )
        self.assertFalse(after_tx["verified"])
        self.assertEqual(after_tx["reason"], "call_already_transferred")

        # P8C4ZR: partner_operated + WCHR.
        e_partner = _engine("no_booking")
        res_p = e_partner.handle(
            "verify_booking", {"booking_reference": "P8C4ZR", "spoken_surname": "Deshmukh"}
        )
        self.assertFalse(res_p["verified"])
        self.assertTrue(res_p["requires_transfer"])
        self.assertIn("partner_operated_flight", res_p["transfer_reasons"])
        self.assertIn("special_service_codes:WCHR", res_p["transfer_reasons"])
        self.assertNotIn("Kavita", json.dumps(res_p))


class TestIntentsTemplatesAndDisruption(unittest.TestCase):
    def test_all_five_intents_en_and_hi(self):
        # 1. Flight status (standalone EN & HI, no verification)
        e = _engine("no_booking")
        e.handle("set_intent", {"intent": "flight_status"})
        self.assertEqual(e.active_card, 3)
        fs_en = e.handle("get_flight_status", {"flight_number": "aj402"})
        self.assertIn("Flight AJ-402 from Delhi to Bengaluru", fs_en["spoken_text"])
        self.assertIn("the gate is not yet published", fs_en["spoken_text"])

        fs_hi = e.handle("get_flight_status", {"flight_number": "AJ-402", "language": "hi"})
        self.assertIn("फ़्लाइट AJ-402", fs_hi["spoken_text"])
        self.assertEqual(e.state.language, "hi")

        # 2. Terminal info (standalone HI carries forward without passing language again)
        e.handle("set_intent", {"intent": "terminal_info"})
        self.assertEqual(e.active_card, 4)
        ti_hi = e.handle("get_flight_status", {"flight_number": "AJ-402"})
        self.assertIn("बोर्डिंग प्रस्थान से 30 मिनट पहले बंद हो जाती है।", ti_hi["spoken_text"])
        ti_en = e.handle("get_flight_status", {"flight_number": "AJ-402", "language": "en"})
        self.assertIn("leaves Delhi from Terminal 3", ti_en["spoken_text"])

        # 3. Booking status (verified EN & HI)
        e2 = _engine("single_booking")
        e2.handle("set_intent", {"intent": "booking_status"})
        v_en = e2.handle("verify_booking", {"booking_reference": "K7M2QD", "spoken_surname": "Mehta"})
        self.assertIn("Your booking Kilo, 7, Mike, 2, Quebec, Delta", v_en["spoken_text"])
        bk_hi = e2.handle("get_booking", {"booking_reference": "K7M2QD", "language": "hi"})
        self.assertIn("आपकी बुकिंग Kilo, 7, Mike, 2, Quebec, Delta", bk_hi["spoken_text"])

        # 4. Refund status (verified EN & HI)
        e2.handle("set_intent", {"intent": "refund_status"})
        self.assertEqual(e2.active_card, 6)
        rf_en = e2.handle("get_refund_status", {"booking_reference": "K7M2QD", "language": "en"})
        self.assertIn("4,850 rupees", rf_en["spoken_text"])
        rf_hi = e2.handle("get_refund_status", {"booking_reference": "K7M2QD", "language": "hi"})
        self.assertIn("4,850 रुपये", rf_hi["spoken_text"])

        # 5. Baggage info (KB + verified allowance EN & HI)
        e2.handle("set_intent", {"intent": "baggage_info"})
        self.assertEqual(e2.active_card, 7)
        kb = e2.handle("search_policy_kb", {"question": "Can I carry a power bank?", "travel_type": "domestic"})
        self.assertTrue(kb["found"])
        self.assertEqual(kb["results"][0]["id"], "KB-BAG-ITEMS")
        bag_en = e2.handle("get_baggage_allowance", {"booking_reference": "K7M2QD", "language": "en"})
        self.assertIn("15 kg", bag_en["spoken_text"])
        bag_hi = e2.handle("get_baggage_allowance", {"booking_reference": "K7M2QD", "language": "hi"})
        self.assertIn("चेक-इन बैगेज सीमा", bag_hi["spoken_text"])

    def test_verify_booking_terminal_info_shortcut(self):
        e = _engine("single_booking")
        res = e.handle(
            "verify_booking",
            {"booking_reference": "K7M2QD", "spoken_surname": "Mehta", "intent": "terminal_info"},
        )
        self.assertTrue(res["verified"])
        self.assertEqual(e.active_card, 4)
        self.assertIn("leaves Delhi from Terminal 3", res["spoken_text"])

    def test_disruption_check_notice_and_transfer(self):
        e = _engine("disrupted_flight")
        e.handle("set_intent", {"intent": "flight_status"})
        v = e.handle("verify_booking", {"booking_reference": "D6W9PL", "spoken_surname": "Kulkarni"})
        dup_dn = e.handle("send_disruption_notice", {"booking_reference": "D6W9PL", "flight_number": "AJ-305"})
        self.assertFalse(dup_dn["sent"])
        self.assertTrue(dup_dn["already_sent"])
        # Consolidated single-hop: verify_booking auto-detects disruption, sends notice, and transfers.
        self.assertTrue(v["disruption_eligible"])
        self.assertTrue(v["disruption_notice_sent"])
        self.assertTrue(v["transferred"])
        self.assertEqual(v["queue"], "Disruption Recovery Desk")
        self.assertTrue(e.state.disruption_notice_sent)
        self.assertTrue(e.state.transferred)
        self.assertEqual(e.active_card, 8)
        # Duplicate transfer_to_human is safely rejected.
        dup = e.handle("transfer_to_human", {"reason": "disruption_recovery"})
        self.assertFalse(dup.get("success", True))

        # Direct tool calls still work on an already-verified booking without pre-transfer.
        e2 = _engine("disrupted_flight")
        e2.handle("set_intent", {"intent": "booking_status"})
        e2.handle("verify_booking", {"booking_reference": "D6W9PL", "spoken_surname": "Kulkarni"})
        fs = e2.handle("get_flight_status", {"booking_reference": "D6W9PL"})
        self.assertTrue(fs["disruption_eligible"])
        self.assertEqual(fs["flight_number"], "AJ-305")
        self.assertTrue(e2.state.disruption_found)

        # Standalone AJ-305 lookup after verifying D6W9PL also catches disruption.
        fs_code = e2.handle("get_flight_status", {"flight_number": "AJ-305"})
        self.assertTrue(fs_code["disruption_eligible"])

        # Refund status on D6W9PL also catches disruption internally.
        rf = e2.handle("get_refund_status", {"booking_reference": "D6W9PL"})
        self.assertTrue(rf["disruption_eligible"])

        notice = e2.handle(
            "send_disruption_notice", {"booking_reference": "D6W9PL", "flight_number": "AJ-305"}
        )
        self.assertTrue(notice["sent"])
        self.assertTrue(e2.state.disruption_notice_sent)

        tx = e2.handle("transfer_to_human", {"reason": "disruption_recovery"})
        self.assertTrue(tx["transferred"])
        self.assertEqual(tx["queue"], "Disruption Recovery Desk")
        self.assertEqual(e2.active_card, 8)

    def test_multi_intent_queue_and_cycle2_carry_forward(self):
        e = _engine("connecting_booking")
        r = e.handle(
            "load_skill",
            {"skill_name": "booking_status", "queued_intents": ["flight_status", "refund_status"]},
        )
        self.assertEqual(r["active_intent"], "booking_status")
        self.assertEqual(r["queued_intents"], ["flight_status", "refund_status"])
        self.assertEqual(e.active_card, 2)

        # Verify R4N8KP (Priya Nair).
        v = e.handle("verify_booking", {"booking_reference": "R4N8KP", "spoken_surname": "Nair"})
        self.assertTrue(v["verified"])
        self.assertEqual(e.active_card, 5)

        # Cycle-2: advance to flight_status -> still verified, connecting + round-trip prefixes.
        r2 = e.handle("set_intent", {"intent": "flight_status"})
        self.assertEqual(r2["queued_intents"], ["refund_status"])
        self.assertTrue(r2["is_verified"])
        self.assertIn("booking_status", e.state.completed_intents)
        fs = e.handle("get_flight_status", {})
        self.assertIn("For your onward journey — For your first flight —", fs["spoken_text"])
        self.assertIn("For your connecting flight —", fs["spoken_text"])
        self.assertIn("Estimated departure is 2:05 PM.", fs["spoken_text"])
        self.assertIn("For your return journey — For your second connecting flight —", fs["spoken_text"])

        # Cycle-2: advance to refund_status and check SECOND booking M9T3VX (same surname Nair).
        r3 = e.handle("set_intent", {"intent": "refund_status"})
        self.assertEqual(r3["queued_intents"], [])
        rf = e.handle("get_refund_status", {"booking_reference": "M9T3VX"})
        self.assertIn("6,200 rupees", rf["spoken_text"])

        # Cancelled booking with 0 segments returns clean message, not empty/crash.
        fs_empty = e.handle("get_flight_status", {"booking_reference": "M9T3VX"})
        self.assertIn("no active flight segments", fs_empty["spoken_text"])

    def test_missing_terminals_and_never_speak_gate_or_null(self):
        base = {
            "flight_number": "AJ-901",
            "origin": "Delhi",
            "destination": "Goa",
            "date": "18 December 2026",
            "status": "On Time",
            "scheduled_departure": "10:00 AM",
            "scheduled_arrival": "12:30 PM",
            "estimated_departure": "10:00 AM",
            "estimated_arrival": "12:30 PM",
            "gate": "A12",  # MUST NEVER be spoken!
        }
        cases = [
            ("3", "1", "You depart from Terminal 3 and arrive at Terminal 1; the gate is not yet published.",
             "leaves Delhi from Terminal 3 at 10:00 AM and lands at Goa Terminal 1."),
            ("3", None, "You depart from Terminal 3; the arrival terminal and gate are not yet published.",
             "and lands at Goa; the arrival terminal is not yet published."),
            ("null", "2", "You arrive at Terminal 2; the departure terminal and gate are not yet published.",
             "the departure terminal is not yet published."),
            (None, "None", "Terminal and gate details are not yet published.",
             "Terminal details for flight AJ-901 are not yet published."),
        ]
        for dep_t, arr_t, exp_fs, exp_ti in cases:
            seg = {**base, "departure_terminal": dep_t, "arrival_terminal": arr_t}
            fs_en, fs_hi = _format_flight_status_templates([seg])
            ti_en, ti_hi = _format_terminal_info_templates([seg])
            self.assertIn(exp_fs, fs_en)
            self.assertIn(exp_ti, ti_en)
            for out in (fs_en, fs_hi, ti_en, ti_hi):
                self.assertNotIn("A12", out)
                self.assertNotIn("Terminal null", out)
                self.assertNotIn("Terminal None", out)

        # Booking status drops "at {TIME}" cleanly when time is missing.
        bk_en, bk_hi = _format_booking_status_templates(
            {
                "booking_reference": "K7M2QD",
                "passengers": ["Aarav Mehta"],
                "status": "Confirmed",
                "journey_summary": {
                    "origin": "Delhi",
                    "destination": "Bengaluru",
                    "date": "18 December 2026",
                    "time": None,
                },
            }
        )
        self.assertTrue(bk_en.endswith("on 18 December 2026."))
        self.assertNotIn("at None", bk_en)
        self.assertNotIn("बजे", bk_hi)
        self.assertEqual(pnr_to_nato("K7M2QD"), "Kilo, 7, Mike, 2, Quebec, Delta")


class TestNegativeCasesModesAndCrm(unittest.TestCase):
    def test_cross_passenger_access_blocked_and_kb_negatives(self):
        e = _engine("single_booking")
        e.handle("verify_booking", {"booking_reference": "K7M2QD", "spoken_surname": "Mehta"})
        for tool in ("get_booking", "get_refund_status", "get_baggage_allowance", "get_flight_status"):
            res = e.handle(tool, {"booking_reference": "P8C4ZR"})
            self.assertFalse(res.get("success", True))
            self.assertIn("different passenger", res["error"].lower())

        # Unknown intent / unknown tool / KB miss / travel_type-only false positive.
        self.assertFalse(e.handle("set_intent", {"intent": "buy_pizza"})["success"])
        self.assertFalse(e.handle("unknown_tool", {})["success"])
        miss = e.handle("search_policy_kb", {"question": "pet iguana fee", "travel_type": "domestic"})
        self.assertFalse(miss["found"])
        self.assertTrue(miss["requires_transfer"])

        # Duplicate terminal actions blocked & failure() helper works.
        self.assertTrue(e.handle("end_call", {"reason": "done"})["end_call"])
        self.assertFalse(e.handle("end_call", {"reason": "again"})["success"])
        self.assertFalse(e.handle("transfer_to_human", {"reason": "late"})["success"])
        fail = e.failure("get_booking")
        self.assertFalse(fail["success"])
        self.assertIn("call_state", fail)

    def test_transfer_queues(self):
        for reason, expected_queue in (
            ("security_bomb_threat", "Security & Safety Desk"),
            ("loyalty_missing_points", "Loyalty Specialist Desk"),
            ("disruption_waiver", "Disruption Recovery Desk"),
            ("unclear_intent", "Customer Care Specialist"),
        ):
            e = _engine()
            res = e.handle("transfer_to_human", {"reason": reason})
            self.assertEqual(res["queue"], expected_queue)

    def test_static_manual_mode_omits_prompt_card_bloat(self):
        e_dyn = _engine(static_manual_mode=False)
        r_dyn = e_dyn.handle("set_intent", {"intent": "flight_status"})
        self.assertIn("prompt_card", r_dyn)
        self.assertIn("call_state", r_dyn)
        self.assertEqual(r_dyn["vocal_tone"], VOCAL_TONE)

        e_static = _engine(static_manual_mode=True)
        r_static = e_static.handle("set_intent", {"intent": "flight_status"})
        self.assertNotIn("prompt_card", r_static)
        self.assertIn("call_state", r_static)
        self.assertIn("next_action", r_static)
        self.assertEqual(e_static.active_card, 3)

        # opening_tail_context works cleanly without leaking secrets.
        tail = e_static.opening_tail_context()
        self.assertIn("caller_first_name: Aarav", tail)
        self.assertNotIn("K7M2QD", tail)

    def test_slots_and_post_call_crm_case(self):
        e = _engine("single_booking")
        slots_before = e.slots()
        self.assertNotIn("verified_booking_ref", slots_before)
        self.assertFalse(slots_before["is_verified"])

        e.handle("set_intent", {"intent": "booking_status"})
        e.handle("verify_booking", {"booking_reference": "K7M2QD", "spoken_surname": "Mehta"})
        e.handle("send_selfserve_link", {"intent": "web_checkin", "flight_number": "aj402"})
        e.handle("end_call", {"reason": "resolved"})

        slots_after = e.slots()
        self.assertEqual(slots_after["verified_booking_ref"], "K7M2QD")
        self.assertTrue(slots_after["call_ended"])

        crm = e.build_post_call_crm_case(transcript_turns=8)
        self.assertGreaterEqual(len(crm), 10)
        self.assertEqual(crm["case_id"], "AJ-2612181030")
        self.assertEqual(crm["account_id"], "ACC-882410")
        self.assertEqual(crm["caller_name"], "Aarav Mehta")
        self.assertEqual(crm["booking_reference"], "K7M2QD")
        self.assertTrue(crm["is_verified"])
        self.assertEqual(crm["transcript_turns"], 8)
        self.assertEqual(crm["call_outcome"], "resolved:resolved")


class TestMicroOrchestrationAndCostOptimizations(unittest.TestCase):
    def test_devanagari_surname_transliteration_matches_and_rejects(self):
        from persona_tools.airjet_airways import _phonetic_similarity

        for hi, en in (
            ("मेहता", "Mehta"),
            ("शर्मा", "Sharma"),
            ("वर्मा", "Verma"),
            ("नायर", "Nair"),
            ("कुलकर्णी", "Kulkarni"),
            ("देशमुख", "Deshmukh"),
            ("सिंघानिया", "Singhania"),
            ("अग्रवाल", "Agarwal"),
        ):
            self.assertGreaterEqual(_phonetic_similarity(hi, en), 0.80, f"{hi} vs {en}")
        self.assertLess(_phonetic_similarity("अग्रवाल", "Mehta"), 0.80)

        e = _engine("single_booking")
        res = e.handle(
            "verify_booking",
            {"booking_reference": "K7M2QD", "spoken_surname": "मेहता", "intent": "booking_status", "language": "hi"},
        )
        self.assertTrue(res["verified"])
        self.assertIn("spoken_text", res)

    def test_verified_set_intent_inlines_spoken_text(self):
        e = _engine("single_booking")
        v = e.handle(
            "verify_booking",
            {"booking_reference": "K7M2QD", "spoken_surname": "Mehta", "intent": "booking_status"},
        )
        self.assertTrue(v["verified"])
        for intent, expected_substr in (
            ("flight_status", "AJ-402"),
            ("terminal_info", "Terminal"),
            ("baggage_info", "15 kg"),
            ("refund_status", "refund"),
        ):
            r = e.handle("set_intent", {"intent": intent})
            self.assertTrue(r["is_verified"])
            self.assertIn("spoken_text", r)
            self.assertIn(expected_substr.lower(), r["spoken_text"].lower(), intent)

    def test_compact_responses_omit_bloat_fields(self):
        e = _engine("single_booking", compact_responses=True)
        r = e.handle("verify_booking", {"booking_reference": "K7M2QD", "spoken_surname": "Mehta", "intent": "booking_status"})
        self.assertTrue(r["verified"])
        self.assertIn("spoken_text", r)
        for bloat in ("vocal_tone", "prompt_card", "call_state"):
            self.assertNotIn(bloat, r)

    def test_micro_tools_zero_trust_and_terse_declarations(self):
        from persona_tools.airjet_airways import LIVE_CACHED_TOOL_NAMES, micro_tools_for_state

        self.assertEqual(len(LIVE_CACHED_TOOL_NAMES), 7)
        for intent in ("triage", "booking_status", "flight_status", "refund_status", "baggage_info", "policy"):
            locked = micro_tools_for_state(intent, is_verified=False)
            self.assertTrue(set(locked).isdisjoint(PRIVILEGED_BOOKING_TOOLS))
            self.assertNotIn("set_intent", locked)
            self.assertEqual(list(locked), sorted(locked))
        self.assertEqual(micro_tools_for_state("booking_status", is_verified=False), ("transfer_to_human", "verify_booking"))
        unlocked = micro_tools_for_state("booking_status", is_verified=True)
        self.assertEqual(unlocked, ("end_call", "search_policy_kb", "set_intent", "transfer_to_human"))

        full_json = json.dumps(wire_declarations(LIVE_CACHED_TOOL_NAMES), separators=(",", ":"))
        terse_json = json.dumps(wire_declarations(LIVE_CACHED_TOOL_NAMES, terse=True), separators=(",", ":"))
        self.assertLess(len(terse_json), len(full_json))

    def test_classify_intent_hint_multilingual_and_negative(self):
        from persona_tools.airjet_airways import classify_intent_hint, wants_selfserve_link

        self.assertEqual(classify_intent_hint("Check my flight status please"), "flight_status")
        self.assertEqual(classify_intent_hint("Mera booking confirm hai kya"), "booking_status")
        self.assertEqual(classify_intent_hint("मेरा बैग कितना kg ले जा सकता हूँ"), "baggage_info")
        self.assertEqual(classify_intent_hint("Where is my refund?"), "refund_status")
        self.assertEqual(classify_intent_hint("Which terminal?"), "terminal_info")
        self.assertEqual(classify_intent_hint("Can I carry a power bank?"), "policy")
        self.assertIsNone(classify_intent_hint("Hello, good morning"))
        self.assertIsNone(classify_intent_hint(""))
        self.assertTrue(wants_selfserve_link("Send me the WhatsApp link"))
        self.assertFalse(wants_selfserve_link("Check my flight"))

    def test_architecture_cache_tier_defaults_and_external_orchestrator(self):
        import asyncio
        import os
        from persona_registry import AirJetAirwaysArchitecture

        prev = os.environ.pop("AIRJET_CACHE_TIER", None)
        try:
            arch_l1 = AirJetAirwaysArchitecture()
            arch_l1.bind_live_model("gemini-live-1", vertex=False)
            self.assertEqual(arch_l1._cache_tier, "rich")
            self.assertEqual(len(arch_l1.get_tool_schemas("live")), 7)

            arch_38_ai = AirJetAirwaysArchitecture()
            arch_38_ai.bind_live_model("gemini-3.8-live", vertex=False)
            self.assertEqual(arch_38_ai._cache_tier, "compact")

            arch_38_v = AirJetAirwaysArchitecture()
            self.assertTrue(arch_38_v.bind_live_model("gemini-3.8-live", vertex=True))
            self.assertTrue(arch_38_v.engine.compact_responses)
            self.assertEqual(len(arch_38_v.get_tool_schemas("live")), 4)

            sent_frames = []

            class _FakeWS:
                async def send(self, payload):
                    sent_frames.append(json.loads(payload))

            class _FakeLLM:
                _session = type("S", (), {"_ws": _FakeWS()})()

            arch_38_v._llm = _FakeLLM()
            asyncio.run(arch_38_v.on_user_transcript("Check my booking status"))
            self.assertEqual(arch_38_v.engine.state.active_intent, "booking_status")
            self.assertEqual(arch_38_v.engine.active_card, 2)
            self.assertEqual(arch_38_v.engine.state.active_card, 2)
            self.assertIn("booking_status", arch_38_v.engine.intent_history)
            self.assertTrue(sent_frames, "Expected context_update frame from external orchestrator")
            decls = sent_frames[-1]["context_update"]["tools"]["tools"][0]["functionDeclarations"]
            tool_names = [d["name"] for d in decls]
            self.assertEqual(tool_names, ["transfer_to_human", "verify_booking"])
            sent_si = sent_frames[-1]["context_update"]["systemInstruction"]["parts"][0]["text"]
            self.assertNotIn("On [CALL_CONNECTED]", sent_si)
            self.assertNotIn("get_flight_status", sent_si)

            # Preview tool schemas match live runtime declarations.
            self.assertEqual(
                len(arch_l1.preview_tool_schemas(None, model="gemini-live-1", vertex=False)),
                7,
            )
            self.assertEqual(
                len(arch_38_v.preview_tool_schemas(None, model="gemini-3.8-live", vertex=True)),
                4,
            )

            # AIRJET_SKIP_CACHED_FAREWELL and queue-safe cached farewell selection.
            prev_skip = os.environ.pop("AIRJET_SKIP_CACHED_FAREWELL", None)
            try:
                picked_bye = arch_38_v._pick_cached_farewell_wav({"end_call": True})
                self.assertIsNotNone(picked_bye)
                self.assertTrue(picked_bye[0].endswith("airjet_goodbye_en_24k.wav"))
                self.assertGreater(len(picked_bye[1]), 0)
                self.assertEqual(picked_bye[2], 24000)

                picked_disrupt = arch_38_v._pick_cached_farewell_wav(
                    {"transferred": True, "reason": "disruption_recovery", "queue": "Disruption Recovery Desk"}
                )
                self.assertIsNotNone(picked_disrupt)
                self.assertTrue(picked_disrupt[0].endswith("airjet_disruption_en_24k.wav"))

                self.assertIsNone(
                    arch_38_v._pick_cached_farewell_wav(
                        {"transferred": True, "reason": "security_threat", "queue": "Security & Safety Desk"}
                    )
                )
                self.assertIsNone(
                    arch_38_v._pick_cached_farewell_wav(
                        {"transferred": True, "reason": "loyalty_missing_points", "queue": "Loyalty Specialist Desk"}
                    )
                )

                os.environ["AIRJET_SKIP_CACHED_FAREWELL"] = "1"
                self.assertIsNone(arch_38_v._pick_cached_farewell_wav({"end_call": True}))
            finally:
                os.environ.pop("AIRJET_SKIP_CACHED_FAREWELL", None)
                if prev_skip is not None:
                    os.environ["AIRJET_SKIP_CACHED_FAREWELL"] = prev_skip

            # R2-2: Reconnect setup_system_instruction omits Turn-0 greeting and equals _live_instruction().
            arch_reconn = AirJetAirwaysArchitecture()
            arch_reconn.bind_live_model("gemini-3.8-live", vertex=True)
            initial_si = arch_reconn.setup_system_instruction()
            self.assertIn("On [CALL_CONNECTED]", initial_si)
            arch_reconn._sessions = 1
            arch_reconn.engine.handle(
                "verify_booking",
                {"booking_reference": "K7M2QD", "spoken_surname": "Mehta", "intent": "booking_status"},
            )
            reconn_si = arch_reconn.setup_system_instruction()
            self.assertNotIn("On [CALL_CONNECTED]", reconn_si)
            self.assertIn("Opening done; never greet again.", reconn_si)
            self.assertEqual(reconn_si, arch_reconn._live_instruction())

            # R2-1: voice=None (cloned voice) blocks Aoede external TTS offload; voice="Aoede" allows it.
            prev_tts = os.environ.get("AIRJET_EXTERNAL_TTS_READOUT")
            prev_key = os.environ.get("GEMINI_API_KEY")
            try:
                os.environ["AIRJET_EXTERNAL_TTS_READOUT"] = "1"
                os.environ["GEMINI_API_KEY"] = "test-key"
                sink = type("Sink", (), {"queue_frame": staticmethod(lambda *a, **k: asyncio.sleep(0))})()
                arch_reconn.attach_audio_output(sink, voice=None)
                self.assertFalse(asyncio.run(arch_reconn._try_offload_spoken_text_tts("Test readout")))

                from persona_registry import _AIRJET_TTS_RAM_CACHE
                _AIRJET_TTS_RAM_CACHE[("Aoede", "__unit_test_cached__")] = b"\x00\x00" * 480
                try:
                    arch_reconn.attach_audio_output(sink, voice="Aoede")

                    async def _probe_aoede():
                        ok = await arch_reconn._try_offload_spoken_text_tts("__unit_test_cached__")
                        await asyncio.sleep(0)
                        return ok

                    self.assertTrue(asyncio.run(_probe_aoede()))
                finally:
                    _AIRJET_TTS_RAM_CACHE.pop(("Aoede", "__unit_test_cached__"), None)
            finally:
                if prev_tts is None:
                    os.environ.pop("AIRJET_EXTERNAL_TTS_READOUT", None)
                else:
                    os.environ["AIRJET_EXTERNAL_TTS_READOUT"] = prev_tts
                if prev_key is None:
                    os.environ.pop("GEMINI_API_KEY", None)
                else:
                    os.environ["GEMINI_API_KEY"] = prev_key

            # R5: Static cached Live 1 disruption via get_flight_status auto-sends notice and transfers
            # without instructing the model to call undeclared send_disruption_notice.
            arch_disrupt = AirJetAirwaysArchitecture(scenario="disrupted_flight")
            arch_disrupt.bind_live_model("gemini-live-1", vertex=False)
            v_dis = arch_disrupt.engine.handle(
                "verify_booking",
                {"booking_reference": "D6W9PL", "spoken_surname": "Kulkarni", "intent": "booking_status"},
            )
            self.assertTrue(v_dis["verified"])
            gfs = arch_disrupt.engine.handle("get_flight_status", {"booking_reference": "D6W9PL"})
            self.assertTrue(gfs["disruption_eligible"])
            self.assertTrue(gfs["disruption_notice_sent"])
            self.assertTrue(gfs["transferred"])
            self.assertEqual(gfs["queue"], "Disruption Recovery Desk")
            self.assertEqual(arch_disrupt.engine.active_card, 8)
            self.assertNotIn("send_disruption_notice", gfs["next_action"])
            self.assertTrue(arch_disrupt.engine.state.disruption_notice_sent)
            self.assertNotIn("send_disruption_notice", get_airjet_cached_system_instruction(tier="rich"))
            self.assertNotIn("send_disruption_notice", get_airjet_cached_system_instruction(tier="compact"))

            # R3-2: Direct get_refund_status disruption emits refund-waiver wording and card 8.
            arch_ref = AirJetAirwaysArchitecture(scenario="disrupted_flight")
            v_ref = arch_ref.engine.handle(
                "verify_booking",
                {"booking_reference": "D6W9PL", "spoken_surname": "Kulkarni", "intent": "booking_status"},
            )
            self.assertTrue(v_ref["verified"])
            ref_dis = arch_ref.engine.handle(
                "get_refund_status", {"booking_reference": "D6W9PL", "language": "en"}
            )
            self.assertTrue(ref_dis["disruption_eligible"])
            self.assertTrue(ref_dis["transferred"])
            self.assertIn("disruption waiver", ref_dis["spoken_text"])
            self.assertEqual(arch_ref.engine.active_card, 8)
        finally:
            if prev is not None:
                os.environ["AIRJET_CACHE_TIER"] = prev


if __name__ == "__main__":
    unittest.main()
