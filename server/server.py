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
from fastapi.responses import FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware

# Load environment variables
load_dotenv(override=True)
import diagnostic_buffer
import voice_profiles
import session_access


def load_pipeline(bot_type):
    """Load only the requested media pipeline after a connection is accepted."""
    from runtime_compat import install_runtime_patches
    install_runtime_patches()
    if bot_type == "gemini-live":
        from agent_live import run_agent_live
        return run_agent_live
    from agent import run_agent
    return run_agent


def _safe_print(msg: str) -> None:
    try:
        print(msg, flush=True)
    except OSError:
        pass


def warm_media_pipelines():
    """Pay the one-time media SDK import cost (~25s on Cloud Run) before the first call.

    Without this, the first WebSocket on a fresh instance waits for pipecat, google-genai and
    transformers (pulled in by Smart Turn v3) to import, which outlasts client timeouts.
    """
    from runtime_compat import _ensure_valid_adc
    _ensure_valid_adc()
    for bot_type in ("tts-llm-stt", "gemini-live"):
        load_pipeline(bot_type)
    importlib.import_module("pipecat.audio.turn.smart_turn.local_smart_turn_v3")


async def _warm_in_background():
    started = time.monotonic()
    try:
        await asyncio.to_thread(warm_media_pipelines)
        _safe_print(f"Media pipelines warmed in {time.monotonic() - started:.1f}s")
    except Exception as exc:  # Warmup is an optimization; a call will retry the import.
        _safe_print(f"Media pipeline warmup failed (will load on first call): {exc!r}")


from system_prompt import SYSTEM_PROMPT, tts_prompt

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Handles FastAPI startup and shutdown."""
    warmup = asyncio.create_task(_warm_in_background())
    yield  # Run app
    if not warmup.done():
        warmup.cancel()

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
    ambient_volume: float = 0.12,
    ambient_typing_on_tools: bool = False,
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
                handoff = await asyncio.to_thread(session_access.take_handoff, session_id)
                custom_voice_key = (
                    await asyncio.to_thread(voice_profiles.consume, voice_profile_id)
                    if voice_profile_id
                    else None
                )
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
            run_agent_live = await asyncio.to_thread(load_pipeline, bot_type)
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
            )
        elif bot_type == "tts-llm-stt":
            run_agent = await asyncio.to_thread(load_pipeline, bot_type)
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
