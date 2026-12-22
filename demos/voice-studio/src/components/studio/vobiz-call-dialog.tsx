import { useCallback, useEffect, useRef, useState } from "react";
import { GlassButton, GlassCard } from "@/components/liquid-glass";
import { GlassInput } from "@/components/liquid-glass/glass-input";
import type { VoiceStudio } from "@/hooks/use-voice-session";
import { formatVoiceShortLabel } from "@/lib/call-console";
import {
  DEFAULT_VOBIZ_SIGNUP_URL,
  buildVobizCallUrl,
  buildVobizSessionUrl,
  buildVobizStatusUrl,
  formatIndianPhoneDisplay,
  formatVobizStatusLabel,
  isTerminalVobizStatus,
  mapNoiseLaneToVobiz,
  normalizeIndianPhoneInput,
  parseVobizCallSession,
  parseVobizStatus,
  vobizNoiseLaneLabel,
  type VobizCallRequest,
  type VobizCallSession,
  type VobizStatusResponse,
} from "@/lib/vobiz-telephony";
import { resolveNoiseLane, supportsGemini38LibraryVoices } from "@/lib/voice-session";
import {
  CloseIcon,
  ExternalLinkIcon,
  PhoneCallIcon,
  PhoneEndIcon,
  RefreshIcon,
  SlidersIcon,
} from "./console-icons";
import { OBSIDIAN_MODAL_OPTICS } from "./glass-optics";

interface VobizCallDialogProps {
  readonly open: boolean;
  readonly onClose: () => void;
  readonly studio: VoiceStudio;
}

const FAST_POLL_INTERVAL_MS = 600;
const CONNECTED_POLL_INTERVAL_MS = 2000;
const MAX_POLL_ATTEMPTS = 240;
const DIAL_PIN_STORAGE_KEY = "voice_studio_vobiz_dial_pin";

