/**
 * Direct browser-to-Google WebRTC session client for the Gemini Live Interactions API.
 *
 * Used for `gemini-live-duplex-1`, which runs on the Live Interactions API
 * (`/v1beta/interactions/{id}:webrtc`) rather than `BidiGenerateContent`.
 *
 * Flow:
 *   1. POST `/api/live-interactions/session` on our authenticated backend to create
 *      the interaction (`store: false`) and mint an ephemeral `auth_token`.
 *      `GEMINI_API_KEY` stays strictly on the server.
 *   2. Open a native `RTCPeerConnection` with an `"events"` `RTCDataChannel`, attach
 *      the user's microphone track (with `echoCancellation: true`), gather ICE
 *      candidates (bounded timeout), and POST `{ offer_sdp }` directly to Google's
 *      `:webrtc` endpoint with `?auth_token=...`.
 *   3. Stream Opus RTP audio directly between browser and Google (no server UDP),
 *      handle `output.transcript.*` / `interaction.status_update` / `function_call`
 *      events on the DataChannel, and revoke the ephemeral token on disconnect.
 */

import type { LiveSession, SessionEvents } from "./pipecat-session.ts";
import {
  buildSessionInstructions,
  getDefaultBackendUrl,
  validatedBackendUrl,
  type SessionSettings,
} from "./voice-session.ts";

const ICE_GATHER_TIMEOUT_MS = 3000;
const CONNECT_TIMEOUT_MS = 25000;
const SDP_FETCH_TIMEOUT_MS = 15000;
const TOOL_FETCH_TIMEOUT_MS = 18000;
const COMPLETE_WAIT_TIMEOUT_MS = 1500;
const DURATION_TICK_INTERVAL_MS = 1000;
const LEVEL_POLL_INTERVAL_MS = 75;
let utf8Decoder: TextDecoder | null = null;
function decodeUtf8(bytes: Uint8Array): string {
  if (!utf8Decoder) {
    utf8Decoder = new TextDecoder("utf-8");
  }
  return utf8Decoder.decode(bytes);
}

function decodeDataChannelPayload(data: unknown, onText: (text: string) => void): void {
  if (typeof data === "string") {
    onText(data);
    return;
  }
  if (data instanceof ArrayBuffer) {
    onText(decodeUtf8(new Uint8Array(data)));
    return;
  }
  if (ArrayBuffer.isView(data)) {
    onText(decodeUtf8(new Uint8Array(data.buffer, data.byteOffset, data.byteLength)));
    return;
  }
  if (typeof Blob !== "undefined" && data instanceof Blob) {
    void data.text().then(onText).catch(() => undefined);
  }
}

interface BrokerSessionResponse {
  interaction_id: string;
  auth_token: string;
  session_token?: string;
  expires_at: string;
  model: string;
  voice: string;
  language: string;
  thinking_level: string;
  webrtc_url: string;
  tools_count?: number;
}

interface TranscriptEntry {
  readonly id: string;
  readonly role: "user" | "assistant";
  finalText: string;
  interimText: string;
  emittedAny: boolean;
  lastEmittedText: string;
}

function asNonNegInt(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return 0;
  const floored = Math.floor(value);
  return Number.isSafeInteger(floored) ? floored : 0;
}

function asNonNegSeconds(value: unknown): number {
  if (typeof value === "number") return asNonNegInt(value);
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (/^\d+(?:\.\d+)?s?$/.test(trimmed)) {
      return asNonNegInt(Number.parseFloat(trimmed));
    }
  }
  return 0;
}

export interface DuplexUsageSnapshot {
  audioSeconds: number;
  audioVideoSeconds: number;
  inputTokens: number;
  cachedInputTokens: number;
  outputTokens: number;
  thoughtTokens: number;
}

/**
 * Parse cumulative usage from a Live Interactions `interaction.status_update` or
 * terminal `interaction.completed` / `interaction.cancelled` event.
 */
