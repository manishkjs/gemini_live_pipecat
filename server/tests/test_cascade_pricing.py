"""Provider-request accounting regressions; no credentials or network calls."""
import ast
import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cascade_pricing import CascadeCostLedger, quote, rate_card
from cascade_metering import billed_duration, observe_tokens


def record(model="gemini-3.5-flash-lite", **extra):
    return dict(stage="llm", model=model, provider="vertex", region="global", complete=True,
                input_mode="text", usage=dict(prompt_token_count=1000, candidates_token_count=200,
                thoughts_token_count=100, cached_content_token_count=400, total_token_count=1300), **extra)


def test_llm_cache_is_subtracted_and_thinking_is_charged():
    value, issue, _ = quote(record())
    assert issue is None
    assert value == Decimal("0.000942")  # 600*.30 + 400*.03 + 300*2.50, per million.


def test_exact_model_provider_and_promotion_dates():
    assert rate_card("llm", "gemini-3.5-flash-lite-unknown", "vertex") is None
    assert rate_card("llm", "gemini-3.5-flash-lite", "other") is None
    assert rate_card("llm", "gemini-3.7-flash", "vertex", at="2026-12-31")["text_in"] == "0.75"
    assert rate_card("llm", "gemini-3.7-flash", "vertex", at="2027-01-01")["text_out"] == "7.50"
    assert Decimal(rate_card("llm", "gemini-3.5-flash-lite", "vertex", "us-central1")["text_in"]) == Decimal(".33")


def test_invalid_and_unreconciled_usage_stays_unknown():
    for mutation in ({"prompt_token_count": -1}, {"thoughts_token_count": True},
                     {"total_token_count": 9999}, {"cached_content_token_count": 1001},
                     {"traffic_type": "PROVISIONED_THROUGHPUT"}):
        r = record()
        r["usage"].update(mutation)
        assert quote(r)[0] is None


def test_audio_and_cache_modalities_for_skip_stt():
    r = record("gemini-2.5-flash")
    r["input_mode"] = "audio"
    assert quote(r)[0] is None
    r["usage"].update(prompt_tokens_details=[{"modality": "TEXT", "token_count": 600}, {"modality": "AUDIO", "token_count": 400}],
                      cache_tokens_details=[{"modality": "TEXT", "token_count": 200}, {"modality": "AUDIO", "token_count": 200}])
    assert quote(r)[0] == Decimal("0.001096")


def test_named_and_cloned_chirp_use_different_skus_and_unicode_characters():
    r = dict(stage="tts", provider="cloud-tts", complete=True, usage={"characters": len("नमस्ते 👋\n")})
    named = quote(dict(r, model="chirp3-hd"))[0]
    cloned = quote(dict(r, model="chirp3-instant-custom-voice"))[0]
    assert cloned == named * 2
    assert named == Decimal(len("नमस्ते 👋\n")) * Decimal(".00003")


def test_gemini_tts_charges_input_and_audio_output():
    r = dict(stage="tts", model="gemini-3.1-flash-tts-preview", provider="vertex", complete=True,
             usage={"prompt_token_count": 100, "candidates_token_count": 250, "total_token_count": 350})
    assert quote(r)[0] == Decimal(".0051")
    assert quote(dict(r, model="gemini-2.5-pro-preview-tts"))[0] == Decimal(".0051")
    # Gemini 3.8 Flash TTS ($0.50/1M in, $9.00/1M audio out) on AI Studio (provider="gemini"):
    # 100 * 0.50/1M + 250 * 9.00/1M = 0.00005 + 0.00225 = 0.00230
    r38 = dict(stage="tts", model="gemini-3.8-flash-tts", provider="gemini", complete=True,
               usage={"prompt_token_count": 100, "candidates_token_count": 250, "total_token_count": 350})
    assert quote(r38)[0] == Decimal(".0023")
    # Gemini 3.8 Flash Lite TTS ($0.50/1M in, $6.00/1M audio out) on AI Studio (provider="gemini"):
    # 100 * 0.50/1M + 250 * 6.00/1M = 0.00005 + 0.00150 = 0.00155
    r38_lite = dict(stage="tts", model="gemini-3.8-flash-lite-tts", provider="gemini", complete=True,
                    usage={"prompt_token_count": 100, "candidates_token_count": 250, "total_token_count": 350})
    assert quote(r38_lite)[0] == Decimal(".00155")


