"""Audio denoiser registry, shared-session DPDFNet runtime, and fail-open control lane.

This module provides the denoiser abstraction used by the Split-Lane Audio
pipeline (``noise_lane=split``) and the optional inline filter path
(``noise_lane=inline``):

- ``ControlDenoiser``: Synchronous per-stream denoiser protocol operating on
  16 kHz mono 16-bit PCM bytes.
- ``DPDFNetDenoiser``: Causal Vorbis-windowed STFT/iSTFT wrapper over a single
  process-shared ``onnxruntime.InferenceSession`` (Apache-2.0
  ``dpdfnet_baseline.onnx``), keeping only per-stream RNN state (~150 KiB).
- ``ControlLane``: Runs any ``ControlDenoiser`` on a dedicated single-worker
  executor with a 20 ms await-side watchdog (env-overridable via
  ``SPLIT_LANE_WATCHDOG_MS``), busy-skip when a previous native call is still
  running, and a 3-strike circuit breaker that resets denoiser state and fails
  open to raw PCM without stalling downstream audio.
- ``SplitLaneAdmissionLimiter``: Caps concurrent denoised sessions per instance
  (default ``min(12, 3 * usable_vcpus)``, overridable via
  ``SPLIT_LANE_MAX_SESSIONS``) so per-process GIL/CPU contention never degrades
  admitted calls; over-cap sessions fail open cleanly.
- ``ControlLaneAudioFilter``: ``BaseAudioFilter`` adapter exposing a
  ``ControlLane`` to ``FastAPIWebsocketParams(audio_in_filter=...)``.
"""

from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
import importlib.util
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Optional, Protocol
from uuid import uuid4

from loguru import logger
import numpy as np
from pipecat.audio.filters.base_audio_filter import BaseAudioFilter
from pipecat.frames.frames import (
    FilterControlFrame,
    FilterEnableFrame,
    OutputTransportMessageUrgentFrame,
)

NOISE_LANE_MODES: frozenset[str] = frozenset({"off", "split", "inline"})
DENOISER_CHOICES: frozenset[str] = frozenset({"auto", "krisp", "aic", "dpdfnet", "none"})
AUTO_DENOISER_ORDER: tuple[str, ...] = ("krisp", "aic", "dpdfnet", "none")

DEFAULT_SAMPLE_RATE_HZ = 16000
DEFAULT_WATCHDOG_SECS = 0.020
MAX_WATCHDOG_MS = 30.0
DEFAULT_BREAKER_THRESHOLD = 3
DEFAULT_BREAKER_COOLDOWN_SECS = 5.0
DEFAULT_SESSIONS_PER_VCPU = 3
DEFAULT_MAX_AUTO_SESSIONS = 12
# Measured causal end-to-end delay of dpdfnet_baseline.onnx at 16 kHz:
# 40 ms internal model/overlap signal lag + 10 ms (1 hop) STFT buffering deficit.
DPDFNET_CAUSAL_DELAY_MS = 50.0

KRISP_FILTER_MODEL_ENV = "KRISP_VIVA_FILTER_MODEL_PATH"
KRISP_API_KEY_ENV = "KRISP_VIVA_API_KEY"
AIC_LICENSE_KEY_ENV = "AIC_LICENSE_KEY"
DPDFNET_MODEL_ENV = "DPDFNET_MODEL_PATH"
SPLIT_LANE_MAX_SESSIONS_ENV = "SPLIT_LANE_MAX_SESSIONS"
SPLIT_LANE_WATCHDOG_MS_ENV = "SPLIT_LANE_WATCHDOG_MS"

_TRUTHY = frozenset({"1", "true", "yes", "on", "enabled"})
_FALSY = frozenset({"0", "false", "no", "off", "disabled"})
_LATENCY_WINDOW_SIZE = 512
_RMS_EPSILON = 1e-7
_MAX_RMS_DROP_DB = 60.0
# 90 ms triggers cleanly on every 3rd 32 ms (512-sample) frame (~10.4 Hz).
DEFAULT_RMS_INTERVAL_SECS = 0.090
_MAX_INFLIGHT_RMS_TASKS = 2

_BUNDLED_DPDFNET_PATH = (
    Path(__file__).resolve().parent / "assets" / "models" / "dpdfnet_baseline.onnx"
)
_CACHE_DPDFNET_PATH = Path.home() / ".cache" / "dpdfnet" / "models" / "baseline.onnx"


def normalize_noise_lane(value: Optional[str]) -> str:
    """Normalize a ``noise_lane`` query/config value into ``off|split|inline``."""
    normalized = (value or "off").strip().lower()
    if normalized in NOISE_LANE_MODES:
        return normalized
    return "off"


def normalize_denoiser(value: Optional[str]) -> str:
    """Normalize a ``denoiser`` query/config value into a supported choice."""
    normalized = (value or "auto").strip().lower()
    if normalized in DENOISER_CHOICES:
        return normalized
    return "auto"


def _tristate_env(name: str, default: str = "auto") -> str:
    raw = (os.getenv(name) or default).strip().lower()
    if raw in _TRUTHY:
        return "on"
    if raw in _FALSY:
        return "off"
    return "auto"


def _krisp_filter_mode() -> str:
    if os.getenv("KRISP_FILTER_ENABLED") is not None:
        return _tristate_env("KRISP_FILTER_ENABLED")
    return _tristate_env("KRISP_ENABLED")


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def _cgroup_cpu_quota() -> Optional[int]:
    """Read Linux cgroup v2 or v1 CPU quota (whole vCPUs), or None if unlimited."""
    v2_path = Path("/sys/fs/cgroup/cpu.max")
    if v2_path.is_file():
        try:
            parts = v2_path.read_text(encoding="utf-8").strip().split()
            if len(parts) == 2 and parts[0] != "max":
                quota, period = int(parts[0]), int(parts[1])
                if quota > 0 and period > 0:
                    return max(1, int(math.ceil(quota / period)))
        except (OSError, ValueError):
            pass

    v1_quota = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
    v1_period = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
    if v1_quota.is_file() and v1_period.is_file():
        try:
            quota = int(v1_quota.read_text(encoding="utf-8").strip())
            period = int(v1_period.read_text(encoding="utf-8").strip())
            if quota > 0 and period > 0:
                return max(1, int(math.ceil(quota / period)))
        except (OSError, ValueError):
            pass
    return None