function formatElapsed(sec: number): string {
  const safe = Math.max(0, Math.floor(sec));
  const mm = String(Math.floor(safe / 60)).padStart(2, "0");
  const ss = String(safe % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

function callStepIndex(status: string): 0 | 1 | 2 {
  const norm = status.trim().toLowerCase();
  if (isTerminalVobizStatus(norm)) return 2;
  if (norm === "connected" || norm === "in_progress" || norm === "answered") return 1;
  return 0;
}

/** Liquid Glass outbound telephony dialog for India PSTN calls via Vobiz.ai. */
export default function VobizCallDialog({ open, onClose, studio }: VobizCallDialogProps) {
  const { persona, settings } = studio;
  const [statusLoading, setStatusLoading] = useState(false);
  const [statusData, setStatusData] = useState<VobizStatusResponse | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);

  const [phoneInput, setPhoneInput] = useState("+91 ");
  const [callerName, setCallerName] = useState("");
  const [dialPin, setDialPin] = useState(() => {
    try {
      return window.sessionStorage.getItem(DIAL_PIN_STORAGE_KEY) || "";
    } catch {
      return "";
    }
  });
  const [inputError, setInputError] = useState<string | null>(null);

  const [dialing, setDialing] = useState(false);
  const [hangingUp, setHangingUp] = useState(false);
  const [callError, setCallError] = useState<string | null>(null);
  const [activeCall, setActiveCall] = useState<VobizCallSession | null>(null);
  const [elapsedSec, setElapsedSec] = useState(0);

  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const pollTimerRef = useRef<number | null>(null);
  const elapsedTimerRef = useRef<number | null>(null);

  const isCascade = settings.engine === "cascade";
  const engineLabel = isCascade ? "Cascade STT · TTS" : "Gemini Live";
  const noiseLaneMode = resolveNoiseLane(settings);
  const vobizNoiseLane = mapNoiseLaneToVobiz(noiseLaneMode);
  const audioLaneLabel = vobizNoiseLaneLabel(vobizNoiseLane);
  const activeModel = isCascade ? settings.llmModel : settings.model;

  const stopPolling = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const stopElapsedTimer = useCallback(() => {
    if (elapsedTimerRef.current !== null) {
      window.clearInterval(elapsedTimerRef.current);
      elapsedTimerRef.current = null;
    }
  }, []);

  const fetchStatus = useCallback(async () => {
    setStatusLoading(true);
    setStatusError(null);
    try {
      const url = buildVobizStatusUrl(settings.backendUrl);
      const res = await fetch(url);
      if (!res.ok) {
        throw new Error(`Status endpoint returned HTTP ${res.status}`);
      }
      const raw = (await res.json()) as unknown;
      const parsed = parseVobizStatus(raw);
      if (!parsed) {
        throw new Error("Unexpected response from /api/telephony/vobiz/status");
      }
      setStatusData(parsed);
    } catch (err) {
      setStatusData(null);
      setStatusError(
        err instanceof Error ? err.message : "Could not reach Vobiz telephony status endpoint.",
      );
    } finally {
      setStatusLoading(false);
    }
  }, [settings.backendUrl]);

  useEffect(() => {
    if (!open) {
      stopPolling();
      stopElapsedTimer();
      return;
    }
    void fetchStatus();
    const raf = requestAnimationFrame(() => closeBtnRef.current?.focus({ preventScroll: true }));
    return () => {
      cancelAnimationFrame(raf);
      stopPolling();
      stopElapsedTimer();
    };
  }, [fetchStatus, open, stopElapsedTimer, stopPolling]);

  // Poll active call status adaptively (600ms while ringing/answered, 2s once connected)
  // until terminal state or hard poll ceiling, guarding against stale in-flight responses.
  useEffect(() => {
    stopPolling();
    if (!open || !activeCall?.session_id || isTerminalVobizStatus(activeCall.status)) {
      return;
    }
    const sessionId = activeCall.session_id;
    let cancelled = false;
    let inFlight = false;
    let attempts = 0;
    const abortController = new AbortController();

    const poll = async () => {
      if (cancelled || inFlight) return;
      inFlight = true;
      attempts += 1;
      if (attempts > MAX_POLL_ATTEMPTS) {
        inFlight = false;
        stopPolling();
        setActiveCall((prev) =>
          prev && !isTerminalVobizStatus(prev.status)
            ? { ...prev, status: "ended", error: "Call status polling timed out." }
            : prev,
        );
        return;
      }
      try {
        const url = buildVobizSessionUrl(sessionId, settings.backendUrl);
        const headers: Record<string, string> = {};
        if (dialPin.trim()) headers["X-Vobiz-Pin"] = dialPin.trim();
        const res = await fetch(url, { headers, signal: abortController.signal });
        if (cancelled) return;
        if (!res.ok) {
          if (res.status === 404) {
            setActiveCall((prev) => (prev ? { ...prev, status: "ended" } : prev));
            stopPolling();
          }
          return;
        }
        const parsed = parseVobizCallSession((await res.json()) as unknown);
        if (cancelled || !parsed) return;
        setActiveCall((prev) => {
          // Never let a stale in-flight poll resurrect a locally ended/failed session.
          if (prev && prev.session_id === sessionId && isTerminalVobizStatus(prev.status)) {
            return prev;
          }
          return {
            ...(prev ?? parsed),
            ...parsed,
            session_id: parsed.session_id || sessionId,
          };
        });
        if (isTerminalVobizStatus(parsed.status)) {
          stopPolling();
        }
      } catch {
        // Keep polling across transient network hiccups or abort on cleanup.
      } finally {
        inFlight = false;
      }
    };
    const pollIntervalMs =
      activeCall.status.trim().toLowerCase() === "connected"
        ? CONNECTED_POLL_INTERVAL_MS
        : FAST_POLL_INTERVAL_MS;
    pollTimerRef.current = window.setInterval(() => {
      void poll();
    }, pollIntervalMs);
    return () => {
      cancelled = true;
      abortController.abort();
      stopPolling();
    };
  }, [activeCall?.session_id, activeCall?.status, dialPin, open, settings.backendUrl, stopPolling]);

  // Track live call duration while connected (narrow deps so polls do not reset the 1s interval).
  useEffect(() => {
    stopElapsedTimer();
    const status = activeCall?.status?.trim().toLowerCase();
    if (!open || !activeCall?.session_id || !status) return;
    if (status === "connected" || status === "in_progress" || status === "answered") {
      elapsedTimerRef.current = window.setInterval(() => {
        setElapsedSec((s) => s + 1);
      }, 1000);
    }
    return stopElapsedTimer;
  }, [activeCall?.session_id, activeCall?.status, open, stopElapsedTimer]);

  const handleDial = async () => {
    setCallError(null);
    const check = normalizeIndianPhoneInput(phoneInput);
    if (!check.valid) {
      setInputError(check.error);
      return;
    }
    setInputError(null);
    setPhoneInput(check.display);
    setDialing(true);
    setElapsedSec(0);

    const payload: VobizCallRequest = {
      to: check.normalized,
      persona: settings.personaId,
      tone: settings.tone,
      language: settings.language,
      engine: settings.engine,
      model: activeModel,
      voice: settings.voice,
      ...(isCascade
        ? {
            stt_model: settings.sttModel,
            tts_model: settings.ttsModel,
            ...(supportsGemini38LibraryVoices(settings.ttsModel)
              ? { expressive: settings.ttsExpressive ?? true }
              : {}),
          }
        : { expressive: settings.liveExpressive ?? true }),
      ambient_sound: settings.ambientSound ?? "office",
      ambient_volume: settings.ambientVolume ?? 0.1,
      ambient_typing_on_tools: settings.ambientTypingOnTools ?? true,
      noise_lane: vobizNoiseLane,
      denoiser: settings.denoiser ?? "auto",
      ...(callerName.trim() ? { caller_name: callerName.trim() } : {}),
    };

    try {
      const url = buildVobizCallUrl(settings.backendUrl);
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      if (dialPin.trim()) {
        headers["X-Vobiz-Pin"] = dialPin.trim();
        try {
          window.sessionStorage.setItem(DIAL_PIN_STORAGE_KEY, dialPin.trim());
        } catch {
          // Ignore private-mode storage restrictions.
        }
      }
      const res = await fetch(url, {
        method: "POST",
        headers,
        body: JSON.stringify(payload),
      });
      const body = (await res.json().catch(() => null)) as Record<string, unknown> | null;
      if (!res.ok) {
        const msg =
          (typeof body?.error === "string" && body.error) ||
          (typeof body?.detail === "string" && body.detail) ||
          `Failed to initiate call (HTTP ${res.status})`;
        if (res.status === 503 && body) {
          const missing = Array.isArray(body.missing)
            ? body.missing.filter((v): v is string => typeof v === "string")
            : [];
          if (missing.length > 0) {
            setStatusData((prev) => ({
              configured: false,
              ready_for_outbound: false,
              dial_pin_required: prev?.dial_pin_required ?? false,
              allowed_prefixes: prev?.allowed_prefixes ?? ["+91"],
              max_concurrent_calls: prev?.max_concurrent_calls ?? 3,
              from_number: prev?.from_number ?? "",
              public_base_url: prev?.public_base_url ?? "",
              missing,
              audio_format: prev?.audio_format ?? {
                inbound: "audio/x-l16;rate=16000",
                outbound: "audio/x-l16;rate=24000",
                fallback: "audio/x-mulaw;rate=8000",
              },
              active_calls: prev?.active_calls ?? 0,
              signup_url:
                typeof body.signup_url === "string" ? body.signup_url : DEFAULT_VOBIZ_SIGNUP_URL,
            }));
          }
        }
        setCallError(msg);
        return;
      }

      const parsed = parseVobizCallSession(body);
      if (!parsed) {
        setCallError("Call started but server returned an unexpected payload.");
        return;
      }
      setActiveCall(parsed);
    } catch (err) {
      setCallError(err instanceof Error ? err.message : "Network error while starting Vobiz call.");
    } finally {
      setDialing(false);
    }
  };

  const handleHangUp = async () => {
    if (!activeCall?.session_id) return;
    setHangingUp(true);
    setCallError(null);
    try {
      const url = buildVobizSessionUrl(activeCall.session_id, settings.backendUrl);
      const headers: Record<string, string> = {};
      if (dialPin.trim()) headers["X-Vobiz-Pin"] = dialPin.trim();
      const res = await fetch(url, { method: "DELETE", headers });
      if (!res.ok && res.status !== 404) {
        throw new Error(`Hang up failed (HTTP ${res.status})`);
      }
      stopPolling();
      stopElapsedTimer();
      setActiveCall((prev) => (prev ? { ...prev, status: "ended" } : prev));
    } catch (err) {
      setCallError(err instanceof Error ? err.message : "Unable to hang up call.");
    } finally {
      setHangingUp(false);
    }
  };

  if (!open) return null;

  const isReady = Boolean(statusData?.ready_for_outbound);
  const isTerminal = activeCall ? isTerminalVobizStatus(activeCall.status) : false;
  const stepIdx = activeCall ? callStepIndex(activeCall.status) : 0;
  const phonePreview = normalizeIndianPhoneInput(phoneInput);
  const signupUrl = statusData?.signup_url || DEFAULT_VOBIZ_SIGNUP_URL;

  return (
    <div
      className="modal-backdrop vobiz-backdrop"
      id="vobiz-scrim"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <GlassCard
        id="vobiz-call-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="vobiz-dialog-title"
        blur={16}
        tint={0.74}
        optics={OBSIDIAN_MODAL_OPTICS}
        className="vobiz-dialog rounded-[22px]"
      >
        <header className="vobiz-head">
          <div className="vobiz-head-left">
            <span className="vobiz-icon-badge" aria-hidden="true">
              <PhoneCallIcon size={17} />
            </span>
            <div>
              <h2 className="vobiz-title" id="vobiz-dialog-title">
                Call My Phone
              </h2>
              <p className="vobiz-sub">India HD PSTN telephony powered by Vobiz.ai</p>
            </div>
          </div>

          <button
            ref={closeBtnRef}
            type="button"
            className="glass-icon-close"
            id="btn-vobiz-close"
            aria-label="Close Call Phone dialog"
            onClick={onClose}
          >
            <CloseIcon />
          </button>
        </header>

        <div className="vobiz-context-strip" aria-label="Active call configuration">
          <div className="vobiz-persona-chip">
            <span className="vobiz-persona-avatar" aria-hidden="true">
              {persona.portrait ? (
                <img src={persona.portrait} alt="" width={26} height={26} />
              ) : (
                <SlidersIcon size={13} />
              )}
            </span>
            <span className="vobiz-persona-name">
              {persona.id === "custom" ? persona.name : persona.agentName}
            </span>
            <span className="vobiz-persona-voice">{formatVoiceShortLabel(settings.voice)}</span>
          </div>

          <div className="vobiz-pill-group">
            <span className="vobiz-pill is-accent">{engineLabel}</span>
            <span className="vobiz-pill is-live">{audioLaneLabel}</span>
          </div>
        </div>

        <div className="vobiz-body">
          {statusLoading && !statusData && (
            <div className="vobiz-status-card" role="status">
              <span className="vobiz-status-dot is-pulse" aria-hidden="true" />
              <span>Checking Vobiz telephony status…</span>
            </div>
          )}

          {statusError && (
            <div className="vobiz-alert is-error" role="alert">
              <div>
                <strong>Telephony service unavailable</strong>
                <p>{statusError}</p>
              </div>
              <GlassButton size="sm" onClick={() => void fetchStatus()} icon={<RefreshIcon />} iconPosition="start">
                Retry
              </GlassButton>
            </div>
          )}

          {statusData && !isReady && (
            <div className="vobiz-setup-card" data-testid="vobiz-setup-required">
              <div className="vobiz-setup-head">
                <span className="vobiz-status-pill is-warn">Setup required</span>
                <button
                  type="button"
                  className="ghost-btn"
                  onClick={() => void fetchStatus()}
                  disabled={statusLoading}
                >
                  <RefreshIcon />
                  <span>{statusLoading ? "Checking…" : "Refresh"}</span>
                </button>
              </div>

              <p className="vobiz-setup-copy">
                Add the missing Vobiz credentials to <code>server/.env</code> and restart the backend to dial Indian phone numbers directly from Voice Studio.
              </p>

              {statusData.missing.length > 0 && (
                <div className="vobiz-missing-block">
                  <div className="vobiz-missing-label">Missing environment variables</div>
                  <ul className="vobiz-missing-list" aria-label="Missing Vobiz environment variables">
                    {statusData.missing.map((envVar) => (
                      <li key={envVar} className="vobiz-env-chip">
                        {envVar}
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              <div className="vobiz-setup-actions">
                <GlassButton
                  asChild
                  material="tinted"
                  size="md"
                  className="bg-[#38bdf8] text-[#05121d]"
                  icon={<ExternalLinkIcon />}
                  iconPosition="end"
                >
                  <a href={signupUrl} target="_blank" rel="noreferrer">
                    Open Vobiz Console
                  </a>
                </GlassButton>
                <span className="vobiz-audio-spec">
                  HD PCM · 16 kHz in / 24 kHz out
                </span>
              </div>
            </div>
          )}

          {statusData && isReady && (
            <>
              <div className="vobiz-ready-bar">
                <span className="vobiz-status-pill is-live">
                  <span className="vobiz-status-dot is-live" aria-hidden="true" />
                  Ready for India outbound
                </span>
                {statusData.from_number && (
                  <span className="vobiz-caller-id">
                    Caller ID {formatIndianPhoneDisplay(statusData.from_number)}
                  </span>
                )}
              </div>

              {!activeCall ? (
                <form
                  className="vobiz-form"
                  onSubmit={(e) => {
                    e.preventDefault();
                    void handleDial();
                  }}
                >
                  <div className="vobiz-field">
                    <label htmlFor="vobiz-phone-input" className="vobiz-field-label">
                      Indian Phone Number
                    </label>
                    <GlassInput
                      id="vobiz-phone-input"
                      type="tel"
                      inputMode="tel"
                      autoComplete="tel"
                      size="lg"
                      className="w-full"
                      placeholder="+91 98765 43210"
                      value={phoneInput}
                      onValueChange={(val) => {
                        setPhoneInput(val);
                        if (inputError) setInputError(null);
                      }}
                      onBlur={() => {
                        const check = normalizeIndianPhoneInput(phoneInput);
                        if (check.valid) setPhoneInput(check.display);
                      }}
                      disabled={dialing}
                      aria-invalid={Boolean(inputError) || undefined}
                      start={<PhoneCallIcon size={15} />}
                    />
                    <div className="vobiz-field-hint">
                      {phonePreview.valid
                        ? `Normalized E.164: ${phonePreview.normalized}`
                        : "Enter a 10-digit Indian mobile number (auto-prefixes +91) or full E.164."}
                    </div>
                    {inputError && (
                      <p className="vobiz-inline-error" role="alert">
                        {inputError}
                      </p>
                    )}
                  </div>

                  <div className="vobiz-field">
                    <label htmlFor="vobiz-caller-name" className="vobiz-field-label">
                      Caller Name <span className="vobiz-optional">(optional)</span>
                    </label>
                    <GlassInput
                      id="vobiz-caller-name"
                      type="text"
                      size="md"
                      className="w-full"
                      placeholder="e.g. Manish"
                      value={callerName}
                      onValueChange={setCallerName}
                      disabled={dialing}
                    />
                  </div>

                  {statusData.dial_pin_required && (
                    <div className="vobiz-field">
                      <label htmlFor="vobiz-dial-pin" className="vobiz-field-label">
                        Dial Access Code
                      </label>
                      <GlassInput
                        id="vobiz-dial-pin"
                        type="password"
                        autoComplete="off"
                        size="md"
                        className="w-full"
                        placeholder="Enter server dial PIN"
                        value={dialPin}
                        onValueChange={(val) => {
                          setDialPin(val);
                          if (callError) setCallError(null);
                        }}
                        disabled={dialing}
                      />
                    </div>
                  )}

                  {callError && (
                    <div className="vobiz-alert is-error" role="alert">
                      <span>{callError}</span>
                    </div>
                  )}

                  <div className="vobiz-form-actions">
                    <GlassButton size="md" onClick={onClose} disabled={dialing}>
                      Cancel
                    </GlassButton>
                    <GlassButton
                      id="btn-vobiz-dial"
                      type="submit"
                      material="tinted"
                      size="md"
                      className="bg-[#38bdf8] text-[#05121d]"
                      disabled={
                        dialing ||
                        !phonePreview.valid ||
                        (statusData.dial_pin_required && !dialPin.trim())
                      }
                      icon={<PhoneCallIcon />}
                      iconPosition="start"
                    >
                      {dialing ? "Dialing…" : "Call My Phone"}
                    </GlassButton>
                  </div>
                </form>
              ) : (
                <div className="vobiz-live-card" data-testid="vobiz-live-call">
                  <div className="vobiz-live-top">
                    <div>
                      <div className="vobiz-live-number">
                        {formatIndianPhoneDisplay(activeCall.to || phonePreview.normalized)}
                      </div>
                      <div className="vobiz-live-meta">
                        Session {activeCall.session_id.slice(0, 12)}
                        {activeCall.status.toLowerCase() === "connected" ||
                        activeCall.status.toLowerCase() === "in_progress"
                          ? ` · ${formatElapsed(elapsedSec)}`
                          : ""}
                      </div>
                    </div>
                    <span
                      className={`vobiz-status-pill ${
                        isTerminal
                          ? "is-ended"
                          : stepIdx === 1
                            ? "is-live"
                            : "is-warn"
                      }`}
                      data-testid="vobiz-call-status"
                    >
                      <span
                        className={`vobiz-status-dot ${
                          isTerminal ? "" : stepIdx === 1 ? "is-live" : "is-pulse"
                        }`}
                        aria-hidden="true"
                      />
                      {formatVobizStatusLabel(activeCall.status)}
                    </span>
                  </div>

                  <ol className="vobiz-steps" aria-label="Call progress">
                    {["Ringing", "Connected", "Ended"].map((step, i) => {
                      const isDone = i < stepIdx || (i === 2 && isTerminal);
                      const isCurrent = i === stepIdx && !isTerminal;
                      return (
                        <li
                          key={step}
                          className={`vobiz-step${isCurrent ? " is-now" : isDone ? " is-done" : ""}`}
                        >
                          <span className="vobiz-step-dot" aria-hidden="true" />
                          <span>{step}</span>
                        </li>
                      );
                    })}
                  </ol>

                  {(activeCall.error || callError) && (
                    <div className="vobiz-alert is-error" role="alert">
                      <span>{activeCall.error || callError}</span>
                    </div>
                  )}

                  <div className="vobiz-form-actions">
                    {isTerminal ? (
                      <>
                        <GlassButton size="md" onClick={onClose}>
                          Close
                        </GlassButton>
                        <GlassButton
                          id="btn-vobiz-call-again"
                          material="tinted"
                          size="md"
                          className="bg-[#38bdf8] text-[#05121d]"
                          icon={<PhoneCallIcon />}
                          iconPosition="start"
                          onClick={() => {
                            setActiveCall(null);
                            setCallError(null);
                            setElapsedSec(0);
                          }}
                        >
                          Call Again
                        </GlassButton>
                      </>
                    ) : (
                      <GlassButton
                        id="btn-vobiz-hangup"
                        material="tinted"
                        size="md"
                        className="bg-[#f43f5e] text-white"
                        disabled={hangingUp}
                        icon={<PhoneEndIcon />}
                        iconPosition="start"
                        onClick={() => void handleHangUp()}
                      >
                        {hangingUp ? "Hanging up…" : "Hang Up"}
                      </GlassButton>
                    )}
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      </GlassCard>
    </div>
  );
}
