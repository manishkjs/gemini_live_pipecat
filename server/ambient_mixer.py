"""Server-side ambient sound mixer and tool-call keyboard typing controller.

Adds realistic background room tone (call center, office, soft cafe) and
optional keyboard typing audio during in-flight tool calls to Pipecat's output
audio transport, with click-free gain ramps, seamless looping, speech ducking,
and mid-call live updates over RTVI messages.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Mapping, Optional

import numpy as np
import soundfile as sf
from loguru import logger
from pipecat.audio.mixers.soundfile_mixer import SoundfileMixer
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    Frame,
    FunctionCallCancelFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    InputTransportMessageFrame,
    MixerControlFrame,
    MixerEnableFrame,
    MixerUpdateSettingsFrame,
    OutputTransportMessageUrgentFrame,
    StartFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.processors.frameworks.rtvi import RTVIClientMessageFrame

VALID_AMBIENT_SOUNDS: frozenset[str] = frozenset({"off", "callcenter", "office", "cafe"})
AMBIENT_TRACK_KEYS: tuple[str, ...] = ("callcenter", "office", "cafe")
TYPING_SOUND_KEY: str = "typing"

DEFAULT_AMBIENT_SOUND: str = "off"
DEFAULT_AMBIENT_VOLUME: float = 0.10
MAX_AMBIENT_VOLUME: float = 0.50

SPEECH_RMS_THRESHOLD: float = 0.015
SPEECH_DUCK_FACTOR: float = 0.65
TYPING_SPEECH_DUCK_FACTOR: float = 0.50
FADE_DURATION_MS: float = 60.0
TOOL_TYPING_WATCHDOG_SECS: float = 15.0
TOOL_TYPING_MIN_HOLD_SECS: float = 0.75

_ASSETS_DIR = Path(__file__).resolve().parent / "assets" / "ambience"
_DECODED_AUDIO_CACHE: dict[tuple[str, int], np.ndarray] = {}
_CACHE_LOCK = threading.Lock()


def normalize_ambient_sound(value: Optional[str]) -> str:
    """Normalize an ambient sound selector into a supported preset name."""
    if not isinstance(value, str):
        return DEFAULT_AMBIENT_SOUND
    cleaned = value.strip().lower()
    if cleaned in VALID_AMBIENT_SOUNDS:
        return cleaned
    return DEFAULT_AMBIENT_SOUND


def normalize_ambient_volume(value: Any, default: float = DEFAULT_AMBIENT_VOLUME) -> float:
    """Clamp an ambient volume scalar to [0.0, MAX_AMBIENT_VOLUME]."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(0.0, min(MAX_AMBIENT_VOLUME, parsed))


def compute_typing_volume(base_volume: float, override: Optional[float] = None) -> float:
    """Compute effective keyboard typing gain from the base ambient volume."""
    if override is not None:
        return normalize_ambient_volume(override, default=0.0)
    clamped = normalize_ambient_volume(base_volume, default=DEFAULT_AMBIENT_VOLUME)
    if clamped <= 0.0:
        return 0.0
    return min(MAX_AMBIENT_VOLUME, max(0.08, clamped * 1.4))


def is_ambient_mixer_requested(
    ambient_sound: Optional[str],
    ambient_typing_on_tools: bool = False,
) -> bool:
    """Return True when the session needs a server-side audio output mixer."""
    return normalize_ambient_sound(ambient_sound) != "off" or bool(ambient_typing_on_tools)


def resolve_ambient_asset_paths(assets_dir: Optional[Path] = None) -> dict[str, str]:
    """Return a map of available ambient and typing audio asset paths."""
    root = assets_dir or _ASSETS_DIR
    paths: dict[str, str] = {}
    for key in (*AMBIENT_TRACK_KEYS, TYPING_SOUND_KEY):
        candidate = root / f"{key}.ogg"
        if candidate.is_file():
            paths[key] = str(candidate)
    return paths


