import asyncio
import warnings
warnings.filterwarnings("ignore", message=".*grpcio < 1.83.0.*", category=FutureWarning)
warnings.filterwarnings("ignore", message=".*vertexai.preview.rag.*")
import importlib
import math
import os
import threading
import time
import argparse
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional
from urllib.parse import quote
from uuid import uuid4

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, Query, HTTPException, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware

# Load environment variables
load_dotenv(override=True)
import diagnostic_buffer
import voice_profiles
import session_access


_PIPELINE_CACHE: dict[str, Any] = {}
_BG_WARM_TASKS: set[asyncio.Task[Any]] = set()
_LIFESPAN_ACTIVE = False


def load_pipeline(bot_type):
    """Load only the requested media pipeline after a connection is accepted."""
    cached = _PIPELINE_CACHE.get(bot_type)
    if cached is not None:
        return cached
    from runtime_compat import install_runtime_patches
    install_runtime_patches()
    if bot_type == "gemini-live":
        from agent_live import run_agent_live
        _PIPELINE_CACHE[bot_type] = run_agent_live
        return run_agent_live
    from agent import run_agent
    _PIPELINE_CACHE[bot_type] = run_agent
    return run_agent


def _safe_print(msg: str) -> None:
    try:
        print(msg, flush=True)
    except OSError:
        pass


def warm_media_pipelines():
    """Pay every one-time import, ONNX, audio-decode, and auth cost before Call #1.

    Without full warmup, Call #1 on a fresh container stalls for ~6.7s importing lazy
    decision/gate modules, loading DPDFNet/Silero/SmartTurn ONNX graphs, decoding
    ambient assets, and reading GCSFuse voice files.
    """
    from runtime_compat import install_runtime_patches, warm_onnx_and_auth_caches

    install_runtime_patches()
    for bot_type in ("tts-llm-stt", "gemini-live"):
        load_pipeline(bot_type)

    for module_name in (
        "pipecat.audio.turn.smart_turn.local_smart_turn_v3",
        "processors.background_speech_gate",
        "processors.emotion_perception",
        "pipecat.classifiers.google.decisions.classifier",
        "processors.audio_accumulator",
        "audio_denoisers",
        "processors.split_lane_vad",
        "ambient_mixer",
        "vobiz_telephony",
        "persona_registry",
        "persona_prompt_cards",
        "tool_catalog",
    ):
        try:
            importlib.import_module(module_name)
        except Exception as exc:
            _safe_print(f"Warmup import skipped ({module_name}): {exc!r}")

    try:
        import vobiz_telephony

        _ = vobiz_telephony.VobizFrameSerializer
        vobiz_cfg = vobiz_telephony.VobizConfig.from_env()
        ambient_rates = tuple(sorted({24000, vobiz_cfg.audio_out_sample_rate}))
    except Exception:
        ambient_rates = (24000,)

    try:
        from audio_denoisers import warm_dpdfnet_runtime

        warm_dpdfnet_runtime()
    except Exception as exc:
        _safe_print(f"Warmup DPDFNet skipped: {exc!r}")

    try:
        warm_onnx_and_auth_caches()
    except Exception as exc:
        _safe_print(f"Warmup ONNX/auth skipped: {exc!r}")

    try:
        from ambient_mixer import warm_ambient_asset_cache

        warm_ambient_asset_cache(sample_rates=ambient_rates)
    except Exception as exc:
        _safe_print(f"Warmup ambient assets skipped: {exc!r}")

    try:
        voice_profiles.warm_voice_profile_caches()
    except Exception as exc:
        _safe_print(f"Warmup voice profiles skipped: {exc!r}")

    try:
        from agent import _resolve_gemini_api_key

        _resolve_gemini_api_key()
    except Exception:
        pass


async def _warm_in_background():
    started = time.monotonic()
    try:
        await asyncio.to_thread(warm_media_pipelines)
        try:
            from vobiz_telephony import warm_vobiz_http_client

            await warm_vobiz_http_client()
        except Exception:
            pass
        _safe_print(f"Media pipelines warmed in {time.monotonic() - started:.1f}s")
    except Exception as exc:  # Warmup is an optimization; a call will retry the import.
        _safe_print(f"Media pipeline warmup failed (will load on first call): {exc!r}")


