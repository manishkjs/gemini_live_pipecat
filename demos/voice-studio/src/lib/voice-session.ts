import { getPersona, getPersonaPrompt, type PersonaId, type PersonaTone } from "./personas.ts";
import { estimateTokens } from "./pricing.ts";

export type Engine = "live" | "cascade";

/**
 * Gemini 3 replaced the numeric `thinking_budget` with discrete `thinking_level`
 * tiers. Sending both in one request is rejected with HTTP 400, so the studio
 * models reasoning as a single choice. "off" means send no thinking config at
 * all and let the model apply its own default.
 * See https://ai.google.dev/gemini-api/docs/thinking
 */
export type ThinkingLevel = "off" | "minimal" | "low" | "medium" | "high";

export const THINKING_LEVELS: [ThinkingLevel, string][] = [
  ["off", "Off (model default)"],
  ["minimal", "Minimal (lowest latency)"],
  ["low", "Low (brief reasoning)"],
  ["medium", "Medium (balanced)"],
  ["high", "High (deep reasoning)"],
];

export type VadMode = "both" | "gemini" | "silero";

export const VAD_MODES: [VadMode, string][] = [
  ["both", "Both (Silero VAD + Gemini Internal VAD)"],
  ["gemini", "Gemini Internal VAD Only (Server-Side)"],
  ["silero", "Silero VAD Only (Pipecat Local VAD)"],
];

export type NoiseLaneMode = "off" | "split" | "inline";

export const NOISE_LANE_MODES: readonly [NoiseLaneMode, string][] = [
  ["split", "Split-Lane (VAD only)"],
  ["inline", "Inline (VAD + Model)"],
  ["off", "Off"],
];

export type DenoiserBackend = "auto" | "krisp" | "aic" | "dpdfnet" | "none";

export const DENOISER_OPTIONS: readonly [DenoiserBackend, string][] = [
  ["auto", "Auto (Krisp -> AIC -> DPDFNet)"],
  ["dpdfnet", "DPDFNet Baseline (Apache 2.0, CPU)"],
  ["krisp", "Krisp VIVA (Licensed, Phase 1b)"],
  ["aic", "ai-coustics (Licensed, Phase 1b)"],
  ["none", "None (Passthrough)"],
];

/** Returns true when a string is one of the supported denoiser backend values. */
export function isDenoiserBackend(value: string): value is DenoiserBackend {
  return (
    value === "auto" ||
    value === "krisp" ||
    value === "aic" ||
    value === "dpdfnet" ||
    value === "none"
  );
}

export interface NoiseLaneStatus {
  readonly noiseLane: NoiseLaneMode;
  readonly denoiser: string;
  readonly requestedDenoiser: string;
  readonly fallbackFrom: string | null;
  readonly active: boolean;
  readonly reason: string;
  readonly delayMs: number;
  readonly denoiseMsP50: number;
  readonly denoiseMsP99: number;
  readonly framesProcessed: number;
  readonly failOpenFrames: number;
  readonly breakerTripped: boolean;
  readonly breakerOpen: boolean;
  readonly splitLaneOvercap: boolean;
  readonly activeSessions: number;
  readonly maxSessions: number;
  readonly rmsDropDb: number;
  readonly prerollMs: number;
  readonly rawOnlyStarts: number;
  readonly controlOnlyStarts: number;
}

function readObjectField(obj: object, key: string): unknown {
  if (!Object.prototype.hasOwnProperty.call(obj, key)) {
    return undefined;
  }
  return Object.getOwnPropertyDescriptor(obj, key)?.value;
}

/** Parses an RTVI `noise_lane_status` payload into a typed status snapshot. */
export function parseNoiseLaneStatusPayload(raw: unknown): NoiseLaneStatus | null {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return null;
  const rawLane = readObjectField(raw, "noise_lane");
  if (rawLane !== "off" && rawLane !== "split" && rawLane !== "inline") {
    return null;
  }
  const noiseLane: NoiseLaneMode = rawLane;
  const str = (key: string, fallback: string): string => {
    const value = readObjectField(raw, key);
    return typeof value === "string" ? value : fallback;
  };
  const num = (key: string, fallback = 0): number => {
    const value = readObjectField(raw, key);
    return typeof value === "number" && Number.isFinite(value) ? value : fallback;
  };
  const rawFallback = readObjectField(raw, "fallback_from");
  return {
    noiseLane,
    denoiser: str("denoiser", "none"),
    requestedDenoiser: str("requested_denoiser", "auto"),
    fallbackFrom: typeof rawFallback === "string" ? rawFallback : null,
    active: Boolean(readObjectField(raw, "active")),
    reason: str("reason", ""),
    delayMs: num("delay_ms"),
    denoiseMsP50: num("denoise_ms_p50"),
    denoiseMsP99: num("denoise_ms_p99"),
    framesProcessed: num("frames_processed"),
    failOpenFrames: num("fail_open_frames"),
    breakerTripped: Boolean(readObjectField(raw, "breaker_tripped")),
    breakerOpen: Boolean(readObjectField(raw, "breaker_open")),
    splitLaneOvercap: Boolean(readObjectField(raw, "split_lane_overcap")),
    activeSessions: num("active_sessions"),
    maxSessions: num("max_sessions"),
    rmsDropDb: num("rms_drop_db"),
    prerollMs: num("preroll_ms"),
    rawOnlyStarts: num("raw_only_starts"),
    controlOnlyStarts: num("control_only_starts"),
  };
}

export interface NoiseLaneRmsSample {
  readonly raw: number;
  readonly clean: number;
  readonly rawVad: boolean;
  readonly cleanVad: boolean;
}

export interface NoiseLaneRmsFrame {
  readonly noiseLane: NoiseLaneMode;
  readonly denoiser: string;
  readonly active: boolean;
  readonly overcap: boolean;
  readonly breakerOpen: boolean;
  readonly rmsDropDb: number;
  readonly rawOnlyStarts: number;
  readonly samples: readonly NoiseLaneRmsSample[];
}

export interface NoiseLaneRmsSnapshot {
  readonly seq: number;
  readonly lastBatch: readonly NoiseLaneRmsSample[];
  readonly samples: readonly NoiseLaneRmsSample[];
  readonly noiseLane: NoiseLaneMode;
  readonly denoiser: string;
  readonly active: boolean;
  readonly overcap: boolean;
  readonly breakerOpen: boolean;
  readonly rmsDropDb: number;
  readonly rawOnlyStarts: number;
  readonly lastReceivedAt: number;
}

/** Converts normalized linear PCM16 RMS ([0, 1]) to a perceptual [0, 1] display level (-58 to -6 dBFS). */
export function rmsToDisplayLevel(rms: number): number {
  if (!Number.isFinite(rms) || rms <= 0) return 0;
  const db = 20 * Math.log10(Math.max(rms, 1e-4));
  const minDb = -58;
  const maxDb = -6;
  return Math.max(0, Math.min(1, (db - minDb) / (maxDb - minDb)));
}

/** Parses an RTVI `noise_lane_rms` (~10 Hz) payload into typed dual-lane RMS samples. */
export function parseNoiseLaneRmsPayload(raw: unknown): NoiseLaneRmsFrame | null {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return null;
  const rawLane = readObjectField(raw, "noise_lane");
  if (rawLane !== "off" && rawLane !== "split" && rawLane !== "inline") {
    return null;
  }
  const rawSamples = readObjectField(raw, "samples");
  if (!Array.isArray(rawSamples)) return null;
  const samples: NoiseLaneRmsSample[] = [];
  for (const entry of rawSamples) {
    if (!Array.isArray(entry) || entry.length < 2) continue;
    const rawVal = Number(entry[0]);
    const cleanVal = Number(entry[1]);
    if (!Number.isFinite(rawVal) || !Number.isFinite(cleanVal)) continue;
    samples.push({
      raw: Math.max(0, Math.min(1, rawVal)),
      clean: Math.max(0, Math.min(1, cleanVal)),
      rawVad: Boolean(entry[2]),
      cleanVad: Boolean(entry[3]),
    });
  }
  const denoiserVal = readObjectField(raw, "denoiser");
  const rmsDropVal = readObjectField(raw, "rms_drop_db");
  const rawOnlyVal = readObjectField(raw, "raw_only_starts");
  return {
    noiseLane: rawLane,
    denoiser: typeof denoiserVal === "string" ? denoiserVal : "none",
    active: Boolean(readObjectField(raw, "active")),
    overcap: Boolean(readObjectField(raw, "overcap")),
    breakerOpen: Boolean(readObjectField(raw, "breaker_open")),
    rmsDropDb: typeof rmsDropVal === "number" && Number.isFinite(rmsDropVal) ? rmsDropVal : 0,
    rawOnlyStarts:
      typeof rawOnlyVal === "number" && Number.isFinite(rawOnlyVal) ? Math.max(0, Math.round(rawOnlyVal)) : 0,
    samples,
  };
}

export type AmbientSound = "off" | "callcenter" | "office" | "cafe";

export const DEFAULT_AMBIENT_VOLUME = 0.10;

export const AMBIENT_SOUND_OPTIONS: [AmbientSound, string][] = [
  ["off", "Off (Studio Clean)"],
  ["callcenter", "Call Center Floor"],
  ["office", "Office Room Tone"],
  ["cafe", "Soft Cafe"],
];

export type AvatarCharacter = {
  id: string;
  name: string;
  role: string;
  gender: "female" | "male" | "auto" | "custom";
  accentColor: string;
  badge: string;
};