def _resample_mono_int16(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Resample mono int16 PCM cleanly from ``src_rate`` to ``dst_rate``."""
    if src_rate == dst_rate or samples.size == 0:
        return samples
    float_in = samples.astype(np.float32) / 32768.0
    try:
        import soxr

        resampled = soxr.resample(float_in, src_rate, dst_rate, quality="HQ")
    except Exception:
        target_len = max(1, int(round(samples.size * float(dst_rate) / float(src_rate))))
        src_x = np.arange(samples.size, dtype=np.float64)
        dst_x = np.linspace(0.0, max(0, samples.size - 1), target_len, dtype=np.float64)
        resampled = np.interp(dst_x, src_x, float_in).astype(np.float32)
    return np.clip(np.rint(resampled * 32768.0), -32768, 32767).astype(np.int16)


def _load_cached_mono_int16(file_path: str, expected_sample_rate: int) -> Optional[np.ndarray]:
    """Decode and cache a mono int16 numpy array for `file_path` at `expected_sample_rate`."""
    if expected_sample_rate <= 0:
        return None
    cache_key = (file_path, expected_sample_rate)
    with _CACHE_LOCK:
        cached = _DECODED_AUDIO_CACHE.get(cache_key)
        if cached is not None:
            return cached

    try:
        data, sample_rate = sf.read(file_path, dtype="int16", always_2d=False)
    except Exception as exc:
        logger.error("[AmbientMixer] Unable to read audio asset {}: {}", file_path, exc)
        return None

    arr = np.asarray(data, dtype=np.int16)
    if arr.ndim == 2:
        arr = arr[:, 0]
    if sample_rate != expected_sample_rate:
        if sample_rate <= 0:
            logger.warning(
                "[AmbientMixer] Asset {} has invalid sample rate {}; skipping.",
                file_path,
                sample_rate,
            )
            return None
        logger.info(
            "[AmbientMixer] Resampling asset {} from {} Hz to {} Hz for cached playback.",
            file_path,
            sample_rate,
            expected_sample_rate,
        )
        arr = _resample_mono_int16(arr, sample_rate, expected_sample_rate)

    arr = np.ascontiguousarray(arr, dtype=np.int16)
    arr.setflags(write=False)

    with _CACHE_LOCK:
        _DECODED_AUDIO_CACHE[cache_key] = arr
    return arr


def warm_ambient_asset_cache(
    sample_rates: tuple[int, ...] = (24000,),
    assets_dir: Optional[Path] = None,
) -> int:
    """Pre-decode ambient `.ogg` assets into RAM so first call has <1 ms mixer startup."""
    paths = resolve_ambient_asset_paths(assets_dir)
    loaded = 0
    for sr in sample_rates:
        if sr <= 0:
            continue
        for file_path in paths.values():
            if _load_cached_mono_int16(file_path, sr) is not None:
                loaded += 1
    return loaded


def _read_loop_chunk(
    samples: np.ndarray,
    pos: int,
    chunk_size: int,
    *,
    loop: bool = True,
) -> tuple[np.ndarray, int]:
    """Read exactly `chunk_size` samples seamlessly across loop boundaries."""
    total = len(samples)
    if total == 0 or chunk_size <= 0:
        return np.zeros(chunk_size, dtype=np.float32), 0

    pos = pos % total if loop else min(pos, total)
    if not loop and pos >= total:
        return np.zeros(chunk_size, dtype=np.float32), total

    end = pos + chunk_size
    if end <= total:
        return samples[pos:end].astype(np.float32), (end % total if loop else end)

    if not loop:
        out = np.zeros(chunk_size, dtype=np.float32)
        rem = total - pos
        out[:rem] = samples[pos:total]
        return out, total

    out = np.empty(chunk_size, dtype=np.float32)
    written = 0
    cursor = pos
    while written < chunk_size:
        take = min(chunk_size - written, total - cursor)
        out[written : written + take] = samples[cursor : cursor + take]
        written += take
        cursor = (cursor + take) % total
    return out, cursor


def _ramp_gain(current: float, target: float, num_samples: int, max_step_per_sample: float) -> tuple[np.ndarray, float]:
    """Generate a smooth linear gain envelope bounded by `max_step_per_sample`."""
    if num_samples <= 0:
        return np.empty(0, dtype=np.float32), current
    diff = target - current
    if abs(diff) <= 1e-6:
        return np.full(num_samples, target, dtype=np.float32), target

    max_delta = max_step_per_sample * num_samples
    if abs(diff) <= max_delta:
        steps_needed = max(1, int(math.ceil(abs(diff) / max_step_per_sample)))
        if steps_needed >= num_samples:
            ramp = np.linspace(current, target, num_samples, dtype=np.float32)
            return ramp, target
        ramp = np.empty(num_samples, dtype=np.float32)
        ramp[:steps_needed] = np.linspace(current, target, steps_needed, dtype=np.float32)
        ramp[steps_needed:] = target
        return ramp, target

    step = max_delta if diff > 0 else -max_delta
    next_gain = current + step
    ramp = np.linspace(current, next_gain, num_samples, dtype=np.float32)
    return ramp, next_gain


class AmbientSoundMixer(SoundfileMixer):
    """Layered ambient room-tone + tool-call keyboard typing mixer.

    Extends Pipecat's ``SoundfileMixer`` with:
    - Process-wide decoded PCM caching so session start adds <1 ms overhead.
    - Seamless tail+head loop reads (zero silence gaps at loop wrap).
    - Click-free 60 ms linear gain ramps and crossfades on live track switch.
    - Gentle speech ducking when bot voice audio is present in the chunk.
    - Independent keyboard typing layer mixed *over* the active base track
      (or solo when base ambience is ``off``).
    """

    def __init__(
        self,
        *,
        sound_files: Mapping[str, str],
        default_sound: str = DEFAULT_AMBIENT_SOUND,
        volume: float = DEFAULT_AMBIENT_VOLUME,
        mixing: bool = True,
        loop: bool = True,
        typing_sound_key: str = TYPING_SOUND_KEY,
        typing_volume: Optional[float] = None,
        **kwargs: Any,
    ):
        normalized_default = normalize_ambient_sound(default_sound)
        normalized_volume = normalize_ambient_volume(volume)
        super().__init__(
            sound_files=dict(sound_files),
            default_sound=normalized_default if normalized_default != "off" else "",
            volume=normalized_volume,
            mixing=mixing,
            loop=loop,
            **kwargs,
        )
        self._ambient_enabled: bool = normalized_default != "off"
        self._typing_sound_key: str = typing_sound_key
        self._typing_active: bool = False
        self._typing_volume_override: Optional[float] = (
            normalize_ambient_volume(typing_volume) if typing_volume is not None else None
        )
        self._typing_pos: int = 0

        # Smooth gain states (start at 0.0 so session start fades in smoothly).
        self._base_gain: float = 0.0
        self._typing_gain: float = 0.0

        # Crossfade state when switching base tracks mid-call.
        self._outgoing_sound: Optional[str] = None
        self._outgoing_pos: int = 0
        self._outgoing_gain: float = 0.0
        self._crossfade_samples_left: int = 0
        self._crossfade_total_samples: int = 1

    async def start(self, sample_rate: int):
        """Load (or fetch from cache) all configured mono int16 audio assets."""
        self._sample_rate = sample_rate
        for sound_name, file_name in self._sound_files.items():
            arr = await asyncio.to_thread(_load_cached_mono_int16, file_name, sample_rate)
            if arr is not None:
                self._sounds[sound_name] = arr
        if self._current_sound and self._current_sound not in self._sounds:
            logger.warning(
                "[AmbientMixer] Requested default sound '{}' unavailable; disabling base ambience.",
                self._current_sound,
            )
            self._ambient_enabled = False

    async def process_frame(self, frame: MixerControlFrame):
        """Apply runtime mixer updates from ``MixerUpdateSettingsFrame`` or ``MixerEnableFrame``."""
        if isinstance(frame, MixerUpdateSettingsFrame):
            await self._update_settings(frame)
        elif isinstance(frame, MixerEnableFrame):
            await self._enable_mixing(frame.enable)

    async def _update_settings(self, frame: MixerUpdateSettingsFrame):
        settings = frame.settings
        if "sound" in settings:
            await self._change_sound(str(settings["sound"]))
        if "ambient_enabled" in settings:
            self._ambient_enabled = bool(settings["ambient_enabled"]) and bool(
                self._current_sound in self._sounds
            )
        if "volume" in settings:
            self._volume = normalize_ambient_volume(settings["volume"], default=self._volume)
        if "typing_volume" in settings:
            raw_tv = settings["typing_volume"]
            self._typing_volume_override = (
                None if raw_tv is None else normalize_ambient_volume(raw_tv, default=0.0)
            )
        if "typing_active" in settings:
            self._typing_active = bool(settings["typing_active"])
        if "loop" in settings:
            self._loop = bool(settings["loop"])

    async def _change_sound(self, sound: str):
        normalized = normalize_ambient_sound(sound)
        if normalized == "off":
            self._ambient_enabled = False
            return
        if normalized not in self._sounds and normalized not in self._sound_files:
            logger.warning("[AmbientMixer] Ignoring unknown ambient sound '{}'.", sound)
            return
        if normalized == self._current_sound:
            self._ambient_enabled = normalized in self._sounds
            return

        # Crossfade smoothly from the outgoing track whenever it is still audible
        # (including mid-fadeout after switching to "off").
        if self._current_sound in self._sounds and self._base_gain > 1e-4:
            fade_samples = max(1, int(round((self._sample_rate or 24000) * FADE_DURATION_MS / 1000.0)))
            self._outgoing_sound = self._current_sound
            self._outgoing_pos = self._sound_pos
            self._outgoing_gain = self._base_gain
            self._crossfade_samples_left = fade_samples
            self._crossfade_total_samples = fade_samples
            self._base_gain = 0.0

        self._current_sound = normalized
        self._sound_pos = 0
        self._ambient_enabled = normalized in self._sounds

    def _mix_with_sound(self, audio: bytes) -> bytes:
        """Mix voice PCM with smoothly ramped base ambience and optional typing overlay."""
        if len(audio) < 2:
            return audio
        even_len = len(audio) & ~1
        voice_bytes = audio[:even_len]
        voice_np = np.frombuffer(voice_bytes, dtype=np.int16).astype(np.float32)
        chunk_size = len(voice_np)
        if chunk_size == 0:
            return audio

        # Measure incoming bot speech RMS to apply gentle ducking during active speech.
        voice_rms = float(np.sqrt(np.mean((voice_np / 32768.0) ** 2)))
        speech_active = voice_rms > SPEECH_RMS_THRESHOLD

        base_available = self._mixing and self._ambient_enabled and self._current_sound in self._sounds
        target_base_gain = (
            self._volume * (SPEECH_DUCK_FACTOR if speech_active else 1.0)
            if base_available
            else 0.0
        )

        typing_available = self._mixing and self._typing_active and self._typing_sound_key in self._sounds
        raw_typing_vol = compute_typing_volume(self._volume, self._typing_volume_override)
        target_typing_gain = (
            raw_typing_vol * (TYPING_SPEECH_DUCK_FACTOR if speech_active else 1.0)
            if typing_available
            else 0.0
        )

        # Fast-path bypass when every layer is completely silent and settled.
        if (
            target_base_gain <= 1e-6
            and self._base_gain <= 1e-6
            and target_typing_gain <= 1e-6
            and self._typing_gain <= 1e-6
            and self._crossfade_samples_left <= 0
        ):
            self._base_gain = 0.0
            self._typing_gain = 0.0
            return audio

        sample_rate = self._sample_rate or 24000
        fade_samples = max(1, int(round(sample_rate * FADE_DURATION_MS / 1000.0)))
        max_step = max(self._volume, raw_typing_vol, 0.15) / float(fade_samples)

        mixed = voice_np

        # 1. Outgoing crossfade tail when switching tracks live.
        if self._crossfade_samples_left > 0 and self._outgoing_sound in self._sounds:
            out_samples = self._sounds[self._outgoing_sound]
            fade_take = min(chunk_size, self._crossfade_samples_left)
            out_chunk, self._outgoing_pos = _read_loop_chunk(
                out_samples, self._outgoing_pos, fade_take, loop=self._loop
            )
            start_ratio = self._crossfade_samples_left / float(self._crossfade_total_samples)
            end_ratio = (self._crossfade_samples_left - fade_take) / float(self._crossfade_total_samples)
            out_env = np.linspace(
                self._outgoing_gain * start_ratio,
                self._outgoing_gain * end_ratio,
                fade_take,
                dtype=np.float32,
            )
            mixed[:fade_take] += out_chunk * out_env
            self._crossfade_samples_left -= fade_take
            if self._crossfade_samples_left <= 0:
                self._outgoing_sound = None
                self._outgoing_gain = 0.0

        # 2. Active base ambience layer (including smooth fade-out when disabled).
        if (target_base_gain > 1e-6 or self._base_gain > 1e-6) and self._current_sound in self._sounds:
            base_samples = self._sounds[self._current_sound]
            base_chunk, self._sound_pos = _read_loop_chunk(
                base_samples, self._sound_pos, chunk_size, loop=self._loop
            )
            base_env, self._base_gain = _ramp_gain(self._base_gain, target_base_gain, chunk_size, max_step)
            mixed = mixed + base_chunk * base_env
        else:
            self._base_gain = 0.0

        # 3. Layered keyboard typing overlay (plays over base track, or solo if base is off).
        if (target_typing_gain > 1e-6 or self._typing_gain > 1e-6) and self._typing_sound_key in self._sounds:
            typing_samples = self._sounds[self._typing_sound_key]
            typing_chunk, self._typing_pos = _read_loop_chunk(
                typing_samples, self._typing_pos, chunk_size, loop=True
            )
            typing_env, self._typing_gain = _ramp_gain(
                self._typing_gain, target_typing_gain, chunk_size, max_step
            )
            mixed = mixed + typing_chunk * typing_env
        else:
            self._typing_gain = 0.0

        return np.clip(mixed, -32768.0, 32767.0).astype(np.int16).tobytes()


class AmbientOutputProcessor(FrameProcessor):
    """Sits immediately upstream of ``transport.output()`` to coordinate mixer state.

    Responsibilities:
    1. Tracks in-flight tool calls (via ``FunctionCallInProgressFrame`` /
       ``FunctionCallResultFrame`` / ``FunctionCallCancelFrame`` or callbacks
       from ``AmbientToolWatcher`` in Cascade) and toggles ``typing_active``
       on ``AmbientSoundMixer`` with a 15 s safety watchdog.
    2. Accepts live mid-call updates from ``AmbientInputProcessor`` and pushes
       ``MixerUpdateSettingsFrame`` directly to ``transport.output()``.
    3. Forwards authoritative ``BotStartedSpeakingFrame`` /
       ``BotStoppedSpeakingFrame`` (travelling upstream from
       ``transport.output()``) to the browser as ``bot_speaking`` RTVI events so
       the UI never confuses continuous ambient room tone with active speech.
    """

    def __init__(
        self,
        *,
        ambient_sound: str = DEFAULT_AMBIENT_SOUND,
        ambient_volume: float = DEFAULT_AMBIENT_VOLUME,
        typing_on_tools: bool = False,
        watchdog_secs: float = TOOL_TYPING_WATCHDOG_SECS,
        min_typing_hold_secs: float = TOOL_TYPING_MIN_HOLD_SECS,
        watch_tool_frames: bool = True,
    ):
        super().__init__()
        self._ambient_sound: str = normalize_ambient_sound(ambient_sound)
        self._ambient_volume: float = normalize_ambient_volume(ambient_volume)
        self._typing_on_tools: bool = bool(typing_on_tools)
        self._watchdog_secs: float = max(0.05, float(watchdog_secs))
        self._min_typing_hold_secs: float = max(0.0, float(min_typing_hold_secs))
        self._watch_tool_frames: bool = bool(watch_tool_frames)

        self._active_tool_ids: set[str] = set()
        self._anonymous_tools_in_flight: int = 0
        self._typing_active: bool = False
        self._typing_started_at: float = 0.0
        self._bot_speaking: bool = False
        self._watchdog_task: Optional[asyncio.Task] = None
        self._hold_task: Optional[asyncio.Task] = None
        self._closed: bool = False

    def current_state(self) -> dict[str, Any]:
        """Return the current ambient mixer configuration snapshot."""
        return {
            "sound": self._ambient_sound,
            "volume": round(self._ambient_volume, 4),
            "typing_on_tools": self._typing_on_tools,
            "typing_active": self._typing_active,
        }

    def _has_active_tools(self) -> bool:
        return bool(self._active_tool_ids) or self._anonymous_tools_in_flight > 0

    def _cancel_watchdog(self) -> None:
        task = self._watchdog_task
        self._watchdog_task = None
        if task is not None and not task.done():
            task.cancel()

    def _cancel_hold(self) -> None:
        task = self._hold_task
        self._hold_task = None
        if task is not None and not task.done():
            task.cancel()

    def _arm_watchdog(self) -> None:
        self._cancel_watchdog()
        if self._closed:
            return
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def _watchdog_loop(self) -> None:
        try:
            await asyncio.sleep(self._watchdog_secs)
            if self._closed:
                return
            if self._has_active_tools() or self._typing_active:
                logger.warning(
                    "[AmbientOutput] Tool typing watchdog expired after {:.1f}s; clearing typing state.",
                    self._watchdog_secs,
                )
                self._active_tool_ids.clear()
                self._anonymous_tools_in_flight = 0
                await self._sync_typing_state(immediate_off=True)
        except asyncio.CancelledError:
            pass

    async def _hold_then_clear_typing(self, delay_secs: float) -> None:
        try:
            await asyncio.sleep(delay_secs)
            self._hold_task = None
            if self._closed or self._has_active_tools():
                return
            await self._sync_typing_state(immediate_off=True)
        except asyncio.CancelledError:
            pass

    async def _push_ambient_state_event(self) -> None:
        if self._closed:
            return
        await self.push_frame(
            OutputTransportMessageUrgentFrame(
                message={
                    "label": "rtvi-ai",
                    "type": "server-message",
                    "data": {"type": "ambient_state", **self.current_state()},
                }
            ),
            FrameDirection.DOWNSTREAM,
        )

    async def _sync_typing_state(self, *, immediate_off: bool = False) -> None:
        want_typing = self._typing_on_tools and self._has_active_tools()
        if want_typing:
            self._cancel_hold()
            if self._typing_active:
                return
            self._typing_active = True
            self._typing_started_at = time.monotonic()
            self._arm_watchdog()
        else:
            if not self._typing_active:
                self._cancel_hold()
                return
            # Hold fast tool calls briefly so the caller hears a natural typing burst,
            # unless typing was turned off explicitly or the bot already started speaking.
            if (
                not immediate_off
                and self._typing_on_tools
                and not self._bot_speaking
                and self._min_typing_hold_secs > 0.0
            ):
                elapsed = time.monotonic() - self._typing_started_at
                remaining = self._min_typing_hold_secs - elapsed
                if remaining > 0.02:
                    if self._hold_task is None or self._hold_task.done():
                        self._hold_task = asyncio.create_task(self._hold_then_clear_typing(remaining))
                    return
            self._cancel_hold()
            self._cancel_watchdog()
            self._typing_active = False

        if self._closed:
            return
        await self.push_frame(
            MixerUpdateSettingsFrame(settings={"typing_active": self._typing_active}),
            FrameDirection.DOWNSTREAM,
        )
        await self._push_ambient_state_event()

    async def on_tool_start(self, tool_call_id: Optional[str] = None) -> None:
        """Record an in-flight tool call and fade keyboard typing in when enabled."""
        if self._closed:
            return
        if tool_call_id:
            self._active_tool_ids.add(str(tool_call_id))
        else:
            self._anonymous_tools_in_flight += 1
        if self._typing_on_tools and self._typing_active:
            # Refresh watchdog when a second tool starts back-to-back.
            self._arm_watchdog()
        await self._sync_typing_state()

    async def on_tool_end(self, tool_call_id: Optional[str] = None) -> None:
        """Mark a tool call complete/cancelled and fade typing out once all finish."""
        if self._closed:
            return
        if tool_call_id:
            self._active_tool_ids.discard(str(tool_call_id))
        elif self._anonymous_tools_in_flight > 0:
            self._anonymous_tools_in_flight -= 1
        await self._sync_typing_state()

    async def apply_live_update(
        self,
        *,
        sound: Optional[str] = None,
        volume: Any = None,
        typing_on_tools: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Apply a mid-call ambient update directly to ``transport.output()``."""
        if self._closed:
            return self.current_state()

        mixer_settings: dict[str, Any] = {}
        if sound is not None:
            self._ambient_sound = normalize_ambient_sound(sound)
            mixer_settings["sound"] = self._ambient_sound
        if volume is not None:
            self._ambient_volume = normalize_ambient_volume(volume, default=self._ambient_volume)
            mixer_settings["volume"] = self._ambient_volume
        if typing_on_tools is not None:
            self._typing_on_tools = bool(typing_on_tools)

        want_typing = self._typing_on_tools and self._has_active_tools()
        if want_typing != self._typing_active:
            self._cancel_hold()
            self._typing_active = want_typing
            mixer_settings["typing_active"] = want_typing
            if want_typing:
                self._typing_started_at = time.monotonic()
                self._arm_watchdog()
            else:
                self._cancel_watchdog()

        if mixer_settings:
            await self.push_frame(
                MixerUpdateSettingsFrame(settings=mixer_settings),
                FrameDirection.DOWNSTREAM,
            )
            await self._push_ambient_state_event()
        return self.current_state()

    async def send_client_ack(self, msg_id: str, state: dict[str, Any]) -> None:
        """Send an RTVI response ack immediately downstream to ``transport.output()``."""
        if self._closed or not msg_id:
            return
        await self.push_frame(
            OutputTransportMessageUrgentFrame(
                message={
                    "label": "rtvi-ai",
                    "type": "response",
                    "id": msg_id,
                    "data": {"status": "ok", **state},
                }
            ),
            FrameDirection.DOWNSTREAM,
        )

    async def process_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        await super().process_frame(frame, direction)

        if isinstance(frame, StartFrame):
            await self.push_frame(frame, direction)
            await self._push_ambient_state_event()
            return

        if isinstance(frame, (CancelFrame, EndFrame)):
            self._closed = True
            self._cancel_hold()
            self._cancel_watchdog()
            self._active_tool_ids.clear()
            self._anonymous_tools_in_flight = 0
            self._typing_active = False
            await self.push_frame(frame, direction)
            return

        if direction == FrameDirection.UPSTREAM:
            if isinstance(frame, BotStartedSpeakingFrame):
                self._bot_speaking = True
                # Immediately end any post-tool minimum typing hold once speech starts.
                if self._typing_active and not self._has_active_tools():
                    await self._sync_typing_state(immediate_off=True)
                await self.push_frame(
                    OutputTransportMessageUrgentFrame(
                        message={
                            "label": "rtvi-ai",
                            "type": "server-message",
                            "data": {"type": "bot_speaking", "speaking": True},
                        }
                    ),
                    FrameDirection.DOWNSTREAM,
                )
            elif isinstance(frame, BotStoppedSpeakingFrame):
                self._bot_speaking = False
                await self.push_frame(
                    OutputTransportMessageUrgentFrame(
                        message={
                            "label": "rtvi-ai",
                            "type": "server-message",
                            "data": {"type": "bot_speaking", "speaking": False},
                        }
                    ),
                    FrameDirection.DOWNSTREAM,
                )
            await self.push_frame(frame, direction)
            return

        if self._watch_tool_frames:
            if isinstance(frame, FunctionCallInProgressFrame):
                await self.on_tool_start(getattr(frame, "tool_call_id", None))
            elif isinstance(frame, (FunctionCallResultFrame, FunctionCallCancelFrame)):
                await self.on_tool_end(getattr(frame, "tool_call_id", None))

        await self.push_frame(frame, direction)


class AmbientToolWatcher(FrameProcessor):
    """Observes Cascade tool-call frames right after the LLM before assistant aggregation."""

    def __init__(self, output_processor: AmbientOutputProcessor):
        super().__init__()
        self._output = output_processor

    async def process_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM:
            if isinstance(frame, FunctionCallInProgressFrame):
                await self._output.on_tool_start(getattr(frame, "tool_call_id", None))
            elif isinstance(frame, (FunctionCallResultFrame, FunctionCallCancelFrame)):
                await self._output.on_tool_end(getattr(frame, "tool_call_id", None))
        await self.push_frame(frame, direction)


class AmbientInputProcessor(FrameProcessor):
    """Intercepts client ``ambient_update`` RTVI messages for live mid-call updates."""

    def __init__(self, output_processor: AmbientOutputProcessor):
        super().__init__()
        self._output = output_processor
        self._seen_msg_ids: deque[str] = deque(maxlen=64)

    @staticmethod
    def _extract_update(frame: Frame) -> Optional[tuple[Optional[str], dict[str, Any]]]:
        """Extract ``(msg_id, payload)`` from RTVI client-message or direct transport message."""
        if isinstance(frame, RTVIClientMessageFrame):
            if frame.type == "ambient_update":
                payload = frame.data if isinstance(frame.data, dict) else {}
                return frame.msg_id or None, payload
            return None

        if isinstance(frame, InputTransportMessageFrame) and isinstance(frame.message, dict):
            message = frame.message
            msg_type = message.get("type")
            raw_id = message.get("id")
            msg_id = raw_id if isinstance(raw_id, str) and raw_id else None
            if msg_type == "ambient_update":
                raw_data = message.get("data")
                payload = raw_data if isinstance(raw_data, dict) else message
                return msg_id, payload
            if msg_type == "client-message":
                raw_data = message.get("data")
                if isinstance(raw_data, dict) and raw_data.get("t") == "ambient_update":
                    inner = raw_data.get("d")
                    payload = inner if isinstance(inner, dict) else {}
                    return msg_id, payload
        return None

    async def process_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        await super().process_frame(frame, direction)
        extracted = self._extract_update(frame)
        if extracted is not None:
            msg_id, payload = extracted
            if msg_id and msg_id in self._seen_msg_ids:
                return
            if msg_id:
                self._seen_msg_ids.append(msg_id)
            sound = payload.get("sound") if "sound" in payload else None
            volume = payload.get("volume") if "volume" in payload else None
            typing_on_tools = (
                bool(payload["typing_on_tools"])
                if "typing_on_tools" in payload and payload["typing_on_tools"] is not None
                else None
            )
            state = await self._output.apply_live_update(
                sound=sound,
                volume=volume,
                typing_on_tools=typing_on_tools,
            )
            if msg_id:
                await self._output.send_client_ack(msg_id, state)
            return
        await self.push_frame(frame, direction)


def build_ambient_components(
    *,
    ambient_sound: Optional[str] = DEFAULT_AMBIENT_SOUND,
    ambient_volume: Any = DEFAULT_AMBIENT_VOLUME,
    ambient_typing_on_tools: bool = False,
    use_external_tool_watcher: bool = False,
    assets_dir: Optional[Path] = None,
) -> tuple[
    Optional[AmbientSoundMixer],
    Optional[AmbientInputProcessor],
    Optional[AmbientOutputProcessor],
    Optional[AmbientToolWatcher],
]:
    """Build mixer + processors when ambience or tool typing is requested, else all None."""
    norm_sound = normalize_ambient_sound(ambient_sound)
    norm_volume = normalize_ambient_volume(ambient_volume)
    typing_enabled = bool(ambient_typing_on_tools)

    if not is_ambient_mixer_requested(norm_sound, typing_enabled):
        return None, None, None, None

    sound_files = resolve_ambient_asset_paths(assets_dir)
    if not sound_files:
        logger.warning("[AmbientMixer] No ambient audio assets found; skipping mixer setup.")
        return None, None, None, None

    if norm_sound != "off" and norm_sound not in sound_files:
        logger.warning("[AmbientMixer] Asset for '{}' missing; falling back to off.", norm_sound)
        norm_sound = "off"
        if not typing_enabled:
            return None, None, None, None

    mixer = AmbientSoundMixer(
        sound_files=sound_files,
        default_sound=norm_sound,
        volume=norm_volume,
        mixing=True,
        loop=True,
    )
    output_proc = AmbientOutputProcessor(
        ambient_sound=norm_sound,
        ambient_volume=norm_volume,
        typing_on_tools=typing_enabled,
        watch_tool_frames=not use_external_tool_watcher,
    )
    input_proc = AmbientInputProcessor(output_proc)
    tool_watcher = AmbientToolWatcher(output_proc) if use_external_tool_watcher else None
    logger.info(
        "[AmbientMixer] Enabled (sound={}, volume={:.2f}, typing_on_tools={}, assets={})",
        norm_sound,
        norm_volume,
        typing_enabled,
        sorted(sound_files.keys()),
    )
    return mixer, input_proc, output_proc, tool_watcher
