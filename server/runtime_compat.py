"""Existing media SDK compatibility patches and process-wide runtime pools."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import sys
import threading
import time
from typing import Any, Optional

_lock = threading.Lock()
_installed = False

_VERTEX_CREDS_LOCK = threading.Lock()
_VERTEX_CREDS_CACHE: dict[str, tuple[Any, Optional[int], float]] = {}
_VERTEX_CREDS_KEY_LOCKS: dict[str, threading.Lock] = {}
_VERTEX_CREDS_REFRESH_MARGIN_SECS = 120.0
_ADC_LOCK = threading.Lock()

_GENAI_SSL_CTX_LOCK = threading.Lock()
_GENAI_SSL_CTX_TTL_SECS = 600.0
_genai_ssl_ctx_cached = False
_genai_ssl_ctx_value: Any = None
_genai_ssl_ctx_expires_at = 0.0
_orig_genai_get_client_cert_ssl_ctx: Any = None

_SILERO_SESSION_LOCK = threading.Lock()
_SILERO_SESSION_CACHE: dict[tuple[str, bool], Any] = {}

_SMART_TURN_SESSION_LOCK = threading.Lock()
_SMART_TURN_SESSION_CACHE: dict[tuple[str, int], Any] = {}


def _is_creds_fresh(creds: Any, cached_at: float) -> bool:
    """Return True when cached Google credentials have a usable non-expiring token."""
    if creds is None or not getattr(creds, "token", None):
        return False
    if not getattr(creds, "valid", False) or getattr(creds, "expired", False):
        return False
    expiry = getattr(creds, "expiry", None)
    if isinstance(expiry, datetime.datetime):
        now = (
            datetime.datetime.now(datetime.timezone.utc)
            if expiry.tzinfo is not None
            else datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        )
        if (expiry - now).total_seconds() <= _VERTEX_CREDS_REFRESH_MARGIN_SECS:
            return False
    elif (time.monotonic() - cached_at) > 2700.0:
        return False
    return True


def _file_mtime_ns(path: Optional[str]) -> Optional[int]:
    if not path:
        return None
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def get_cached_vertex_credentials(
    credentials: Optional[str] = None,
    credentials_path: Optional[str] = None,
) -> Any:
    """Return process-cached Vertex AI credentials without per-call OAuth refresh I/O.

    Stock Pipecat's ``_vertex_credentials`` calls ``creds.refresh(Request())``
    synchronously on every session start (~580 ms blocking the asyncio event loop).
    Caching valid tokens with a 120 s pre-expiry refresh margin eliminates the
    per-call OAuth round-trip while preserving key rotation and explicit overrides.
    """
    from google.auth import default as google_auth_default
    from google.auth.exceptions import GoogleAuthError
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    scopes = ["https://www.googleapis.com/auth/cloud-platform"]
    if credentials:
        digest = hashlib.sha256(credentials.encode("utf-8")).hexdigest()
        cache_key = f"json:{digest}"
        current_mtime: Optional[int] = None
    elif credentials_path:
        resolved = os.path.abspath(credentials_path)
        cache_key = f"path:{resolved}"
        current_mtime = _file_mtime_ns(resolved)
    else:
        adc_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or os.path.expanduser(
            "~/.config/gcloud/application_default_credentials.json"
        )
        cache_key = f"adc:{adc_path}"
        current_mtime = _file_mtime_ns(adc_path)

    with _VERTEX_CREDS_LOCK:
        entry = _VERTEX_CREDS_CACHE.get(cache_key)
        if entry is not None:
            cached_creds, cached_mtime, cached_at = entry
            if cached_mtime == current_mtime and _is_creds_fresh(cached_creds, cached_at):
                return cached_creds
        key_lock = _VERTEX_CREDS_KEY_LOCKS.setdefault(cache_key, threading.Lock())

    with key_lock:
        # Re-check after acquiring per-key lock so concurrent cold/near-expiry callers
        # coalesce onto a single OAuth refresh round-trip.
        with _VERTEX_CREDS_LOCK:
            entry = _VERTEX_CREDS_CACHE.get(cache_key)
            if entry is not None:
                cached_creds, cached_mtime, cached_at = entry
                if cached_mtime == current_mtime and _is_creds_fresh(cached_creds, cached_at):
                    return cached_creds

        creds = None
        if credentials:
            creds = service_account.Credentials.from_service_account_info(
                json.loads(credentials), scopes=scopes
            )
        elif credentials_path:
            creds = service_account.Credentials.from_service_account_file(
                credentials_path, scopes=scopes
            )
        else:
            creds = _ensure_valid_adc()
            if creds is None:
                try:
                    creds, _ = google_auth_default(scopes=scopes)
                except GoogleAuthError:
                    creds = None

        if not creds:
            raise ValueError("No valid credentials provided.")

        if not _is_creds_fresh(creds, 0.0):
            creds.refresh(Request())

        with _VERTEX_CREDS_LOCK:
            _VERTEX_CREDS_CACHE[cache_key] = (creds, current_mtime, time.monotonic())
        return creds


def _get_shared_silero_session(path: str, force_onnx_cpu: bool) -> Any:
    """Return a process-shared read-only Silero VAD ``onnxruntime.InferenceSession``."""
    import onnxruntime

    cache_key = (os.path.abspath(str(path)), bool(force_onnx_cpu))
    with _SILERO_SESSION_LOCK:
        session = _SILERO_SESSION_CACHE.get(cache_key)
        if session is not None:
            return session

        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_ENABLE_ALL

        if force_onnx_cpu and "CPUExecutionProvider" in onnxruntime.get_available_providers():
            session = onnxruntime.InferenceSession(
                str(path), providers=["CPUExecutionProvider"], sess_options=opts
            )
        else:
            session = onnxruntime.InferenceSession(str(path), sess_options=opts)
        _SILERO_SESSION_CACHE[cache_key] = session
        return session


def _get_shared_smart_turn_session(model_path: str, cpu_count: int) -> Any:
    """Return a process-shared read-only Local Smart Turn v3 ``InferenceSession``."""
    import onnxruntime as ort

    cache_key = (os.path.abspath(str(model_path)), int(cpu_count))
    with _SMART_TURN_SESSION_LOCK:
        session = _SMART_TURN_SESSION_CACHE.get(cache_key)
        if session is not None:
            return session

        so = ort.SessionOptions()
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        so.inter_op_num_threads = 1
        so.intra_op_num_threads = cpu_count
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        session = ort.InferenceSession(str(model_path), sess_options=so)
        _SMART_TURN_SESSION_CACHE[cache_key] = session
        return session


def _install_vertex_credential_cache_patch() -> None:
    """Patch Pipecat's Google Vertex credential loader to reuse cached refreshed tokens."""
    try:
        from pipecat.services.google import utils as google_utils

        google_utils._vertex_credentials = get_cached_vertex_credentials
    except Exception:
        pass
    for mod_name in (
        "pipecat.services.google.vertex.llm",
        "pipecat.services.google.gemini_live.vertex.llm",
        "pipecat.services.google.interactions.vertex.llm",
    ):
        try:
            import importlib

            mod = importlib.import_module(mod_name)
            if hasattr(mod, "_vertex_credentials"):
                mod._vertex_credentials = get_cached_vertex_credentials
        except Exception:
            pass