export const AVATAR_CHARACTERS: AvatarCharacter[] = [
  {
    id: "auto",
    name: "Auto-Match Persona",
    role: "Automatically pairs Kira, Vera, Ben, or Leo with the active persona & voice",
    gender: "auto",
    accentColor: "#1a73e8",
    badge: "Recommended",
  },
  {
    id: "Kira",
    name: "Kira",
    role: "Executive Advisor · Warm & Articulate",
    gender: "female",
    accentColor: "#9334e6",
    badge: "Female",
  },
  {
    id: "Ben",
    name: "Ben",
    role: "Concierge Specialist · Friendly & Grounded",
    gender: "male",
    accentColor: "#1a73e8",
    badge: "Male",
  },
  {
    id: "Vera",
    name: "Vera",
    role: "Multilingual Specialist · Expressive & Clear",
    gender: "female",
    accentColor: "#e8710a",
    badge: "Female",
  },
  {
    id: "Leo",
    name: "Leo",
    role: "Technical Architect · Composed & Precise",
    gender: "male",
    accentColor: "#1e8e3e",
    badge: "Male",
  },
  {
    id: "Sam",
    name: "Sam",
    role: "Support Specialist · Approachable & Calm",
    gender: "male",
    accentColor: "#12b5cb",
    badge: "Male",
  },
  {
    id: "Kai",
    name: "Kai",
    role: "Product Guide · Energetic & Modern",
    gender: "male",
    accentColor: "#f29900",
    badge: "Male",
  },
  {
    id: "Jay",
    name: "Jay",
    role: "Wealth Specialist · Confident & Direct",
    gender: "male",
    accentColor: "#3949ab",
    badge: "Male",
  },
  {
    id: "Paul",
    name: "Paul",
    role: "Senior Consultant · Authoritative & Steady",
    gender: "male",
    accentColor: "#5f6368",
    badge: "Male",
  },
  {
    id: "custom",
    name: "Custom Portrait",
    role: "Take a webcam photo or upload any portrait (704×1280 9:16 RGB PNG via customized_avatar)",
    gender: "custom",
    accentColor: "#d93025",
    badge: "Camera / Upload",
  },
];

export type SessionSettings = {
  backendUrl: string;
  engine: Engine;
  personaId: PersonaId;
  /** Which register of the selected persona to run. Defaults to professional. */
  tone: PersonaTone;
  model: string;
  voice: string;
  language: string;
  instructions: string;
  sttModel: string;
  llmModel: string;
  ttsModel: string;
  ttsPace?: number;
  ttsStyle?: string;
  ttsAccent?: string;
  ttsPitch?: string;
  ttsPaceLabel?: string;
  ttsVoicePrompt?: string;
  /** Enable per-turn [[emotion, pitch, pace]] style cues and inline vocal tags on Gemini 3.8 TTS. Defaults to true. */
  ttsExpressive?: boolean;
  tts?: boolean;
  skipStt?: boolean;
  vad?: boolean;
  vadMode?: VadMode;
  contextCompression?: boolean;
  contextCompressionTokens?: number;
  toolsJson?: string;
  thinkingLevel?: ThinkingLevel;
  customVoiceKey?: string;
  /** Optional base64 WAV data URI for Gemini 3.8 Live voice replication (`replicated_voice_config`). */
  customVoiceAudio?: string;
  /** Whether Gemini 3.8 Live Avatar (lip-synced H.264/AAC MP4 stream) is active. Defaults to false. */
  avatarEnabled?: boolean;
  /** Selected prebuilt avatar ('auto', 'Ben', 'Kira', 'Leo', 'Vera', 'Sam', 'Kai', 'Jay', 'Paul', or 'custom'). */
  avatarName?: string;
  /** Optional base64 data URI for Custom Portrait upload (`customized_avatar`). */
  avatarCustomImage?: string;
  /** Whether non-blocking user vocal emotion perception (`gemini-decision-2`) is active. Defaults to false. */
  emotionPerception?: boolean;
  /** Whether background speech & side-talk gating (`gemini-decision-2`) is active. Defaults to false. */
  ignoreBackground?: boolean;
  /** Audio denoising lane topology (`split` for VAD-only denoising, `inline`, or `off`). */
  noiseLane?: NoiseLaneMode;
  /** Preferred denoiser backend (`auto`, `krisp`, `aic`, `dpdfnet`, `none`). */
  denoiser?: DenoiserBackend;
  /** Add persona voice-performance direction to Gemini Live. Defaults to true. */
  liveExpressive?: boolean;
  /** Optional vocal delivery style prompt for Gemini 4 Live (preset or custom natural language). */
  voiceStyle?: string;
  /** Optional proactive audio flag (`proactivity.proactive_audio`) for Gemini 4 Live. */
  proactiveAudio?: boolean;
  /** Server-side Pipecat background room tone preset (`off` disables the output mixer). */
  ambientSound?: AmbientSound;
  /** Ambient room tone mix volume (`0.0` to `0.50`; defaults to `0.10`). */
  ambientVolume?: number;
  /** Whether to layer subtle keyboard typing audio while tool calls are running. */
  ambientTypingOnTools?: boolean;
  /**
   * Identifies this browser's session to the backend diagnostics buffer.
   *
   * The buffer is process-global, so without a session id the Observability
   * drawer shows every concurrent demoer's logs and blends their latency
   * percentiles together.
   */
  sessionId?: string;
};

/** A short, non-secret id used only to partition diagnostics by demoer. */
export function newSessionId(): string {
  const random = typeof crypto !== "undefined" && crypto.randomUUID
    ? crypto.randomUUID()
    : Math.random().toString(36).slice(2, 10);
  return `s_${random}`;
}

/** Resolve the reasoning tier to send, or null when the model default should stand. */
export function supportsLiveThinkingLevel(model: string): boolean {
  const lower = normalizeLiveModelId(model);
  if (lower.includes("3.8") && !lower.includes("thinking")) return false;
  if (lower.includes("2.5")) return false;
  return true;
}

export function isExtendedThinkingOnlyLiveModel(model: string): boolean {
  const lower = normalizeLiveModelId(model);
  return lower.includes("3.8") && lower.includes("thinking");
}

export function resolveEffectiveLiveModel(settings: SessionSettings): string {
  const aiStudioNativeClone =
    supportsAiStudioLiveVoiceKey(settings.model) &&
    !isAvatarActive(settings) &&
    isGeminiClonedVoice(settings.voice);
  const requiresGemini38Live =
    !isGeminiLive1Model(settings.model) &&
    !isGeminiLiveDuplexModel(settings.model) &&
    (isAvatarActive(settings) ||
      isLiveCustomVoice(settings.voice) ||
      (isGeminiClonedVoice(settings.voice) && !aiStudioNativeClone));
  return requiresGemini38Live ? "gemini-3.8-live" : settings.model;
}

export function resolveThinkingLevel(
  settings: Pick<SessionSettings, "model" | "thinkingLevel">,
): ThinkingLevel | null {
  if (!supportsLiveThinkingLevel(settings.model)) return null;
  const level = settings.thinkingLevel;
  if (isGeminiLiveDuplexModel(settings.model) || isExtendedThinkingOnlyLiveModel(settings.model)) {
    return level && level !== "off" && level !== "minimal" ? level : "medium";
  }
  if (!level || level === "off") return null;
  return level;
}

export function getDefaultBackendUrl(): string {
  if (typeof window !== "undefined") {
    return window.location.origin;
  }
  return "http://localhost:7860";
}

export const MIN_CONTEXT_COMPRESSION_TOKENS = 5000;
export const MAX_CONTEXT_COMPRESSION_TOKENS = 128000;
export const DEFAULT_CONTEXT_COMPRESSION_TOKENS = 16000;

export function clampContextCompressionTokens(raw: unknown): number {
  if (typeof raw !== "number" && typeof raw !== "string") {
    return DEFAULT_CONTEXT_COMPRESSION_TOKENS;
  }
  if (typeof raw === "string" && raw.trim() === "") {
    return DEFAULT_CONTEXT_COMPRESSION_TOKENS;
  }
  const num = typeof raw === "number" ? raw : Number(raw.trim());
  if (!Number.isFinite(num)) {
    return DEFAULT_CONTEXT_COMPRESSION_TOKENS;
  }
  return Math.min(
    MAX_CONTEXT_COMPRESSION_TOKENS,
    Math.max(MIN_CONTEXT_COMPRESSION_TOKENS, Math.round(num)),
  );
}

export const DEFAULT_SETTINGS: SessionSettings = {
  backendUrl: typeof window !== "undefined" ? getDefaultBackendUrl() : "http://localhost:7860",
  engine: "live",
  personaId: "debt-collector",
  tone: "professional",
  model: "gemini-3.8-live",
  voice: "Gemini-Clone-Female",
  language: "hi-IN",
  instructions: "",
  sttModel: "gemini-transcribe-live-1-aistudio",
  llmModel: "gemini-3.5-flash-lite",
  ttsModel: "gemini-3.8-flash-lite-tts",
  ttsPace: 1.0,
  ttsStyle: "Empathetic",
  ttsAccent: "Indian",
  ttsPitch: "Default",
  ttsPaceLabel: "Natural",
  ttsVoicePrompt: "Empathetic yet firm collections specialist. Calm, reassuring Indian English cadence.",
  ttsExpressive: true,
  tts: false,
  skipStt: false,
  vad: true,
  vadMode: "both",
  contextCompression: false,
  contextCompressionTokens: DEFAULT_CONTEXT_COMPRESSION_TOKENS,
  toolsJson: "",
  thinkingLevel: "minimal",
  customVoiceKey: "",
  customVoiceAudio: "",
  avatarEnabled: false,
  avatarName: "auto",
  avatarCustomImage: "",
  emotionPerception: false,
  ignoreBackground: false,
  noiseLane: "split",
  denoiser: "auto",
  liveExpressive: true,
  voiceStyle: "",
  proactiveAudio: false,
  ambientSound: "office",
  ambientVolume: DEFAULT_AMBIENT_VOLUME,
  ambientTypingOnTools: true,
  sessionId: "",
};

/** Return true when the call requires Pipecat's server-side ambient audio mixer. */
export function isAmbientMixerActive(
  settings: Pick<SessionSettings, "ambientSound" | "ambientTypingOnTools">,
): boolean {
  return (settings.ambientSound ?? "off") !== "off" || Boolean(settings.ambientTypingOnTools);
}