from system_prompt import SYSTEM_PROMPT, tts_prompt

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Handles FastAPI startup and shutdown."""
    global _LIFESPAN_ACTIVE
    _LIFESPAN_ACTIVE = True
    warmup = asyncio.create_task(_warm_in_background())
    try:
        yield  # Run app
    finally:
        _LIFESPAN_ACTIVE = False
        if not warmup.done():
            warmup.cancel()
        for bg_task in list(_BG_WARM_TASKS):
            if not bg_task.done():
                bg_task.cancel()
        _BG_WARM_TASKS.clear()
        try:
            from vobiz_telephony import close_shared_vobiz_http_client

            await close_shared_vobiz_http_client()
        except Exception:
            pass

# Initialize FastAPI app with lifespan manager
app = FastAPI(lifespan=lifespan)

# Configure CORS to allow requests from any origin
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def check_sni_mismatch_middleware(request: Request, call_next):
    gfe_info = request.headers.get("x-google-gfe-frontline-info")
    if gfe_info:
        host = (request.headers.get("host") or "").split(":")[0].lower()
        sni = None
        for pair in gfe_info.split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                if k.strip().lower() == "sni":
                    sni = v.strip().lower()
                    break
        if sni and host and sni != host:
            return Response(status_code=421, content="Misdirected Request")
    return await call_next(request)

@app.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    bot_type: str = "tts-llm-stt",
    model: str = "gemini-3.8-live",
    voice: Optional[str] = "Puck",
    language: Optional[str] = None,
    system_instruction: Optional[str] = None,
    tts: bool = False,
    tts_voice: str = "en-US-Chirp3-HD-Aoede",
    tts_model: str = "gemini-3.8-flash-tts",
    tts_pace: float = 0.80,
    tts_style: Optional[str] = None,
    tts_accent: Optional[str] = None,
    tts_pitch: Optional[str] = None,
    tts_pace_label: Optional[str] = None,
    tts_voice_prompt: Optional[str] = None,
    llm_model: str = "gemini-3.5-flash-lite",
    stt_model: str = "gemini-3.5-transcribe-live-aistudio",
    stt_language: str = "en-US",
    tools: Optional[str] = None,
    skip_stt: bool = False,
    vad: bool = True,
    context_compression: bool = True,
    context_compression_trigger_tokens: Optional[int] = 5000,
    thinking: bool = False,
    thinking_level: Optional[str] = None,
    vad_mode: Optional[str] = None,
    # Opaque, single-use handle minted by /connect. Raw cloning keys are
    # deliberately not accepted here: this URL is logged in several places.
    voice_profile_id: Optional[str] = None,
    # Stamps every log line and latency sample this session produces, so
    # concurrent demoers do not blend their metrics together.
    session_id: Optional[str] = None,
    connection_id: Optional[str] = None,
    # Selects the persona's execution architecture server-side. This is the only
    # signal that decides which persona tooling loads; the system instruction is
    # never inspected for routing. See server/persona_registry.py.
    persona_id: Optional[str] = None,
    avatar_enabled: bool = False,
    avatar_name: str = "auto",
    emotion_enabled: bool = True,
    ignore_background: bool = False,
    voice_style: Optional[str] = None,
    proactive_audio: bool = False,
    ambient_sound: str = "off",
    ambient_volume: float = 0.10,
    ambient_typing_on_tools: bool = False,
    noise_lane: str = "off",
    denoiser: str = "auto",
):
    await websocket.accept()
    _safe_print("WebSocket connection accepted")
    from shared_session_store import SharedStoreError

    if system_instruction is not None:
        system_instruction = system_instruction.strip() or None
    if tools is not None and not tools.strip():
        tools = None

    if bot_type not in diagnostic_buffer.BOT_TYPES:
        await websocket.close(code=1008, reason="Unknown bot_type")
        return

    opened_session = False
    try:
        if connection_id:
            try:
                joined = await asyncio.to_thread(session_access.consume_join, session_id, connection_id)
            except SharedStoreError as store_err:
                _safe_print(f"Shared session store error during consume_join: {store_err}")
                await websocket.close(code=1011, reason="Session store temporarily unavailable")
                return
            if not joined:
                await websocket.close(code=1008, reason="Invalid or expired connection")
                return
            try:
                if voice_profile_id:
                    handoff, custom_voice_key = await asyncio.gather(
                        asyncio.to_thread(session_access.take_handoff, session_id),
                        asyncio.to_thread(voice_profiles.consume, voice_profile_id),
                    )
                else:
                    handoff = await asyncio.to_thread(session_access.take_handoff, session_id)
                    custom_voice_key = None
                await asyncio.to_thread(session_access.open_connection, session_id)
                opened_session = True
            except SharedStoreError as store_err:
                _safe_print(f"Shared session store error during handoff: {store_err}")
                await websocket.close(code=1011, reason="Session store temporarily unavailable")
                return
        else:
            # Raw websocket clients get an isolated anonymous scope counted against MAX_SESSIONS
            # without issuing shared-store RPCs or impersonating a /connect session.
            session_id = str(uuid4())
            try:
                session_access.open_anonymous_connection(session_id)
                opened_session = True
            except RuntimeError:
                await websocket.close(code=1013, reason="Session capacity reached")
                return
            handoff = {
                "instructions": None,
                "tools": None,
                "avatar_custom_image": None,
                "custom_voice_audio": None,
            }
            custom_voice_key = (
                await asyncio.to_thread(voice_profiles.consume, voice_profile_id)
                if voice_profile_id
                else None
            )

        diagnostic_buffer.bind_session(session_id, bot_type)
        stored_instruction = handoff["instructions"]
        system_instruction = stored_instruction or system_instruction
        stored_tools = handoff["tools"]
        effective_tools = stored_tools if stored_tools is not None else tools
        avatar_custom_image = handoff["avatar_custom_image"]
        custom_voice_audio = handoff["custom_voice_audio"]

        if bot_type == "gemini-live":
            run_agent_live = (
                load_pipeline(bot_type)
                if bot_type in _PIPELINE_CACHE
                else await asyncio.to_thread(load_pipeline, bot_type)
            )
            await run_agent_live(
                websocket,
                model=model,
                voice=voice,
                language=language,
                system_instruction=system_instruction,
                tts=tts,
                tts_pace=tts_pace,
                tools=effective_tools,
                vad=vad,
                vad_mode=vad_mode,
                context_compression=context_compression,
                context_compression_trigger_tokens=max(5000, context_compression_trigger_tokens) if context_compression_trigger_tokens is not None else 5000,
                thinking=thinking,
                thinking_level=thinking_level,
                custom_voice_key=custom_voice_key,
                persona_id=persona_id,
                avatar_enabled=avatar_enabled,
                avatar_name=avatar_name,
                avatar_custom_image=avatar_custom_image,
                custom_voice_audio=custom_voice_audio,
                emotion_enabled=emotion_enabled,
                ignore_background=ignore_background,
                voice_style=voice_style,
                proactive_audio=proactive_audio,
                ambient_sound=ambient_sound,
                ambient_volume=ambient_volume,
                ambient_typing_on_tools=ambient_typing_on_tools,
                noise_lane=noise_lane,
                denoiser=denoiser,
            )
        elif bot_type == "tts-llm-stt":
            run_agent = (
                load_pipeline(bot_type)
                if bot_type in _PIPELINE_CACHE
                else await asyncio.to_thread(load_pipeline, bot_type)
            )
            await run_agent(
                websocket,
                tts_voice=tts_voice,
                tts_pace=tts_pace,
                llm_model=llm_model,
                stt_model=stt_model,
                stt_language=stt_language,
                tts_model=tts_model,
                tts_voice_prompt=tts_voice_prompt,
                tts_style=tts_style,
                tts_accent=tts_accent,
                tts_pitch=tts_pitch,
                tts_pace_label=tts_pace_label,
                system_instruction=system_instruction,
                tools=effective_tools,
                skip_stt=skip_stt,
                vad=vad,
                vad_mode=vad_mode,
                custom_voice_key=custom_voice_key,
                persona_id=persona_id,
                emotion_enabled=emotion_enabled,
                ignore_background=ignore_background,
                ambient_sound=ambient_sound,
                ambient_volume=ambient_volume,
                ambient_typing_on_tools=ambient_typing_on_tools,
                noise_lane=noise_lane,
                denoiser=denoiser,
            )
    except Exception as e:
        diagnostic_buffer.append_raw_log_entry(f"Session failed: {type(e).__name__}: {e}", "ERROR")
        _safe_print(f"Exception in run_bot: {e}")
        try:
            from pipecat.frames.frames import OutputTransportMessageFrame
            from pipecat.serializers.protobuf import ProtobufFrameSerializer
            payload = await ProtobufFrameSerializer().serialize(
                OutputTransportMessageFrame(
                    message={
                        "label": "rtvi-ai",
                        "type": "error",
                        "data": {"error": f"Session failed: {e}", "fatal": True},
                    }
                )
            )
            if payload:
                await websocket.send_bytes(payload if isinstance(payload, bytes) else payload.encode("utf-8"))
        except Exception:
            pass
    finally:
        if opened_session:
            try:
                if session_access.release_local_connection(session_id):
                    await asyncio.to_thread(session_access.clear_shared_handoff, session_id)
            except Exception as close_err:
                _safe_print(f"Error closing session connection: {close_err}")



@app.get("/persona-prompt/{persona_id}")
async def persona_prompt(
    persona_id: str,
    phase: Optional[str] = None,
    engine: Optional[str] = "live",
    tone: str = "professional",
    language: str = "en-US",
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Return the system prompt the backend will actually run for a persona.

    Personas whose architecture owns their prompt discard whatever the client
    sends. Without this endpoint the studio could only preview its own local
    copy, which would silently disagree with the running session.

    If `phase` is specified (e.g. SOP_02_DISCOVERY), returns the JIT
    card formatted prompt for live phase inspection (for live engine).
    In cascade engine, the monolithic prompt is always returned.
    """
    from persona_registry import (
        get_persona_architecture,
        is_persona_ui_editable,
        resolve_persona_architecture,
    )

    editable = is_persona_ui_editable(persona_id)
    architecture = resolve_persona_architecture(persona_id)
    from persona_prompt_cards import get_session_preset, get_persona_card, format_persona_prompt_card
    try:
        composed = get_session_preset(persona_id, engine=engine or "live", tone=tone, language=language)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not editable and phase and engine != "cascade":
        card = get_persona_card(persona_id, phase)
        if card:
            composed = format_persona_prompt_card(persona_id, card)

    persona_arch_obj = get_persona_architecture(persona_id)
    effective_engine = engine or "live"
    uses_live_tool_swap = False
    try:
        if getattr(persona_arch_obj, "has_exclusive_tools", lambda eng="live": False)(effective_engine):
            # Per-card tool sets (Tara on Vertex 3.8): report what the session declares on this phase.
            preview = getattr(persona_arch_obj, "preview_tool_schemas", None)
            if preview is not None and effective_engine != "cascade":
                from live_tool_swapper import supports_context_update
                if model:
                    # The session's model and gateway decide whether tools swap per card.
                    from agent_live import resolve_live_model_gateway
                    is_ai_studio, clean_model = resolve_live_model_gateway(model)
                    uses_live_tool_swap = supports_context_update(clean_model, not is_ai_studio)
                    raw_tools = list(preview(phase, model=clean_model, vertex=not is_ai_studio))
                else:
                    uses_live_tool_swap = supports_context_update("gemini-3.8-live", True)
                    raw_tools = list(preview(phase))
            else:
                raw_tools = list(persona_arch_obj.get_tool_schemas(effective_engine))
        else:
            from tool_catalog import build_default_tool_schemas
            raw_tools = build_default_tool_schemas(persona_arch_obj, effective_engine)
    except Exception:
        raw_tools = []

    serialized_tools = []
    for t in raw_tools:
        if hasattr(t, "name"):
            serialized_tools.append({
                "name": getattr(t, "name", ""),
                "description": getattr(t, "description", ""),
                "properties": getattr(t, "properties", {}),
                "required": list(getattr(t, "required", []) or []),
            })
        elif isinstance(t, dict) and "name" in t:
            serialized_tools.append(t)

    import json as _json
    tools_json_str = _json.dumps(serialized_tools, ensure_ascii=False)
    tools_token_count = max(1, int(round(len(tools_json_str) / 3.8))) if serialized_tools else 0

    return {
        "persona_id": persona_id,
        "architecture": architecture.value,
        "editable": editable,
        "tools_editable": not uses_live_tool_swap,
        "prompt": composed or "",
        "phase": phase if engine != "cascade" else None,
        "engine": engine,
        "tools": serialized_tools,
        "tools_token_count": tools_token_count,
    }


