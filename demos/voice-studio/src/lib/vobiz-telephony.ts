import { getDefaultBackendUrl, type NoiseLaneMode } from "./voice-session.ts";

export const DEFAULT_VOBIZ_SIGNUP_URL = "https://console.vobiz.ai/";

export type VobizNoiseLane = "split_lane" | "single_denoised" | "raw";

export interface VobizAudioFormat {
  readonly inbound: string;
  readonly outbound: string;
  readonly fallback: string;
}

export interface VobizStatusResponse {
  readonly configured: boolean;
  readonly ready_for_outbound: boolean;
  readonly dial_pin_required: boolean;
  readonly allowed_prefixes: readonly string[];
  readonly max_concurrent_calls: number;
  readonly from_number: string;
  readonly public_base_url: string;
  readonly missing: readonly string[];
  readonly audio_format: VobizAudioFormat;
  readonly active_calls: number;
  readonly signup_url: string;
}

export interface VobizCallRequest {
  readonly to: string;
  readonly persona: string;
  readonly tone?: string;
  readonly language?: string;
  readonly engine: "live" | "cascade";
  readonly model: string;
  readonly voice: string;
  readonly stt_model?: string;
  readonly tts_model?: string;
  readonly expressive?: boolean;
  readonly ambient_sound?: string;
  readonly ambient_volume?: number;
  readonly ambient_typing_on_tools?: boolean;
  readonly noise_lane: VobizNoiseLane;
  readonly denoiser: string;
  readonly caller_name?: string;
}

export type VobizCallStatus =
  | "initiating"
  | "ringing"
  | "connected"
  | "in_progress"
  | "ended"
  | "completed"
  | "failed"
  | "busy"
  | "no_answer"
  | string;

export interface VobizCallSession {
  readonly session_id: string;
  readonly call_uuid: string;
  readonly status: VobizCallStatus;
  readonly to: string;
  readonly from?: string;
  readonly persona: string;
  readonly engine: string;
  readonly noise_lane: string;
  readonly started_at?: string | null;
  readonly ended_at?: string | null;
  readonly error?: string | null;
}

export interface PhoneNormalizationResult {
  readonly normalized: string;
  readonly display: string;
  readonly valid: boolean;
  readonly error: string | null;
}

const E164_RE = /^\+[1-9]\d{6,14}$/;
const INDIAN_10_RE = /^[6-9]\d{9}$/;
const INDIAN_010_RE = /^0([6-9]\d{9})$/;
const INDIAN_91_RE = /^91([6-9]\d{9})$/;

/** Map Studio NoiseLaneMode (`split` | `inline` | `off`) to Vobiz API `noise_lane`. */
export function mapNoiseLaneToVobiz(mode: NoiseLaneMode): VobizNoiseLane {
  if (mode === "inline") return "single_denoised";
  if (mode === "off") return "raw";
  return "split_lane";
}

/** Human-readable label for the Vobiz audio lane badge. */
export function vobizNoiseLaneLabel(lane: VobizNoiseLane | NoiseLaneMode): string {
  if (lane === "single_denoised" || lane === "inline") return "Single Denoised";
  if (lane === "raw" || lane === "off") return "Raw Mic";
  return "Split-Lane Audio";
}

/** Format an E.164 Indian number (`+919876543210`) as `+91 98765 43210`. */
export function formatIndianPhoneDisplay(normalized: string): string {
  const m = /^\+91(\d{5})(\d{5})$/.exec(normalized);
  if (m) {
    return `+91 ${m[1]} ${m[2]}`;
  }
  return normalized;
}

/**
 * Normalize Indian or international phone input into strict E.164 format.
 * Supports 10-digit Indian mobile numbers (`9876543210` -> `+919876543210`),
 * `0`-prefixed (`09876543210`), `91`-prefixed, and spaced `+91 98765 43210`.
 */
export function normalizeIndianPhoneInput(raw: string): PhoneNormalizationResult {
  const trimmed = raw.trim();
  if (!trimmed) {
    return {
      normalized: "",
      display: "",
      valid: false,
      error: "Enter a 10-digit Indian mobile number or full E.164 number.",
    };
  }

  const compact = trimmed.replace(/[\s().-]+/g, "");
  let candidate = compact;

  if (INDIAN_10_RE.test(compact)) {
    candidate = `+91${compact}`;
  } else if (INDIAN_010_RE.test(compact)) {
    candidate = `+91${compact.slice(1)}`;
  } else if (INDIAN_91_RE.test(compact)) {
    candidate = `+${compact}`;
  }

  if (!E164_RE.test(candidate)) {
    return {
      normalized: candidate,
      display: trimmed,
      valid: false,
      error: "Use a valid Indian number (e.g. +91 98765 43210 or 9876543210) or E.164 format.",
    };
  }

  return {
    normalized: candidate,
    display: formatIndianPhoneDisplay(candidate),
    valid: true,
    error: null,
  };
}