/** Clamp ambient mix volume into the backend's safe [0.0, 0.50] range. */
export function normalizeAmbientVolume(value: number | undefined): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return DEFAULT_AMBIENT_VOLUME;
  }
  return Math.max(0, Math.min(0.5, value));
}

/**
 * The Live Avatar is a Gemini 3.8 Live feature. Cascade has no video path, so a
 * stored `avatarEnabled` flag is inert there: every UI surface, request
 * builder and event handler asks this one predicate instead of the raw flag.
 */
export function isAvatarActive(
  settings: Pick<SessionSettings, "engine" | "avatarEnabled"> & { model?: string },
): boolean {
  if (!settings.avatarEnabled || settings.engine !== "live") return false;
  if (settings.model && (isGeminiLive1Model(settings.model) || isGeminiLiveDuplexModel(settings.model))) {
    return false;
  }
  return true;
}

export type PersonaVoiceDesign = {
  ttsStyle: string;
  ttsPaceLabel: string;
  ttsAccent: string;
  ttsPitch: string;
  ttsVoicePrompt: string;
};

export const PERSONA_VOICE_DESIGN_MAP: Record<string, PersonaVoiceDesign> = {
  "lamborghini-concierge": {
    ttsStyle: "Warm & Friendly",
    ttsPaceLabel: "Natural",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Warm, confident luxury automotive concierge from Mumbai. Speak with a welcoming smile.",
  },
  pragya: {
    ttsStyle: "Warm & Friendly",
    ttsPaceLabel: "Natural",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Warm, confident luxury automotive concierge from Mumbai. Speak with a welcoming smile.",
  },
  "car-negotiator": {
    ttsStyle: "Expressive / Dramatic",
    ttsPaceLabel: "Conversational",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Sharp, witty Delhi car dealer with lively pitch modulation, playful sarcasm, and punchy emphasis.",
  },
  "debt-collector": {
    ttsStyle: "Empathetic",
    ttsPaceLabel: "Natural",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Empathetic yet firm collections specialist. Calm, reassuring Indian English cadence.",
  },
  storyteller: {
    ttsStyle: "Expressive / Dramatic",
    ttsPaceLabel: "Conversational",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Expressive Indian storyteller. Rich theatrical modulation and warm emotional pacing.",
  },
  "ai-companion": {
    ttsStyle: "Warm & Friendly",
    ttsPaceLabel: "Conversational",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Warm, witty, affectionate companion with playful modulation and natural conversational flow.",
  },
  "groww-advisor": {
    ttsStyle: "Professional",
    ttsPaceLabel: "Natural",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Trusted wealth & mutual fund advisor. Articulate, reassuring, and clear with financial numbers.",
  },
  "mf-advisor": {
    ttsStyle: "Professional",
    ttsPaceLabel: "Natural",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Trusted wealth & mutual fund advisor. Articulate, reassuring, and clear with financial numbers.",
  },
  "reservation-agent": {
    ttsStyle: "Conversational",
    ttsPaceLabel: "Brisk",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Friendly smart-glasses AI companion. Crisp, upbeat, and helpful.",
  },
  "glass-buddy": {
    ttsStyle: "Conversational",
    ttsPaceLabel: "Brisk",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Friendly smart-glasses AI companion. Crisp, upbeat, and helpful.",
  },
  "travel-concierge": {
    ttsStyle: "Warm & Friendly",
    ttsPaceLabel: "Natural",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Calm, bright young woman from Delhi booking flights on a phone call. Patient, clear with fares and dates.",
  },
  tara: {
    ttsStyle: "Warm & Friendly",
    ttsPaceLabel: "Natural",
    ttsAccent: "Indian",
    ttsPitch: "Default",
    ttsVoicePrompt: "Calm, bright young woman from Delhi booking flights on a phone call. Patient, clear with fares and dates.",
  },
};

export function getPersonaVoiceDesign(personaId: string): PersonaVoiceDesign {
  return (
    PERSONA_VOICE_DESIGN_MAP[personaId] ?? {
      ttsStyle: "Empathetic",
      ttsPaceLabel: "Natural",
      ttsAccent: "Indian",
      ttsPitch: "Default",
      ttsVoicePrompt: "Warm, natural conversational tone.",
    }
  );
}

export const LANGUAGE_MAP: Record<string, string> = {
  "hi-IN": "Hindi",
  "en-IN": "Indian English",
  "bn-IN": "Bengali",
  "te-IN": "Telugu",
  "mr-IN": "Marathi",
  "ta-IN": "Tamil",
  "gu-IN": "Gujarati",
  "kn-IN": "Kannada",
  "ml-IN": "Malayalam",
  "pa-IN": "Punjabi",
  "ur-IN": "Urdu",
  "en-US": "American English",
  "es-ES": "Spanish",
  "fr-FR": "French",
  "de-DE": "German",
  "ja-JP": "Japanese",
};

export const LANGUAGE_OPTIONS: [string, string][] = [
  ["hi-IN", "Hindi (हिंदी)"],
  ["en-IN", "English (India)"],
  ["bn-IN", "Bengali (বাংলা)"],
  ["te-IN", "Telugu (తెలుగు)"],
  ["mr-IN", "Marathi (मराठी)"],
  ["ta-IN", "Tamil (தமிழ்)"],
  ["gu-IN", "Gujarati (ગુજરાતી)"],
  ["kn-IN", "Kannada (ಕನ್ನಡ)"],
  ["ml-IN", "Malayalam (മലയാളം)"],
  ["pa-IN", "Punjabi (ਪੰਜਾਬੀ)"],
  ["ur-IN", "Urdu (اردو)"],
  ["en-US", "English (US)"],
  ["es-ES", "Spanish"],
  ["fr-FR", "French"],
  ["de-DE", "German"],
  ["ja-JP", "Japanese"],
];

export const LIVE_MODEL_GROUPS: { label: string; options: [string, string][] }[] = [
  {
    label: "Vertex AI (Gemini Live)",
    options: [
      ["gemini-3.8-live", "gemini-3.8-live (Vertex AI Live - Default)"],
      ["gemini-3.8-live-extended-thinking-preview", "gemini-3.8-live-extended-thinking-preview (Vertex AI Thinking)"],
      ["gemini-live-2.5-flash-native-audio", "gemini-live-2.5-flash-native-audio (Vertex AI)"],
      ["gemini-live-2.5-flash", "gemini-live-2.5-flash (Vertex AI Cascaded)"],
    ],
  },
  {
    label: "AI Studio (Gemini Live)",
    options: [
      ["gemini-live-1", "Gemini Live 1 (AI Studio · GA · 95% Cache)"],
      ["gemini-live-duplex-1", "Gemini Live Duplex 1 (AI Studio · WebRTC Full-Duplex)"],
      ["gemini-4-live", "Gemini 4 Live (AI Studio · Optional Thinking)"],
      ["gemini-3.8-live-aistudio", "gemini-3.8-live (AI Studio)"],
      ["gemini-3.8-live-extended-thinking", "gemini-3.8-live-extended-thinking (AI Studio Thinking)"],
      ["gemini-3.1-flash-live-preview", "gemini-3.1-flash-live-preview (AI Studio)"],
      ["gemini-2.5-flash-native-audio-latest", "gemini-2.5-flash-native-audio-latest (AI Studio)"],
    ],
  },
];

export const LIVE_MODELS: [string, string][] = LIVE_MODEL_GROUPS.flatMap((group) => group.options);

export const CASCADE_STT_MODEL_GROUPS: { label: string; options: [string, string][] }[] = [
  {
    label: "Vertex AI & Google Cloud (STT)",
    options: [
      ["gemini-transcribe-live-1", "gemini-transcribe-live-1 (Vertex AI US · GA)"],
      ["gemini-3.5-transcribe-live-preview", "gemini-3.5-transcribe-live-preview (Vertex AI Global)"],
      ["chirp_3", "chirp_3 (Vertex / Cloud Speech v2 Multilingual)"],
      ["chirp_2", "chirp_2 (Vertex / Cloud Speech v2 - us-central1)"],
      ["latest_long", "latest_long (Cloud Speech v2 Long)"],
      ["telephony", "telephony (Cloud Speech v2 Telephony)"],
    ],
  },
  {
    label: "AI Studio (Gemini Live STT)",
    options: [
      ["gemini-transcribe-live-1-aistudio", "gemini-transcribe-live-1 (AI Studio · GA - Default)"],
      ["gemini-3.5-transcribe-live-aistudio", "gemini-3.5-transcribe-live (AI Studio)"],
    ],
  },
];

export const CASCADE_STT_MODELS: [string, string][] = CASCADE_STT_MODEL_GROUPS.flatMap((group) => group.options);

export const CASCADE_LLM_MODEL_GROUPS: { label: string; options: [string, string][] }[] = [
  {
    label: "Vertex AI (Enterprise LLM)",
    options: [
      ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite (Vertex AI - Default)"],
      ["gemini-3.8-flash", "gemini-3.8-flash (Vertex AI)"],
      ["gemini-3.7-flash", "gemini-3.7-flash (Vertex AI)"],
      ["gemini-2.5-flash", "gemini-2.5-flash (Vertex AI)"],
      ["gemini-2.5-flash-lite", "gemini-2.5-flash-lite (Vertex AI)"],
    ],
  },
  {
    label: "Vertex AI Model-as-a-Service (MaaS)",
    options: [
      ["gemma-4-26b-a4b-it-maas", "gemma-4-26b-a4b-it-maas (Vertex MaaS - $0.15/$0.60)"],
    ],
  },
  {
    label: "AI Studio (Gemini & Gemma LLM)",
    options: [
      ["gemini-3.5-flash-lite-aistudio", "gemini-3.5-flash-lite (AI Studio)"],
      ["gemini-3.8-flash-aistudio", "gemini-3.8-flash (AI Studio)"],
      ["gemma-4-26b-a4b-it-aistudio", "gemma-4-26b-a4b-it (AI Studio - Free Tier)"],
    ],
  },
];