def test_transcribe_rate_is_token_based_but_unverified_scope_is_not_billed():
    r = dict(stage="stt", model="gemini-3.5-transcribe-live", provider="gemini", complete=True,
             usage={"prompt_token_count": 1500, "response_token_count": 175, "total_token_count": 1675})
    assert quote(r)[0] is None
    assert quote(dict(r, scope_verified=True))[0] == Decimal(".008925")
    assert rate_card("stt", "gemini-3.5-transcribe-live-preview", "vertex")["audio_in"] == "3.50"


def test_cloud_speech_billed_duration_and_missing_field():
    assert billed_duration(None) is None
    assert billed_duration(SimpleNamespace(_pb=SimpleNamespace(HasField=lambda _: False), total_billed_duration=timedelta())) is None
    assert billed_duration(SimpleNamespace(total_billed_duration=timedelta(seconds=61))) == 61
    r = dict(stage="stt", model="chirp_3", provider="cloud-speech-v2", complete=True, usage={"billed_seconds": 61})
    assert quote(r)[0] == Decimal(61) * Decimal(".016") / 60


def test_stream_revisions_replace_and_distinct_requests_add():
    ledger = CascadeCostLedger("call", skip_stt=True)
    a = ledger.begin("llm", "gemini-3.5-flash-lite", "vertex")
    ledger.update(a, **record())
    ledger.update(a, **record())
    b = ledger.begin("llm", "gemini-3.5-flash-lite", "vertex")
    ledger.update(b, **record())
    snapshot = ledger.snapshot()
    assert snapshot["known_usd"] == "0.001884"
    assert snapshot["complete"] is False  # TTS has not reported; not a free stage.
    assert snapshot["stages"][0]["disabled"] is True
    assert snapshot["stages"][1]["requests"] == 2
    assert CascadeCostLedger("another").snapshot()["known_usd"] == "0"


def test_failed_or_interrupted_requests_are_explicitly_partial():
    ledger = CascadeCostLedger("call")
    key = ledger.begin("tts", "chirp3-hd", "cloud-tts")
    ledger.update(key, complete=False, usage={"characters": 500}, issue="interrupted")
    stage = ledger.snapshot()["stages"][2]
    assert stage["known_usd"] == "0"
    assert stage["issues"] == ["interrupted"]


def test_actual_llm_stream_keeps_last_metadata_and_meter_is_optional():
    source = ast.parse((Path(__file__).parents[1] / "agent.py").read_text())
    cls = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == "_MeteredGeminiLLMMixin")
    method = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_stream_content")
    emit_usage = True
    class FakeBase:
        async def _stream_content(self, context):
            async def chunks():
                if emit_usage:
                    yield SimpleNamespace(usage_metadata={"prompt_token_count": 5, "cached_content_token_count": 3, "candidates_token_count": 200, "total_token_count": 205})
                    yield SimpleNamespace(usage_metadata={"prompt_token_count": 1000, "candidates_token_count": 200, "total_token_count": 1200})
                # Gemma 4 MaaS emits empty usageMetadata={} chunks alongside text chunks; must not overwrite real usage!
                yield SimpleNamespace(usage_metadata=SimpleNamespace(prompt_token_count=None, total_token_count=None))
            return chunks()
    ns = dict(FakeBase=FakeBase, observe_tokens=observe_tokens, publish_cost=AsyncMock())
    extracted = ast.ClassDef(name="Metered", bases=[ast.Name(id="FakeBase", ctx=ast.Load())], keywords=[], body=[method], decorator_list=[])
    exec(compile(ast.fix_missing_locations(ast.Module(body=[extracted], type_ignores=[])), "actual_llm_method", "exec"), ns)
    async def run():
        nonlocal emit_usage
        service = ns["Metered"]()
        service._settings = SimpleNamespace(model="gemini-3.5-flash-lite")
        service._location = "global"
        # Unmetered passthrough merges cached_content_token_count across chunks and runs without _MeteredGeminiLLMMixin in globals()
        assert len([x async for x in await service._stream_content(None)]) == 3
        assert service._last_merged_usage["prompt_token_count"] == 1000
        assert service._last_merged_usage["cached_content_token_count"] == 3
        # Metered stream bills 997 uncached * $0.30/1M + 3 cached * $0.03/1M + 200 out * $2.50/1M = $0.00079919
        service._cascade_meter = CascadeCostLedger("call")
        assert len([x async for x in await service._stream_content(None)]) == 3
        assert len(service._cascade_meter.records) == 1
        assert service._cascade_meter.snapshot()["stages"][1]["known_usd"] == "0.00079919"
        # Cross-turn reset: if the next turn emits zero usage metadata (e.g. interrupted before usage),
        # _last_merged_usage and _last_usage_metadata MUST be cleared rather than leaking Turn 1's counts.
        emit_usage = False
        assert len([x async for x in await service._stream_content(None)]) == 1
        assert service._last_merged_usage is None
        assert service._last_usage_metadata is None
    asyncio.run(run())