def usable_cpu_count() -> int:
    """Return usable CPUs respecting Linux CPU affinity and cgroup quotas."""
    affinity_count: Optional[int] = None
    if hasattr(os, "sched_getaffinity"):
        try:
            affinity_count = len(os.sched_getaffinity(0))
        except OSError:
            affinity_count = None
    base = affinity_count or os.cpu_count() or 2
    quota = _cgroup_cpu_quota()
    if quota is not None:
        return max(1, min(base, quota))
    return max(1, base)


def get_split_lane_max_sessions() -> int:
    """Return the instance-wide concurrent split-lane denoiser session cap."""
    raw = os.getenv(SPLIT_LANE_MAX_SESSIONS_ENV)
    if raw is not None:
        try:
            parsed = int(raw.strip())
            if parsed >= 0:
                return parsed
        except ValueError:
            logger.warning(
                f"[split-lane] Invalid {SPLIT_LANE_MAX_SESSIONS_ENV}={raw!r}; using vCPU default."
            )
    vcpus = usable_cpu_count()
    return min(DEFAULT_MAX_AUTO_SESSIONS, vcpus * DEFAULT_SESSIONS_PER_VCPU)


def get_split_lane_watchdog_secs() -> float:
    """Return the await-side denoiser watchdog in seconds (default 20 ms, clamped to [1, 30] ms)."""
    raw = os.getenv(SPLIT_LANE_WATCHDOG_MS_ENV)
    if raw is not None:
        try:
            parsed_ms = float(raw.strip())
            if math.isfinite(parsed_ms) and parsed_ms >= 1.0:
                return min(parsed_ms, MAX_WATCHDOG_MS) / 1000.0
        except ValueError:
            logger.warning(
                f"[split-lane] Invalid {SPLIT_LANE_WATCHDOG_MS_ENV}={raw!r}; using default."
            )
    return DEFAULT_WATCHDOG_SECS


def resolve_dpdfnet_model_path(explicit_path: Optional[str | Path] = None) -> Optional[Path]:
    """Locate ``dpdfnet_baseline.onnx`` from explicit path, env, assets, or cache."""
    candidates: list[Path] = []
    if explicit_path is not None:
        candidates.append(Path(explicit_path).expanduser())
    env_path = os.getenv(DPDFNET_MODEL_ENV)
    if env_path:
        candidates.append(Path(env_path).expanduser())
    candidates.append(_BUNDLED_DPDFNET_PATH)
    candidates.append(_CACHE_DPDFNET_PATH)
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


@dataclass(frozen=True)
class DenoiserCapability:
    """Describes why a denoiser backend is active or fell back."""

    name: str
    active: bool
    reason: str
    delay_ms: float = 0.0
    model_path: Optional[str] = None
    requested: Optional[str] = None
    fallback_from: Optional[str] = None

    def as_dict(self, *, expose_paths: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "active": self.active,
            "reason": self.reason,
            "delay_ms": round(self.delay_ms, 2),
            "model_filename": os.path.basename(self.model_path) if self.model_path else None,
            "model_present": bool(self.model_path and os.path.isfile(self.model_path)),
            "requested": self.requested,
            "fallback_from": self.fallback_from,
        }
        if expose_paths:
            payload["model_path"] = self.model_path
        return payload


class ControlDenoiser(Protocol):
    """Synchronous per-stream PCM16 denoiser contract."""

    @property
    def name(self) -> str:
        ...

    @property
    def delay_ms(self) -> float:
        ...

    def process(self, pcm16: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE_HZ) -> bytes:
        ...

    def reset(self) -> None:
        ...

    def close(self) -> None:
        ...


class PassthroughDenoiser:
    """No-op denoiser returning input PCM unchanged (``denoiser=none``)."""

    @property
    def name(self) -> str:
        return "none"

    @property
    def delay_ms(self) -> float:
        return 0.0

    def process(self, pcm16: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE_HZ) -> bytes:
        del sample_rate
        return pcm16

    def reset(self) -> None:
        pass

    def close(self) -> None:
        pass


@dataclass(frozen=True)
class _DPDFNetRuntime:
    """Process-shared ONNX Runtime session and static STFT constants."""

    session: Any
    init_state: np.ndarray
    in_spec_name: str
    in_state_name: str
    out_spec_name: str
    out_state_name: str
    win_len: int
    hop_size: int
    window: np.ndarray
    model_sr: int


_DPDFNET_RUNTIME_CACHE: dict[str, _DPDFNetRuntime] = {}
_DPDFNET_RUNTIME_LOCK = threading.Lock()


def _vorbis_window(window_len: int) -> np.ndarray:
    """Build a COLA-compliant Vorbis window for 50% overlap STFT/iSTFT."""
    half = window_len / 2.0
    indices = np.arange(window_len, dtype=np.float64)
    sine = np.sin(0.5 * np.pi * (indices + 0.5) / half)
    return np.sin(0.5 * np.pi * sine * sine).astype(np.float32)


def _load_dpdfnet_init_state(session: Any) -> np.ndarray:
    meta = session.get_modelmeta().custom_metadata_map
    try:
        state_size = int(meta["state_size"])
        erb_size = int(meta["erb_norm_state_size"])
        spec_size = int(meta["spec_norm_state_size"])
        erb_init = np.array([float(x) for x in meta["erb_norm_init"].split(",")], dtype=np.float32)
        spec_init = np.array(
            [float(x) for x in meta["spec_norm_init"].split(",")], dtype=np.float32
        )
    except KeyError as exc:
        raise ValueError(f"DPDFNet ONNX model missing metadata key: {exc}") from exc

    init_state = np.zeros(state_size, dtype=np.float32)
    init_state[0:erb_size] = erb_init
    init_state[erb_size : erb_size + spec_size] = spec_init
    return np.ascontiguousarray(init_state)