def _record_googler_activity(request: Request, kind: str, **extras) -> None:
    """Best-effort daily usage record keyed on the Cloud IAP email header."""
    import demo_users
    email = demo_users.googler_email(request.headers)
    if not email:
        return
    threading.Thread(
        target=demo_users.record_activity,
        args=(email, kind),
        kwargs=extras,
        daemon=True,
    ).start()


MAX_CONNECT_BODY_BYTES = 12 * 1024 * 1024
MAX_AVATAR_IMAGE_B64_CHARS = 7_000_000  # ~5 MB binary
MAX_VOICE_AUDIO_B64_CHARS = 4_000_000   # ~3 MB binary
MAX_WS_URL_TOOLS_CHARS = 2048


@app.post("/connect")
async def bot_connect(request: Request) -> Dict[Any, Any]:
    import json
    from urllib.parse import parse_qs, urlencode
    # Get the original query string from the incoming request (e.g., "model=...&voice=...")
    query_params_raw = request.url.query
    params_dict: Dict[str, str] = {
        k: v[-1] for k, v in parse_qs(query_params_raw, keep_blank_values=True).items()
    }

    # Finish reading and validating the request before allocating any handles.
    # Invalid requests must not occupy a session slot for the four-hour TTL.
    instructions = params_dict.pop("system_instruction", None)
    if instructions is not None:
        instructions = instructions.strip() or None
    serialized_tools = params_dict.pop("tools", None)
    if serialized_tools is not None and not serialized_tools.strip():
        serialized_tools = None

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_CONNECT_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Request body exceeds 12 MB limit")
        except ValueError:
            pass
    chunks = []
    received_bytes = 0
    async for chunk in request.stream():
        received_bytes += len(chunk)
        if received_bytes > MAX_CONNECT_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Request body exceeds 12 MB limit")
        chunks.append(chunk)
    raw_body = b"".join(chunks)

    try:
        body = json.loads(raw_body) if raw_body else {}
        if not isinstance(body, dict):
            raise ValueError("Expected a configuration object")
        for field in (
            "system_instruction",
            "prompt_source",
            "persona_tone",
            "thinking_level",
            "vad_mode",
            "tts_style",
            "tts_accent",
            "tts_pitch",
            "tts_pace_label",
            "tts_voice_prompt",
            "avatar_name",
            "avatar_custom_image",
            "custom_voice_audio",
            "ambient_sound",
            "noise_lane",
            "denoiser",
        ):
            if field in body and body[field] is not None and not isinstance(body[field], str):
                raise ValueError(f"Invalid {field}")
        for field in (
            "context_compression",
            "thinking",
            "vad",
            "avatar_enabled",
            "emotion_enabled",
            "ignore_background",
            "ambient_typing_on_tools",
        ):
            if field in body and not isinstance(body[field], bool):
                raise ValueError(f"Invalid {field}")
        clone_key = body.get("custom_voice_key")
        if clone_key is not None and not isinstance(clone_key, str):
            raise ValueError("Invalid custom_voice_key")
        bot_type = params_dict.get("bot_type", "tts-llm-stt")
        if bot_type not in diagnostic_buffer.BOT_TYPES:
            raise ValueError("Unknown bot_type")

        if body.get("prompt_source") == "preset" and params_dict.get("persona_id") != "custom":
            from persona_prompt_cards import get_session_preset
            preset = get_session_preset(params_dict.get("persona_id", ""),
                engine="cascade" if bot_type == "tts-llm-stt" else "live",
                tone=body.get("persona_tone", "professional"),
                language=params_dict.get("language") or params_dict.get("stt_language", "en-US"))
            if preset:
                body["system_instruction"] = preset
        raw_instruction = (body.get("system_instruction") or "").strip()
        if raw_instruction:
            instructions = raw_instruction

        avatar_custom_image = body.get("avatar_custom_image")
        custom_voice_audio = body.get("custom_voice_audio")
        if avatar_custom_image and len(avatar_custom_image) > MAX_AVATAR_IMAGE_B64_CHARS:
            raise HTTPException(status_code=413, detail="Custom avatar image exceeds 5 MB limit")
        if custom_voice_audio and len(custom_voice_audio) > MAX_VOICE_AUDIO_B64_CHARS:
            raise HTTPException(status_code=413, detail="Custom voice sample exceeds 3 MB limit")

        from tool_catalog import (
            _strip_additional_properties,
            normalize_tool_definitions,
            uses_per_card_live_tool_swap,
        )

        effective_avatar_enabled = (
            bool(body["avatar_enabled"])
            if "avatar_enabled" in body
            else params_dict.get("avatar_enabled", "").lower() == "true"
        )
        managed_per_card = uses_per_card_live_tool_swap(
            params_dict.get("persona_id"),
            bot_type=bot_type,
            model=params_dict.get("model"),
            avatar_enabled=effective_avatar_enabled,
            voice=params_dict.get("voice"),
            has_custom_voice_audio=bool(custom_voice_audio and custom_voice_audio.strip()),
        )

        if "tools" in body and body["tools"] is not None:
            tools_data = body["tools"]
            normalize_tool_definitions(tools_data)
            if managed_per_card:
                serialized_tools = None
            else:
                cleaned_tools = (
                    _strip_additional_properties(tools_data)
                    if isinstance(tools_data, (dict, list))
                    else _strip_additional_properties(json.loads(str(tools_data).strip()))
                )
                serialized_tools = json.dumps(cleaned_tools)
                if len(serialized_tools) <= MAX_WS_URL_TOOLS_CHARS:
                    params_dict["tools"] = serialized_tools
        elif serialized_tools is not None:
            normalize_tool_definitions(serialized_tools)
            if managed_per_card:
                serialized_tools = None
            else:
                cleaned_tools = _strip_additional_properties(json.loads(str(serialized_tools).strip()))
                serialized_tools = json.dumps(cleaned_tools)
                if len(serialized_tools) <= MAX_WS_URL_TOOLS_CHARS:
                    params_dict["tools"] = serialized_tools

        for field in (
            "context_compression",
            "thinking",
            "vad",
            "avatar_enabled",
            "emotion_enabled",
            "ignore_background",
            "proactive_audio",
            "ambient_typing_on_tools",
        ):
            if field in body:
                params_dict[field] = "true" if body[field] else "false"
        if "ambient_sound" in body and body["ambient_sound"]:
            params_dict["ambient_sound"] = body["ambient_sound"]
        if "ambient_volume" in body and body["ambient_volume"] is not None:
            if isinstance(body["ambient_volume"], bool):
                raise ValueError("Invalid ambient_volume")
            try:
                vol = float(body["ambient_volume"])
                if not math.isfinite(vol):
                    raise ValueError("Invalid ambient_volume")
            except (TypeError, ValueError):
                raise ValueError("Invalid ambient_volume")
            params_dict["ambient_volume"] = f"{max(0.0, min(0.50, vol)):.4f}"
        if "ambient_volume" in params_dict:
            try:
                q_vol = float(params_dict["ambient_volume"])
                if not math.isfinite(q_vol):
                    raise ValueError("Invalid ambient_volume")
            except (TypeError, ValueError):
                raise ValueError("Invalid ambient_volume")
            params_dict["ambient_volume"] = f"{max(0.0, min(0.50, q_vol)):.4f}"
        if "ambient_typing_on_tools" in params_dict:
            raw_typing = params_dict["ambient_typing_on_tools"].strip().lower()
            if raw_typing not in ("true", "false", "1", "0"):
                raise ValueError("Invalid ambient_typing_on_tools")
            params_dict["ambient_typing_on_tools"] = "true" if raw_typing in ("true", "1") else "false"
        if "context_compression_trigger_tokens" in body:
            try:
                raw_val = int(body["context_compression_trigger_tokens"])
                # Preserve the existing minimum and invalid-value fallback.
                params_dict["context_compression_trigger_tokens"] = str(max(5000, raw_val))
            except (ValueError, TypeError, OverflowError):
                params_dict["context_compression_trigger_tokens"] = "5000"
        if "thinking_level" in body:
            params_dict["thinking_level"] = body["thinking_level"]
        if "vad_mode" in body and body["vad_mode"]:
            params_dict["vad_mode"] = body["vad_mode"]
        from audio_denoisers import DENOISER_CHOICES, NOISE_LANE_MODES

        raw_lane_candidate = (
            body["noise_lane"]
            if ("noise_lane" in body and body["noise_lane"] is not None)
            else params_dict.get("noise_lane")
        )
        if raw_lane_candidate is not None:
            raw_lane = raw_lane_candidate.strip().lower()
            if not raw_lane:
                params_dict.pop("noise_lane", None)
            elif raw_lane not in NOISE_LANE_MODES:
                raise ValueError(f"Invalid noise_lane: {raw_lane_candidate!r}")
            else:
                params_dict["noise_lane"] = raw_lane

        raw_denoiser_candidate = (
            body["denoiser"]
            if ("denoiser" in body and body["denoiser"] is not None)
            else params_dict.get("denoiser")
        )
        if raw_denoiser_candidate is not None:
            raw_denoiser = raw_denoiser_candidate.strip().lower()
            if not raw_denoiser:
                params_dict.pop("denoiser", None)
            elif raw_denoiser not in DENOISER_CHOICES:
                raise ValueError(f"Invalid denoiser: {raw_denoiser_candidate!r}")
            else:
                params_dict["denoiser"] = raw_denoiser
        if "avatar_name" in body and body["avatar_name"]:
            params_dict["avatar_name"] = body["avatar_name"]
        for field in ("tts_style", "tts_accent", "tts_pitch", "tts_pace_label", "tts_voice_prompt", "voice_style"):
            if field in body and body[field]:
                params_dict[field] = body[field]
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid session configuration: {exc}")

    # Dynamically determine WebSocket scheme (ws vs wss) and host
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    ws_scheme = "wss" if scheme == "https" else "ws"
    host = request.headers.get("x-forwarded-host", request.url.netloc)

    try:
        session_id, viewer_token, connection_id = await asyncio.to_thread(
            lambda: session_access.issue(
                params_dict.get("session_id"),
                request.headers.get("x-session-token"),
                instructions=instructions,
                tools=serialized_tools,
                avatar_custom_image=avatar_custom_image,
                custom_voice_audio=custom_voice_audio,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    from shared_session_store import SharedStoreError

    profile_id = None
    try:
        params_dict.update(session_id=session_id, connection_id=connection_id)
        # Exchange credentials for a one-use handle only after validation.
        if clone_key:
            profile_id = await asyncio.to_thread(voice_profiles.register, clone_key)
            if profile_id:
                params_dict["voice_profile_id"] = profile_id
        ws_url = f"{ws_scheme}://{host}/ws?{urlencode(params_dict)}"
        _record_googler_activity(
            request,
            "session",
            persona=params_dict.get("persona_id"),
            engine="cascade" if bot_type == "tts-llm-stt" else "live",
            model=params_dict.get("model") or params_dict.get("llm_model"),
        )
        return {"ws_url": ws_url, "session_id": session_id, "diagnostic_token": viewer_token}
    except SharedStoreError as exc:
        try:
            await asyncio.to_thread(voice_profiles.consume, profile_id)
            await asyncio.to_thread(session_access.discard, session_id)
        except Exception:
            pass
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception:
        # These handles have not reached the caller. Release both on failure.
        try:
            await asyncio.to_thread(voice_profiles.consume, profile_id)
            await asyncio.to_thread(session_access.discard, session_id)
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="Unable to prepare session")


@app.get("/connect/system-prompt")
async def get_system_prompt():
    return {"system_prompt": SYSTEM_PROMPT}


_LIVE_VOICES_CACHE: dict[str, tuple[float, list[dict]]] = {}
_LIVE_VOICES_CACHE_TTL_SECONDS = 900.0


def _fetch_ai_studio_library_voices(language_code: str) -> tuple[list[dict], str]:
    """Fetch regional Extended Voice Library entries from AI Studio Voices API with TTL cache."""
    import time

    lang = (language_code or "en-IN").strip() or "en-IN"
    now = time.monotonic()
    cached = _LIVE_VOICES_CACHE.get(lang)
    if cached and (now - cached[0]) < _LIVE_VOICES_CACHE_TTL_SECONDS:
        return cached[1], "cache"

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        project_id = os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT")
        if project_id:
            try:
                from google.cloud import secretmanager
                sm_client = secretmanager.SecretManagerServiceClient()
                sm_res = sm_client.access_secret_version(
                    request={"name": f"projects/{project_id}/secrets/GEMINI_API_KEY/versions/latest"}
                )
                api_key = sm_res.payload.data.decode("UTF-8").strip()
                if api_key:
                    os.environ["GEMINI_API_KEY"] = api_key
            except Exception:
                api_key = None

    if not api_key:
        return [], "unavailable"

    try:
        from google import genai
        client = genai.Client(api_key=api_key, vertexai=False, http_options={"api_version": "v1beta"})
        resp = client.voices.list(language_code=[lang], page_size=100)
        raw_voices = getattr(resp, "voices", None) or []
        items: list[dict] = []
        for v in raw_voices:
            vid = getattr(v, "id", None)
            if not vid:
                continue
            # Keep regional Extended Voice Library IDs (e.g. en-in-csagent-4, hi-in-advisor-1);
            # classic/Daikon names are bundled in the frontend catalog.
            if not voice_profiles.is_library_voice_id(vid):
                continue
            items.append({
                "id": vid,
                "name": getattr(v, "display_name", None) or vid,
                "gender": (getattr(v, "gender", None) or "").capitalize(),
                "language_code": getattr(v, "language_code", None) or lang,
                "accent": getattr(v, "accent", None) or "",
                "context": getattr(v, "context", None) or "",
                "persona": getattr(v, "persona", None) or "",
                "pitch": (getattr(v, "pitch", None) or "").capitalize(),
                "description": getattr(v, "description", None) or "",
            })
        items.sort(key=lambda item: (item["context"], item["name"], item["id"]))
        _LIVE_VOICES_CACHE[lang] = (now, items)
        return items, "api"
    except Exception as exc:
        _safe_print(f"Unable to fetch AI Studio Voice Library for {lang}: {type(exc).__name__}: {exc}")
        return [], "error"


@app.get("/api/live-voices")
async def get_live_voices(language_code: str = Query(default="en-IN", min_length=2, max_length=24)):
    """Return regional Extended Voice Library entries usable with AI Studio Gemini 4 Live."""
    voices, source = await asyncio.to_thread(_fetch_ai_studio_library_voices, language_code)
    return {"language_code": language_code, "voices": voices, "source": source}


@app.get("/api/audio/denoisers")
async def get_audio_denoisers():
    """Return available control-lane denoiser backends and instance admission capacity."""
    from audio_denoisers import describe_denoisers

    return describe_denoisers()


_MAX_VOBIZ_BODY_BYTES = 64 * 1024


def _create_vobiz_client(config):
    """Build a Vobiz REST client from runtime config (patchable in tests)."""
    from vobiz_telephony import VobizClient

    return VobizClient(
        config.auth_id,
        config.auth_token,
        api_base_url=config.api_base_url,
    )


async def _read_bounded_body(request: Request, max_bytes: int = _MAX_VOBIZ_BODY_BYTES) -> bytes:
    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > max_bytes:
            raise HTTPException(status_code=413, detail="Request body too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_vobiz_webhook_params(request: Request) -> Dict[str, str]:
    """Merge Vobiz webhook parameters from form/JSON body and query string.

    Query parameters take precedence over body fields so signed ``session_id``
    and ``token`` query parameters cannot be shadowed by untrusted payloads.
    """
    import json
    from urllib.parse import parse_qs

    merged: Dict[str, str] = {}
    if request.method.upper() == "POST":
        raw = await _read_bounded_body(request)
        if raw:
            content_type = (request.headers.get("content-type") or "").lower()
            if "application/json" in content_type:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        for k, v in parsed.items():
                            if v is not None and not isinstance(v, (dict, list)):
                                merged[str(k)] = str(v)
                except ValueError:
                    pass
            else:
                for k, vals in parse_qs(
                    raw.decode("utf-8", errors="ignore"), keep_blank_values=True
                ).items():
                    if vals:
                        merged[k] = vals[-1]
    for k, v in request.query_params.items():
        merged[k] = v
    return merged


def _is_loopback_request(request: Request) -> bool:
    """True only when both the request Host header and client IP are loopback."""
    host_raw = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").strip()
    host = host_raw.split(":", 1)[0].lower() if not host_raw.startswith("[") else host_raw.split("]", 1)[0].lstrip("[").lower()
    if host not in ("localhost", "127.0.0.1", "::1", "testserver"):
        return False
    if request.headers.get("x-forwarded-for"):
        return False
    client_host = (request.client.host if request.client else "").strip().lower()
    return client_host in ("127.0.0.1", "::1", "localhost", "testclient", "")


def _resolve_vobiz_public_base_url(request: Request, config) -> str:
    if config.public_base_url:
        return config.public_base_url
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.url.netloc)
    return f"{scheme}://{host}".rstrip("/")


@app.get("/api/telephony/vobiz/status")
async def get_vobiz_status():
    """Return non-secret Vobiz telephony readiness, audio formats, and active call count."""
    from vobiz_telephony import VobizConfig, get_call_store, warm_vobiz_http_client

    config = VobizConfig.from_env()
    store = get_call_store()
    if _LIFESPAN_ACTIVE and config.configured:
        task = asyncio.create_task(warm_vobiz_http_client(config))
        _BG_WARM_TASKS.add(task)
        task.add_done_callback(_BG_WARM_TASKS.discard)
    return config.status_payload(active_calls=store.active_count())


def _extract_client_ip(request: Request) -> str:
    """Return the trusted client IP (rightmost X-Forwarded-For hop appended by Cloud Run)."""
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        hops = [part.strip() for part in forwarded.split(",") if part.strip()]
        if hops:
            return hops[-1]
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _verify_vobiz_dial_pin(request: Request, config) -> Optional[JSONResponse]:
    """Enforce strong ``X-Vobiz-Pin`` with per-IP brute-force throttling."""
    from vobiz_telephony import get_call_store, verify_constant_time

    if not config.dial_pin_required:
        return None
    if not config.dial_pin_valid_strength:
        msg = "Outbound dialing is locked until VOBIZ_DIAL_PIN (>=12 chars) is configured on the server."
        return JSONResponse(status_code=503, content={"error": msg, "detail": msg})

    client_ip = _extract_client_ip(request)
    store = get_call_store()
    if store.is_auth_rate_limited(client_ip):
        msg = "Too many failed dial access code attempts. Try again later."
        return JSONResponse(status_code=429, content={"error": msg, "detail": msg})

    provided = (
        request.headers.get("x-vobiz-pin")
        or request.headers.get("x-telephony-pin")
        or ""
    ).strip()
    if not verify_constant_time(provided, config.dial_pin):
        locked = store.record_auth_failure(client_ip)
        if locked:
            msg = "Too many failed dial access code attempts. Try again later."
            return JSONResponse(status_code=429, content={"error": msg, "detail": msg})
        msg = "Invalid or missing Vobiz dial access code (X-Vobiz-Pin header)."
        return JSONResponse(status_code=403, content={"error": msg, "detail": msg})
    return None


@app.post("/api/telephony/vobiz/call")
async def create_vobiz_outbound_call(request: Request):
    """Validate auth, destination allowlist, rate limits, and originate an outbound Vobiz call."""
    import json
    import math
    from urllib.parse import urlencode
    from ambient_mixer import normalize_ambient_sound
    from vobiz_telephony import (
        VOBIZ_SIGNUP_URL,
        VobizAPIError,
        VobizConfig,
        encode_signed_session_hint,
        get_call_store,
        normalize_phone_number,
        normalize_telephony_denoiser,
        normalize_telephony_engine,
        normalize_telephony_noise_lane,
    )

    config = VobizConfig.from_env()
    raw_body = await _read_bounded_body(request)
    try:
        body = json.loads(raw_body) if raw_body else {}
        if not isinstance(body, dict):
            raise ValueError("Request body must be a JSON object.")

        normalized_to = normalize_phone_number(body.get("to"))
        engine = normalize_telephony_engine(body.get("engine"), default=config.default_engine)
        api_noise_lane, pipeline_noise_lane = normalize_telephony_noise_lane(
            body.get("noise_lane"), default=config.default_noise_lane
        )
        denoiser = normalize_telephony_denoiser(
            body.get("denoiser"), default=config.default_denoiser
        )

        for field_name in (
            "persona",
            "tone",
            "model",
            "voice",
            "stt_model",
            "tts_model",
            "ambient_sound",
            "caller_name",
            "language",
        ):
            val = body.get(field_name)
            if val is not None and not isinstance(val, str):
                raise ValueError(f"Invalid {field_name}: expected string.")

        persona = (body.get("persona") or "").strip()[:128] or config.default_persona
        tone = (body.get("tone") or "professional").strip().lower() or "professional"
        if tone not in ("professional", "signature"):
            tone = "professional"
        model = (body.get("model") or "").strip()[:128] or None
        voice = (body.get("voice") or "").strip()[:128] or None
        stt_model = (body.get("stt_model") or "").strip()[:128] or None
        tts_model = (body.get("tts_model") or "").strip()[:128] or None
        raw_ambient = body.get("ambient_sound")
        ambient_sound = (
            "office"
            if raw_ambient is None or not raw_ambient.strip()
            else normalize_ambient_sound(raw_ambient)
        )
        raw_amb_vol = body.get("ambient_volume")
        if raw_amb_vol is None:
            ambient_volume = 0.10
        elif (
            isinstance(raw_amb_vol, bool)
            or not isinstance(raw_amb_vol, (int, float))
            or not math.isfinite(float(raw_amb_vol))
        ):
            raise ValueError("Invalid ambient_volume: expected finite number between 0.0 and 0.5.")
        else:
            ambient_volume = max(0.0, min(0.50, float(raw_amb_vol)))
        raw_typing = body.get("ambient_typing_on_tools")
        if raw_typing is None:
            ambient_typing_on_tools = True
        elif isinstance(raw_typing, bool):
            ambient_typing_on_tools = raw_typing
        else:
            raise ValueError("Invalid ambient_typing_on_tools: expected boolean.")
        caller_name = (body.get("caller_name") or "").strip()[:120] or None
        language = (body.get("language") or "").strip()[:32] or None
    except ValueError as exc:
        msg = str(exc)
        return JSONResponse(status_code=400, content={"error": msg, "detail": msg})

    if not config.ready_for_outbound:
        msg = "Vobiz telephony is not configured for outbound calls."
        return JSONResponse(
            status_code=503,
            content={
                "error": msg,
                "detail": msg,
                "missing": config.missing_outbound_vars,
                "signup_url": VOBIZ_SIGNUP_URL,
            },
        )

    pin_err = _verify_vobiz_dial_pin(request, config)
    if pin_err is not None:
        return pin_err

    dest_ok, dest_err = config.is_destination_allowed(normalized_to)
    if not dest_ok:
        return JSONResponse(status_code=403, content={"error": dest_err, "detail": dest_err})

    store = get_call_store()
    quota_ok, quota_err = store.check_and_record_dial_quota(
        _extract_client_ip(request),
        normalized_to,
        max_concurrent=config.max_concurrent_calls,
        per_ip_limit=config.rate_limit_per_ip,
        ip_window_secs=config.rate_limit_ip_window_secs,
        per_number_limit=config.rate_limit_per_number,
        number_window_secs=config.rate_limit_number_window_secs,
        ringing_ttl_secs=config.ringing_ttl_secs,
        connected_ttl_secs=config.connected_ttl_secs,
    )
    if not quota_ok:
        return JSONResponse(status_code=429, content={"error": quota_err, "detail": quota_err})

    session = store.create(
        signing_secret=config.signing_secret,
        direction="outbound",
        to_number=normalized_to,
        from_number=config.from_number,
        persona=persona,
        engine=engine,
        noise_lane=api_noise_lane,
        pipeline_noise_lane=pipeline_noise_lane,
        denoiser=denoiser,
        model=model,
        voice=voice,
        tone=tone,
        stt_model=stt_model,
        tts_model=tts_model,
        ambient_sound=ambient_sound,
        ambient_volume=ambient_volume,
        ambient_typing_on_tools=ambient_typing_on_tools,
        caller_name=caller_name,
        language=language,
        status="ringing",
    )

    session_hint = encode_signed_session_hint(session, config.signing_secret)
    signed_qs = urlencode(
        {"session_id": session.session_id, "token": session.token, "hint": session_hint}
    )
    answer_url = f"{config.public_base_url}/api/telephony/vobiz/answer?{signed_qs}"
    hangup_url = f"{config.public_base_url}/api/telephony/vobiz/hangup?{urlencode({'session_id': session.session_id, 'token': session.token})}"

    client = _create_vobiz_client(config)
    try:
        result = await client.create_call(
            to_number=normalized_to,
            from_number=config.from_number,
            answer_url=answer_url,
            hangup_url=hangup_url,
        )
    except VobizAPIError as exc:
        err_msg = str(exc)
        store.mark_ended(session.session_id, error=err_msg, failed=True)
        return JSONResponse(
            status_code=502,
            content={"error": err_msg, "detail": err_msg, "session_id": session.session_id},
        )
    except Exception as exc:
        err_msg = f"Unable to reach Vobiz API: {type(exc).__name__}"
        store.mark_ended(session.session_id, error=err_msg, failed=True)
        return JSONResponse(
            status_code=502,
            content={"error": err_msg, "detail": err_msg, "session_id": session.session_id},
        )

    store.set_call_uuid(session.session_id, result.call_uuid)
    return session.to_create_response()


@app.get("/api/telephony/vobiz/calls/{session_id}")
async def get_vobiz_call_state(session_id: str, request: Request):
    """Return current call status and metadata for a Vobiz telephony session."""
    from vobiz_telephony import VobizConfig, get_call_store

    config = VobizConfig.from_env()
    pin_err = _verify_vobiz_dial_pin(request, config)
    if pin_err is not None:
        return pin_err

    session = get_call_store().get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Vobiz call session not found")
    return session.to_public_dict()


@app.delete("/api/telephony/vobiz/calls/{session_id}")
async def hangup_vobiz_call_session(session_id: str, request: Request):
    """Terminate an active Vobiz call (best-effort) and mark the session ended."""
    from vobiz_telephony import VobizConfig, get_call_store

    config = VobizConfig.from_env()
    pin_err = _verify_vobiz_dial_pin(request, config)
    if pin_err is not None:
        return pin_err

    store = get_call_store()
    session = store.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Vobiz call session not found")

    if session.status not in ("ended", "failed") and session.call_uuid and config.configured:
        client = _create_vobiz_client(config)
        try:
            await client.hangup_call(session.call_uuid)
        except Exception as exc:
            _safe_print(f"[vobiz] Best-effort hangup error for {session_id}: {exc}")

    updated = store.mark_ended(session_id)
    return (updated or session).to_public_dict()


@app.api_route("/api/telephony/vobiz/answer", methods=["GET", "POST"])
async def vobiz_answer_webhook(request: Request):
    """Return VobizXML ``<Response><Stream>...</Stream></Response>`` for outbound/inbound calls."""
    from vobiz_telephony import (
        VobizConfig,
        build_vobiz_stream_xml,
        build_vobiz_ws_url,
        encode_signed_session_hint,
        get_call_store,
        normalize_telephony_noise_lane,
        verify_constant_time,
    )

    config = VobizConfig.from_env()
    store = get_call_store()
    params = await _read_vobiz_webhook_params(request)

    session_id = (params.get("session_id") or "").strip()
    token = (params.get("token") or request.headers.get("x-vobiz-webhook-token") or "").strip()
    hint = (params.get("hint") or "").strip() or None
    call_uuid = (params.get("CallUUID") or params.get("call_uuid") or "").strip() or None

    if session_id:
        session = store.authorize_token(
            session_id,
            token,
            hint=hint,
            signing_secret=config.signing_secret,
        )
        if session is None:
            raise HTTPException(status_code=403, detail="Invalid or missing telephony session token")
        store.mark_answered(session.session_id, call_uuid=call_uuid)
    else:
        token_valid = bool(config.webhook_token) and verify_constant_time(
            token, config.webhook_token
        )
        inbound_authorized = token_valid or (
            config.allow_inbound and not config.is_public_base_url and _is_loopback_request(request)
        )
        if not inbound_authorized:
            raise HTTPException(status_code=403, detail="Inbound telephony calls are not authorized")
        api_lane, pipeline_lane = normalize_telephony_noise_lane(
            config.default_noise_lane, default="split_lane"
        )
        session = store.create(
            signing_secret=config.signing_secret,
            direction="inbound",
            to_number=(params.get("To") or config.from_number or "").strip(),
            from_number=(params.get("From") or "").strip(),
            persona=config.default_persona,
            engine=config.default_engine,
            noise_lane=api_lane,
            pipeline_noise_lane=pipeline_lane,
            denoiser=config.default_denoiser,
            model=config.default_model,
            voice=config.default_voice,
            call_uuid=call_uuid,
            status="answered",
        )

    base_url = _resolve_vobiz_public_base_url(request, config)
    ws_hint = hint or encode_signed_session_hint(session, config.signing_secret)
    ws_url = build_vobiz_ws_url(base_url, session.session_id, session.token, hint=ws_hint)
    xml_body = build_vobiz_stream_xml(ws_url, content_type=config.audio_in_content_type)
    return Response(content=xml_body, media_type="application/xml")


@app.api_route("/api/telephony/vobiz/hangup", methods=["GET", "POST"])
async def vobiz_hangup_webhook(request: Request):
    """Handle Vobiz hangup callback and mark the matching call session ended."""
    from vobiz_telephony import (
        VobizConfig,
        get_call_store,
        sign_session_token,
        verify_constant_time,
    )

    config = VobizConfig.from_env()
    store = get_call_store()
    params = await _read_vobiz_webhook_params(request)

    session_id = (params.get("session_id") or "").strip()
    token = (params.get("token") or request.headers.get("x-vobiz-webhook-token") or "").strip()
    call_uuid = (params.get("CallUUID") or params.get("call_uuid") or "").strip() or None

    if session_id:
        existing = store.get(session_id)
        expected_hmac = sign_session_token(session_id, config.signing_secret)
        if existing is not None:
            valid = (
                verify_constant_time(token, existing.token)
                or verify_constant_time(token, expected_hmac)
                or verify_constant_time(token, config.webhook_token)
            )
            if not valid:
                raise HTTPException(status_code=403, detail="Invalid or missing telephony token")
            store.mark_ended(session_id)
        else:
            valid = verify_constant_time(token, expected_hmac) or (
                bool(config.webhook_token) and verify_constant_time(token, config.webhook_token)
            )
            if not valid and (config.webhook_token or config.is_public_base_url):
                raise HTTPException(status_code=403, detail="Invalid or missing telephony token")
        return {"status": "ended", "session_id": session_id}

    if call_uuid:
        existing = store.find_by_call_uuid(call_uuid)
        if existing is not None:
            valid = (
                verify_constant_time(token, existing.token)
                or verify_constant_time(token, config.webhook_token)
                or (config.allow_inbound and not config.is_public_base_url and _is_loopback_request(request))
            )
            if not valid:
                raise HTTPException(status_code=403, detail="Invalid or missing telephony token")
            store.mark_ended(existing.session_id)
            return {"status": "ended", "session_id": existing.session_id}

    return {"status": "ended", "session_id": None}


def _resolve_vobiz_system_instruction(session) -> Optional[str]:
    """Resolve preset prompt and optional caller context for a Vobiz session."""
    from persona_prompt_cards import get_session_preset
    from persona_registry import is_persona_ui_editable

    prompt: Optional[str] = None
    if session.persona and is_persona_ui_editable(session.persona):
        try:
            prompt = get_session_preset(
                session.persona,
                engine="cascade" if session.engine == "cascade" else "live",
                tone=getattr(session, "tone", None) or "professional",
                language=session.language or "en-IN",
            )
        except ValueError:
            prompt = None
        if session.caller_name:
            caller_note = f"\n\nCaller name: {session.caller_name}"
            prompt = (prompt + caller_note) if prompt else f"You are speaking on a phone call with {session.caller_name}."
    return prompt


@app.websocket("/ws/vobiz")
async def vobiz_websocket_endpoint(
    websocket: WebSocket,
    session_id: Optional[str] = None,
    token: Optional[str] = None,
    hint: Optional[str] = None,
):
    """Bidirectional Vobiz.ai telephony media WebSocket endpoint."""
    from vobiz_telephony import (
        VobizConfig,
        get_call_store,
        wait_for_vobiz_start_event,
    )

    await websocket.accept()
    config = VobizConfig.from_env()
    store = get_call_store()

    session = store.authorize_ws(
        session_id,
        token,
        hint=hint,
        signing_secret=config.signing_secret,
    )
    if session is None:
        await websocket.close(code=1008, reason="Invalid or expired telephony session")
        return

    opened_capacity = False
    try:
        try:
            session_access.open_anonymous_connection(session.session_id)
            opened_capacity = True
        except RuntimeError:
            store.mark_ended(session.session_id, error="Session capacity reached", failed=True)
            await websocket.close(code=1013, reason="Session capacity reached")
            return

        bot_type = "gemini-live" if session.engine == "live" else "tts-llm-stt"
        # Overlap cold pipeline module resolution & prompt lookup with waiting for Vobiz's
        # start event; once warmed, invoke load_pipeline directly with zero thread hop.
        pipeline_is_warm = bot_type in _PIPELINE_CACHE
        pipeline_loader_task: Optional[asyncio.Task[Any]] = (
            None
            if pipeline_is_warm
            else asyncio.create_task(asyncio.to_thread(load_pipeline, bot_type))
        )
        system_instruction = _resolve_vobiz_system_instruction(session)
        try:
            try:
                start_event = await wait_for_vobiz_start_event(
                    websocket, timeout_secs=config.start_event_timeout_secs
                )
            except asyncio.TimeoutError:
                store.mark_ended(
                    session.session_id,
                    error="Timed out waiting for Vobiz start event",
                    failed=True,
                )
                await websocket.close(code=1008, reason="Timed out waiting for start event")
                return

            if start_event is None:
                store.mark_ended(session.session_id)
                return

            from vobiz_telephony import VobizFrameSerializer

            effective_call_id = start_event.call_id or session.call_uuid
            vobiz_client = _create_vobiz_client(config) if config.configured else None
            serializer = VobizFrameSerializer(
                stream_id=start_event.stream_id,
                call_id=effective_call_id,
                auth_id=config.auth_id or None,
                auth_token=config.auth_token or None,
                params=VobizFrameSerializer.InputParams(
                    audio_in_sample_rate=start_event.sample_rate,
                    audio_out_sample_rate=config.audio_out_sample_rate,
                    inbound_encoding=start_event.encoding,
                    outbound_encoding=config.audio_out_encoding,
                    pipeline_sample_rate=16000,
                    auto_hang_up=True,
                    api_base_url=config.api_base_url,
                ),
                client=vobiz_client,
            )
            store.mark_connected(
                session.session_id,
                stream_id=start_event.stream_id,
                call_uuid=effective_call_id,
            )

            diagnostic_buffer.bind_session(session.session_id, bot_type)

            pipeline_runner = (
                load_pipeline(bot_type)
                if pipeline_loader_task is None
                else await pipeline_loader_task
            )
            pipeline_loader_task = None
        finally:
            if pipeline_loader_task is not None and not pipeline_loader_task.done():
                pipeline_loader_task.cancel()
                try:
                    await pipeline_loader_task
                except (asyncio.CancelledError, Exception):
                    pass

        if session.engine == "live":
            await pipeline_runner(
                websocket,
                model=session.model or config.default_model,
                voice=session.voice or config.default_voice,
                language=session.language,
                system_instruction=system_instruction,
                tts=False,
                persona_id=session.persona,
                avatar_enabled=False,
                emotion_enabled=False,
                ambient_sound=session.ambient_sound,
                ambient_volume=session.ambient_volume,
                ambient_typing_on_tools=session.ambient_typing_on_tools,
                noise_lane=session.pipeline_noise_lane,
                denoiser=session.denoiser,
                transport_serializer=serializer,
                telephony_mode=True,
            )
        else:
            await pipeline_runner(
                websocket,
                stt_model=session.stt_model or "gemini-3.5-transcribe-live-aistudio",
                tts_model=session.tts_model or "gemini-3.8-flash-tts",
                tts_voice=session.voice or "Gemini-Clone-Female",
                tts_pace=1.0,
                llm_model=session.model or "gemini-3.5-flash-lite",
                stt_language=session.language or "hi-IN",
                system_instruction=system_instruction,
                persona_id=session.persona,
                emotion_enabled=False,
                ambient_sound=session.ambient_sound,
                ambient_volume=session.ambient_volume,
                ambient_typing_on_tools=session.ambient_typing_on_tools,
                noise_lane=session.pipeline_noise_lane,
                denoiser=session.denoiser,
                transport_serializer=serializer,
                telephony_mode=True,
            )
    except Exception as exc:
        diagnostic_buffer.append_raw_log_entry(
            f"Vobiz telephony session failed: {type(exc).__name__}: {exc}", "ERROR"
        )
        _safe_print(f"[vobiz] Session {session.session_id} failed: {exc}")
        store.mark_ended(session.session_id, error=str(exc), failed=True)
    finally:
        store.mark_ended(session.session_id)
        if opened_capacity:
            try:
                session_access.release_local_connection(session.session_id)
            except Exception as close_err:
                _safe_print(f"[vobiz] Error releasing telephony capacity: {close_err}")

async def diagnostic_session(request: Request, session_id: str = Query(min_length=1, max_length=128)):
    from shared_session_store import SharedStoreError

    try:
        ok = await asyncio.to_thread(
            session_access.authorized,
            session_id,
            request.headers.get("x-session-token"),
        )
    except SharedStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    if not ok:
        raise HTTPException(status_code=403, detail="Session access denied")
    return session_id


@app.get("/api/logs")
async def get_diagnostic_logs(session_id: str = Depends(diagnostic_session), limit: int = Query(default=500, ge=1, le=1500)):
    """Recent logs and latency percentiles.

    A session identifier is mandatory; unscoped process logs are excluded.
    """
    from diagnostic_buffer import get_recent_diagnostic_logs, get_latency_summary
    return {
        "logs": get_recent_diagnostic_logs(limit, session_id=session_id),
        "latency_summary": get_latency_summary(session_id=session_id),
        "session_id": session_id,
    }

@app.get("/api/metrics/latency")
async def get_latency_metrics_endpoint(session_id: str = Depends(diagnostic_session)):
    from diagnostic_buffer import get_latency_summary
    return get_latency_summary(session_id=session_id)

@app.post("/api/logs/clear")
async def clear_diagnostic_logs_endpoint(session_id: str = Depends(diagnostic_session)):
    """Clear this session only."""
    from diagnostic_buffer import clear_diagnostic_logs
    clear_diagnostic_logs(session_id=session_id)
    return {"status": "cleared", "session_id": session_id}

@app.get("/api/trace/current")
async def get_current_trace_endpoint(session_id: str = Depends(diagnostic_session)):
    from tracing import GLOBAL_LANGSMITH_TRACER
    return {"trace_url": GLOBAL_LANGSMITH_TRACER.get_current_trace_url(session_id)}


@app.get("/api/visits")
async def get_studio_visits_endpoint():
    import visit_counter
    return await asyncio.to_thread(visit_counter.get_visits)


@app.post("/api/visits")
async def record_studio_visit_endpoint(request: Request):
    import json
    import visit_counter
    page_load_id: Optional[str] = None
    try:
        chunks = bytearray()
        async for chunk in request.stream():
            chunks.extend(chunk)
            if len(chunks) > 4096:
                raise HTTPException(status_code=413, detail="Payload too large")
        raw = bytes(chunks)
        if raw:
            body = json.loads(raw)
            if isinstance(body, dict) and isinstance(body.get("page_load_id"), str):
                page_load_id = body["page_load_id"]
    except HTTPException:
        raise
    except Exception:
        pass
    _record_googler_activity(request, "visit")
    return await asyncio.to_thread(visit_counter.record_visit, page_load_id=page_load_id)


# Mount the static files directory
possible_dist_dirs = [
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../demos/voice-studio/dist")),
    os.path.abspath(os.path.join(os.path.dirname(__file__), "demos/voice-studio/dist")),
    os.path.abspath("/app/demos/voice-studio/dist"),
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../client/dist")),
    os.path.abspath(os.path.join(os.path.dirname(__file__), "client/dist")),
    os.path.abspath("/app/client/dist"),
]

client_dist_dir = next((d for d in possible_dist_dirs if os.path.exists(d)), None)

if client_dist_dir:
    app.mount("/assets", StaticFiles(directory=os.path.join(client_dist_dir, "assets")), name="assets")
    
    personas_dir = os.path.join(client_dist_dir, "personas")
    if os.path.exists(personas_dir):
        app.mount("/personas", StaticFiles(directory=personas_dir), name="personas")

    @app.get("/favicon.svg")
    async def read_favicon():
        fav_path = os.path.join(client_dist_dir, "favicon.svg")
        if os.path.exists(fav_path):
            return FileResponse(fav_path)
        return Response(status_code=404)

    @app.get("/diagnostics")
    async def read_diagnostics():
        diag_path = os.path.join(client_dist_dir, "diagnostics.html")
        headers = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}
        if os.path.exists(diag_path):
            return FileResponse(diag_path, headers=headers)
        return FileResponse(os.path.join(client_dist_dir, "index.html"), headers=headers)

    @app.get("/{catch_all:path}")
    async def read_index(catch_all: str):
        headers = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}
        return FileResponse(os.path.join(client_dist_dir, "index.html"), headers=headers)

async def main():
    port = int(os.environ.get("PORT", 7860))
    config = uvicorn.Config(app, host="0.0.0.0", port=port)
    server = uvicorn.Server(config)
    await server.serve()


if __name__ == "__main__":
    asyncio.run(main())