export function parseDuplexUsagePayload(
  raw: unknown,
): DuplexUsageSnapshot | null {
  if (!raw || typeof raw !== "object") return null;
  const u = raw as Record<string, unknown>;
  const audioSeconds = asNonNegSeconds(u.total_audio_seconds ?? u.audio_seconds);
  const audioVideoSeconds = asNonNegSeconds(u.total_audio_video_seconds ?? u.audio_video_seconds);
  const inputTokens = asNonNegInt(u.total_input_tokens ?? u.input_tokens ?? u.prompt_token_count);
  const rawCached = asNonNegInt(
    u.total_cached_input_tokens ?? u.total_cached_tokens ?? u.cached_tokens ?? u.cached_content_token_count,
  );
  const cachedInputTokens = inputTokens > 0 ? Math.min(inputTokens, rawCached) : 0;
  const thoughtTokens = asNonNegInt(u.total_thought_tokens ?? u.thought_tokens ?? u.thoughts_token_count);
  const outputTokens = asNonNegInt(u.total_output_tokens ?? u.output_tokens ?? u.response_token_count);
  if (
    audioSeconds === 0 &&
    audioVideoSeconds === 0 &&
    inputTokens === 0 &&
    cachedInputTokens === 0 &&
    outputTokens === 0 &&
    thoughtTokens === 0
  ) {
    return null;
  }
  return {
    audioSeconds,
    audioVideoSeconds,
    inputTokens,
    cachedInputTokens,
    outputTokens,
    thoughtTokens,
  };
}

function backendEndpoint(settings: SessionSettings, path: string): string {
  const base = settings.backendUrl?.trim() || getDefaultBackendUrl();
  const url = validatedBackendUrl(base);
  url.pathname = `${url.pathname.replace(/\/$/, "")}${path}`;
  return url.toString();
}

async function waitForIceGathering(pc: RTCPeerConnection, timeoutMs: number): Promise<void> {
  if (pc.iceGatheringState === "complete") return;
  await new Promise<void>((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      pc.removeEventListener("icegatheringstatechange", onChange);
      resolve();
    };
    const onChange = () => {
      if (pc.iceGatheringState === "complete") finish();
    };
    const timer = setTimeout(finish, timeoutMs);
    pc.addEventListener("icegatheringstatechange", onChange);
  });
}

async function fetchWithTimeout(
  url: string,
  init: RequestInit,
  timeoutMs: number,
  parentSignal?: AbortSignal,
): Promise<Response> {
  const controller = new AbortController();
  const onParentAbort = () => controller.abort();
  if (parentSignal) {
    if (parentSignal.aborted) {
      controller.abort();
    } else {
      parentSignal.addEventListener("abort", onParentAbort, { once: true });
    }
  }
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...init, signal: controller.signal });
  } finally {
    clearTimeout(timer);
    parentSignal?.removeEventListener("abort", onParentAbort);
  }
}