def _get_shared_dpdfnet_runtime(model_path: Path) -> _DPDFNetRuntime:
    """Return a process-shared CPU InferenceSession for ``model_path``."""
    resolved_key = str(model_path.resolve())
    with _DPDFNET_RUNTIME_LOCK:
        cached = _DPDFNET_RUNTIME_CACHE.get(resolved_key)
        if cached is not None:
            return cached

        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        session = ort.InferenceSession(
            resolved_key,
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        inputs = session.get_inputs()
        outputs = session.get_outputs()
        if len(inputs) < 2 or len(outputs) < 2:
            raise ValueError("Expected streaming DPDFNet ONNX model with 2 inputs and 2 outputs.")

        spec_shape = inputs[0].shape
        freq_bins = spec_shape[-2] if len(spec_shape) >= 2 else None
        win_len = (
            int((freq_bins - 1) * 2)
            if isinstance(freq_bins, int) and freq_bins > 1
            else int(round(DEFAULT_SAMPLE_RATE_HZ * 0.02))
        )
        runtime = _DPDFNetRuntime(
            session=session,
            init_state=_load_dpdfnet_init_state(session),
            in_spec_name=inputs[0].name,
            in_state_name=inputs[1].name,
            out_spec_name=outputs[0].name,
            out_state_name=outputs[1].name,
            win_len=win_len,
            hop_size=win_len // 2,
            window=_vorbis_window(win_len),
            model_sr=DEFAULT_SAMPLE_RATE_HZ,
        )
        # Warm ORT's CPU arena once per process so the first live frame never hits the 20 ms watchdog.
        dummy_spec = np.zeros((1, 1, win_len // 2 + 1, 2), dtype=np.float32)
        runtime.session.run(
            [runtime.out_spec_name, runtime.out_state_name],
            {runtime.in_spec_name: dummy_spec, runtime.in_state_name: runtime.init_state.copy()},
        )
        _DPDFNET_RUNTIME_CACHE[resolved_key] = runtime
        return runtime


def clear_dpdfnet_runtime_cache_for_tests() -> None:
    """Clear the shared ONNX runtime cache. Intended for unit tests only."""
    with _DPDFNET_RUNTIME_LOCK:
        _DPDFNET_RUNTIME_CACHE.clear()


def warm_dpdfnet_runtime(model_path: Optional[str | Path] = None) -> bool:
    """Pre-load and warm the shared DPDFNet ONNX session at container startup."""
    resolved = resolve_dpdfnet_model_path(model_path)
    if resolved is None:
        return False
    try:
        denoiser = DPDFNetDenoiser(model_path=resolved)
        # Exercise full STFT + ONNX + iSTFT path once so frame #1 never trips the 20 ms watchdog.
        denoiser.process(b"\x00" * 1280, sample_rate=DEFAULT_SAMPLE_RATE_HZ)
        denoiser.close()
        return True
    except Exception as exc:
        logger.warning(f"[split-lane] Startup DPDFNet warmup skipped: {exc}")
        return False


class DPDFNetDenoiser:
    """Streaming 16 kHz causal DPDFNet denoiser sharing one ONNX session.

    Each stream keeps only its private RNN state vector (~150 KiB for
    ``baseline.onnx``) plus small STFT input/output overlap-add buffers.
    """

    def __init__(self, model_path: Optional[str | Path] = None) -> None:
        resolved = resolve_dpdfnet_model_path(model_path)
        if resolved is None:
            raise FileNotFoundError(
                "DPDFNet ONNX model not found; set DPDFNET_MODEL_PATH or bundle "
                f"{_BUNDLED_DPDFNET_PATH}."
            )
        self._model_path = resolved
        self._runtime = _get_shared_dpdfnet_runtime(resolved)
        self._state: np.ndarray = np.empty(0, dtype=np.float32)
        self._in_buf: np.ndarray = np.empty(0, dtype=np.float32)
        self._out_buf: np.ndarray = np.empty(0, dtype=np.float32)
        self.reset()

    @property
    def name(self) -> str:
        return "dpdfnet"

    @property
    def delay_ms(self) -> float:
        """Measured causal latency (~40 ms model lag + 10 ms STFT hop buffer)."""
        return DPDFNET_CAUSAL_DELAY_MS

    @property
    def model_path(self) -> Path:
        return self._model_path

    @property
    def state_bytes(self) -> int:
        return int(self._state.nbytes)

    @property
    def shared_session_id(self) -> int:
        """Identifier of the process-shared ONNX session backing this stream."""
        return id(self._runtime.session)

    def reset(self) -> None:
        """Reset private RNN hidden state and STFT overlap-add buffers."""
        self._state = self._runtime.init_state.copy()
        self._in_buf = np.zeros(0, dtype=np.float32)
        self._out_buf = np.zeros(self._runtime.win_len, dtype=np.float32)

    def close(self) -> None:
        """Release per-stream buffers without disturbing the shared ONNX session."""
        self._in_buf = np.zeros(0, dtype=np.float32)
        self._out_buf = np.zeros(0, dtype=np.float32)

    def process_float32(self, samples: np.ndarray) -> np.ndarray:
        """Enhance mono float32 samples in ``[-1.0, 1.0]`` at 16 kHz."""
        chunk = np.asarray(samples, dtype=np.float32).reshape(-1)
        if chunk.size == 0:
            return np.zeros(0, dtype=np.float32)

        rt = self._runtime
        self._in_buf = np.concatenate((self._in_buf, chunk))
        output_frames: list[np.ndarray] = []

        while self._in_buf.size >= rt.win_len:
            windowed = self._in_buf[: rt.win_len] * rt.window
            spec_complex = np.fft.rfft(windowed, n=rt.win_len)
            spec_ri = np.stack(
                (spec_complex.real.astype(np.float32), spec_complex.imag.astype(np.float32)),
                axis=-1,
            )
            spec_t = spec_ri[np.newaxis, np.newaxis, :, :]

            spec_e_t, self._state = rt.session.run(
                [rt.out_spec_name, rt.out_state_name],
                {rt.in_spec_name: spec_t, rt.in_state_name: self._state},
            )

            ri = spec_e_t[0, 0]
            complex_frame = ri[:, 0] + 1j * ri[:, 1]
            time_frame = (np.fft.irfft(complex_frame, n=rt.win_len) * rt.window).astype(np.float32)

            self._out_buf += time_frame
            committed = self._out_buf[: rt.hop_size].copy()
            overlap = rt.win_len - rt.hop_size
            self._out_buf[:overlap] = self._out_buf[rt.hop_size :]
            self._out_buf[overlap:] = 0.0

            output_frames.append(committed)
            self._in_buf = self._in_buf[rt.hop_size :]

        if not output_frames:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(output_frames)

    def process(self, pcm16: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE_HZ) -> bytes:
        """Enhance little-endian 16-bit mono PCM bytes at 16 kHz."""
        if not pcm16:
            return b""
        if sample_rate != self._runtime.model_sr:
            raise ValueError(
                f"DPDFNetDenoiser expects {self._runtime.model_sr} Hz PCM, got {sample_rate} Hz."
            )
        usable_bytes = len(pcm16) - (len(pcm16) % 2)
        if usable_bytes <= 0:
            return b""
        raw_i16 = np.frombuffer(pcm16[:usable_bytes], dtype="<i2")
        enhanced_f32 = self.process_float32(raw_i16.astype(np.float32) / 32768.0)
        if enhanced_f32.size == 0:
            return b""
        clipped = np.clip(enhanced_f32, -1.0, 1.0)
        return (clipped * 32767.0).astype("<i2").tobytes()


def probe_backend_capability(
    backend: str,
    *,
    dpdfnet_model_path: Optional[str | Path] = None,
) -> DenoiserCapability:
    """Inspect whether ``backend`` can run in the current container environment."""
    if backend == "krisp":
        mode = _krisp_filter_mode()
        if mode == "off":
            return DenoiserCapability("krisp", False, "disabled by KRISP_ENABLED/KRISP_FILTER_ENABLED")
        if not _module_available("krisp_audio"):
            return DenoiserCapability("krisp", False, "krisp_audio wheel not installed")
        model_path = os.getenv(KRISP_FILTER_MODEL_ENV)
        if not model_path:
            return DenoiserCapability("krisp", False, f"{KRISP_FILTER_MODEL_ENV} not set")
        if not os.path.isfile(model_path):
            return DenoiserCapability(
                "krisp", False, f"model file missing: {os.path.basename(model_path)}", model_path=model_path
            )
        # Phase 1b wires KrispVivaFilter once licensed wheels/models land in server/dep/.
        return DenoiserCapability(
            "krisp",
            False,
            "krisp adapter deferred to Phase 1b (license/wheel verification pending)",
            model_path=model_path,
        )

    if backend == "aic":
        if _tristate_env("AIC_ENABLED") == "off":
            return DenoiserCapability("aic", False, "disabled by AIC_ENABLED")
        if not _module_available("aic_sdk"):
            return DenoiserCapability("aic", False, "aic_sdk package not installed")
        if not os.getenv(AIC_LICENSE_KEY_ENV):
            return DenoiserCapability("aic", False, f"{AIC_LICENSE_KEY_ENV} not set")
        return DenoiserCapability(
            "aic",
            False,
            "aic adapter deferred to Phase 1b (license key integration pending)",
        )

    if backend == "dpdfnet":
        if not _module_available("onnxruntime"):
            return DenoiserCapability("dpdfnet", False, "onnxruntime package not installed")
        resolved = resolve_dpdfnet_model_path(dpdfnet_model_path)
        if resolved is None:
            return DenoiserCapability("dpdfnet", False, "dpdfnet_baseline.onnx not found")
        return DenoiserCapability(
            "dpdfnet",
            True,
            "available",
            delay_ms=DPDFNET_CAUSAL_DELAY_MS,
            model_path=str(resolved),
        )

    return DenoiserCapability("none", True, "passthrough")


def describe_denoisers(*, dpdfnet_model_path: Optional[str | Path] = None) -> dict[str, Any]:
    """Return a JSON-serializable summary of all denoiser backends and capacity."""
    backends = {
        name: probe_backend_capability(name, dpdfnet_model_path=dpdfnet_model_path).as_dict(
            expose_paths=False
        )
        for name in AUTO_DENOISER_ORDER
    }
    return {
        "auto_order": list(AUTO_DENOISER_ORDER),
        "usable_vcpus": usable_cpu_count(),
        "max_sessions": _ADMISSION_LIMITER.max_sessions,
        "active_sessions": _ADMISSION_LIMITER.active_count,
        "overcap_rejections": _ADMISSION_LIMITER.overcap_count,
        "backends": backends,
    }


def resolve_denoiser(
    requested: Optional[str] = "auto",
    *,
    dpdfnet_model_path: Optional[str | Path] = None,
) -> tuple[ControlDenoiser, DenoiserCapability]:
    """Build the highest-priority available denoiser, always failing open."""
    choice = normalize_denoiser(requested)
    if choice == "none":
        return (
            PassthroughDenoiser(),
            DenoiserCapability("none", True, "selected", requested="none"),
        )

    fallback_reasons: list[str] = []
    fallback_from: Optional[str] = None
    candidates: tuple[str, ...]
    if choice == "auto":
        candidates = AUTO_DENOISER_ORDER
    else:
        candidates = (choice,) + tuple(b for b in AUTO_DENOISER_ORDER if b != choice)

    for candidate in candidates:
        cap = probe_backend_capability(candidate, dpdfnet_model_path=dpdfnet_model_path)
        if not cap.active:
            if choice != "auto" and candidate == choice:
                fallback_from = choice
                fallback_reasons.append(f"{candidate}: {cap.reason}")
                logger.warning(
                    f"[split-lane] Requested denoiser '{choice}' unavailable ({cap.reason}); "
                    "falling back along auto chain."
                )
            continue

        if candidate == "dpdfnet":
            try:
                denoiser = DPDFNetDenoiser(model_path=cap.model_path)
            except Exception as exc:
                logger.warning(f"[split-lane] dpdfnet init failed ({exc}); falling back.")
                if choice != "auto" and fallback_from is None:
                    fallback_from = choice
                fallback_reasons.append(f"dpdfnet: init failed ({exc})")
                continue
            reason = (
                f"fallback from {fallback_from} ({'; '.join(fallback_reasons)})"
                if fallback_from
                else "active"
            )
            return (
                denoiser,
                DenoiserCapability(
                    name="dpdfnet",
                    active=True,
                    reason=reason,
                    delay_ms=denoiser.delay_ms,
                    model_path=str(denoiser.model_path),
                    requested=choice,
                    fallback_from=fallback_from,
                ),
            )

        if candidate == "none":
            reason = (
                f"fallback from {fallback_from or choice} ({'; '.join(fallback_reasons)})"
                if fallback_reasons
                else "no neural denoiser available"
            )
            return (
                PassthroughDenoiser(),
                DenoiserCapability(
                    name="none",
                    active=False,
                    reason=reason,
                    delay_ms=0.0,
                    requested=choice,
                    fallback_from=fallback_from or (choice if choice != "auto" else None),
                ),
            )

    return (
        PassthroughDenoiser(),
        DenoiserCapability(
            name="none",
            active=False,
            reason="exhausted fallback chain",
            requested=choice,
            fallback_from=fallback_from or (choice if choice != "auto" else None),
        ),
    )


class SplitLaneAdmissionLimiter:
    """Thread-safe concurrency cap for CPU-bound neural denoisers."""

    def __init__(self, max_sessions: Optional[int] = None) -> None:
        self._explicit_max = max_sessions
        self._lock = threading.Lock()
        self._active_tokens: set[str] = set()
        self._overcap_count = 0

    @property
    def max_sessions(self) -> int:
        if self._explicit_max is not None:
            return max(0, self._explicit_max)
        return get_split_lane_max_sessions()

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._active_tokens)

    @property
    def overcap_count(self) -> int:
        with self._lock:
            return self._overcap_count

    def try_acquire(self, token: str) -> bool:
        """Reserve a unique admission slot for ``token`` or record an overcap fail-open."""
        cap = self.max_sessions
        with self._lock:
            if token in self._active_tokens:
                return True
            if len(self._active_tokens) >= cap:
                self._overcap_count += 1
                return False
            self._active_tokens.add(token)
            return True

    def release(self, token: str) -> None:
        with self._lock:
            self._active_tokens.discard(token)

    def reset_for_tests(self, max_sessions: Optional[int] = None) -> None:
        with self._lock:
            self._explicit_max = max_sessions
            self._active_tokens.clear()
            self._overcap_count = 0


_ADMISSION_LIMITER = SplitLaneAdmissionLimiter()


def get_admission_limiter() -> SplitLaneAdmissionLimiter:
    """Return the process-wide split-lane session admission limiter."""
    return _ADMISSION_LIMITER


def _pcm16_rms(pcm16: bytes) -> float:
    usable = len(pcm16) - (len(pcm16) % 2)
    if usable <= 0:
        return 0.0
    samples = np.frombuffer(pcm16[:usable], dtype="<i2").astype(np.float32) / 32768.0
    if samples.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples * samples)))


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    idx = (pct / 100.0) * (len(ordered) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


class ControlLane:
    """Fail-open async wrapper around a synchronous ``ControlDenoiser``.

    Runs denoising on a dedicated 1-worker thread pool so a slow or wedged
    native library can never stall Silero's executor or the asyncio event loop.
    Applies:
      - Await-side watchdog (default 20 ms).
      - Busy-skip when the previous call is still running on the worker thread.
      - 3-strike circuit breaker that resets denoiser state and fails open to
        raw PCM during cooldown.
      - Instance-wide admission cap (``SPLIT_LANE_MAX_SESSIONS``) keyed by a
        private per-lane token so external/rejected connections cannot evict
        active sessions.
      - FIFO-serialized teardown so ``denoiser.close()`` never races with an
        in-flight ``denoiser.process()`` call.
    """

    def __init__(
        self,
        denoiser: ControlDenoiser,
        capability: DenoiserCapability,
        *,
        noise_lane: str = "split",
        session_id: Optional[str] = None,
        watchdog_secs: float = DEFAULT_WATCHDOG_SECS,
        breaker_threshold: int = DEFAULT_BREAKER_THRESHOLD,
        breaker_cooldown_secs: float = DEFAULT_BREAKER_COOLDOWN_SECS,
        limiter: Optional[SplitLaneAdmissionLimiter] = None,
        on_telemetry: Optional[Callable[[dict[str, Any]], Any]] = None,
        telemetry_interval_secs: float = 2.0,
        on_rms: Optional[Callable[[dict[str, Any]], Any]] = None,
        rms_interval_secs: float = DEFAULT_RMS_INTERVAL_SECS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._denoiser = denoiser
        self._capability = capability
        self._noise_lane = normalize_noise_lane(noise_lane)
        self._session_label = session_id or "anonymous"
        # Every lane owns a unique admission token so duplicate session_ids,
        # UNSCOPED tokens, or rejected /ws handshakes can never collide or evict it.
        self._admission_token = f"lane-{uuid4().hex}"
        self._watchdog_secs = max(0.001, float(watchdog_secs))
        self._breaker_threshold = max(1, int(breaker_threshold))
        self._breaker_cooldown_secs = max(0.0, float(breaker_cooldown_secs))
        self._limiter = limiter if limiter is not None else _ADMISSION_LIMITER
        self._on_telemetry = on_telemetry
        self._telemetry_interval_secs = max(0.25, float(telemetry_interval_secs))
        self._on_rms = on_rms
        self._rms_interval_secs = max(0.05, float(rms_interval_secs))
        self._clock = clock
        self._last_telemetry_at = 0.0
        self._telemetry_tasks: set[asyncio.Task[Any]] = set()
        self._last_rms_at = 0.0
        self._rms_batch: list[list[float | int]] = []
        self._rms_tasks: set[asyncio.Task[Any]] = set()
        self._last_raw_rms = 0.0
        self._last_clean_rms = 0.0

        self._was_admitted = False
        self._slot_held = False
        self._overcap = False
        self._closed = False
        self._executor: Optional[ThreadPoolExecutor] = None
        self._inflight: Optional[Future[bytes]] = None
        self._inflight_started_at = 0.0
        self._reset_pending = False

        self._consecutive_failures = 0
        self._breaker_until = 0.0
        self._breaker_trips = 0
        self._frames_processed = 0
        self._fail_open_frames = 0
        self._timeout_frames = 0
        self._busy_skip_frames = 0
        self._error_frames = 0
        self._latencies_ms: deque[float] = deque(maxlen=_LATENCY_WINDOW_SIZE)
        self._rms_drop_db_samples: deque[float] = deque(maxlen=64)

        needs_slot = self._denoiser.name != "none" and self._capability.active
        if needs_slot:
            if self._limiter.try_acquire(self._admission_token):
                self._was_admitted = True
                self._slot_held = True
                self._executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="control-lane"
                )
            else:
                self._overcap = True
                logger.warning(
                    f"[split-lane] Admission cap reached ({self._limiter.max_sessions} active "
                    f"sessions); failing open to raw audio for session={self._session_label}."
                )

    @property
    def noise_lane(self) -> str:
        return self._noise_lane

    @property
    def capability(self) -> DenoiserCapability:
        return self._capability

    @property
    def active_backend(self) -> str:
        if self._overcap or not self._was_admitted:
            return "none"
        return self._denoiser.name

    @property
    def is_active(self) -> bool:
        return self._was_admitted and not self._overcap and not self._closed

    @property
    def overcap(self) -> bool:
        return self._overcap

    @property
    def delay_ms(self) -> float:
        return self._denoiser.delay_ms if (self._was_admitted and not self._overcap) else 0.0

    @property
    def breaker_open(self) -> bool:
        return self._clock() < self._breaker_until

    @property
    def breaker_tripped(self) -> bool:
        return self._breaker_trips > 0

    @property
    def last_rms_pair(self) -> tuple[float, float]:
        """Most recently observed ``(raw_rms, clean_rms)`` pair in normalized ``[0, 1]`` scale."""
        return (self._last_raw_rms, self._last_clean_rms)

    def set_telemetry_callback(
        self,
        callback: Optional[Callable[[dict[str, Any]], Any]],
        *,
        interval_secs: Optional[float] = None,
    ) -> None:
        """Attach or replace the periodic telemetry callback."""
        self._on_telemetry = callback
        if interval_secs is not None:
            self._telemetry_interval_secs = max(0.25, float(interval_secs))

    def set_rms_callback(
        self,
        callback: Optional[Callable[[dict[str, Any]], Any]],
        *,
        interval_secs: Optional[float] = None,
    ) -> None:
        """Attach or replace the high-frequency (~10 Hz) live RMS waveform callback."""
        self._on_rms = callback
        if interval_secs is not None:
            self._rms_interval_secs = max(0.05, float(interval_secs))

    def rms_meta(self) -> dict[str, Any]:
        """Return lightweight O(1) lane metadata for ~10 Hz RMS packets (no latency sorting)."""
        rms_samples = list(self._rms_drop_db_samples)
        rms_drop_db = round(sum(rms_samples) / len(rms_samples), 1) if rms_samples else 0.0
        return {
            "noise_lane": self._noise_lane,
            "denoiser": self.active_backend,
            "active": self.is_active and not self.breaker_open,
            "overcap": self._overcap,
            "breaker_open": self.breaker_open,
            "rms_drop_db": rms_drop_db,
        }

    def _record_rms_pair(self, raw_rms: float, clean_rms: float) -> None:
        self._last_raw_rms = raw_rms
        self._last_clean_rms = clean_rms
        if self._on_rms is None or self._closed:
            return
        self._rms_batch.append([round(raw_rms, 4), round(clean_rms, 4), 0, 0])
        if len(self._rms_batch) > 16:
            del self._rms_batch[:-16]
        now = self._clock()
        if (now - self._last_rms_at) < self._rms_interval_secs:
            return
        self._last_rms_at = now
        if len(self._rms_tasks) >= _MAX_INFLIGHT_RMS_TASKS:
            # Drop ephemeral RMS packet if transport is backed up.
            self._rms_batch = []
            return
        samples = self._rms_batch
        self._rms_batch = []
        payload = {
            **self.rms_meta(),
            "raw_only_starts": 0,
            "samples": samples,
        }
        try:
            result = self._on_rms(payload)
            if asyncio.iscoroutine(result):
                task = asyncio.get_running_loop().create_task(result)
                self._rms_tasks.add(task)
                task.add_done_callback(self._rms_tasks.discard)
        except Exception as exc:
            logger.debug(f"[split-lane] Lane RMS callback skipped: {exc}")

    def _emit_telemetry(self, *, force: bool = False) -> None:
        if self._on_telemetry is None or self._closed:
            return
        now = self._clock()
        if not force and (now - self._last_telemetry_at) < self._telemetry_interval_secs:
            return
        self._last_telemetry_at = now
        try:
            result = self._on_telemetry(self.snapshot())
            if asyncio.iscoroutine(result):
                task = asyncio.get_running_loop().create_task(result)
                self._telemetry_tasks.add(task)
                task.add_done_callback(self._telemetry_tasks.discard)
        except Exception as exc:
            logger.debug(f"[split-lane] Lane telemetry callback skipped: {exc}")

    def _run_denoiser_sync(self, pcm16: bytes, sample_rate: int, reset_first: bool) -> bytes:
        if reset_first:
            self._denoiser.reset()
        return self._denoiser.process(pcm16, sample_rate=sample_rate)

    def _record_failure(
        self,
        *,
        timed_out: bool = False,
        busy_skip: bool = False,
        count_strike: bool = True,
    ) -> None:
        self._fail_open_frames += 1
        if timed_out:
            self._timeout_frames += 1
        elif busy_skip:
            self._busy_skip_frames += 1
        else:
            self._error_frames += 1

        if not count_strike:
            return

        self._consecutive_failures += 1
        if self._consecutive_failures >= self._breaker_threshold:
            self._breaker_trips += 1
            self._consecutive_failures = 0
            self._breaker_until = self._clock() + self._breaker_cooldown_secs
            self._reset_pending = True
            # If the worker is idle, reset immediately so stale RNN state is dropped now.
            if self._inflight is None or self._inflight.done():
                self._schedule_reset_if_idle()
            logger.warning(
                f"[split-lane] Circuit breaker tripped (#{self._breaker_trips}) for "
                f"denoiser={self._denoiser.name}; failing open for "
                f"{self._breaker_cooldown_secs:.1f}s."
            )
            self._emit_telemetry(force=True)

    def _schedule_reset_if_idle(self) -> None:
        if not self._reset_pending:
            return
        if self._executor is None or self._closed:
            return
        if self._inflight is not None and not self._inflight.done():
            return
        self._reset_pending = False
        try:
            self._inflight = self._executor.submit(self._reset_sync)
        except RuntimeError:
            # Executor was already shut down during session teardown.
            return

    def _reset_sync(self) -> bytes:
        self._denoiser.reset()
        return b""

    def _close_denoiser_sync(self) -> None:
        try:
            self._denoiser.close()
        except Exception as exc:
            logger.debug(f"[split-lane] Best-effort denoiser close failed: {exc}")

    async def process(self, pcm16: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE_HZ) -> bytes:
        """Denoise ``pcm16`` under the watchdog, failing open to ``pcm16`` on error."""
        if not pcm16:
            return pcm16
        if not self.is_active or self._executor is None:
            raw_rms = _pcm16_rms(pcm16)
            self._record_rms_pair(raw_rms, raw_rms)
            return pcm16

        if self.breaker_open:
            raw_rms = _pcm16_rms(pcm16)
            self._fail_open_frames += 1
            self._schedule_reset_if_idle()
            self._record_rms_pair(raw_rms, raw_rms)
            self._emit_telemetry()
            return pcm16

        if self._inflight is not None and not self._inflight.done():
            # Burst frames arriving microseconds after a single 13 ms jitter spike still
            # fail open immediately without stalling Lane B, but only add extra breaker
            # strikes once the in-flight call is genuinely wedged (>= 2x watchdog).
            raw_rms = _pcm16_rms(pcm16)
            wedged = (self._clock() - self._inflight_started_at) >= (2.0 * self._watchdog_secs)
            self._record_failure(busy_skip=True, count_strike=wedged)
            self._record_rms_pair(raw_rms, raw_rms)
            self._emit_telemetry()
            return pcm16

        reset_first = self._reset_pending
        self._reset_pending = False
        started = self._clock()
        try:
            fut = self._executor.submit(self._run_denoiser_sync, pcm16, sample_rate, reset_first)
        except RuntimeError:
            raw_rms = _pcm16_rms(pcm16)
            self._fail_open_frames += 1
            self._record_rms_pair(raw_rms, raw_rms)
            return pcm16

        self._inflight = fut
        self._inflight_started_at = started
        try:
            out = await asyncio.wait_for(asyncio.wrap_future(fut), timeout=self._watchdog_secs)
        except asyncio.TimeoutError:
            if reset_first:
                self._reset_pending = True
            elapsed_ms = (self._clock() - started) * 1000.0
            self._latencies_ms.append(elapsed_ms)
            self._record_failure(timed_out=True)
            raw_rms = _pcm16_rms(pcm16)
            self._record_rms_pair(raw_rms, raw_rms)
            self._emit_telemetry()
            return pcm16
        except Exception as exc:
            if reset_first:
                self._reset_pending = True
            logger.warning(
                f"[split-lane] Denoiser {self._denoiser.name} failed ({type(exc).__name__}: {exc}); "
                "failing open."
            )
            self._record_failure()
            raw_rms = _pcm16_rms(pcm16)
            self._record_rms_pair(raw_rms, raw_rms)
            self._emit_telemetry()
            return pcm16

        elapsed_ms = max(0.0, (self._clock() - started) * 1000.0)
        self._latencies_ms.append(elapsed_ms)
        self._frames_processed += 1
        self._consecutive_failures = 0

        raw_rms = _pcm16_rms(pcm16)
        if out:
            out_rms = _pcm16_rms(out)
            if raw_rms > _RMS_EPSILON:
                drop_db = 20.0 * math.log10((raw_rms + _RMS_EPSILON) / (out_rms + _RMS_EPSILON))
                clamped = max(-_MAX_RMS_DROP_DB, min(_MAX_RMS_DROP_DB, drop_db))
                self._rms_drop_db_samples.append(clamped)
            self._record_rms_pair(raw_rms, out_rms)
        else:
            self._record_rms_pair(raw_rms, 0.0)
        self._emit_telemetry()
        return out

    def snapshot(self) -> dict[str, Any]:
        """Return telemetry counters suitable for logs, RTVI, and TurnTracker."""
        latencies = list(self._latencies_ms)
        rms_samples = list(self._rms_drop_db_samples)
        rms_drop_db = round(sum(rms_samples) / len(rms_samples), 2) if rms_samples else 0.0
        reason = (
            f"admission cap reached ({self._limiter.max_sessions} sessions)"
            if self._overcap
            else self._capability.reason
        )
        return {
            "noise_lane": self._noise_lane,
            "denoiser": self.active_backend,
            "requested_denoiser": self._capability.requested or self._denoiser.name,
            "fallback_from": self._capability.fallback_from,
            "active": self.is_active,
            "reason": reason,
            "delay_ms": round(self.delay_ms, 2),
            "denoise_ms_p50": round(_percentile(latencies, 50.0), 3),
            "denoise_ms_p99": round(_percentile(latencies, 99.0), 3),
            "frames_processed": self._frames_processed,
            "fail_open_frames": self._fail_open_frames,
            "timeout_frames": self._timeout_frames,
            "busy_skip_frames": self._busy_skip_frames,
            "error_frames": self._error_frames,
            "breaker_open": self.breaker_open,
            "breaker_tripped": self.breaker_tripped,
            "breaker_trips": self._breaker_trips,
            "split_lane_overcap": self._overcap,
            "active_sessions": self._limiter.active_count,
            "max_sessions": self._limiter.max_sessions,
            "rms_drop_db": rms_drop_db,
            "preroll_ms": 0.0,
            "raw_only_starts": 0,
            "control_only_starts": 0,
            "shadow_raw_vad": False,
        }

    def as_audio_filter(self) -> "ControlLaneAudioFilter":
        """Wrap this ``ControlLane`` as a Pipecat ``BaseAudioFilter`` for inline mode."""
        return ControlLaneAudioFilter(self)

    def close(self) -> None:
        """Release admission slot and serialize denoiser teardown on the worker thread."""
        if self._closed:
            return
        self._closed = True
        if self._slot_held:
            self._limiter.release(self._admission_token)
            self._slot_held = False
        for task in list(self._telemetry_tasks):
            if not task.done():
                task.cancel()
        self._telemetry_tasks.clear()
        for task in list(self._rms_tasks):
            if not task.done():
                task.cancel()
        self._rms_tasks.clear()
        self._rms_batch.clear()
        executor = self._executor
        self._executor = None
        if executor is not None:
            # Submit close() onto the single-worker FIFO executor so it runs strictly
            # after any in-flight process() finishes (preventing buffer/native-SDK races).
            try:
                executor.submit(self._close_denoiser_sync)
            except RuntimeError:
                self._close_denoiser_sync()
            executor.shutdown(wait=False, cancel_futures=False)
        else:
            self._close_denoiser_sync()


class ControlLaneAudioFilter(BaseAudioFilter):
    """Pipecat ``BaseAudioFilter`` backed by ``ControlLane`` (``noise_lane=inline``)."""

    def __init__(self, control_lane: ControlLane) -> None:
        super().__init__()
        self._lane = control_lane
        self._sample_rate = DEFAULT_SAMPLE_RATE_HZ
        self._enabled = True

    @property
    def control_lane(self) -> ControlLane:
        return self._lane

    async def start(self, sample_rate: int) -> None:
        self._sample_rate = sample_rate or DEFAULT_SAMPLE_RATE_HZ

    async def stop(self) -> None:
        self._lane.close()

    async def process_frame(self, frame: FilterControlFrame) -> None:
        if isinstance(frame, FilterEnableFrame):
            self._enabled = bool(frame.enable)

    async def filter(self, audio: bytes) -> bytes:
        if not self._enabled or not audio:
            return audio
        return await self._lane.process(audio, sample_rate=self._sample_rate)


def build_control_lane(
    *,
    noise_lane: Optional[str] = "off",
    denoiser: Optional[str] = "auto",
    session_id: Optional[str] = None,
    dpdfnet_model_path: Optional[str | Path] = None,
    watchdog_secs: Optional[float] = None,
    breaker_threshold: int = DEFAULT_BREAKER_THRESHOLD,
    breaker_cooldown_secs: float = DEFAULT_BREAKER_COOLDOWN_SECS,
    limiter: Optional[SplitLaneAdmissionLimiter] = None,
    on_telemetry: Optional[Callable[[dict[str, Any]], Any]] = None,
    telemetry_interval_secs: float = 2.0,
) -> Optional[ControlLane]:
    """Construct a ``ControlLane`` when ``noise_lane`` is ``split`` or ``inline``."""
    mode = normalize_noise_lane(noise_lane)
    if mode == "off":
        return None
    backend, capability = resolve_denoiser(denoiser, dpdfnet_model_path=dpdfnet_model_path)
    effective_watchdog = (
        get_split_lane_watchdog_secs() if watchdog_secs is None else float(watchdog_secs)
    )
    return ControlLane(
        backend,
        capability,
        noise_lane=mode,
        session_id=session_id,
        watchdog_secs=effective_watchdog,
        breaker_threshold=breaker_threshold,
        breaker_cooldown_secs=breaker_cooldown_secs,
        limiter=limiter,
        on_telemetry=on_telemetry,
        telemetry_interval_secs=telemetry_interval_secs,
    )


async def broadcast_noise_lane_status(transport: Any, snapshot: dict[str, Any]) -> None:
    """Queue an RTVI ``noise_lane_status`` frame directly onto ``transport.output()``.

    Using ``queue_frame(OutputTransportMessageUrgentFrame(...))`` ensures
    ``BaseOutputTransport`` serializes and delivers the message through
    ``send_message()`` to the WebSocket client (calling ``push_frame`` on
    ``transport.output()`` would skip the output transport and leak downstream).
    """
    try:
        await transport.output().queue_frame(
            OutputTransportMessageUrgentFrame(
                message={
                    "label": "rtvi-ai",
                    "type": "server-message",
                    "data": {"type": "noise_lane_status", **snapshot},
                }
            )
        )
    except Exception as exc:
        logger.debug(f"[split-lane] Skipping RTVI noise_lane_status push: {exc}")


async def broadcast_noise_lane_rms(transport: Any, payload: dict[str, Any]) -> None:
    """Queue a lightweight ~10 Hz ``noise_lane_rms`` frame for live RMS waveforms."""
    try:
        await transport.output().queue_frame(
            OutputTransportMessageUrgentFrame(
                message={
                    "label": "rtvi-ai",
                    "type": "server-message",
                    "data": {"type": "noise_lane_rms", **payload},
                }
            )
        )
    except Exception as exc:
        logger.debug(f"[split-lane] Skipping RTVI noise_lane_rms push: {exc}")