def _install_onnx_session_pool_patches() -> None:
    """Pool read-only ONNX InferenceSessions for Silero VAD and Local Smart Turn v3.

    Each analyzer instance keeps its own private recurrent/buffer state while
    sharing the immutable ONNX graph weights and CPU execution arena, cutting
    per-call analyzer construction from ~50-240 ms to <0.5 ms.
    """
    try:
        from pipecat.audio.vad.silero import SileroOnnxModel

        if not getattr(SileroOnnxModel, "_jetski_pooled_session", False):
            def _pooled_silero_init(self, path, force_onnx_cpu=True):
                self.session = _get_shared_silero_session(path, force_onnx_cpu)
                self.reset_states()
                self.sample_rates = [8000, 16000]

            SileroOnnxModel.__init__ = _pooled_silero_init
            SileroOnnxModel._jetski_pooled_session = True
    except Exception:
        pass

    try:
        from pipecat.audio.turn.smart_turn import local_smart_turn_v3 as st_mod
        from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3

        if not getattr(LocalSmartTurnAnalyzerV3, "_jetski_pooled_session", False):
            def _pooled_smart_turn_init(
                self,
                *,
                smart_turn_model_path: Optional[str] = None,
                cpu_count: int = 1,
                **kwargs,
            ):
                super(LocalSmartTurnAnalyzerV3, self).__init__(**kwargs)
                self._log_data = st_mod.env_truthy("PIPECAT_SMART_TURN_LOG_DATA", default=False)
                self._resampler = None

                if not smart_turn_model_path:
                    model_name = "smart-turn-v3.2-cpu.onnx"
                    package_path = "pipecat.audio.turn.smart_turn.data"
                    try:
                        import importlib_resources as impresources

                        smart_turn_model_path = str(
                            impresources.files(package_path).joinpath(model_name)
                        )
                    except BaseException:
                        from importlib import resources as impresources

                        try:
                            with impresources.path(package_path, model_name) as f:
                                smart_turn_model_path = str(f)
                        except BaseException:
                            smart_turn_model_path = str(
                                impresources.files(package_path).joinpath(model_name)
                            )

                self._session = _get_shared_smart_turn_session(smart_turn_model_path, cpu_count)

            LocalSmartTurnAnalyzerV3.__init__ = _pooled_smart_turn_init
            LocalSmartTurnAnalyzerV3._jetski_pooled_session = True
    except Exception:
        pass


