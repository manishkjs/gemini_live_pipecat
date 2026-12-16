"""Reliability helpers for Gemini 3.8 TTS: runaway-silence guard, token caps, and greeting cache.

Protects both HTTP SSE (``streamGenerateContent``) and bidirectional WebSocket
(``BidiGenerateContent``) streams against two observed failure modes on short
utterances:

1. Missed end-of-speech causing long tails of exact ``0x0000`` PCM silence.
2. Trailing ellipses or slow/lingering style words on 1-2 word replies that
   trigger prolonged silent padding.

Uses only the Python standard library and NumPy.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import io
import math
import os
import re
import threading
from typing import Optional
import wave

import numpy as np

DEFAULT_SAMPLE_RATE = 24000
AUDIO_TOKENS_PER_SEC = 25.0

# Bucketed server-side maxOutputTokens limits for BidiGenerateContent ONLY.
# Never send maxOutputTokens to unary generateContent or HTTP SSE
# streamGenerateContent (both reject it with HTTP 400 INVALID_ARGUMENT).
BIDI_SHORT_MAX_OUTPUT_TOKENS = 125   # ~5 s
BIDI_NORMAL_MAX_OUTPUT_TOKENS = 500  # ~20 s (default warm-pool bucket)
BIDI_NORMAL_WORD_CEILING = 30

_MARKUP_TAG_RE = re.compile(r"<[^>]+>|\[\[[^\]]*\]\]")
_SPOKEN_TOKEN_RE = re.compile(r"[\w\u0900-\u097F]")
_CJK_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_TRAILING_ELLIPSIS_RE = re.compile(r"(?:\.\.\.|…)+\s*$")
_SHORT_STRETCH_STYLE_RE = re.compile(
    r"\b(?:trailing(?:\s+off)?|unhurried|slowly|slow|lingering|drawn[- ]out"
    r"|long\s+pause|pause|sleepy|drowsy)\b",
    re.IGNORECASE,
)
_QUIET_STYLE_RE = re.compile(
    r"\b(?:whisper|whispers|whispering|soft|quiet|intimate|gentle|shy|hushed|low)\b",
    re.IGNORECASE,
)


def strip_wav_header(raw: bytes) -> bytes:
    """Return raw PCM bytes with a leading RIFF/WAVE header removed, if present."""
    if len(raw) >= 44 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(raw), "rb") as wf:
                return wf.readframes(wf.getnframes())
        except Exception:
            data_idx = raw.find(b"data", 12, min(len(raw), 256))
            return raw[(data_idx + 8) if data_idx != -1 else 44 :]
    return raw


def apply_cosine_fade_out_pcm16(
    pcm_bytes: bytes,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    fade_ms: float = 10.0,
) -> bytes:
    """Apply a short half-cosine fade-out to 16-bit little-endian mono PCM."""
    aligned_len = len(pcm_bytes) & ~1
    if aligned_len <= 0 or fade_ms <= 0:
        return pcm_bytes[:aligned_len] if aligned_len > 0 else b""
    samples = np.frombuffer(pcm_bytes[:aligned_len], dtype="<i2").astype(np.float32).copy()
    rate = max(8000, int(sample_rate or DEFAULT_SAMPLE_RATE))
    fade_n = min(samples.size, max(1, int(round(rate * fade_ms / 1000.0))))
    ramp = 0.5 * (1.0 + np.cos(np.linspace(0.0, np.pi, fade_n, dtype=np.float32)))
    samples[-fade_n:] *= ramp
    return np.clip(np.round(samples), -32768, 32767).astype("<i2").tobytes()


def count_spoken_words(text: str) -> int:
    """Count spoken tokens after removing inline markup (CJK-aware)."""
    spoken = _MARKUP_TAG_RE.sub(" ", text or "").strip()
    if not spoken:
        return 0
    total = 0
    for word in spoken.split():
        cjk_count = len(_CJK_CHAR_RE.findall(word))
        if cjk_count:
            total += max(1, math.ceil(cjk_count / 2.5))
            rest = _CJK_CHAR_RE.sub("", word)
            if _SPOKEN_TOKEN_RE.search(rest):
                total += 1
        elif _SPOKEN_TOKEN_RE.search(word):
            total += 1
    return total


def compute_max_tts_duration_s(text: str, *, hard_cap_s: float = 120.0) -> float:
    """Estimate a generous upper bound (seconds) for synthesizing ``text``.

    Digits are weighted individually (0.55 s each) because phone numbers and
    reference IDs are read aloud digit by digit rather than as one word.
    """
    spoken = _MARKUP_TAG_RE.sub(" ", text or "")
    words = count_spoken_words(spoken)
    compact = re.sub(r"\s+", "", spoken)
    digits = sum(1 for ch in compact if ch.isdigit())
    non_digits = len(compact) - digits
    est = 1.8 + 0.55 * max(1, words) + 0.55 * digits + 0.08 * non_digits
    cap = max(2.8, float(hard_cap_s))
    return float(min(cap, max(2.8, est)))


def compute_bidi_max_output_tokens(
    text: str,
    *,
    safety_margin: float = 1.25,
    floor_tokens: int = 85,
    ceiling_tokens: int = 500,
) -> int:
    """Compute a ``BidiGenerateContent`` ``maxOutputTokens`` cap (~25 tok/s).

    Only valid on ``BidiGenerateContent`` WebSocket setup frames. Never send
    this on unary ``generateContent`` or HTTP SSE ``streamGenerateContent``.
    """
    max_s = compute_max_tts_duration_s(text, hard_cap_s=ceiling_tokens / AUDIO_TOKENS_PER_SEC)
    est_tokens = int(math.ceil(max_s * AUDIO_TOKENS_PER_SEC * safety_margin))
    return max(int(floor_tokens), min(int(ceiling_tokens), est_tokens))


def bidi_max_output_tokens_bucket(text: str, *, strict_short_cap: bool = False) -> Optional[int]:
    """Choose a pool-friendly ``maxOutputTokens`` bucket for ``text``.

    Uses a single ``BIDI_NORMAL_MAX_OUTPUT_TOKENS`` bucket (500 tok, ~20 s) for
    replies up to ``BIDI_NORMAL_WORD_CEILING`` words so the warm WebSocket pool
    stays on one key and achieves warm hits; returns ``None`` (uncapped, still
    protected by ``TTSAudioRunawayGuard``) for longer replies to avoid clipping.
    When ``strict_short_cap`` is True, 1-2 word lines use 125 tokens (~5 s).
    """
    words = count_spoken_words(text)
    has_digits = any(ch.isdigit() for ch in (text or ""))
    if strict_short_cap and not has_digits and 0 < words <= 2 and compute_max_tts_duration_s(text) <= 4.0:
        return BIDI_SHORT_MAX_OUTPUT_TOKENS
    if has_digits and sum(1 for ch in (text or "") if ch.isdigit()) >= 30:
        return None
    if words <= BIDI_NORMAL_WORD_CEILING:
        return BIDI_NORMAL_MAX_OUTPUT_TOKENS
    return None


def prepare_short_tts_input(
    text: str,
    style: str = "",
    *,
    max_short_style_chars: int = 88,
) -> tuple[str, str]:
    """Trim trailing ellipses and stretch-style cues on 1-2 word utterances."""
    clean_text = (text or "").strip()
    clean_style = (style or "").strip()
    if count_spoken_words(clean_text) <= 2 and clean_text:
        stripped = _TRAILING_ELLIPSIS_RE.sub("", clean_text).strip()
        if stripped:
            clean_text = stripped
        if clean_style:
            if "whisper" not in clean_style.lower():
                clean_style = _SHORT_STRETCH_STYLE_RE.sub("", clean_style)
                clean_style = re.sub(r"\s*(?:,\s*){2,}", ", ", clean_style)
                clean_style = re.sub(r"\s+", " ", clean_style).strip(" ,;-")
            if len(clean_style) > max_short_style_chars:
                cut = clean_style[:max_short_style_chars]
                clean_style = cut[: cut.rfind(" ")] if " " in cut[30:] else cut
    return clean_text, clean_style


class TTSAudioRunawayGuard:
    """Real-time 20 ms hold-back streaming guard against exact-zero TTS runaways.

    Active speech is emitted immediately with zero added TTFA. Silent 20 ms
    windows are buffered until either speech resumes (keeping natural pauses
    intact) or the post-input-complete threshold is exceeded, in which case
    ``should_abort`` becomes ``True`` and a short cosine-faded tail is emitted.

    - Short utterances (<= 2 words): 900 ms exact-zero / 1400 ms dead-air abort.
    - Multi-word utterances (> 2 words): 2500 ms exact-zero / 3000 ms dead-air abort.
    - Quiet/whisper styles: lowers RMS floor from 35 to 12 to preserve whispers.
    """

    def __init__(
        self,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        text: str = "",
        style: str = "",
        input_complete: bool = True,
        max_exact_zero_tail_ms: Optional[float] = None,
        max_trailing_silence_ms: Optional[float] = None,
        max_leading_silence_ms: float = 1500.0,
        silence_rms_threshold: Optional[float] = None,
        keep_tail_ms: float = 40.0,
        keep_leading_ms: float = 40.0,
        max_normal_zero_tail_ms: float = 160.0,
        max_normal_tail_ms: float = 320.0,
        max_audio_s: Optional[float] = None,
        hard_cap_s: float = 120.0,
    ) -> None:
        self.sample_rate = max(8000, int(sample_rate or DEFAULT_SAMPLE_RATE))
        self._explicit_zero_ms = max_exact_zero_tail_ms is not None
        self._explicit_trail_ms = max_trailing_silence_ms is not None
        self._explicit_rms = silence_rms_threshold is not None
        self._hard_cap_s = max(2.8, float(hard_cap_s))
        is_short = 0 < count_spoken_words(text) <= 2
        self.max_exact_zero_tail_ms = float(
            max_exact_zero_tail_ms if max_exact_zero_tail_ms is not None else (900.0 if is_short else 2500.0)
        )
        self.max_trailing_silence_ms = float(
            max_trailing_silence_ms if max_trailing_silence_ms is not None else (1400.0 if is_short else 3000.0)
        )
        self.max_leading_silence_ms = float(max_leading_silence_ms)
        self.silence_rms_threshold = float(
            silence_rms_threshold
            if silence_rms_threshold is not None
            else (12.0 if _QUIET_STYLE_RE.search(style or "") else 35.0)
        )
        self.keep_tail_ms = float(keep_tail_ms)
        self.keep_leading_ms = float(keep_leading_ms)
        self.max_normal_zero_tail_ms = float(max_normal_zero_tail_ms)
        self.max_normal_tail_ms = float(max_normal_tail_ms)
        self.input_complete = bool(input_complete)
        self.max_audio_s = (
            max(0.1, float(max_audio_s))
            if max_audio_s is not None
            else compute_max_tts_duration_s(text, hard_cap_s=self._hard_cap_s)
        )
        self.had_real_speech = False
        self.should_abort = False
        self.silence_clipped = False
        self.clip_reason: Optional[str] = None
        self.emitted_audio_s = 0.0
        self.trailing_exact_zero_ms = 0.0
        self.trailing_silence_ms = 0.0
        self._pending_silent = bytearray()
        self._odd_byte = b""

    def mark_input_complete(
        self,
        *,
        text: Optional[str] = None,
        style: Optional[str] = None,
        hard_cap_s: Optional[float] = None,
    ) -> None:
        """Enable trailing-silence abort once all text chunks have been sent."""
        self.input_complete = True
        cap = self._hard_cap_s if hard_cap_s is None else max(2.8, float(hard_cap_s))
        if text is not None:
            is_short = 0 < count_spoken_words(text) <= 2
            self.max_audio_s = compute_max_tts_duration_s(text, hard_cap_s=cap)
            if not self._explicit_zero_ms:
                self.max_exact_zero_tail_ms = 900.0 if is_short else 2500.0
            if not self._explicit_trail_ms:
                self.max_trailing_silence_ms = 1400.0 if is_short else 3000.0
        if style and not self._explicit_rms and _QUIET_STYLE_RE.search(style):
            self.silence_rms_threshold = min(self.silence_rms_threshold, 12.0)

    def _keep_front_tail(self) -> bytes:
        keep_b = int(round(self.sample_rate * (self.keep_tail_ms / 1000.0))) * 2
        trimmed = bytes(self._pending_silent[:keep_b]) if (self._pending_silent and keep_b > 0) else b""
        self._pending_silent.clear()
        return apply_cosine_fade_out_pcm16(trimmed, sample_rate=self.sample_rate, fade_ms=10.0) if trimmed else b""

    def _keep_back_leading(self) -> bytes:
        keep_b = int(round(self.sample_rate * (self.keep_leading_ms / 1000.0))) * 2
        if not self._pending_silent or keep_b <= 0:
            self._pending_silent.clear()
            return b""
        raw = bytes(self._pending_silent[-keep_b:]) if len(self._pending_silent) > keep_b else bytes(self._pending_silent)
        self._pending_silent.clear()
        return raw

    def _abort_with_tail(self, reason: str, out: list[bytes]) -> None:
        tail = self._keep_front_tail()
        if tail:
            out.append(tail)
            self.emitted_audio_s += (len(tail) / 2.0) / float(self.sample_rate)
        self.should_abort = True
        self.silence_clipped = True
        self.clip_reason = reason

    def feed(self, pcm_bytes: bytes, *, sample_rate: Optional[int] = None) -> bytes:
        """Process incoming 16-bit mono PCM and return safe bytes ready for playout."""
        if sample_rate is not None and int(sample_rate) > 0:
            self.sample_rate = max(8000, int(sample_rate))
        if self.should_abort or not pcm_bytes:
            return b""
        if self._odd_byte:
            pcm_bytes = self._odd_byte + pcm_bytes
            self._odd_byte = b""
        if len(pcm_bytes) & 1:
            self._odd_byte = pcm_bytes[-1:]
            pcm_bytes = pcm_bytes[:-1]
        if not pcm_bytes:
            return b""

        samples = np.frombuffer(pcm_bytes, dtype="<i2")
        win_n = max(1, int(round(self.sample_rate * 0.020)))
        max_lead_buf = max(2, int(round(self.sample_rate * (self.keep_leading_ms / 1000.0))) * 2)
        out: list[bytes] = []

        for s_idx in range(0, samples.size, win_n):
            window = samples[s_idx : s_idx + win_n]
            w_s = window.size / float(self.sample_rate)
            w_ms = w_s * 1000.0
            wb = window.tobytes()
            is_zero = float(np.mean(window == 0)) >= 0.995
            is_silent = is_zero or (
                float(np.sqrt(np.mean(window.astype(np.float64) ** 2))) < self.silence_rms_threshold
            )
            if not is_silent:
                if not self.had_real_speech:
                    lead = self._keep_back_leading()
                    if lead:
                        out.append(lead)
                        self.emitted_audio_s += (len(lead) / 2.0) / float(self.sample_rate)
                    self.had_real_speech = True
                elif self._pending_silent:
                    flushed = bytes(self._pending_silent)
                    self._pending_silent.clear()
                    out.append(flushed)
                    self.emitted_audio_s += (len(flushed) / 2.0) / float(self.sample_rate)
                self.trailing_exact_zero_ms = 0.0
                self.trailing_silence_ms = 0.0
                if self.emitted_audio_s + w_s >= self.max_audio_s:
                    rem_b = int(round(max(0.0, self.max_audio_s - self.emitted_audio_s) * self.sample_rate)) * 2
                    piece = wb[:rem_b] if rem_b > 0 else b""
                    if piece:
                        faded = apply_cosine_fade_out_pcm16(piece, sample_rate=self.sample_rate, fade_ms=10.0)
                        out.append(faded)
                        self.emitted_audio_s += (len(faded) / 2.0) / float(self.sample_rate)
                    elif out:
                        out[-1] = apply_cosine_fade_out_pcm16(out[-1], sample_rate=self.sample_rate, fade_ms=10.0)
                    self.should_abort = True
                    self.silence_clipped = True
                    self.clip_reason = "max_duration_cap"
                    break
                out.append(wb)
                self.emitted_audio_s += w_s
                continue

            self.trailing_silence_ms += w_ms
            self.trailing_exact_zero_ms = (self.trailing_exact_zero_ms + w_ms) if is_zero else 0.0
            self._pending_silent.extend(wb)
            if self.had_real_speech:
                if self.input_complete and self.trailing_exact_zero_ms >= self.max_exact_zero_tail_ms:
                    self._abort_with_tail("exact_zero_runaway", out)
                    break
                if self.input_complete and self.trailing_silence_ms >= self.max_trailing_silence_ms:
                    self._abort_with_tail("trailing_silence", out)
                    break
                if self.emitted_audio_s + (self.trailing_silence_ms / 1000.0) >= self.max_audio_s:
                    self._abort_with_tail("max_duration_cap", out)
                    break
            else:
                # Bound pre-speech silence buffer so stalled pre-turnComplete streams cannot grow RAM.
                if len(self._pending_silent) > max_lead_buf:
                    del self._pending_silent[:-max_lead_buf]
                if self.input_complete and self.trailing_silence_ms >= self.max_leading_silence_ms:
                    self._pending_silent.clear()
                    self.should_abort = True
                    self.silence_clipped = True
                    self.clip_reason = "leading_silence_only"
                    break
        return b"".join(out)

    def finish(self) -> bytes:
        """Flush buffered trailing silence at normal end-of-stream."""
        if self.should_abort or not self._pending_silent:
            self._pending_silent.clear()
            return b""
        if not self.had_real_speech:
            # Drop pure exact-zero / long dead-air responses, while preserving brief
            # ultra-quiet non-zero audio (e.g. soft breaths) that ended normally.
            if self.trailing_exact_zero_ms > 0.0 or self.trailing_silence_ms > self.max_normal_tail_ms:
                self._pending_silent.clear()
                return b""
            raw = bytes(self._pending_silent)
            self._pending_silent.clear()
            self.emitted_audio_s += (len(raw) / 2.0) / float(self.sample_rate)
            return raw
        dur_ms = (len(self._pending_silent) / 2.0) / float(self.sample_rate) * 1000.0
        if self.trailing_exact_zero_ms >= self.max_normal_zero_tail_ms or dur_ms > self.max_normal_tail_ms:
            self.silence_clipped = True
            self.clip_reason = (
                "exact_zero_runaway"
                if self.trailing_exact_zero_ms >= self.max_normal_zero_tail_ms
                else "trailing_silence"
            )
            tail = self._keep_front_tail()
            self.emitted_audio_s += (len(tail) / 2.0) / float(self.sample_rate)
            return tail
        raw = bytes(self._pending_silent)
        self._pending_silent.clear()
        self.emitted_audio_s += (len(raw) / 2.0) / float(self.sample_rate)
        return raw


def trim_runaway_silence_pcm16(
    pcm_bytes: bytes,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    text: str = "",
    silence_rms_threshold: float = 35.0,
    max_trailing_zero_ms: float = 120.0,
    max_trailing_silence_ms: float = 280.0,
    keep_tail_ms: float = 40.0,
    hard_cap_s: float = 20.0,
) -> tuple[bytes, bool, Optional[str]]:
    """Trim trailing exact-zero or dead-air silence from a completed PCM buffer."""
    aligned_len = len(pcm_bytes) & ~1
    if aligned_len <= 0:
        return b"", True, "empty_audio"
    rate = max(8000, int(sample_rate or DEFAULT_SAMPLE_RATE))
    samples = np.frombuffer(pcm_bytes[:aligned_len], dtype="<i2")
    win = max(1, int(round(rate * 0.020)))
    n_wins = (samples.size + win - 1) // win
    last_active = -1
    zero_flags: list[bool] = []
    for i in range(n_wins):
        window = samples[i * win : min(samples.size, (i + 1) * win)]
        is_zero = float(np.mean(window == 0)) >= 0.995
        zero_flags.append(is_zero)
        if not is_zero and float(np.sqrt(np.mean(window.astype(np.float64) ** 2))) >= silence_rms_threshold:
            last_active = i
    if last_active == -1:
        return b"", True, "all_silent"
    speech_end = min(samples.size, (last_active + 1) * win)
    trail_ms = ((samples.size - speech_end) / float(rate)) * 1000.0
    tz_ms = sum(1 for flag in zero_flags[last_active + 1 :] if flag) * 20.0
    end_idx = samples.size
    clipped = False
    reason: Optional[str] = None
    if tz_ms > max_trailing_zero_ms or trail_ms > max_trailing_silence_ms:
        end_idx = min(samples.size, speech_end + int(round(rate * keep_tail_ms / 1000.0)))
        clipped = True
        reason = "exact_zero_runaway" if tz_ms > max_trailing_zero_ms else "trailing_silence"
    max_n = int(round(compute_max_tts_duration_s(text, hard_cap_s=hard_cap_s) * rate))
    if end_idx > max_n:
        end_idx = max_n
        clipped = True
        reason = reason or "max_duration_cap"
    out_raw = samples[:end_idx].tobytes()
    if clipped:
        out_raw = apply_cosine_fade_out_pcm16(out_raw, sample_rate=rate, fade_ms=10.0)
    return out_raw, clipped, reason


def is_cacheable_short_greeting(text: str) -> bool:
    """True for 1-2 word greetings/fillers eligible for the RAM greeting cache."""
    clean = (text or "").strip()
    if not clean or len(clean) > 40 or any(ch.isdigit() for ch in clean):
        return False
    # Space-less CJK sentences split as 1 whitespace token; cap CJK length.
    if len(_CJK_CHAR_RE.findall(clean)) > 6:
        return False
    return 1 <= count_spoken_words(clean) <= 2


def _hash_key_part(value: str) -> str:
    """Hash cache-key components so raw voice keys or caller text stay out of RAM keys."""
    return hashlib.sha256((value or "").strip().encode("utf-8")).hexdigest()[:24]


def _hash_voice_id(voice: str) -> str:
    """Hash voice identifiers so raw replicated voice keys never live in cache keys."""
    return _hash_key_part(voice)


class GreetingBackchannelCache:
    """Bounded, thread-safe LRU cache of short (<2.5 s) 1-2 word PCM greetings."""

    MAX_CACHED_DURATION_S = 2.5

    def __init__(self, *, max_entries: int = 128, max_total_bytes: int = 16 * 1024 * 1024) -> None:
        self._max_entries = max(1, int(max_entries))
        self._max_total_bytes = max(4096, int(max_total_bytes))
        self._lock = threading.Lock()
        self._store: OrderedDict[tuple[str, str, str, str, int, str, str], bytes] = OrderedDict()
        self._total_bytes = 0

    @staticmethod
    def _make_key(
        model: str,
        voice: str,
        text: str,
        style: str,
        sample_rate: int,
        language: str = "",
        transport: str = "",
    ) -> tuple[str, str, str, str, int, str, str]:
        return (
            (model or "").strip().lower(),
            _hash_voice_id(voice),
            _hash_key_part((text or "").strip().lower()),
            _hash_key_part((style or "").strip().lower()),
            max(8000, int(sample_rate or DEFAULT_SAMPLE_RATE)),
            (language or "").strip().lower(),
            (transport or "").strip().lower(),
        )

    @staticmethod
    def is_eligible(text: str) -> bool:
        return is_cacheable_short_greeting(text)

    def lookup(
        self,
        model: str,
        voice: str,
        text: str,
        style: str = "",
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        language: str = "",
        transport: str = "",
    ) -> Optional[bytes]:
        if not is_cacheable_short_greeting(text):
            return None
        key = self._make_key(model, voice, text, style, sample_rate, language, transport)
        with self._lock:
            pcm = self._store.get(key)
            if pcm is not None:
                self._store.move_to_end(key)
            return pcm

    def put(
        self,
        model: str,
        voice: str,
        text: str,
        style: str,
        pcm_bytes: bytes,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        language: str = "",
        transport: str = "",
    ) -> bool:
        if not is_cacheable_short_greeting(text) or not pcm_bytes:
            return False
        rate = max(8000, int(sample_rate or DEFAULT_SAMPLE_RATE))
        clean_pcm, _, _ = trim_runaway_silence_pcm16(
            pcm_bytes,
            sample_rate=rate,
            text=text,
            hard_cap_s=self.MAX_CACHED_DURATION_S,
        )
        if not clean_pcm:
            return False
        dur_s = (len(clean_pcm) / 2.0) / float(rate)
        if dur_s <= 0.05 or dur_s > self.MAX_CACHED_DURATION_S or len(clean_pcm) > self._max_total_bytes:
            return False
        key = self._make_key(model, voice, text, style, rate, language, transport)
        with self._lock:
            existing = self._store.pop(key, None)
            if existing is not None:
                self._total_bytes -= len(existing)
            while self._store and (
                len(self._store) >= self._max_entries
                or self._total_bytes + len(clean_pcm) > self._max_total_bytes
            ):
                _, evicted = self._store.popitem(last=False)
                self._total_bytes -= len(evicted)
            self._store[key] = clean_pcm
            self._total_bytes += len(clean_pcm)
            return True

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._total_bytes = 0

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._store)


_greeting_cache_lock = threading.Lock()
_greeting_cache: Optional[GreetingBackchannelCache] = None


def is_greeting_cache_enabled() -> bool:
    """True unless ``GEMINI_TTS_GREETING_CACHE`` is explicitly disabled."""
    raw = (os.getenv("GEMINI_TTS_GREETING_CACHE") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def get_greeting_cache() -> Optional[GreetingBackchannelCache]:
    """Return the process-wide greeting cache, or ``None`` when disabled."""
    global _greeting_cache
    if not is_greeting_cache_enabled():
        return None
    with _greeting_cache_lock:
        if _greeting_cache is None:
            _greeting_cache = GreetingBackchannelCache()
        return _greeting_cache