function buildBackendApiUrl(backendUrl: string | undefined, apiPath: string): string {
  const target = (backendUrl?.trim() || getDefaultBackendUrl()).trim();
  const parsed = new URL(target);
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`Unsupported backend URL protocol: ${parsed.protocol}`);
  }
  const basePath = parsed.pathname.replace(/\/$/, "");
  parsed.pathname = `${basePath}${apiPath}`;
  parsed.search = "";
  parsed.hash = "";
  return parsed.href;
}

export function buildVobizStatusUrl(backendUrl?: string): string {
  return buildBackendApiUrl(backendUrl, "/api/telephony/vobiz/status");
}

export function buildVobizCallUrl(backendUrl?: string): string {
  return buildBackendApiUrl(backendUrl, "/api/telephony/vobiz/call");
}

export function buildVobizSessionUrl(sessionId: string, backendUrl?: string): string {
  const safeId = encodeURIComponent(sessionId.trim());
  if (!safeId) {
    throw new Error("Missing Vobiz session id");
  }
  return buildBackendApiUrl(backendUrl, `/api/telephony/vobiz/calls/${safeId}`);
}

export function isTerminalVobizStatus(status: string): boolean {
  const norm = status.trim().toLowerCase();
  return (
    norm === "ended" ||
    norm === "completed" ||
    norm === "failed" ||
    norm === "busy" ||
    norm === "no_answer" ||
    norm === "canceled" ||
    norm === "cancelled"
  );
}

export function formatVobizStatusLabel(status: string): string {
  const norm = status.trim().toLowerCase();
  if (norm === "ringing") return "Ringing";
  if (norm === "connected" || norm === "in_progress" || norm === "answered") return "Connected";
  if (norm === "ended" || norm === "completed") return "Ended";
  if (norm === "failed") return "Failed";
  if (norm === "busy") return "Busy";
  if (norm === "no_answer") return "No Answer";
  if (norm === "initiating" || norm === "queued") return "Dialing";
  return status ? status.charAt(0).toUpperCase() + status.slice(1) : "Unknown";
}

export function parseVobizStatus(payload: unknown): VobizStatusResponse | null {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return null;
  }
  const rec = payload as Record<string, unknown>;
  const rawFormat =
    rec.audio_format && typeof rec.audio_format === "object"
      ? (rec.audio_format as Record<string, unknown>)
      : {};
  const missing = Array.isArray(rec.missing)
    ? rec.missing.filter((v): v is string => typeof v === "string" && v.trim().length > 0)
    : [];
  const signupUrl =
    typeof rec.signup_url === "string" && /^https?:\/\//i.test(rec.signup_url)
      ? rec.signup_url
      : DEFAULT_VOBIZ_SIGNUP_URL;

  const allowedPrefixes = Array.isArray(rec.allowed_prefixes)
    ? rec.allowed_prefixes.filter((v): v is string => typeof v === "string" && v.trim().length > 0)
    : ["+91"];

  return {
    configured: Boolean(rec.configured),
    ready_for_outbound: Boolean(rec.ready_for_outbound),
    dial_pin_required: Boolean(rec.dial_pin_required),
    allowed_prefixes: allowedPrefixes,
    max_concurrent_calls:
      typeof rec.max_concurrent_calls === "number" && Number.isFinite(rec.max_concurrent_calls)
        ? Math.max(1, Math.floor(rec.max_concurrent_calls))
        : 3,
    from_number: typeof rec.from_number === "string" ? rec.from_number : "",
    public_base_url: typeof rec.public_base_url === "string" ? rec.public_base_url : "",
    missing,
    audio_format: {
      inbound:
        typeof rawFormat.inbound === "string" ? rawFormat.inbound : "audio/x-l16;rate=16000",
      outbound:
        typeof rawFormat.outbound === "string" ? rawFormat.outbound : "audio/x-l16;rate=24000",
      fallback:
        typeof rawFormat.fallback === "string" ? rawFormat.fallback : "audio/x-mulaw;rate=8000",
    },
    active_calls:
      typeof rec.active_calls === "number" && Number.isFinite(rec.active_calls)
        ? Math.max(0, Math.floor(rec.active_calls))
        : 0,
    signup_url: signupUrl,
  };
}

export function parseVobizCallSession(payload: unknown): VobizCallSession | null {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return null;
  }
  const rec = payload as Record<string, unknown>;
  const sessionId = typeof rec.session_id === "string" ? rec.session_id : "";
  const status = typeof rec.status === "string" ? rec.status : "";
  if (!sessionId && !status) {
    return null;
  }
  return {
    session_id: sessionId,
    call_uuid: typeof rec.call_uuid === "string" ? rec.call_uuid : "",
    status: status || "ringing",
    to: typeof rec.to === "string" ? rec.to : "",
    from: typeof rec.from === "string" ? rec.from : undefined,
    persona: typeof rec.persona === "string" ? rec.persona : "",
    engine: typeof rec.engine === "string" ? rec.engine : "live",
    noise_lane: typeof rec.noise_lane === "string" ? rec.noise_lane : "split_lane",
    started_at: typeof rec.started_at === "string" ? rec.started_at : null,
    ended_at: typeof rec.ended_at === "string" ? rec.ended_at : null,
    error: typeof rec.error === "string" ? rec.error : null,
  };
}