def _get_cached_genai_client_cert_ssl_ctx():
    """Return a TTL-cached SSLContext for google.genai clients.

    ``google.genai._api_client.BaseApiClient.__init__`` invokes
    ``_get_client_cert_ssl_ctx()`` three times per client (httpx, aiohttp,
    websockets), re-parsing the system CA bundle and spawning mTLS cert
    providers each time (~43 ms per client). Caching the reusable SSLContext
    for 10 minutes cuts warm client construction to <3 ms.
    """
    global _genai_ssl_ctx_cached, _genai_ssl_ctx_value, _genai_ssl_ctx_expires_at
    now = time.monotonic()
    with _GENAI_SSL_CTX_LOCK:
        if _genai_ssl_ctx_cached and now < _genai_ssl_ctx_expires_at:
            return _genai_ssl_ctx_value
    orig = _orig_genai_get_client_cert_ssl_ctx
    ctx = orig() if orig is not None else None
    with _GENAI_SSL_CTX_LOCK:
        _genai_ssl_ctx_value = ctx
        _genai_ssl_ctx_cached = True
        _genai_ssl_ctx_expires_at = time.monotonic() + _GENAI_SSL_CTX_TTL_SECS
        return _genai_ssl_ctx_value


class _CachedSslModule:
    """Stand-in for the ``ssl`` module inside ``google.genai._api_client``.

    google-genai 3.x builds its default contexts with ``ssl.create_default_context``
    instead of the helper patched below, so each client parsed the CA bundle three
    times again (about 19 ms of blocked event loop). Contexts are cached per calling
    transport because httpx, aiohttp and websockets each configure their own ALPN.
    """

    def __init__(self, module: Any):
        self._module = module
        self._lock = threading.Lock()
        self._contexts: dict[tuple[Any, ...], tuple[float, Any]] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._module, name)

    def create_default_context(self, *args: Any, **kwargs: Any) -> Any:
        """Return a context cached per transport and CA settings for ten minutes."""
        caller = sys._getframe(1).f_code.co_name
        key = (caller, args, tuple(sorted(kwargs.items())))
        now = time.monotonic()
        with self._lock:
            cached = self._contexts.get(key)
            if cached is None or now >= cached[0]:
                context = self._module.create_default_context(*args, **kwargs)
                cached = (now + _GENAI_SSL_CTX_TTL_SECS, context)
                self._contexts[key] = cached
            return cached[1]