def extracted_method(class_name, method_name, base, namespace, filename="agent.py"):
    source = ast.parse((Path(__file__).parents[1] / filename).read_text())
    cls = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    method = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == method_name)
    node = ast.ClassDef(name="Subject", bases=[ast.Name(id="Base", ctx=ast.Load())], keywords=[], body=[method], decorator_list=[])
    namespace["Base"] = base
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), "actual_provider_method", "exec"), namespace)
    return namespace["Subject"]


def test_gemini_tts_reads_usage_only_chunk_and_interruption_is_partial():
    import tts_script
    from google.genai import types
    class FakeBase:
        async def start_ttfb_metrics(self): pass
        async def stop_ttfb_metrics(self): pass
    frames = lambda *args, **kwargs: SimpleNamespace(args=args, kwargs=kwargs)
    ns = dict(types=types, tts_script=tts_script, observe_tokens=observe_tokens, publish_cost=AsyncMock(),
              logger=SimpleNamespace(debug=lambda *a: None, exception=lambda *a: None),
              TTSAudioRawFrame=frames, TTSStoppedFrame=frames, ErrorFrame=frames)
    cls = extracted_method("CustomVertexGeminiTTSService", "run_tts", FakeBase, ns)
    async def run():
        async def chunks():
            yield SimpleNamespace(usage_metadata=None, candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b'\0' * 32))]))])
            yield SimpleNamespace(candidates=None, usage_metadata={"prompt_token_count": 100, "candidates_token_count": 250, "total_token_count": 350})
        async def generate(**kwargs): return chunks()
        service = cls()
        service._settings = SimpleNamespace(model="gemini-3.1-flash-tts-preview", voice="Aoede")
        service._voice_prompt = None
        service._language_code = "hi-IN"
        service._cost_region = "global"
        service.sample_rate, service.chunk_size = 24000, 32
        service._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=generate)))
        service._cascade_meter = CascadeCostLedger("call")
        assert len([f async for f in service.run_tts("नमस्ते", "context")]) == 1
        assert service._cascade_meter.snapshot()["stages"][2]["known_usd"] == "0.0051"
        interrupted = service.run_tts("Next sentence", "context")
        await anext(interrupted)
        await interrupted.aclose()
        stage = service._cascade_meter.snapshot()["stages"][2]
        assert stage["requests"] == 2 and not stage["complete"]
        assert stage["known_usd"] == "0.0051"  # Previously measured audio is retained.
    asyncio.run(run())


def test_chirp_character_count_is_recorded_after_stream_finishes():
    class FakeBase:
        async def _stream_tts(self, *args): yield "audio"
    ns = dict(publish_cost=AsyncMock())
    cls = extracted_method("CustomGoogleTTSService", "_stream_tts", FakeBase, ns)
    async def run():
        service = cls()
        service._voice_cloning_key = "DUMMY_ONLY"
        service._settings = SimpleNamespace(voice="en-US-Chirp3-HD-Aoede")
        service._cascade_meter = CascadeCostLedger("call")
        text = "नमस्ते 👋\n"
        assert [f async for f in service._stream_tts(None, text, "ctx")] == ["audio"]
        stage = service._cascade_meter.snapshot()["stages"][2]
        assert stage["complete"]
        assert Decimal(stage["known_usd"]) == Decimal(len(text)) * Decimal(".00006")
        service._voice_cloning_key = None
        service._settings.voice = "en-US-Journey-F"
        assert [f async for f in service._stream_tts(None, text, "ctx")] == ["audio"]
        stage = service._cascade_meter.snapshot()["stages"][2]
        assert not stage["complete"]  # An unverified voice SKU is not priced as Chirp.
    asyncio.run(run())