export const CASCADE_LLM_MODELS: [string, string][] = CASCADE_LLM_MODEL_GROUPS.flatMap((group) => group.options);

/** Gemma 4 MaaS accepts text/image input only (no raw audio input), so Cascade requires STT enabled. */
export function supportsCascadeAudioInput(llmModel: string): boolean {
  return !(llmModel || "").trim().toLowerCase().startsWith("gemma-4");
}

export const GEMINI_38_TTS_PROMO_END = "2026-12-31";

/** Returns the active public list-price badge for Gemini 3.8 TTS models (promo thru 2026-12-31, standard 2027+). */
export function getGemini38TtsRateLabel(
  model: string,
  isoDate: string = new Date().toISOString().slice(0, 10),
): string | null {
  const promo = isoDate <= GEMINI_38_TTS_PROMO_END;
  const clean = (model || "").replace(/-aistudio$/, "").replace(/-bidi$/, "");
  if (clean === "gemini-3.8-flash-tts") {
    return promo ? "$0.50 / 1M in · $9.00 / 1M audio out" : "$1.00 / 1M in · $18.00 / 1M audio out";
  }
  if (clean === "gemini-3.8-flash-lite-tts") {
    return promo ? "$0.50 / 1M in · $6.00 / 1M audio out" : "$1.00 / 1M in · $12.00 / 1M audio out";
  }
  return null;
}

const _isGemini38TtsPromoToday = new Date().toISOString().slice(0, 10) <= GEMINI_38_TTS_PROMO_END;

export const CASCADE_TTS_MODEL_GROUPS: { label: string; options: [string, string][] }[] = [
  {
    label: "AI Studio (Gemini 3.8 TTS)",
    options: [
      [
        "gemini-3.8-flash-lite-tts",
        `gemini-3.8-flash-lite-tts (AI Studio - ${_isGemini38TtsPromoToday ? "$0.50/$6.00" : "$1.00/$12.00"} - Default)`,
      ],
      [
        "gemini-3.8-flash-tts",
        `gemini-3.8-flash-tts (AI Studio Voice Design - ${_isGemini38TtsPromoToday ? "$0.50/$9.00" : "$1.00/$18.00"})`,
      ],
    ],
  },
  {
    label: "Vertex AI (Gemini TTS & Cloud TTS)",
    options: [
      [
        "gemini-3.8-flash-lite-tts-bidi",
        `gemini-3.8-flash-lite-tts (Vertex Bidi WS - Prebuilt/Library Voices - ${_isGemini38TtsPromoToday ? "$0.50/$6.00" : "$1.00/$12.00"})`,
      ],
      ["gemini-3.1-flash-tts-preview", "gemini-3.1-flash-tts-preview (Vertex AI)"],
      ["gemini-2.5-flash-lite-preview-tts", "gemini-2.5-flash-lite-preview-tts (Vertex AI)"],
      ["gemini-2.5-flash-preview-tts", "gemini-2.5-flash-preview-tts (Vertex AI)"],
      ["gemini-2.5-pro-preview-tts", "gemini-2.5-pro-preview-tts (Vertex AI)"],
      ["google-tts", "Google Cloud TTS (Chirp 3 HD Indian Voices)"],
    ],
  },
];

export const CASCADE_TTS_MODELS: [string, string][] = CASCADE_TTS_MODEL_GROUPS.flatMap((group) => group.options);

export const TTS_STYLE_OPTIONS: [string, string][] = [
  ["Empathetic", "Empathetic (Warm & understanding)"],
  ["Conversational", "Conversational (Natural everyday tone)"],
  ["Warm & Friendly", "Warm & Friendly (Approachable & kind)"],
  ["Professional", "Professional (Crisp & authoritative)"],
  ["Cheerful", "Cheerful (Upbeat & enthusiastic)"],
  ["Calm & Soothing", "Calm & Soothing (Gentle & reassuring)"],
  ["Expressive / Dramatic", "Expressive / Dramatic (Storytelling & theatrical)"],
];

export const TTS_ACCENT_OPTIONS: [string, string][] = [
  ["Indian", "Indian"],
  ["American (Gen)", "American (Gen)"],
  ["British", "British"],
  ["Australian", "Australian"],
  ["Auto", "Auto (from language)"],
];

export const TTS_PITCH_OPTIONS: [string, string][] = [
  ["Default", "Default"],
  ["Low", "Low"],
  ["Medium", "Medium"],
  ["High", "High"],
];

export const TTS_PACE_OPTIONS: [string, string][] = [
  ["Natural", "Natural"],
  ["Conversational", "Conversational"],
  ["Brisk", "Brisk / Energetic"],
  ["Slow", "Slow / Calm"],
];

export const GEMINI_VOICES: [string, string][] = [
  ["Gemini-Clone-Female", "Female · Gemini Voice Clone"],
  ["Gemini-Clone-Male", "Manish · Gemini Voice Clone (Male)"],
  ["Custom-Live-Voice", "Record / Upload Your Voice (Gemini 3.8 Clone)"],
  ["Gacrux", "Gacrux (Female - Gemini 3.8 Default)"],
  ["Aoede", "Aoede (Female)"],
  ["Puck", "Puck (Male)"],
  ["Charon", "Charon (Male)"],
  ["Kore", "Kore (Female)"],
  ["Fenrir", "Fenrir (Male)"],
  ["Zephyr", "Zephyr (Female)"],
  ["Leda", "Leda (Female)"],
  ["Orus", "Orus (Male)"],
  ["Sulafat", "Sulafat (Female)"],
  ["Achird", "Achird (Male)"],
  ["Vindemiatrix", "Vindemiatrix (Female)"],
  ["Rasalgethi", "Rasalgethi (Male)"],
  ["Autonoe", "Autonoe (Female)"],
  ["Enceladus", "Enceladus (Male)"],
  ["Iapetus", "Iapetus (Male)"],
  ["Umbriel", "Umbriel (Male)"],
  ["Algieba", "Algieba (Male)"],
  ["Despina", "Despina (Female)"],
  ["Erinome", "Erinome (Female)"],
  ["Algenib", "Algenib (Male)"],
  ["Laomedeia", "Laomedeia (Female)"],
  ["Achernar", "Achernar (Female)"],
  ["Alnilam", "Alnilam (Male)"],
  ["Schedar", "Schedar (Male)"],
  ["Pulcherrima", "Pulcherrima (Female)"],
  ["Zubenelgenubi", "Zubenelgenubi (Male)"],
  ["Sadachbia", "Sadachbia (Male)"],
  ["Sadaltager", "Sadaltager (Male)"],
  ["Custom-Male", "Chirp 3 HD Voice Clone (Male)"],
  ["Custom-Female", "Chirp 3 HD Voice Clone (Female)"],
  ["Custom-Key", "Custom Voice Cloning Key"],
];

/**
 * Indian English voices from the Gemini 3.8 TTS Extended Voice Library (Cascade + 3.8 TTS
 * only). The accent lives in the voice itself, so speech_metadata.style never asks for it:
 * the 3.8 guide says accent text in style makes the voice drift between sentences.
 */
export const GEMINI_38_LIBRARY_VOICES: [string, string][] = [
  ["en-in-csagent-3", "Indian English · Call Center Agent 3 (Female, low)"],
  ["en-in-csagent-5", "Indian English · Call Center Agent 5 (Female, medium)"],
  ["en-in-concierge-2", "Indian English · Concierge 2 (Female, medium)"],
  ["en-in-concierge-3", "Indian English · Concierge 3 (Female, low)"],
  ["en-in-commercial-5", "Indian English · Commercial 5 (Female, high)"],
  ["en-in-assistant-8", "Indian English · Digital Assistant 8 (Female, high)"],
  ["en-in-csagent-1", "Indian English · Call Center Agent 1 (Male, low)"],
  ["en-in-csagent-4", "Indian English · Call Center Agent 4 (Male, low)"],
  ["en-in-concierge-1", "Indian English · Concierge 1 (Male, low)"],
  ["en-in-commercial-7", "Indian English · Commercial 7 (Male, medium)"],
];

export interface Gemini4VoiceOption {
  readonly id: string;
  readonly gender: "Feminine" | "Masculine";
  readonly accent: string;
  readonly persona: string;
  readonly context: string;
  readonly pitch: string;
  readonly traits: string;
}

export interface LiveLibraryVoiceOption {
  readonly id: string;
  readonly name: string;
  readonly gender: string;
  readonly language_code: string;
  readonly accent: string;
  readonly context: string;
  readonly persona: string;
  readonly pitch: string;
  readonly description: string;
}

/** AI Studio Voice Library context groups in display order for Gemini 4 Live. */
export const GEMINI_4_VOICE_CONTEXTS: readonly string[] = [
  "All",
  "Call Center",
  "Concierge",
  "Digital Assistant",
  "Tech Support",
  "Professional",
  "Tutor",
  "Podcast",
  "Storyteller",
  "Commercial Voiceover",
  "Instructional",
];