class _CachedHttpx2Module:
    """Stand-in for ``httpx2`` inside ``google.genai._api_client``.

    When ``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` are unset (e.g. Cloud Run slim images),
    google-genai 3.x calls ``httpx2.create_ssl_context()`` instead of ``ssl.create_default_context``,
    rebuilding the OS truststore context on every client. Cache default contexts for ten minutes.
    """

    def __init__(self, module: Any):
        self._module = module
        self._lock = threading.Lock()
        self._contexts: dict[tuple[Any, ...], tuple[float, Any]] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._module, name)

    def create_ssl_context(self, *args: Any, **kwargs: Any) -> Any:
        """Return a cached httpx2 SSL context when arguments are hashable."""
        try:
            key = (
                args,
                tuple(sorted(kwargs.items())),
                os.environ.get("SSL_CERT_FILE"),
                os.environ.get("SSL_CERT_DIR"),
            )
            hash(key)
        except TypeError:
            return self._module.create_ssl_context(*args, **kwargs)
        now = time.monotonic()
        with self._lock:
            cached = self._contexts.get(key)
            if cached is None or now >= cached[0]:
                context = self._module.create_ssl_context(*args, **kwargs)
                cached = (now + _GENAI_SSL_CTX_TTL_SECS, context)
                self._contexts[key] = cached
            return cached[1]


def _install_genai_ssl_ctx_cache_patch() -> None:
    """Cache the SSL contexts that every google-genai client would otherwise rebuild."""
    global _orig_genai_get_client_cert_ssl_ctx
    try:
        from google.genai import _api_client

        current = getattr(_api_client, "_get_client_cert_ssl_ctx", None)
        if current is not None and current is not _get_cached_genai_client_cert_ssl_ctx:
            _orig_genai_get_client_cert_ssl_ctx = current
            _api_client._get_client_cert_ssl_ctx = _get_cached_genai_client_cert_ssl_ctx
        if not isinstance(_api_client.ssl, _CachedSslModule):
            _api_client.ssl = _CachedSslModule(_api_client.ssl)
        httpx2_mod = getattr(_api_client, "httpx2", None)
        if (
            httpx2_mod is not None
            and hasattr(httpx2_mod, "create_ssl_context")
            and not isinstance(httpx2_mod, _CachedHttpx2Module)
        ):
            _api_client.httpx2 = _CachedHttpx2Module(httpx2_mod)
    except Exception:
        pass


def warm_onnx_and_auth_caches() -> None:
    """Pre-warm Silero VAD, Local Smart Turn v3, SSL context, and Vertex ADC caches at startup."""
    import numpy as np

    _ensure_valid_adc()
    try:
        get_cached_vertex_credentials()
    except Exception:
        pass
    try:
        _install_genai_ssl_ctx_cache_patch()
        _get_cached_genai_client_cert_ssl_ctx()
    except Exception:
        pass

    try:
        from pipecat.audio.vad.silero import SileroVADAnalyzer

        silero = SileroVADAnalyzer()
        silero.set_sample_rate(16000)
        silero.voice_confidence(b"\x00" * 1024)
    except Exception:
        pass

    try:
        from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3

        st = LocalSmartTurnAnalyzerV3()
        st._predict_endpoint(np.zeros(16000, dtype=np.float32))
    except Exception:
        pass