def test_all_persona_declarations_survive_actual_sdk_conversion():
    from google.genai.types import GenerateContentConfig
    from persona_registry import get_persona_architecture
    for persona in ("lamborghini-concierge", "car-negotiator", "ananya-advisor", "kavya-glass-buddy"):
        arch = get_persona_architecture(persona)
        for engine in ("live", "cascade"):
            schemas = arch.get_tool_schemas(engine=engine)
            declarations = [s.to_default_dict() for s in schemas]
            config = GenerateContentConfig(tools=[{"function_declarations": declarations}])
            names = [f.name for t in config.tools for f in t.function_declarations]
            assert names == [s.name for s in schemas]
            if engine == "cascade": assert "switch_phase" not in names


def test_normal_cascade_tts_setup_works_with_and_without_stt():
    import tts_script
    import voice_profiles
    from pipecat.transcriptions.language import Language
    source = ast.parse((Path(__file__).parents[1] / "agent.py").read_text())
    fn = next(n for n in source.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_agent")
    start = next(i for i, n in enumerate(fn.body) if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "is_clone")
    end = next(i for i, n in enumerate(fn.body) if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "turn_tracker")
    code = compile(ast.Module(body=fn.body[start:end], type_ignores=[]), "actual_tts_setup", "exec")
    for skip in (False, True):
        calls = []
        ns = dict(clean_tts_model="gemini-3.1-flash-tts-preview", tts_voice="Aoede", custom_voice_key=None,
                  gemini_voice_key=None, stt_language="hi-IN", project_id="dummy", location="us-central1",
                  tts_voice_prompt=None, tts_style=None, tts_accent=None, tts_pitch=None, tts_pace=1.0,
                  tts_pace_label=None, tts_script=tts_script, voice_profiles=voice_profiles,
                  MarkdownTextFilter=lambda: None, strip_markdown=tts_script.strip_markdown,
                  CustomVertexGeminiTTSService=lambda **kwargs: calls.append(kwargs))
        if not skip: ns["stt_languages"] = [Language.HI_IN]
        exec(code, ns)
        assert len(calls) == 1 and calls[0]["language_code"] == "hi-IN"


def test_active_cloud_stream_keeps_reported_subtotal_but_not_complete_total():
    meter = CascadeCostLedger("call")
    key = meter.begin("stt", "chirp_3", "cloud-speech-v2", in_flight=True)
    meter.update(key, complete=True, usage={"billed_seconds": 60})
    stage = meter.snapshot()["stages"][0]
    assert stage["known_usd"] == "0.016" and not stage["complete"]


def test_skip_stt_keeps_stt_stage_disabled_and_zero_cost(monkeypatch):
    import sys
    from types import ModuleType
    cloud_types = ModuleType("google.cloud.speech_v2.types")
    decoding = lambda **kwargs: SimpleNamespace(**kwargs)
    decoding.AudioEncoding = SimpleNamespace(LINEAR16=1)
    cloud_types.cloud_speech = SimpleNamespace(
        RecognitionConfig=decoding, ExplicitDecodingConfig=decoding, RecognizeRequest=decoding)
    monkeypatch.setitem(sys.modules, "google.cloud.speech_v2.types", cloud_types)
    ns = dict(asyncio=asyncio, billed_duration=billed_duration, publish_cost=AsyncMock(),
              logger=SimpleNamespace(debug=lambda *a: None, info=lambda *a: None,
                                     warning=lambda *a: None, error=lambda *a: None))
    cls = extracted_method("AudioAccumulator", "_run_parallel_stt", object, ns, "processors/audio_accumulator.py")

    async def run():
        # 1. When skip_stt=True, AudioAccumulator(enable_parallel_stt=False) NEVER spawns _run_parallel_stt
        # (zero Cloud Speech v2 recognize calls -> true $0 STT spend) and CascadeCostLedger(skip_stt=True) stays disabled ($0).
        from processors.audio_accumulator import AudioAccumulator
        from pipecat.frames.frames import AudioRawFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
        from pipecat.processors.frame_processor import FrameDirection

        ctx_msgs = []
        fake_ctx = SimpleNamespace(
            messages=ctx_msgs,
            add_audio_frames_message=lambda audio_frames, text: ctx_msgs.append({"role": "user", "content": "audio_blob"}),
        )
        acc = AudioAccumulator(fake_ctx, project_id="dummy", stt_languages=["hi-IN"], cost_meter=None, enable_parallel_stt=False)
        acc.push_frame = AsyncMock()
        acc.broadcast_interruption = AsyncMock()
        acc._run_parallel_stt = AsyncMock()
        await acc.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await acc.process_frame(AudioRawFrame(b"\x00\x01" * 160, 16000, 1), FrameDirection.DOWNSTREAM)
        await acc.process_frame(VADUserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        acc._run_parallel_stt.assert_not_called()
        assert acc._stt_task is None

        ledger_skipped = CascadeCostLedger("call-skip", skip_stt=True)
        service_no_meter = cls()
        service_no_meter._cascade_meter = None
        service_no_meter._project_id, service_no_meter._stt_languages = "dummy", ["hi-IN"]
        service_no_meter._get_stt_client = AsyncMock(
            return_value=SimpleNamespace(
                recognize=AsyncMock(return_value=SimpleNamespace(results=[], metadata=SimpleNamespace(total_billed_duration=timedelta(seconds=5))))
            )
        )
        await service_no_meter._run_parallel_stt(b"audio")
        stt_stage = ledger_skipped.snapshot()["stages"][0]
        assert stt_stage["disabled"] is True
        assert stt_stage["known_usd"] == "0"
        assert stt_stage["complete"] is True
        assert stt_stage["requests"] == 0

        # Even if a record were accidentally written to stt while skip_stt=True, STT remains disabled ($0).
        stray = ledger_skipped.begin("stt", "chirp_3", "cloud-speech-v2", "us")
        ledger_skipped.update(stray, complete=True, usage={"billed_seconds": 60})
        stt_stage_after = ledger_skipped.snapshot()["stages"][0]
        assert stt_stage_after["disabled"] is True
        assert stt_stage_after["known_usd"] == "0"

        # 2. When skip_stt=False and a meter is explicitly attached, billed_duration is metered as expected.
        for duration, cancelled in ((timedelta(seconds=2), False), (None, False), (None, True)):
            async def recognize(**kwargs):
                if cancelled:
                    raise asyncio.CancelledError()
                return SimpleNamespace(results=[], metadata=SimpleNamespace(total_billed_duration=duration))
            service = cls()
            service._cascade_meter = CascadeCostLedger("call", skip_stt=False)
            service._project_id, service._stt_languages = "dummy", ["hi-IN"]
            service._get_stt_client = AsyncMock(return_value=SimpleNamespace(recognize=recognize))
            await service._run_parallel_stt(b"audio")
            stage = service._cascade_meter.snapshot()["stages"][0]
            assert stage["requests"] == 1 and not stage["disabled"]
            assert stage["complete"] is (duration is not None)
            if duration is not None:
                assert Decimal(stage["known_usd"]) == Decimal(2) * Decimal(".016") / 60
            else:
                assert stage["issues"]
    asyncio.run(run())


def test_gemma_4_maas_pricing_and_llm_cache_hit_rate_summary():
    card = rate_card("llm", "gemma-4-26b-a4b-it-maas", "vertex", "global")
    assert card is not None
    assert card["text_in"] == "0.15"
    assert card["cached_text_in"] == "0.015"
    assert card["text_out"] == "0.60"
    # Frontend cascade-cost.ts requires every value in rates[] to be a string
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in card.items())

    # Gemma 4 MaaS is strictly Vertex AI global text-only
    assert rate_card("llm", "gemma-4-26b-a4b-it-maas", "gemini", "global") is None
    assert rate_card("llm", "gemma-4-26b-a4b-it-maas", "vertex", "us-central1") is None

    # 600 uncached in * $0.15/1M + 400 cached in * $0.015/1M + 200 out * $0.60/1M
    # = $0.000090 + $0.000006 + $0.000120 = $0.000216 (40% cache hit rate)
    r = dict(
        stage="llm",
        model="gemma-4-26b-a4b-it-maas",
        provider="vertex",
        region="global",
        complete=True,
        input_mode="text",
        usage=dict(
            prompt_token_count=1000,
            candidates_token_count=200,
            cached_content_token_count=400,
            total_token_count=1200,
        ),
    )
    value, issue, quoted_card = quote(r)
    assert issue is None
    assert value == Decimal("0.000216")
    assert all(isinstance(v, str) for v in quoted_card.values())

    # Tool-call turn where candidates_token_count is None/omitted and cached_content_token_count=1500/2000 (75% hit)
    ledger = CascadeCostLedger("sess-cache", skip_stt=False)
    k1 = ledger.begin("llm", "gemini-3.8-flash", "vertex", "global", date="2026-10-29", input_mode="text")
    ledger.update(
        k1,
        complete=True,
        usage={
            "prompt_token_count": 2000,
            "cached_content_token_count": 1500,
            "thoughts_token_count": 40,
            "total_token_count": 2040,
        },
    )
    snap = ledger.snapshot()
    llm_stage = snap["stages"][1]
    assert llm_stage["complete"] is True
    assert llm_stage["prompt_tokens"] == 2000
    assert llm_stage["cached_tokens"] == 1500
    assert llm_stage["uncached_prompt_tokens"] == 500
    assert llm_stage["output_tokens"] == 40
    assert llm_stage["cache_hit_rate"] == 0.75
    # 500 * $0.75/1M + 1500 * $0.075/1M + 40 * $3.75/1M = 0.000375 + 0.0001125 + 0.000150 = 0.0006375
    assert Decimal(llm_stage["known_usd"]) == Decimal("0.0006375")

    # Split-rate audio+text model (gemini-2.5-flash) with implicit prefix cache hit when cache_tokens_details is omitted
    r_split_cache = dict(
        stage="llm",
        model="gemini-2.5-flash",
        provider="vertex",
        region="global",
        complete=True,
        input_mode="audio",
        usage=dict(
            prompt_token_count=2000,
            candidates_token_count=100,
            cached_content_token_count=1500,
            prompt_tokens_details=[{"modality": "TEXT", "token_count": 1800}, {"modality": "AUDIO", "token_count": 200}],
            total_token_count=2100,
        ),
    )
    split_val, split_issue, _ = quote(r_split_cache)
    assert split_issue is None
    # 1500 cached text @ $0.03 + 300 uncached text @ $0.30 + 200 audio @ $1.00 + 100 out @ $2.50
    # = 0.000045 + 0.000090 + 0.000200 + 0.000250 = 0.000585
    assert split_val == Decimal("0.000585")
    ledger_split = CascadeCostLedger("sess-split", skip_stt=True)
    ks = ledger_split.begin("llm", "gemini-2.5-flash", "vertex", "global", date="2026-10-29", input_mode="audio")
    ledger_split.update(ks, complete=True, usage=r_split_cache["usage"])
    assert ledger_split.snapshot()["stages"][1]["estimated"] is True
    assert snap["stages"][1]["estimated"] is False

    # Raw audio input mode must fail closed on a text-only model card
    r_audio = dict(r, input_mode="audio")
    audio_val, audio_issue, _ = quote(r_audio)
    assert audio_val is None
    assert "does not list audio input rates" in (audio_issue or "")

    # AI Studio Gemma 4 fallback/direct card quotes $0 with string rate fields and rejects audio input
    ai_card = rate_card("llm", "gemma-4-26b-a4b-it", "gemini", "global")
    assert ai_card is not None
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in ai_card.items())
    r_ai = dict(
        stage="llm",
        model="gemma-4-26b-a4b-it",
        provider="gemini",
        region="global",
        complete=True,
        input_mode="text",
        usage=dict(prompt_token_count=900, candidates_token_count=120, total_token_count=1020),
    )
    ai_val, ai_issue, _ = quote(r_ai)
    assert ai_issue is None
    assert ai_val == Decimal("0")
    ai_audio_val, ai_audio_issue, _ = quote(dict(r_ai, input_mode="audio"))
    assert ai_audio_val is None
    assert "does not list audio input rates" in (ai_audio_issue or "")


def test_clipper_eap_rate_card_and_quote():
    clipper_card = rate_card("stt", "clipper", "vertex", "us")
    assert clipper_card is not None
    assert clipper_card["audio_in"] == "0"
    assert clipper_card["text_out"] == "0"
    assert rate_card("stt", "clipper", "gemini", "us") is None

    # Clipper stays $0 and complete even after real usage_metadata merges with audio_seconds.
    ledger = CascadeCostLedger("clipper-call")
    key = ledger.begin(
        "stt",
        "clipper",
        "vertex",
        "us",
        complete=True,
        estimated=True,
        usage={"audio_seconds": 3.5, "transcript_chars": 42, "prompt_token_count": 122, "response_token_count": 15, "total_token_count": 137},
    )
    snap = ledger.snapshot()
    stt_stage = next(s for s in snap["stages"] if s["stage"] == "stt")
    assert stt_stage["complete"] is True
    assert stt_stage["issues"] == []
    assert stt_stage["known_usd"] == "0"
    assert key in ledger.records