/** All 40 Gemini 4 Live Daikon preset voices from Google AI Studio's Voice Library. */
export const GEMINI_4_DAIKON_VOICES: readonly Gemini4VoiceOption[] = [
  { id: "Fola", gender: "Feminine", accent: "American (Northwest)", persona: "Articulate", context: "Call Center", pitch: "Medium", traits: "Clear and friendly" },
  { id: "Arlo", gender: "Masculine", accent: "American (Northwest)", persona: "Confident", context: "Concierge", pitch: "Deep", traits: "Confident and clear" },
  { id: "Bodi", gender: "Masculine", accent: "American (West Coast)", persona: "Intimate", context: "Tutor", pitch: "Low", traits: "Quiet and intimate" },
  { id: "Brio", gender: "Masculine", accent: "American (West Coast)", persona: "Intimate", context: "Podcast", pitch: "Medium-low", traits: "Quiet and intimate" },
  { id: "Cleo", gender: "Feminine", accent: "American (East Coast)", persona: "Warm", context: "Concierge", pitch: "Medium-high", traits: "Warm and engaging" },
  { id: "Cruz", gender: "Masculine", accent: "American (Northwest)", persona: "Authoritative", context: "Professional", pitch: "Deep", traits: "Poised and professional" },
  { id: "Daro", gender: "Masculine", accent: "American (Northwest)", persona: "Confident", context: "Call Center", pitch: "Low", traits: "Confident and clear" },
  { id: "Elio", gender: "Masculine", accent: "American (East Coast)", persona: "Soothing", context: "Professional", pitch: "Medium", traits: "Calm and comforting" },
  { id: "Enya", gender: "Feminine", accent: "American (Gulf Coast)", persona: "Firm", context: "Tech Support", pitch: "Medium", traits: "Direct and professional" },
  { id: "Enzo", gender: "Masculine", accent: "American (West Coast)", persona: "Crisp", context: "Storyteller", pitch: "Low", traits: "Crisp and eager" },
  { id: "Finn", gender: "Masculine", accent: "American (Northwest)", persona: "Approachable", context: "Concierge", pitch: "Low", traits: "Warm and approachable" },
  { id: "Gero", gender: "Masculine", accent: "American (Inland Southern)", persona: "Articulate", context: "Digital Assistant", pitch: "Low", traits: "Clear and friendly" },
  { id: "Hali", gender: "Feminine", accent: "American (Midwest)", persona: "Soothing", context: "Call Center", pitch: "Medium-high", traits: "Calm and comforting" },
  { id: "Jett", gender: "Masculine", accent: "American (East Coast)", persona: "Empathetic", context: "Tech Support", pitch: "Deep", traits: "Warm and empathetic" },
  { id: "Jori", gender: "Feminine", accent: "American (Northwest)", persona: "Approachable", context: "Podcast", pitch: "Medium-low", traits: "Warm and approachable" },
  { id: "Kira", gender: "Feminine", accent: "American (West Coast)", persona: "Confident", context: "Instructional", pitch: "Medium", traits: "Cool and confident" },
  { id: "Knox", gender: "Masculine", accent: "American (East Coast)", persona: "Witty", context: "Tech Support", pitch: "Low", traits: "Warm and conversational" },
  { id: "Koda", gender: "Masculine", accent: "American (Inland Southern)", persona: "Direct", context: "Commercial Voiceover", pitch: "Medium-low", traits: "Direct and helpful" },
  { id: "Lora", gender: "Feminine", accent: "American (Inland Southern)", persona: "Articulate", context: "Concierge", pitch: "Medium", traits: "Clear and friendly" },
  { id: "Ludo", gender: "Masculine", accent: "American (Northwest)", persona: "Confident", context: "Instructional", pitch: "Low", traits: "Confident and clear" },
  { id: "Lumi", gender: "Feminine", accent: "American (Gulf Coast)", persona: "Approachable", context: "Tutor", pitch: "Low", traits: "Warm and approachable" },
  { id: "Mako", gender: "Masculine", accent: "American (Northwest)", persona: "Energetic", context: "Instructional", pitch: "Low", traits: "Energetic and colorful" },
  { id: "Milo", gender: "Masculine", accent: "American (East Coast)", persona: "Intimate", context: "Call Center", pitch: "Low", traits: "Quiet and intimate" },
  { id: "Neno", gender: "Masculine", accent: "American (Inland Southern)", persona: "Resonant", context: "Digital Assistant", pitch: "Deep", traits: "Deep and velvety" },
  { id: "Nika", gender: "Feminine", accent: "American (West Coast)", persona: "Approachable", context: "Commercial Voiceover", pitch: "Medium", traits: "Warm and approachable" },
  { id: "Nyla", gender: "Feminine", accent: "American (Northwest)", persona: "Firm", context: "Tech Support", pitch: "Medium-high", traits: "Direct and professional" },
  { id: "Olin", gender: "Masculine", accent: "American (Inland Southern)", persona: "Crisp", context: "Digital Assistant", pitch: "Low", traits: "Light and precise" },
  { id: "Rami", gender: "Masculine", accent: "American (East Coast)", persona: "Approachable", context: "Podcast", pitch: "Low", traits: "Warm and approachable" },
  { id: "Riko", gender: "Masculine", accent: "American (East Coast)", persona: "Confident", context: "Storyteller", pitch: "Deep", traits: "Confident and clear" },
  { id: "Rina", gender: "Feminine", accent: "American (Inland Southern)", persona: "Calm", context: "Instructional", pitch: "Medium", traits: "Gentle and relaxed" },
  { id: "Sami", gender: "Feminine", accent: "American (East Coast)", persona: "Confident", context: "Storyteller", pitch: "Low", traits: "Cool and confident" },
  { id: "Sola", gender: "Feminine", accent: "American (West Coast)", persona: "Calm", context: "Tutor", pitch: "Very high", traits: "Gentle and relaxed" },
  { id: "Tari", gender: "Feminine", accent: "American (Midwest)", persona: "Confident", context: "Digital Assistant", pitch: "Medium", traits: "Confident and clear" },
  { id: "Tavi", gender: "Feminine", accent: "American (Gulf Coast)", persona: "Intimate", context: "Commercial Voiceover", pitch: "Medium-high", traits: "Quiet and intimate" },
  { id: "Tova", gender: "Feminine", accent: "American (Northwest)", persona: "Soothing", context: "Professional", pitch: "Medium-low", traits: "Resonant and soothing" },
  { id: "Varo", gender: "Masculine", accent: "American (Northwest)", persona: "Casual", context: "Tutor", pitch: "Low", traits: "Laid-back and chill" },
  { id: "Veda", gender: "Feminine", accent: "American (Inland Southern)", persona: "Approachable", context: "Podcast", pitch: "High", traits: "Warm and approachable" },
  { id: "Zali", gender: "Feminine", accent: "American (Northwest)", persona: "Empathetic", context: "Storyteller", pitch: "Medium", traits: "Warm and empathetic" },
  { id: "Zeno", gender: "Masculine", accent: "American (Northwest)", persona: "Confident", context: "Commercial Voiceover", pitch: "Medium-high", traits: "Cool and confident" },
  { id: "Zuri", gender: "Feminine", accent: "American (East Coast)", persona: "Articulate", context: "Professional", pitch: "Medium", traits: "Natural and clear" },
];

/** AI Studio Daikon + Gemini Live vocal delivery style presets. */
export const LIVE_VOICE_STYLE_PRESETS: readonly { label: string; value: string }[] = [
  { label: "Default (Persona natural)", value: "" },
  {
    label: "Natural Phone Call",
    value:
      "Real human talking casually on a phone call — warm close-mic intimacy, lively pitch variation, organic micro-pauses and breaths, never flat or scripted",
  },
  { label: "Friendly", value: "Warm and neutral delivery with natural micro-pauses" },
  { label: "Podcast", value: "Calm, measured conversational podcast delivery" },
  { label: "Narration", value: "Commanding, rich vocal modulation with dramatic pauses" },
  { label: "Whisper", value: "Whisper quietly with intimate, breathy close-to-mic tone" },
  { label: "Promote / Hype", value: "High energy, punchy consonants, upbeat enthusiastic tone" },
  { label: "Empathetic", value: "Warm, understanding, soft tone with gentle inflections" },
  { label: "Newscaster", value: "Professional, authoritative, clear broadcast articulation" },
  { label: "Vocal Smile", value: "Bright, sunny, explicitly inviting warm cadence" },
  { label: "Deadpan", value: "Flat affect, minimal pitch variation, dry understated delivery" },
];