def install_runtime_patches():
    global _installed
    with _lock:
        if _installed:
            return
        # Monkey-patch for google-genai BaseApiClient to fix AttributeError in aclose
        from google.genai._api_client import BaseApiClient

        async def patched_aclose(self):
            if hasattr(self, '_async_httpx_client') and self._async_httpx_client:
                try:
                    await self._async_httpx_client.aclose()
                except Exception:
                    pass
            if hasattr(self, '_aiohttp_session') and self._aiohttp_session:
                try:
                    await self._aiohttp_session.close()
                except Exception:
                    pass

        BaseApiClient.aclose = patched_aclose

        # Monkey-patch for Pipecat FrameProcessor to fix bug when frames arrive before StartFrame
        from pipecat.processors.frame_processor import FrameProcessor
        from pipecat.frames.frames import SystemFrame

        # Fix for missing attribute fallback
        FrameProcessor._FrameProcessor__process_queue = None

        async def patched_input_frame_task_handler(self):
            while True:
                (frame, direction, callback) = await self._FrameProcessor__input_queue.get()

                if self._FrameProcessor__should_block_system_frames and self._FrameProcessor__input_event:
                    await self._FrameProcessor__input_event.wait()
                    self._FrameProcessor__input_event.clear()
                    self._FrameProcessor__should_block_system_frames = False

                if isinstance(frame, SystemFrame):
                    await self._FrameProcessor__process_frame(frame, direction, callback)
                elif hasattr(self, '_FrameProcessor__process_queue') and self._FrameProcessor__process_queue:
                    await self._FrameProcessor__process_queue.put((frame, direction, callback))
                else:
                    # Ignore frames before start instead of crashing
                    pass

                self._FrameProcessor__input_queue.task_done()

        FrameProcessor._FrameProcessor__input_frame_task_handler = patched_input_frame_task_handler

        _install_vertex_credential_cache_patch()
        _install_genai_ssl_ctx_cache_patch()
        _install_onnx_session_pool_patches()
        _ensure_valid_adc()
        _installed = True


_cached_adc_creds = None
_cached_adc_mtime = None


def _ensure_valid_adc():
    """Ensure Application Default Credentials can refresh a token for Vertex AI.

    On dual-account developer machines (e.g. corp @google.com + Argolis altostrat.com),
    `~/.config/gcloud/application_default_credentials.json` may hold a restricted corp
    credential (`access_denied: Account restricted`). When default ADC refresh fails,
    fall back to a working `adc.json` under `~/.config/gcloud/legacy_credentials/`.
    Caches the validated credential in-process so individual WebSocket calls do not
    pay a redundant OAuth HTTP roundtrip before opening the Vertex stream.
    """
    global _cached_adc_creds, _cached_adc_mtime
    import glob
    import os
    import google.auth
    import google.auth.transport.requests

    adc_default_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or os.path.expanduser(
        "~/.config/gcloud/application_default_credentials.json"
    )
    try:
        mtime = os.path.getmtime(adc_default_path)
    except OSError:
        mtime = None

    with _ADC_LOCK:
        if _cached_adc_creds is not None and mtime == _cached_adc_mtime:
            if _is_creds_fresh(_cached_adc_creds, 0.0):
                return _cached_adc_creds
            try:
                _cached_adc_creds.refresh(google.auth.transport.requests.Request())
                return _cached_adc_creds
            except Exception:
                _cached_adc_creds = None

        try:
            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            creds.refresh(google.auth.transport.requests.Request())
            _cached_adc_creds = creds
            _cached_adc_mtime = mtime
            return creds
        except Exception:
            pass

        pattern = os.path.expanduser("~/.config/gcloud/legacy_credentials/*/adc.json")
        candidates = sorted(
            glob.glob(pattern),
            key=lambda p: (0 if "altostrat.com" in p else (2 if "@google.com" in p else 1), p),
        )
        for path in candidates:
            try:
                creds, _ = google.auth.load_credentials_from_file(
                    path, scopes=["https://www.googleapis.com/auth/cloud-platform"]
                )
                creds.refresh(google.auth.transport.requests.Request())
                os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = path
                _cached_adc_creds = creds
                try:
                    _cached_adc_mtime = os.path.getmtime(path)
                except OSError:
                    _cached_adc_mtime = None
                return creds
            except Exception:
                continue
        return None