export async function createDuplexWebRtcSession(
  settings: SessionSettings,
  events: SessionEvents,
): Promise<LiveSession> {
  let pc: RTCPeerConnection | null = null;
  let dataChannel: RTCDataChannel | null = null;
  let localStream: MediaStream | null = null;
  let audioEl: HTMLAudioElement | null = null;
  let audioCtx: AudioContext | null = null;
  let levelTimer: ReturnType<typeof setInterval> | null = null;
  let durationTimer: ReturnType<typeof setInterval> | null = null;
  let connectedAtMs: number | null = null;
  let closedAtMs: number | null = null;
  let connectAbort: AbortController | null = null;
  let cancelDcOpen: ((err: Error) => void) | null = null;
  let resolveCompletedWait: (() => void) | null = null;
  let interactionId = "";
  let sessionToken = "";
  const revokedIds = new Set<string>();
  let micEnabled = true;
  let soundEnabled = true;
  let closing = false;
  let disconnected = false;
  let teardownPromise: Promise<void> | null = null;
  let usageRevision = 0;
  let lastUsageSignature = "";
  let lastAuthoritativeUsage: DuplexUsageSnapshot | null = null;
  let hasAuthoritativeDuration = false;
  let modelSpeaking = false;
  let audioStreamActive = false;
  const transcripts = new Map<string, TranscriptEntry>();

  const fireRevoke = (id: string, token = sessionToken) => {
    if (!id || revokedIds.has(id)) return;
    revokedIds.add(id);
    const body: Record<string, string> = { interaction_id: id };
    if (token) body.session_token = token;
    void fetch(backendEndpoint(settings, "/api/live-interactions/revoke"), {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      keepalive: true,
    }).catch(() => undefined);
  };

  const stopDurationTicker = () => {
    if (durationTimer !== null) {
      clearInterval(durationTimer);
      durationTimer = null;
    }
  };

  const stopStreamTracks = (stream: MediaStream | null) => {
    if (!stream) return;
    for (const track of stream.getTracks()) {
      try {
        track.stop();
      } catch {
        // Ignore track stop errors.
      }
    }
  };

  const stopLevelMeter = () => {
    if (levelTimer !== null) {
      clearInterval(levelTimer);
      levelTimer = null;
    }
    if (audioCtx) {
      const ctx = audioCtx;
      audioCtx = null;
      void ctx.close().catch(() => undefined);
    }
  };

  const syncPhase = () => {
    if (closing || disconnected) return;
    events.onPhase(modelSpeaking || audioStreamActive ? "speaking" : "listening");
  };

  const emitUsageSnapshot = (parsed: DuplexUsageSnapshot, authoritative: boolean) => {
    const sig = `${authoritative ? 1 : 0}:${parsed.audioSeconds}:${parsed.audioVideoSeconds}:${parsed.inputTokens}:${parsed.cachedInputTokens}:${parsed.outputTokens}:${parsed.thoughtTokens}`;
    if (sig === lastUsageSignature) return;
    lastUsageSignature = sig;
    usageRevision += 1;
    const totalTokens = parsed.inputTokens + parsed.outputTokens + parsed.thoughtTokens;
    events.onMetricUpdate?.("usage", {
      session_id: settings.sessionId,
      response_id: `duplex:${interactionId || "session"}`,
      service: "live-duplex",
      model: settings.model.replace(/-aistudio$/, ""),
      revision: usageRevision,
      phase: "final",
      prompt_token_count: parsed.inputTokens,
      response_token_count: parsed.outputTokens,
      thoughts_token_count: parsed.thoughtTokens,
      cached_content_token_count: parsed.cachedInputTokens,
      total_token_count: totalTokens,
      prompt_details: parsed.inputTokens > 0 ? { text: parsed.inputTokens } : {},
      response_details: parsed.outputTokens > 0 ? { text: parsed.outputTokens } : {},
      cache_details: parsed.cachedInputTokens > 0 ? { text: parsed.cachedInputTokens } : {},
      duplex_audio_seconds: parsed.audioSeconds,
      duplex_audio_video_seconds: parsed.audioVideoSeconds,
      duplex_duration_estimated: !authoritative,
    });
  };

  const emitUsage = (rawUsage: unknown, nowMs = performance.now()) => {
    const parsed = parseDuplexUsagePayload(rawUsage);
    if (!parsed) return;
    if (parsed.audioSeconds > 0 || parsed.audioVideoSeconds > 0) {
      lastAuthoritativeUsage = parsed;
      hasAuthoritativeDuration = true;
      emitUsageSnapshot(parsed, true);
      return;
    }
    // Terminal or status payload with tokens only (0 seconds reported): preserve previously
    // reported authoritative duration or the local elapsed estimate instead of wiping to 0.
    const prevAudio = lastAuthoritativeUsage?.audioSeconds ?? 0;
    const prevAv = lastAuthoritativeUsage?.audioVideoSeconds ?? 0;
    const elapsedSec = connectedAtMs !== null ? Math.max(0, Math.floor((nowMs - connectedAtMs) / 1000)) : 0;
    lastAuthoritativeUsage = { ...parsed, audioSeconds: prevAudio, audioVideoSeconds: prevAv };
    if (hasAuthoritativeDuration && (prevAudio > 0 || prevAv > 0)) {
      emitUsageSnapshot(lastAuthoritativeUsage, true);
    } else if (elapsedSec > 0) {
      emitUsageSnapshot({ ...parsed, audioSeconds: elapsedSec }, false);
    } else {
      emitUsageSnapshot(parsed, true);
    }
  };

  const emitElapsedEstimate = (nowMs = performance.now()) => {
    if (connectedAtMs === null) return;
    const elapsedSec = Math.floor((nowMs - connectedAtMs) / 1000);
    if (elapsedSec <= 0) return;
    const authAudio = lastAuthoritativeUsage?.audioSeconds ?? 0;
    const authAv = lastAuthoritativeUsage?.audioVideoSeconds ?? 0;
    if (elapsedSec <= authAudio + authAv) return;
    emitUsageSnapshot(
      {
        audioSeconds: Math.max(authAudio, elapsedSec - authAv),
        audioVideoSeconds: authAv,
        inputTokens: lastAuthoritativeUsage?.inputTokens ?? 0,
        cachedInputTokens: lastAuthoritativeUsage?.cachedInputTokens ?? 0,
        outputTokens: lastAuthoritativeUsage?.outputTokens ?? 0,
        thoughtTokens: lastAuthoritativeUsage?.thoughtTokens ?? 0,
      },
      false,
    );
  };

  const startDurationTicker = () => {
    if (closing || disconnected) return;
    if (connectedAtMs === null) {
      connectedAtMs = performance.now();
    }
    if (durationTimer !== null) return;
    durationTimer = setInterval(() => {
      if (closing || disconnected) {
        stopDurationTicker();
        return;
      }
      emitElapsedEstimate();
    }, DURATION_TICK_INTERVAL_MS);
  };

  const sendDcJson = (payload: Record<string, unknown>): boolean => {
    if (!dataChannel || dataChannel.readyState !== "open") return false;
    try {
      dataChannel.send(JSON.stringify(payload));
      return true;
    } catch {
      return false;
    }
  };

  const handleFunctionCall = async (ev: Record<string, unknown>) => {
    const callId = String(ev.call_id ?? "");
    const name = String(ev.name ?? "");
    const rawArgs = ev.arguments;
    let args: Record<string, unknown> = {};
    if (rawArgs && typeof rawArgs === "object" && !Array.isArray(rawArgs)) {
      args = rawArgs as Record<string, unknown>;
    } else if (typeof rawArgs === "string" && rawArgs.trim()) {
      try {
        const parsed = JSON.parse(rawArgs);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          args = parsed as Record<string, unknown>;
        }
      } catch {
        args = {};
      }
    }
    if (!name || !interactionId) return;
    events.onPhase("thinking");
    try {
      const resp = await fetchWithTimeout(
        backendEndpoint(settings, "/api/live-interactions/tool"),
        {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            interaction_id: interactionId,
            session_token: sessionToken || undefined,
            call_id: callId,
            name,
            arguments: args,
          }),
        },
        TOOL_FETCH_TIMEOUT_MS,
        connectAbort?.signal,
      );
      if (closing || disconnected) return;
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        sendDcJson({
          event_type: "function_result",
          call_id: callId,
          name,
          is_error: true,
          result: { error: String(body?.detail || `Tool HTTP ${resp.status}`) },
        });
      } else {
        sendDcJson({
          event_type: "function_result",
          call_id: callId,
          name,
          is_error: Boolean(body?.is_error),
          result: body?.result ?? { status: "ok" },
        });
      }
    } catch (err) {
      if (closing || disconnected) return;
      sendDcJson({
        event_type: "function_result",
        call_id: callId,
        name,
        is_error: true,
        result: { error: err instanceof Error ? err.message : "Tool execution failed" },
      });
    } finally {
      syncPhase();
    }
  };

  const handleServerEvent = (raw: string) => {
    if (disconnected) return;
    let ev: Record<string, unknown>;
    try {
      ev = JSON.parse(raw) as Record<string, unknown>;
    } catch {
      return;
    }
    const etype = String(ev.event_type ?? "");
    if (!etype) return;

    // While graceful disconnect is awaiting Google's authoritative `interaction.completed`
    // usage summary, accept usage & terminal events while dropping everything else.
    if (closing) {
      const refNow = closedAtMs ?? performance.now();
      if (etype === "interaction.status_update" && ev.usage) {
        emitUsage(ev.usage, refNow);
      } else if (etype === "interaction.completed" || etype === "interaction.cancelled") {
        if (ev.usage) emitUsage(ev.usage, refNow);
        resolveCompletedWait?.();
      }
      return;
    }

    if (etype === "interaction.connected") {
      startDurationTicker();
      events.onPhase("listening");
      return;
    }

    if (etype === "output.audio.start") {
      audioStreamActive = true;
      modelSpeaking = true;
      events.onPhase("speaking");
      return;
    }
    if (etype === "output.audio.stop") {
      audioStreamActive = false;
      modelSpeaking = false;
      syncPhase();
      return;
    }

    const commitUserTranscript = (entry: TranscriptEntry) => {
      const combined = `${entry.finalText}${entry.interimText}`.trim();
      if (!combined || combined === entry.lastEmittedText) return;
      events.onPartialUser("");
      events.onMessage("user", combined, entry.emittedAny, { responseId: `duplex-u:${entry.id}` });
      entry.emittedAny = true;
      entry.lastEmittedText = combined;
    };

    if (etype === "output.transcript.start") {
      const tid = String(ev.transcript_id ?? "");
      if (!tid) return;
      const role: "user" | "assistant" = ev.source === "user" ? "user" : "assistant";
      transcripts.set(tid, { id: tid, role, finalText: "", interimText: "", emittedAny: false, lastEmittedText: "" });
      if (role === "assistant") {
        // Commit any open user transcript before the assistant bubble opens so full-duplex
        // replies that arrive before output.transcript.stop never render above the user's line.
        for (const open of transcripts.values()) {
          if (open.role === "user") commitUserTranscript(open);
        }
        modelSpeaking = true;
      }
      syncPhase();
      return;
    }

    if (etype === "output.transcript.delta") {
      const tid = String(ev.transcript_id ?? "");
      const text = typeof ev.text === "string" ? ev.text : "";
      if (!tid || !text) return;
      let entry = transcripts.get(tid);
      if (!entry) {
        const role: "user" | "assistant" = ev.source === "user" ? "user" : "assistant";
        entry = { id: tid, role, finalText: "", interimText: "", emittedAny: false, lastEmittedText: "" };
        transcripts.set(tid, entry);
      }
      const isInterim = ev.transcription_type === "interim";
      if (entry.role === "user") {
        if (isInterim) {
          entry.interimText = text;
        } else {
          entry.finalText += text;
          entry.interimText = "";
        }
        // Emit immediately with a stable duplex-u:<id> so the user's bubble anchors at its
        // true chronological position and updates in place even after the assistant starts replying.
        commitUserTranscript(entry);
      } else if (!isInterim) {
        if (!entry.emittedAny) {
          for (const open of transcripts.values()) {
            if (open.role === "user") commitUserTranscript(open);
          }
        }
        entry.finalText += text;
        events.onMessage("assistant", text, entry.emittedAny, { responseId: `duplex-t:${tid}` });
        entry.emittedAny = true;
        entry.lastEmittedText = entry.finalText;
      }
      return;
    }

    if (etype === "output.transcript.stop") {
      const tid = String(ev.transcript_id ?? "");
      const entry = transcripts.get(tid);
      if (!entry) return;
      transcripts.delete(tid);
      const finalCombined = `${entry.finalText}${entry.interimText}`.trim();
      if (entry.role === "user") {
        events.onPartialUser("");
        if (finalCombined && finalCombined !== entry.lastEmittedText) {
          events.onMessage("user", finalCombined, entry.emittedAny, { responseId: `duplex-u:${tid}` });
        }
      } else {
        if (!audioStreamActive) {
          modelSpeaking = false;
        }
        if (!entry.emittedAny && finalCombined) {
          events.onMessage("assistant", finalCombined, false, { responseId: `duplex-t:${tid}` });
        }
      }
      syncPhase();
      return;
    }

    if (etype === "interaction.status_update") {
      if (ev.usage) emitUsage(ev.usage);
      const status = String(ev.status ?? "");
      if (status === "in_progress") {
        if (!modelSpeaking) events.onPhase("listening");
      } else if (status === "idle") {
        audioStreamActive = false;
        modelSpeaking = false;
        syncPhase();
      } else if (status === "failed") {
        events.onError("Gemini Live Duplex 1 session failed on the server.");
        void teardown(false);
      }
      return;
    }

    if (etype === "interaction.completed" || etype === "interaction.cancelled") {
      if (ev.usage) emitUsage(ev.usage);
      resolveCompletedWait?.();
      void teardown(false);
      return;
    }

    if (etype === "interaction.requires_reconnection") {
      events.onError("Google's Live Interactions task is draining; please reconnect the call.");
      void teardown(false);
      return;
    }

    if (etype === "function_call") {
      void handleFunctionCall(ev);
      return;
    }

    if (etype === "error") {
      const errObj = ev.error as Record<string, unknown> | undefined;
      const msg = String(errObj?.message || "Gemini Live Duplex 1 returned an error.");
      events.onError(msg);
      return;
    }
    // Safely ignore informational step.* events and echoes per Live Interactions docs.
  };

  const startRemoteLevelMeter = (stream: MediaStream) => {
    stopLevelMeter();
    try {
      const Ctx = window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
      if (!Ctx) return;
      audioCtx = new Ctx();
      const source = audioCtx.createMediaStreamSource(stream);
      const analyser = audioCtx.createAnalyser();
      analyser.fftSize = 256;
      source.connect(analyser);
      const samples = new Uint8Array(analyser.fftSize);
      levelTimer = setInterval(() => {
        if (disconnected) return;
        analyser.getByteTimeDomainData(samples);
        let sum = 0;
        for (let i = 0; i < samples.length; i += 1) {
          const centered = (samples[i] - 128) / 128;
          sum += centered * centered;
        }
        const rms = Math.sqrt(sum / samples.length);
        const scaled = Math.min(1, rms * 3.5);
        events.onLevel(scaled);
      }, LEVEL_POLL_INTERVAL_MS);
    } catch {
      // Visualizer metering is optional; never disrupt remote RTP playback.
    }
  };

  const teardown = (sendComplete: boolean): Promise<void> => {
    if (teardownPromise) return teardownPromise;
    closing = true;
    closedAtMs = performance.now();
    stopDurationTicker();
    stopLevelMeter();
    stopStreamTracks(localStream);
    localStream = null;
    if (audioEl) {
      try {
        audioEl.pause();
        audioEl.srcObject = null;
      } catch {
        // Ignore audio element teardown errors.
      }
      audioEl = null;
    }
    teardownPromise = (async () => {
      const savedId = interactionId;
      const savedToken = sessionToken;
      if (sendComplete && sendDcJson({ event_type: "interaction.complete" })) {
        await new Promise<void>((resolve) => {
          let settled = false;
          const finish = () => {
            if (settled) return;
            settled = true;
            clearTimeout(timer);
            resolveCompletedWait = null;
            resolve();
          };
          resolveCompletedWait = finish;
          const timer = setTimeout(finish, COMPLETE_WAIT_TIMEOUT_MS);
        });
      }
      if (!hasAuthoritativeDuration && closedAtMs !== null) {
        emitElapsedEstimate(closedAtMs);
      }
      disconnected = true;
      resolveCompletedWait = null;
      connectAbort?.abort();
      connectAbort = null;
      if (cancelDcOpen) {
        const rejectPending = cancelDcOpen;
        cancelDcOpen = null;
        rejectPending(new Error("WebRTC session disconnected before opening."));
      }
      try {
        dataChannel?.close();
      } catch {
        // Ignore close errors during teardown.
      }
      dataChannel = null;
      try {
        pc?.close();
      } catch {
        // Ignore close errors during teardown.
      }
      pc = null;
      stopStreamTracks(localStream);
      localStream = null;
      transcripts.clear();
      events.onTrack(null);
      events.onLevel(0);
      fireRevoke(savedId, savedToken);
      events.onDisconnected();
    })();
    return teardownPromise;
  };

  return {
    async connect() {
      if (closing || disconnected) return;
      connectAbort = new AbortController();
      const overallTimer = setTimeout(() => connectAbort?.abort(), CONNECT_TIMEOUT_MS);
      const startedAt = performance.now();
      try {
        // 1. Mint interaction + ephemeral auth_token on our authenticated backend.
        const instructions = buildSessionInstructions(settings);
        const sessionResp = await fetchWithTimeout(
          backendEndpoint(settings, "/api/live-interactions/session"),
          {
            method: "POST",
            credentials: "include",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              model: settings.model.replace(/-aistudio$/, ""),
              persona_id: settings.personaId,
              persona_tone: settings.tone ?? "professional",
              voice: settings.voice,
              language: settings.language,
              thinking_level: settings.thinkingLevel && !["off", "minimal"].includes(settings.thinkingLevel) ? settings.thinkingLevel : "medium",
              prompt_source: settings.instructions?.trim() ? "custom" : "preset",
              system_instruction: instructions,
              voice_style: settings.voiceStyle ?? "",
              live_expressive: settings.liveExpressive ?? true,
              avatar_enabled: false,
            }),
          },
          SDP_FETCH_TIMEOUT_MS,
          connectAbort.signal,
        );
        const brokerData = (await sessionResp.json().catch(() => ({}))) as Partial<BrokerSessionResponse> & {
          detail?: string;
        };
        if (!sessionResp.ok || !brokerData.interaction_id || !brokerData.auth_token || !brokerData.webrtc_url) {
          throw new Error(brokerData.detail || `Failed to create Duplex session (HTTP ${sessionResp.status})`);
        }
        interactionId = brokerData.interaction_id;
        sessionToken = typeof brokerData.session_token === "string" ? brokerData.session_token : "";
        if (closing || disconnected) {
          fireRevoke(interactionId, sessionToken);
          return;
        }

        // 2. Acquire microphone with native browser AEC for clean full-duplex barge-in.
        const acquiredStream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          },
        });
        if (closing || disconnected) {
          stopStreamTracks(acquiredStream);
          return;
        }
        localStream = acquiredStream;
        for (const track of localStream.getAudioTracks()) {
          track.enabled = micEnabled;
        }

        // 3. Open RTCPeerConnection + "events" DataChannel.
        pc = new RTCPeerConnection({
          iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
        });
        const peer = pc;
        for (const track of localStream.getTracks()) {
          peer.addTrack(track, localStream);
        }

        audioEl = document.createElement("audio");
        audioEl.autoplay = true;
        audioEl.setAttribute("playsinline", "true");
        audioEl.muted = !soundEnabled;

        peer.ontrack = (ev) => {
          if (closing || disconnected) return;
          const remoteStream = ev.streams[0] || new MediaStream([ev.track]);
          if (audioEl) {
            audioEl.srcObject = remoteStream;
            void audioEl.play().catch(() => undefined);
          }
          events.onTrack(ev.track);
          if (ev.track.kind === "audio") {
            startRemoteLevelMeter(remoteStream);
          }
        };

        peer.onconnectionstatechange = () => {
          if (closing || disconnected) return;
          if (peer.connectionState === "failed" || peer.connectionState === "closed") {
            events.onError("WebRTC connection to Gemini Live Duplex 1 closed.");
            void teardown(false);
          }
        };

        const dc = peer.createDataChannel("events", { ordered: true });
        try {
          dc.binaryType = "arraybuffer";
        } catch {
          // Fake test DataChannels may not expose a writable binaryType property.
        }
        dataChannel = dc;
        peer.ondatachannel = (ev) => {
          const remoteDc = ev.channel;
          if (!remoteDc || remoteDc === dc) return;
          try {
            remoteDc.binaryType = "arraybuffer";
          } catch {
            // Ignore read-only binaryType on test stubs.
          }
          remoteDc.onmessage = (msgEv) => {
            decodeDataChannelPayload(msgEv.data, handleServerEvent);
          };
        };
        let dcSettled = false;
        let dcOpenTimer: ReturnType<typeof setTimeout> | null = null;
        const dcOpenPromise = new Promise<void>((resolve, reject) => {
          const finish = (err?: Error) => {
            if (dcSettled) return;
            dcSettled = true;
            if (dcOpenTimer !== null) {
              clearTimeout(dcOpenTimer);
              dcOpenTimer = null;
            }
            cancelDcOpen = null;
            if (err) reject(err);
            else resolve();
          };
          cancelDcOpen = (err) => finish(err);
          dcOpenTimer = setTimeout(
            () => finish(new Error("WebRTC events DataChannel timed out.")),
            CONNECT_TIMEOUT_MS,
          );
          dc.onopen = () => finish();
          dc.onerror = () => finish(new Error("WebRTC events DataChannel failed."));
          dc.onclose = () => {
            resolveCompletedWait?.();
            if (!dcSettled) {
              const closeErr = new Error("WebRTC events DataChannel closed before opening.");
              events.onError(closeErr.message);
              finish(closeErr);
              void teardown(false);
            } else if (!closing && !disconnected) {
              void teardown(false);
            }
          };
        });
        // Prevent unhandledRejection if dcOpenPromise rejects while SDP exchange is still in flight.
        void dcOpenPromise.catch(() => undefined);
        dc.onmessage = (ev) => {
          decodeDataChannelPayload(ev.data, handleServerEvent);
        };

        // 4. Create SDP offer, gather ICE candidates, exchange directly with Google's :webrtc edge.
        const offer = await peer.createOffer();
        await peer.setLocalDescription(offer);
        await waitForIceGathering(peer, ICE_GATHER_TIMEOUT_MS);
        if (closing || disconnected) return;
        const localSdp = peer.localDescription?.sdp;
        if (!localSdp) {
          throw new Error("Failed to build local WebRTC SDP offer.");
        }

        const sdpUrl = `${brokerData.webrtc_url}?auth_token=${encodeURIComponent(brokerData.auth_token)}`;
        const sdpResp = await fetchWithTimeout(
          sdpUrl,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ offer_sdp: localSdp }),
          },
          SDP_FETCH_TIMEOUT_MS,
          connectAbort.signal,
        );
        const sdpBody = (await sdpResp.json().catch(() => ({}))) as {
          answer_sdp?: string;
          error?: { message?: string };
        };
        if (!sdpResp.ok || !sdpBody.answer_sdp) {
          throw new Error(
            sdpBody.error?.message || `WebRTC SDP exchange failed (HTTP ${sdpResp.status})`,
          );
        }
        if (closing || disconnected) return;
        await peer.setRemoteDescription({ type: "answer", sdp: sdpBody.answer_sdp });
        await dcOpenPromise;
        if (closing || disconnected) return;

        startDurationTicker();
        events.onLatency(Math.round(performance.now() - startedAt));
        events.onPhase("listening");
      } catch (err) {
        const message = err instanceof Error ? err.message : "Failed to connect to Gemini Live Duplex 1.";
        await teardown(false);
        throw new Error(message);
      } finally {
        clearTimeout(overallTimer);
      }
    },

    async disconnect() {
      await teardown(true);
    },

    setMic(enabled: boolean) {
      micEnabled = Boolean(enabled);
      if (localStream) {
        for (const track of localStream.getAudioTracks()) {
          track.enabled = micEnabled;
        }
      }
    },

    isMicEnabled() {
      return micEnabled;
    },

    setSound(enabled: boolean) {
      soundEnabled = Boolean(enabled);
      if (audioEl) {
        audioEl.muted = !soundEnabled;
      }
    },
  };
}