const EXTENDED_LIBRARY_VOICE_ID_RE = /^[a-z]{2,3}-[a-z]{2}-[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/;

function normalizeLiveModelId(model: string): string {
  return (model || "").trim().toLowerCase().replace(/^models\//, "").replace(/-aistudio$/, "");
}

export function isGemini4LiveModel(model: string): boolean {
  return normalizeLiveModelId(model) === "gemini-4-live";
}

export function isGeminiLive1Model(model: string): boolean {
  return normalizeLiveModelId(model) === "gemini-live-1";
}

export function isGeminiLiveDuplexModel(model: string): boolean {
  return normalizeLiveModelId(model) === "gemini-live-duplex-1";
}

/** True for AI Studio Live models that support the 40 Daikon presets and 2,000+ Voice Library. */
export function supportsAiStudioLiveVoiceLibrary(model: string): boolean {
  const clean = normalizeLiveModelId(model);
  return clean === "gemini-live-1" || clean === "gemini-live-duplex-1" || clean === "gemini-4-live";
}

/** True for AI Studio Live models that natively accept stateless `voicekey_...` voice replication. */
export function supportsAiStudioLiveVoiceKey(model: string): boolean {
  const clean = normalizeLiveModelId(model);
  return clean === "gemini-live-1" || clean === "gemini-4-live";
}

/** True for AI Studio Live models that support `proactivity.proactive_audio` over BidiGenerateContent. */
export function supportsLiveProactiveAudio(model: string): boolean {
  const clean = normalizeLiveModelId(model);
  return clean === "gemini-live-1" || clean === "gemini-4-live";
}

/**
 * Resolve the Live model when the user picks a new voice in the Live dropdown.
 *
 * `Gemini-Clone-Male` and `Gemini-Clone-Female` run natively on `gemini-live-1` and
 * `gemini-4-live` (AI Studio stateless `voicekey_`), and `Gemini-Clone-Male` runs on
 * `gemini-3.8-live` (bundled 24 kHz WAV). Raw uploaded/recorded `Custom-Live-Voice`
 * samples require `gemini-3.8-live`.
 */
export function resolveLiveModelForVoiceSelection(
  currentModel: string,
  nextVoice: string,
): string {
  if (isLiveCustomVoice(nextVoice)) {
    return "gemini-3.8-live";
  }
  if (isGeminiClonedVoice(nextVoice)) {
    return supportsAiStudioLiveVoiceKey(currentModel) ? currentModel : "gemini-3.8-live";
  }
  return currentModel;
}

/**
 * Reconcile the selected Live voice when the user picks a different Live model.
 *
 * - Daikon and Extended Voice Library voices require an AI Studio Live Voice Library model
 *   (`gemini-live-1`, `gemini-live-duplex-1`, or `gemini-4-live`) -> fall back to `Aoede`.
 * - `Gemini-Clone-*` runs natively on `gemini-live-1` / `gemini-4-live` (AI Studio `voicekey_`)
 *   and Vertex `gemini-3.8-live` (bundled WAV). Switching to any other Live model (including
 *   `gemini-live-duplex-1`, which does not support voice replication) reconciles to `Aoede`/`Puck`.
 * - `Custom-Live-Voice` requires Vertex `gemini-3.8-live` -> fall back to `Puck`.
 */
export function reconcileVoiceForLiveModel(
  nextModel: string,
  currentVoice: string,
): string {
  if (
    !supportsAiStudioLiveVoiceLibrary(nextModel) &&
    (isGemini4DaikonVoice(currentVoice) || isLibraryVoice(currentVoice))
  ) {
    return "Aoede";
  }
  const cleanModel = (nextModel || "").trim().toLowerCase();
  if (isGeminiClonedVoice(currentVoice)) {
    const supportsClone = supportsAiStudioLiveVoiceKey(cleanModel) || cleanModel === "gemini-3.8-live";
    return supportsClone ? currentVoice : currentVoice === "Gemini-Clone-Female" ? "Aoede" : "Puck";
  }
  if (isLiveCustomVoice(currentVoice)) {
    return cleanModel === "gemini-3.8-live" ? currentVoice : "Puck";
  }
  return currentVoice;
}

export function isGemini4DaikonVoice(voice: string): boolean {
  const lower = (voice || "").trim().toLowerCase();
  return GEMINI_4_DAIKON_VOICES.some((v) => v.id.toLowerCase() === lower);
}

export function isLibraryVoice(voice: string): boolean {
  const trimmed = (voice || "").trim();
  return (
    GEMINI_38_LIBRARY_VOICES.some(([id]) => id === trimmed) ||
    (EXTENDED_LIBRARY_VOICE_ID_RE.test(trimmed) && !trimmed.includes("chirp"))
  );
}

export function buildLiveVoicesUrl(backendUrl: string, languageCode: string): string {
  const url = validatedBackendUrl(backendUrl?.trim() || getDefaultBackendUrl());
  const base = url.pathname.replace(/\/$/, "");
  url.pathname = `${base}/api/live-voices`;
  url.search = new URLSearchParams({ language_code: languageCode || "en-IN" }).toString();
  return url.toString();
}

export const CHIRP_HD_VOICES: [string, string][] = [
  ["Custom-Male", "Chirp 3 HD Voice Clone (Male)"],
  ["Custom-Female", "Chirp 3 HD Voice Clone (Female)"],
  ["hi-IN-Chirp3-HD-Sulafat", "hi-IN-Chirp3-HD-Sulafat (Hindi Female)"],
  ["hi-IN-Chirp3-HD-Achird", "hi-IN-Chirp3-HD-Achird (Hindi Male)"],
  ["hi-IN-Chirp3-HD-Vindemiatrix", "hi-IN-Chirp3-HD-Vindemiatrix (Hindi Female)"],
  ["hi-IN-Chirp3-HD-Rasalgethi", "hi-IN-Chirp3-HD-Rasalgethi (Hindi Male)"],
  ["en-IN-Chirp3-HD-Aoede", "en-IN-Chirp3-HD-Aoede (Indian English Female)"],
  ["en-IN-Chirp3-HD-Zephyr", "en-IN-Chirp3-HD-Zephyr (Indian English Female)"],
  ["en-US-Chirp3-HD-Aoede", "en-US-Chirp3-HD-Aoede (US Female)"],
  ["en-US-Chirp3-HD-Charon", "en-US-Chirp3-HD-Charon (US Male)"],
  ["en-US-Chirp3-HD-Despina", "en-US-Chirp3-HD-Despina (US Female)"],
  ["en-US-Chirp3-HD-Gacrux", "en-US-Chirp3-HD-Gacrux (US Female)"],
  ["en-US-Chirp3-HD-Leda", "en-US-Chirp3-HD-Leda (US Female)"],
  ["en-US-Chirp3-HD-Puck", "en-US-Chirp3-HD-Puck (US Male)"],
];

/**
 * Gemini 3.8 cloned voices.
 * - In Cascade (`gemini-3.8-flash(-lite)-tts`), uses server-managed `voicekey_...`
 *   sent as `VoiceConfig(voice=...)`.
 * - In Gemini Live (`google/gemini-3.8-live`), uses the server-bundled 24 kHz 16-bit
 *   mono reference WAV via `ReplicatedVoiceConfig`.
 */
export const GEMINI_CLONE_VOICES: [string, string][] = [
  ["Gemini-Clone-Female", "Female · Gemini Voice Clone"],
  ["Gemini-Clone-Male", "Manish · Gemini Voice Clone (Male)"],
];
export const GEMINI_CLONE_TTS_MODELS = ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"];

export function isGeminiClonedVoice(voice: string): boolean {
  return GEMINI_CLONE_VOICES.some(([id]) => id === voice);
}

/** Browser-recorded or uploaded 24 kHz 16-bit mono WAV voice sample for Gemini 3.8 Live (`ReplicatedVoiceConfig`). */
export function isLiveCustomVoice(voice: string): boolean {
  return voice === "Custom-Live-Voice";
}

const FALLBACK_CAUSES: Record<"avatar" | "voice", Record<string, string>> = {
  avatar: {
    project_not_allowlisted: "custom avatars are not allowlisted for this project",
    invalid_image: "the photo could not be used",
    rejected: "Vertex AI rejected the custom avatar",
  },
  voice: {
    project_not_allowlisted: "custom voices are not allowlisted for this project",
    invalid_sample: "the recording could not be read",
    missing_sample: "no voice sample was recorded",
    expired_key: "the 7-day voice replication key expired",
    rejected_voice_key: "AI Studio rejected the cloned voice key",
    rejected: "Vertex AI rejected the voice sample",
  },
};

/** One-line banner title for a server `avatar_fallback` / `voice_fallback` notice, keyed by its `code`. */
export function fallbackHeadline(kind: "avatar" | "voice", name: string, code: string): string {
  const cause = FALLBACK_CAUSES[kind][code] ?? FALLBACK_CAUSES[kind].rejected;
  return `${kind === "avatar" ? "Showing" : "Speaking as"} ${name}: ${cause}`;
}

export function supportsGeminiClone(ttsModel: string): boolean {
  const raw = (ttsModel || "").trim();
  if (raw.endsWith("-bidi")) return false;
  return GEMINI_CLONE_TTS_MODELS.includes(raw.replace(/-aistudio$/, ""));
}

export function supportsGemini38LibraryVoices(ttsModel: string): boolean {
  return GEMINI_CLONE_TTS_MODELS.includes(
    (ttsModel || "").replace(/-aistudio$/, "").replace(/-bidi$/, ""),
  );
}

/**
 * When the user switches between Gemini Live and Cascade, keep their chosen
 * voice if the target engine can actually speak it; otherwise fall back to the
 * active persona's default voice (or Chirp's default when Cascade is on Chirp).
 */
export function reconcileVoiceForEngine(
  settings: Pick<SessionSettings, "voice" | "personaId" | "ttsModel">,
  nextEngine: Engine,
): string {
  const fallback = getPersona(settings.personaId).defaultVoice || DEFAULT_SETTINGS.voice;
  const nonCloneFallback = isGeminiClonedVoice(fallback)
    ? fallback === "Gemini-Clone-Female"
      ? "Aoede"
      : "Puck"
    : fallback;
  if (nextEngine === "live") {
    if (settings.voice.includes("Chirp") || isLibraryVoice(settings.voice)) {
      return fallback;
    }
    return settings.voice;
  }
  if (settings.ttsModel === "google-tts") {
    if (!isClonedVoice(settings.voice) && !settings.voice.includes("Chirp")) {
      return "hi-IN-Chirp3-HD-Sulafat";
    }
    return settings.voice;
  }
  if (isClonedVoice(settings.voice) || isLiveCustomVoice(settings.voice) || settings.voice.includes("Chirp")) {
    return supportsGeminiClone(settings.ttsModel) ? fallback : nonCloneFallback;
  }
  if (isGeminiClonedVoice(settings.voice) && !supportsGeminiClone(settings.ttsModel)) {
    return nonCloneFallback;
  }
  if (isLibraryVoice(settings.voice) && !supportsGemini38LibraryVoices(settings.ttsModel)) {
    return nonCloneFallback;
  }
  return settings.voice;
}

/**
 * When switching between persona cards, follow each persona's default voice
 * unless the user explicitly selected a cloned or Chirp voice that differs from
 * the previous persona's own default. That way clicking a male persona (whose
 * default is `Gemini-Clone-Male`) and then clicking a female persona cleanly
 * restores the female persona's default voice, while an explicit clone override
 * on a female persona is still preserved across switches.
 */
export function reconcileVoiceForPersona(
  currentVoice: string,
  nextPersonaId: string,
  previousPersonaId?: string,
): string {
  const cameFromPreviousDefault =
    Boolean(previousPersonaId) &&
    currentVoice === getPersona(previousPersonaId!).defaultVoice;
  if (
    !cameFromPreviousDefault &&
    (isGeminiClonedVoice(currentVoice) ||
      isLiveCustomVoice(currentVoice) ||
      isClonedVoice(currentVoice) ||
      currentVoice.includes("Chirp"))
  ) {
    return currentVoice;
  }
  return getPersona(nextPersonaId).defaultVoice || currentVoice;
}


// Per markup opener: the complete construct, and any prefix one can still grow from.
const TRANSCRIPT_MARKUP: Record<string, { whole: RegExp; open: RegExp }> = {
  "[": { whole: /\[\[?[^\[\]]{0,200}\]\]?/y, open: /\[\[?[^\[\]]{0,200}\]?$/y },
  "<": { whole: /<\s*[a-zA-Z][a-zA-Z \-]{0,30}?\s*>/y, open: /<\s*(?:[a-zA-Z][a-zA-Z \-]{0,30}\s*)?$/y },
  "|": { whole: /\|[^|\n]{1,40}\|/y, open: /\|[^|\n]{0,40}$/y },
};
const NO_SPACE_BEFORE = ".,!?;:…।";

/**
 * What the reader sees of a raw Gemini 3.8 reply, streamed so far: [[direction]]
 * blocks, <vocal tags>, |backchannels| and [stage directions] removed, even when
 * they arrive cut across chunks. A construct still open at the end stays hidden
 * until the next chunk decides it. Mirrors `tts_script.TranscriptStream`.
 */
export function transcriptText(raw: string): string {
  let text = "";
  let gap = "";
  for (let i = 0; i < raw.length; i++) {
    const ch = raw[i];
    const markup = TRANSCRIPT_MARKUP[ch];
    if (markup) {
      markup.whole.lastIndex = i;
      if (markup.whole.test(raw)) {
        gap = gap === "\n" ? "\n" : " ";
        i = markup.whole.lastIndex - 1;
        continue;
      }
      markup.open.lastIndex = i;
      if (markup.open.test(raw)) break;
    }
    if ("[]|".includes(ch)) continue; // markup residue, not words
    if (/\s/.test(ch)) {
      gap = ch === "\n" || gap === "\n" ? "\n" : " ";
    } else {
      if (text && !NO_SPACE_BEFORE.includes(ch)) text += gap;
      text += ch;
      gap = "";
    }
  }
  return text;
}

/** Chirp 3 HD cloned voices, backed by a voice cloning key rather than a named Gemini voice. */
export function isClonedVoice(voice: string): boolean {
  return voice === "Custom-Male" || voice === "Custom-Female" || voice === "Custom-Key";
}

/**
 * True when a separate TTS service renders the audio, rather than the model
 * emitting native audio itself.
 *
 * This mirrors `use_external_tts = tts or is_custom_voice` in
 * `server/agent_live.py`. It matters because speaking rate is a property of the
 * TTS request: native-audio Live has no pace parameter, so a pace control is
 * only honest when this returns true.
 */
export function usesExternalTts(settings: SessionSettings): boolean {
  if (settings.engine === "cascade") return true;
  if (isGeminiClonedVoice(settings.voice) || isLiveCustomVoice(settings.voice)) return false;
  return Boolean(settings.tts) || isClonedVoice(settings.voice);
}

export function buildSessionInstructions(settings: SessionSettings): string {
  const persona = getPersona(settings.personaId);
  const language = LANGUAGE_MAP[settings.language] || LANGUAGE_OPTIONS.find(([value]) => value === settings.language)?.[1];
  if (!language) throw new Error("Choose one of the supported session languages.");
  if (estimateTokens(settings.instructions) > 4000) throw new Error("Keep custom persona instructions under 4,000 tokens.");
  const prompt = settings.instructions.trim() || getPersonaPrompt(persona, settings.tone);
  if (!prompt) return ""; // Leave the backend’s existing instructions intact in custom mode.
  return `${prompt} Start in ${language}. If the caller speaks a whole turn in another language, or asks for one, switch to it from your next sentence without announcing it, and stay there until they switch again.`;
}

export function validatedBackendUrl(backendUrl: string): URL {
  const url = new URL(backendUrl.trim());
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) {
    throw new Error("Enter an HTTP or HTTPS server URL without credentials.");
  }
  if (url.search || url.hash) throw new Error("Use your server’s base URL without query parameters.");
  return url;
}

/** Open the existing backend pages without replacing them or sharing session state. */
export function buildBackendPageUrl(backendUrl: string, page: "original" | "diagnostics"): string {
  const url = validatedBackendUrl(backendUrl);
  url.pathname = `${url.pathname.replace(/\/$/, "")}/${page === "diagnostics" ? "diagnostics" : ""}`;
  return url.href;
}

export const VISIT_COUNTER_LABEL = "live studio visits";

/** Build the endpoint URL for recording and reading total Voice Studio visits. */
export function buildVisitsUrl(backendUrl: string = getDefaultBackendUrl()): string {
  const targetUrl = backendUrl?.trim() || getDefaultBackendUrl();
  const url = validatedBackendUrl(targetUrl);
  url.pathname = `${url.pathname.replace(/\/$/, "")}/api/visits`;
  return url.href;
}

/**
 * Where to read the prompt the backend will actually run for a persona.
 *
 * Architecture-managed personas have their prompt composed server-side, so the
 * studio has to ask for it rather than display its own local copy.
 */
export function buildPersonaPromptUrl(settings: SessionSettings, phase?: string): string {
  const targetUrl = settings.backendUrl?.trim() || getDefaultBackendUrl();
  const url = validatedBackendUrl(targetUrl);
  const base = url.pathname.replace(/\/$/, "");
  url.pathname = `${base}/persona-prompt/${encodeURIComponent(settings.personaId)}`;
  const searchParams = new URLSearchParams();
  if (settings.engine) {
    searchParams.set("engine", settings.engine);
  }
  if (phase && settings.engine !== "cascade") {
    searchParams.set("phase", phase);
  }
  if (settings.engine !== "cascade" && settings.model) {
    // Per-card tool swapping depends on the Live model and gateway, so the panel asks for both.
    searchParams.set("model", settings.model);
  }
  searchParams.set("tone", settings.tone);
  searchParams.set("language", settings.language);
  url.search = searchParams.toString();
  return url.href;
}



/** Single source of truth for the active noise-lane topology (defaults to Split-Lane). */
export function resolveNoiseLane(
  settings: Pick<SessionSettings, "noiseLane"> | null | undefined,
): NoiseLaneMode {
  const mode = settings?.noiseLane;
  if (mode === "off" || mode === "split" || mode === "inline") {
    return mode;
  }
  return "split";
}

/** Resolves the effective VAD mode after accounting for split-lane and background-gate locks. */
export function resolveEffectiveVadMode(
  settings: Pick<SessionSettings, "engine" | "ignoreBackground" | "noiseLane" | "vad" | "vadMode">,
): VadMode {
  const lane = resolveNoiseLane(settings);
  if (lane === "split" || (settings.engine === "live" && settings.ignoreBackground)) {
    return "silero";
  }
  if (settings.vad === false && (!settings.vadMode || settings.vadMode === "both")) {
    return "gemini";
  }
  return settings.vadMode ?? "both";
}

export function buildConnectUrl(settings: SessionSettings): URL {
  buildSessionInstructions(settings);
  const targetUrl = settings.backendUrl?.trim() || getDefaultBackendUrl();
  const url = validatedBackendUrl(targetUrl);
  url.pathname = `${url.pathname.replace(/\/$/, "")}/connect`;
  const effectiveVadMode: VadMode = resolveEffectiveVadMode(settings);
  const effectiveVadStr = effectiveVadMode === "gemini" ? "false" : "true";
  const ignoreBackgroundStr = settings.ignoreBackground ? "true" : "false";
  if (settings.engine === "live") {
    const effectiveModel = resolveEffectiveLiveModel(settings);
    const params: Record<string, string> = {
      bot_type: "gemini-live",
      model: effectiveModel,
      voice: settings.voice,
      language: settings.language,
      tts: settings.tts ? "true" : "false",
      vad: effectiveVadStr,
      vad_mode: effectiveVadMode,
      context_compression: settings.contextCompression ? "true" : "false",
      emotion_enabled: settings.emotionPerception === true ? "true" : "false",
      ignore_background: ignoreBackgroundStr,
      // Selects the persona's execution architecture server-side. The backend
      // routes on this id alone and never inspects prompt text, so editing a
      // prompt can no longer silently disable a persona's engine.
      persona_id: settings.personaId,
    };
    if (settings.sessionId) params.session_id = settings.sessionId;
    if (isAvatarActive(settings)) {
      params.avatar_enabled = "true";
      params.avatar_name = settings.avatarName || "auto";
    }
    // Native audio has no pace parameter, so only send one when a TTS service
    // is actually rendering the audio and can apply it.
    if (usesExternalTts(settings) && !isAvatarActive(settings)) {
      params.tts_pace = String(settings.ttsPace ?? 1.0);
    }
    const thinkingLevel = resolveThinkingLevel({
      model: params.model,
      thinkingLevel: settings.thinkingLevel,
    });
    if (thinkingLevel) {
      params.thinking = "true";
      params.thinking_level = thinkingLevel;
    }
    params.live_expressive = settings.liveExpressive === false ? "false" : "true";
    if (settings.voiceStyle?.trim()) {
      params.voice_style = settings.voiceStyle.trim();
    }
    if (settings.proactiveAudio && supportsLiveProactiveAudio(params.model)) {
      params.proactive_audio = "true";
    }
    if (isAmbientMixerActive(settings)) {
      params.ambient_sound = settings.ambientSound ?? "off";
      params.ambient_volume = normalizeAmbientVolume(settings.ambientVolume).toFixed(2);
      params.ambient_typing_on_tools = settings.ambientTypingOnTools ? "true" : "false";
    }
    const noiseLane = resolveNoiseLane(settings);
    if (noiseLane !== "off") {
      params.noise_lane = noiseLane;
      params.denoiser = settings.denoiser ?? "auto";
    }
    url.search = new URLSearchParams(params).toString();
  } else if (settings.engine === "cascade") {
    const cascadeParams: Record<string, string> = {
      bot_type: "tts-llm-stt",
      stt_model: settings.sttModel,
      llm_model: settings.llmModel,
      tts_model: settings.ttsModel,
      tts_voice: settings.voice,
      stt_language: settings.language,
      tts_pace: String(settings.ttsPace ?? 1.0),
      vad: effectiveVadStr,
      vad_mode: effectiveVadMode,
      emotion_enabled: settings.emotionPerception === true ? "true" : "false",
      ignore_background: ignoreBackgroundStr,
      skip_stt: settings.skipStt && supportsCascadeAudioInput(settings.llmModel) ? "true" : "false",
      persona_id: settings.personaId,
    };
    const cascadeNoiseLane = resolveNoiseLane(settings);
    if (cascadeNoiseLane !== "off") {
      cascadeParams.noise_lane = cascadeNoiseLane;
      cascadeParams.denoiser = settings.denoiser ?? "auto";
    }
    if (settings.sessionId) cascadeParams.session_id = settings.sessionId;
    if (settings.ttsStyle) cascadeParams.tts_style = settings.ttsStyle;
    if (settings.ttsAccent) cascadeParams.tts_accent = settings.ttsAccent;
    if (settings.ttsPitch) cascadeParams.tts_pitch = settings.ttsPitch;
    if (settings.ttsPaceLabel) cascadeParams.tts_pace_label = settings.ttsPaceLabel;
    if (settings.ttsVoicePrompt?.trim()) cascadeParams.tts_voice_prompt = settings.ttsVoicePrompt.trim();
    if (supportsGemini38LibraryVoices(settings.ttsModel)) {
      cascadeParams.tts_expressive = settings.ttsExpressive === false ? "false" : "true";
    }
    if (isAmbientMixerActive(settings)) {
      cascadeParams.ambient_sound = settings.ambientSound ?? "off";
      cascadeParams.ambient_volume = normalizeAmbientVolume(settings.ambientVolume).toFixed(2);
      cascadeParams.ambient_typing_on_tools = settings.ambientTypingOnTools ? "true" : "false";
    }
    url.search = new URLSearchParams(cascadeParams).toString();
  } else throw new Error("Choose Gemini Live or Cascade.");
  return url;
}

const VALID_TOOL_NAME_RE = /^[A-Za-z_][A-Za-z0-9_.\-:]{0,63}$/;

export function arePersonaToolsEditable(settings: SessionSettings): boolean {
  if (settings.engine !== "live") return true;
  if (isGeminiLiveDuplexModel(settings.model)) return false;
  const personaId = String(settings.personaId || "");
  if (personaId !== "travel-concierge" && personaId !== "tara") return true;
  const aiStudioNativeClone =
    supportsAiStudioLiveVoiceKey(settings.model) &&
    !isAvatarActive(settings) &&
    isGeminiClonedVoice(settings.voice);
  const requiresVertexGemini38 =
    isAvatarActive(settings) ||
    (isGeminiClonedVoice(settings.voice) && !aiStudioNativeClone) ||
    Boolean(isLiveCustomVoice(settings.voice) && settings.customVoiceAudio?.trim());
  if (requiresVertexGemini38) return false;
  const rawModel = (settings.model || "gemini-3.8-live").trim();
  if (rawModel.toLowerCase().includes("aistudio")) return true;
  const cleanModel = rawModel.replace(/^google\//, "");
  return cleanModel !== "gemini-3.8-live";
}

export function parseToolsOverride(toolsJson: string): Record<string, unknown>[] {
  let parsed: unknown;
  try {
    parsed = JSON.parse(toolsJson);
  } catch {
    throw new Error("Tool definitions must be valid JSON (expected an array of tool objects).");
  }
  if (!Array.isArray(parsed)) {
    throw new Error("Tool definitions must be a JSON array of tool objects.");
  }
  const seen = new Set<string>();
  for (let i = 0; i < parsed.length; i++) {
    const item = parsed[i];
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      throw new Error(`Tool definition at index ${i} must be an object.`);
    }
    const rawName = (item as Record<string, unknown>).name;
    if (typeof rawName !== "string" || !rawName.trim()) {
      throw new Error(`Tool definition at index ${i} must include a non-empty "name".`);
    }
    const name = rawName.trim();
    if (!VALID_TOOL_NAME_RE.test(name)) {
      throw new Error(
        `Invalid tool name "${name}": must start with a letter or underscore and contain only letters, digits, "_", ".", ":", or "-" (max 64 chars).`,
      );
    }
    if (seen.has(name)) {
      throw new Error(`Duplicate tool declaration "${name}" in tool definitions.`);
    }
    seen.add(name);
  }
  return parsed as Record<string, unknown>[];
}

export function buildConnectRequest(settings: SessionSettings) {
  const instructions = buildSessionInstructions(settings);
  const body: Record<string, unknown> = {};
  if (instructions) body.system_instruction = instructions;
  if (!settings.instructions.trim() && settings.personaId !== "custom") {
    body.prompt_source = "preset";
    body.persona_tone = settings.tone;
  }
  if (arePersonaToolsEditable(settings) && settings.toolsJson?.trim()) {
    body.tools = parseToolsOverride(settings.toolsJson.trim());
  }
  if (settings.contextCompression) {
    body.context_compression_trigger_tokens = clampContextCompressionTokens(
      settings.contextCompressionTokens,
    );
  }
  if (isAvatarActive(settings) && settings.avatarName === "custom" && settings.avatarCustomImage?.trim()) {
    body.avatar_custom_image = settings.avatarCustomImage.trim();
  }
  // A voice cloning key is a credential. It travels in the POST body only, and
  // the server exchanges it for an opaque, short-lived voice_profile_id before
  // any WebSocket URL is minted — so it never reaches browser history, access
  // logs, or the in-app diagnostics buffer.
  if (isGeminiClonedVoice(settings.voice) && settings.engine === "cascade") {
    if (!supportsGeminiClone(settings.ttsModel)) {
      throw new Error(
        "Gemini cloned voices require an AI Studio gemini-3.8-flash-lite-tts or gemini-3.8-flash-tts model (not supported on Vertex AI).",
      );
    }
  }
  if (isLiveCustomVoice(settings.voice)) {
    if (settings.engine !== "live") {
      throw new Error("Custom recorded/uploaded voice samples are supported in Gemini 3.8 Live mode.");
    }
    if (!settings.customVoiceAudio?.trim()) {
      throw new Error("Record a 10–20s voice sample or upload a WAV file for your custom voice.");
    }
    body.custom_voice_audio = settings.customVoiceAudio.trim();
  }
  if (isClonedVoice(settings.voice) && settings.engine === "cascade" && settings.ttsModel !== "google-tts") {
    throw new Error("Select Chirp 3 HD to use a cloned voice in Cascade.");
  }
  if (settings.voice === "Custom-Key" && !settings.customVoiceKey?.trim()) {
    throw new Error("Enter your voice cloning key or select another voice.");
  }
  if (settings.voice === "Custom-Key" && settings.customVoiceKey?.trim()) {
    body.custom_voice_key = settings.customVoiceKey.trim();
  }
  // NOTE: thinking_level intentionally travels only in the query string (see
  // buildConnectUrl). The backend appends body fields onto that same query, so
  // repeating it here would duplicate the parameter.
  return { url: buildConnectUrl(settings), body };
}

export function validateSocketUrl(value: unknown, backendUrl: string = getDefaultBackendUrl()): string {
  if (typeof value !== "string") throw new Error("The server did not return a ws_url.");
  const socket = new URL(value);
  const targetUrl = backendUrl?.trim() || getDefaultBackendUrl();
  const backend = new URL(targetUrl);
  if (!["ws:", "wss:"].includes(socket.protocol) || socket.username || socket.password) throw new Error("The server returned an invalid WebSocket URL.");
  
  if (typeof window !== "undefined") {
    const isLoopback = (host: string) => host === "localhost" || host === "127.0.0.1";
    const isLocalSocket = isLoopback(socket.hostname);
    const isLocalPage = isLoopback(window.location.hostname);

    // If the server returned 127.0.0.1/localhost (due to internal reverse proxying),
    // but the client is viewing the page through a remote hostname or Cloudtop web proxy,
    // route WebSocket traffic through the active page host (which reverse-proxies /ws).
    if (isLocalSocket && !isLocalPage) {
      socket.protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
      // Assign hostname and port separately: setting `host` to a portless value
      // leaves any existing port in place, which would carry the backend's
      // :7860 onto the proxy host and break the upgrade.
      socket.hostname = window.location.hostname;
      socket.port = window.location.port;
    } else {
      // Any other destination must live on the configured backend or the page
      // currently being viewed. Without this, a spoofed /connect response could
      // redirect the microphone stream to an attacker-controlled host.
      //
      // Compare hostnames, not host:port: the page and the WebSocket routinely
      // sit on different ports of the same machine (Vite on :5173 proxying to
      // the backend on :7860), and loopback is spelled both "localhost" and
      // "127.0.0.1" interchangeably.
      const sameAsPage = socket.hostname === window.location.hostname;
      const sameAsBackend = socket.hostname === backend.hostname;
      const bothLoopback = isLocalSocket && isLocalPage;
      if (!sameAsPage && !sameAsBackend && !bothLoopback) {
        throw new Error("The WebSocket address must match your configured server host.");
      }
      if (window.location.protocol === "https:" && socket.protocol === "ws:") {
        socket.protocol = "wss:";
      }
    }
  } else {
    const isLocal = (h: string) => h === "localhost" || h === "127.0.0.1";
    const hostsMatch = socket.host === backend.host || (isLocal(socket.hostname) && isLocal(backend.hostname) && (socket.port === backend.port || (!socket.port && !backend.port)));
    if (!hostsMatch) throw new Error("The WebSocket address must match your configured server host.");
    if (backend.protocol === "https:" && socket.protocol !== "wss:") throw new Error("An HTTPS server must return a secure wss:// address.");
  }
  return socket.href;
}
