import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
} from "react";
import { GlassButton, GlassTabs } from "@/components/liquid-glass";
import { useVoiceSession } from "@/hooks/use-voice-session";
import { getPersonaUiAccent } from "@/lib/call-console";
import { preloadPipecatModules } from "@/lib/pipecat-session";
import {
  buildVisitsUrl,
  fallbackHeadline,
  getDefaultBackendUrl,
  newSessionId,
} from "@/lib/voice-session";
import ObservabilityDrawer from "./observability-drawer";
import AmbientBackdrop from "./studio/ambient-backdrop";
import CallDock from "./studio/call-dock";
import CastRail from "./studio/cast-rail";
import {
  BrandWaveIcon,
  CloseIcon,
  ConsoleActivityIcon,
  PhoneCallIcon,
  SlidersIcon,
  SparklesIcon,
} from "./studio/console-icons";
import ContextCompressionToast from "./studio/context-compression-toast";
import LiveCallStage from "./studio/live-call-stage";
import PreCallCard from "./studio/pre-call-card";
import SettingsDialog from "./studio/settings-dialog";
import ToolInjectionToast from "./studio/tool-injection-toast";
import VobizCallDialog from "./studio/vobiz-call-dialog";
import WhatsNewModal, {
  persistWhatsNewDismissed,
  readWhatsNewDismissed,
} from "./studio/whats-new-modal";
import "./voice-studio.css";
import "./liquid-glass-theme.css";

const PAGE_LOAD_VISIT_ID = newSessionId();

interface FlashNotice {
  readonly text: string;
  readonly tone: "info" | "warn";
}

function formatElapsed(sec: number): string {
  const safe = Math.max(0, Math.floor(sec));
  const mm = String(Math.floor(safe / 60)).padStart(2, "0");
  const ss = String(safe % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

/** Root Voice Studio Call Console shell. */
export default function VoiceStudio({ sourceDownload = false }: { sourceDownload?: boolean }) {
  const studio = useVoiceSession();
  const [consoleOpen, setConsoleOpen] = useState(false);
  const [vobizOpen, setVobizOpen] = useState(false);
  const [whatsNewOpen, setWhatsNewOpen] = useState<boolean>(() => !readWhatsNewDismissed());
  const [visitCount, setVisitCount] = useState<number | null>(null);
  const [flash, setFlash] = useState<FlashNotice | null>(null);
  const [isMobileViewport, setIsMobileViewport] = useState<boolean>(() =>
    typeof window === "undefined" ? false : window.matchMedia("(max-width: 900px)").matches,
  );
  const mainColRef = useRef<HTMLDivElement | null>(null);
  const flashTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const {
    active,
    phase,
    error,
    persona,
    settings,
    messages,
    elapsed,
    turnCount,
    tokenCount,
    tokenSplit,
    sessionCostUSD,
    sessionCostBounds,
    cascadeCost,
    interruptCount,
    settingsOpen,
    setSettingsOpen,
    setError,
    voiceFallbackNotice,
    setVoiceFallbackNotice,
    choosePersona,
    chooseEngine,
    endSession,
    startBackend,
    resetToSetup,
  } = studio;

  const triggerFlash = useCallback((text: string, tone: "info" | "warn" = "warn", ms = 2000) => {
    if (flashTimerRef.current) clearTimeout(flashTimerRef.current);
    setFlash({ text, tone });
    flashTimerRef.current = setTimeout(() => {
      setFlash(null);
      flashTimerRef.current = null;
    }, ms);
  }, []);

  useEffect(() => {
    return () => {
      if (flashTimerRef.current) clearTimeout(flashTimerRef.current);
    };
  }, []);

  // Sync dynamic --persona CSS custom property and body.is-live class.
  const personaAccent = getPersonaUiAccent(persona.id);
  const showLiveStage = active || messages.length > 0;
  const isPostCall = !active && messages.length > 0;

  useEffect(() => {
    document.documentElement.style.setProperty("--persona", personaAccent);
  }, [personaAccent]);

  useEffect(() => {
    document.body.classList.toggle("is-live", active);
    return () => {
      document.body.classList.remove("is-live");
    };
  }, [active]);

  // Preload Pipecat WebSocket SDK chunks during idle time so first Start Call is instant.
  useEffect(() => {
    const win = window as Window & {
      requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
      cancelIdleCallback?: (id: number) => void;
    };
    const trigger = () => {
      void preloadPipecatModules().catch(() => {});
    };
    if (typeof win.requestIdleCallback === "function") {
      const id = win.requestIdleCallback(trigger, { timeout: 1500 });
      return () => {
        win.cancelIdleCallback?.(id);
      };
    }
    const timer = window.setTimeout(trigger, 300);
    return () => window.clearTimeout(timer);
  }, []);

  // Track responsive <=900px breakpoint for Session console sheet behavior.
  useEffect(() => {
    const mq = window.matchMedia("(max-width: 900px)");
    const sync = () => setIsMobileViewport(mq.matches);
    sync();
    mq.addEventListener("change", sync);
    return () => mq.removeEventListener("change", sync);
  }, []);

  const closeWhatsNew = useCallback(() => {
    persistWhatsNewDismissed();
    setWhatsNewOpen(false);
    requestAnimationFrame(() => document.getElementById("btn-whats-new")?.focus());
  }, []);

  const closeVobiz = useCallback(() => {
    setVobizOpen(false);
    requestAnimationFrame(() => document.getElementById("btn-vobiz-call")?.focus());
  }, []);

  // Manage background inert state & Escape / Tab focus trap for modal layers.
  const mobileConsoleModal =
    consoleOpen && isMobileViewport && !settingsOpen && !whatsNewOpen && !vobizOpen;
  useEffect(() => {
    const mainEl = mainColRef.current;
    if (mainEl) {
      (mainEl as HTMLDivElement & { inert?: boolean }).inert =
        whatsNewOpen || settingsOpen || vobizOpen || mobileConsoleModal;
    }
  }, [whatsNewOpen, settingsOpen, vobizOpen, mobileConsoleModal]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (vobizOpen) {
          e.preventDefault();
          closeVobiz();
          return;
        }
        if (whatsNewOpen) {
          e.preventDefault();
          closeWhatsNew();
          return;
        }
        if (settingsOpen) {
          setSettingsOpen(false);
          requestAnimationFrame(() => document.getElementById("btn-settings")?.focus());
          return;
        }
        if (consoleOpen) {
          setConsoleOpen(false);
          requestAnimationFrame(() => document.getElementById("btn-console")?.focus());
        }
        return;
      }

      if (e.key === "Tab") {
        const modalRoot = vobizOpen
          ? document.getElementById("vobiz-call-dialog")
          : whatsNewOpen
            ? document.getElementById("whats-new-dialog")
            : settingsOpen
              ? document.getElementById("settings-dialog")
              : mobileConsoleModal
                ? document.getElementById("console-rail")
                : null;
        if (!modalRoot) return;
        const focusables = Array.from(
          modalRoot.querySelectorAll<HTMLElement>(
            'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, a[href], [tabindex="0"]',
          ),
        ).filter((el) => el.offsetParent !== null);
        if (focusables.length === 0) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const activeEl = document.activeElement;
        if (!activeEl || !modalRoot.contains(activeEl) || activeEl === modalRoot) {
          e.preventDefault();
          (e.shiftKey ? last : first).focus();
        } else if (e.shiftKey && activeEl === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && activeEl === last) {
          e.preventDefault();
          first.focus();
        }
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [
    closeVobiz,
    closeWhatsNew,
    consoleOpen,
    mobileConsoleModal,
    setSettingsOpen,
    settingsOpen,
    vobizOpen,
    whatsNewOpen,
  ]);

  // Record studio visit non-blockingly.
  useEffect(() => {
    let cancelled = false;
    const targetBackend = settings.backendUrl?.trim() || getDefaultBackendUrl();
    let url: string;
    try {
      url = buildVisitsUrl(targetBackend);
    } catch {
      return;
    }
    fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ page_load_id: PAGE_LOAD_VISIT_ID }),
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((data: { visits?: unknown } | null) => {
        if (!cancelled && data && typeof data.visits === "number") {
          setVisitCount(data.visits);
        }
      })
      .catch(() => {
        // Non-blocking telemetry.
      });
    return () => {
      cancelled = true;
    };
  }, [settings.backendUrl]);

  const isCascade = settings.engine === "cascade";
  const showAvatarCompatBanner = Boolean(settings.avatarEnabled) && isCascade;

  const handleEngineClick = (target: "live" | "cascade") => {
    if (target === settings.engine) return;
    if (active) {
      triggerFlash("End call first", "warn", 2200);
      return;
    }
    if (flashTimerRef.current) {
      clearTimeout(flashTimerRef.current);
      flashTimerRef.current = null;
    }
    setFlash(null);
    chooseEngine(target);
  };

  const handleSwitchToLiveForAvatar = async () => {
    if (active) {
      await endSession();
      chooseEngine("live");
      await startBackend("live");
      triggerFlash("Switched to Gemini Live", "info", 1600);
    } else {
      chooseEngine("live");
    }
  };

  const sessionChipText = flash
    ? flash.text
    : phase === "connecting"
      ? "Connecting..."
      : active
        ? `Live · ${formatElapsed(elapsed)}`
        : messages.length > 0
          ? `Ended · ${turnCount} ${turnCount === 1 ? "turn" : "turns"}`
          : "Ready";

  const sessionChipTone = flash
    ? flash.tone === "info"
      ? "is-info"
      : "is-warn"
    : active
      ? "is-live"
      : "";

  return (
    <>
      <div
        className={`app ${consoleOpen ? "has-console" : ""} ${active ? "is-in-call" : ""} ${isPostCall ? "is-post-call" : ""}`}
        id="app"
        style={{ "--persona": personaAccent } as CSSProperties}
      >
        <AmbientBackdrop personaAccent={personaAccent} isLiveCall={active} />
        <div ref={mainColRef} className="main-col" id="main-col">
          <header className="topbar">
            <a
              href="/"
              className="brand"
              aria-label="Voice Studio home"
              onClick={(e) => {
                if (active) {
                  e.preventDefault();
                  triggerFlash("End call first", "warn", 2200);
                } else if (messages.length > 0) {
                  e.preventDefault();
                  resetToSetup();
                }
              }}
            >
              <span className="brand-mark" aria-hidden="true">
                <BrandWaveIcon />
              </span>
              <span className="brand-name">Voice Studio</span>
            </a>

            <div className="topbar-engine-tabs">
              <GlassTabs<"live" | "cascade">
                aria-label="Voice engine"
                size="md"
                value={settings.engine}
                onValueChange={(next) => handleEngineClick(next)}
                highlightClassName="bg-[#38bdf8]/22 border border-[#38bdf8]/45"
                className="glass-engine-tabs"
                options={[
                  { value: "live", label: "Gemini Live" },
                  { value: "cascade", label: "Cascade STT · TTS" },
                ]}
              />
            </div>

            <div className="topbar-right">
              <span
                className={`session-chip ${sessionChipTone}`}
                id="session-chip"
                role="status"
                aria-live="polite"
              >
                <span className="dot" aria-hidden="true" />
                <span id="session-chip-text">{sessionChipText}</span>
              </span>

              {sourceDownload && (
                <GlassButton asChild size="sm" pull={false} className="topbar-glass-btn">
                  <a href="/voice-studio-source.zip" download>
                    <span className="btn-text">Source</span>
                  </a>
                </GlassButton>
              )}

              <GlassButton
                id="btn-vobiz-call"
                size="sm"
                pull={false}
                material={vobizOpen ? "tinted" : "clear"}
                icon={<PhoneCallIcon size={14} />}
                iconPosition="start"
                aria-label="Call Phone"
                title="Call Indian phone via Vobiz.ai"
                aria-haspopup="dialog"
                aria-expanded={vobizOpen}
                aria-controls="vobiz-call-dialog"
                className={`topbar-glass-btn topbar-vobiz-btn ${vobizOpen ? "bg-[#38bdf8]/25 text-[#7dd3fc]" : ""}`}
                onClick={() => setVobizOpen(true)}
              >
                <span className="btn-text">Call Phone</span>
              </GlassButton>

              <GlassButton
                id="btn-whats-new"
                size="sm"
                pull={false}
                icon={<SparklesIcon size={14} />}
                iconPosition="start"
                aria-label="What's new"
                title="What's new in this demo"
                aria-haspopup="dialog"
                aria-expanded={whatsNewOpen}
                aria-controls="whats-new-dialog"
                className="topbar-glass-btn"
                onClick={() => setWhatsNewOpen(true)}
              >
                <span className="btn-text">What&apos;s new</span>
              </GlassButton>

              <GlassButton
                id="btn-console"
                size="sm"
                pull={false}
                material={consoleOpen ? "tinted" : "clear"}
                icon={<ConsoleActivityIcon size={14} />}
                iconPosition="start"
                aria-label="Observability"
                title="Observability"
                aria-expanded={consoleOpen}
                aria-controls="console-rail"
                className={`topbar-glass-btn ${consoleOpen ? "bg-[#38bdf8]/25 text-[#7dd3fc]" : ""}`}
                onClick={() => {
                  const next = !consoleOpen;
                  setConsoleOpen(next);
                  if (next) {
                    requestAnimationFrame(() =>
                      document.getElementById("btn-close-console")?.focus(),
                    );
                  }
                }}
              >
                <span className="btn-text">Observability</span>
              </GlassButton>

              <GlassButton
                id="btn-settings"
                size="sm"
                pull={false}
                material={settingsOpen ? "tinted" : "clear"}
                icon={<SlidersIcon size={14} />}
                iconPosition="start"
                aria-label="Settings"
                title="Session configuration"
                aria-expanded={settingsOpen}
                aria-haspopup="dialog"
                aria-controls="settings-dialog"
                className={`topbar-glass-btn ${settingsOpen ? "bg-[#38bdf8]/25 text-[#7dd3fc]" : ""}`}
                onClick={() => setSettingsOpen(!settingsOpen)}
              >
                <span className="btn-text">Settings</span>
              </GlassButton>
            </div>
          </header>

          <CastRail
            selectedPersonaId={settings.personaId}
            active={active}
            onSelectPersona={choosePersona}
            onLockedAttempt={() => triggerFlash("End call to switch persona", "warn", 2000)}
          />

          <main className="stage scroll-area" id="stage">
            {showLiveStage ? (
              <LiveCallStage
                studio={studio}
                onOpenObservability={() => setConsoleOpen(true)}
              />
            ) : (
              <PreCallCard
                studio={studio}
                onOpenVobiz={() => setVobizOpen(true)}
              />
            )}
          </main>

          {showAvatarCompatBanner && (
            <div className="compat-banner" id="compat-banner" role="status">
              <span>
                3.8 Avatar requires the native Gemini Live engine. Cascade runs audio-only with
                Chirp 3 HD or Gemini 3.8 TTS.
              </span>
              <button
                type="button"
                className="ghost-btn warn"
                id="btn-switch-to-live"
                onClick={() => void handleSwitchToLiveForAvatar()}
              >
                {active ? "Restart with Gemini Live" : "Switch to Gemini Live"}
              </button>
            </div>
          )}

          {voiceFallbackNotice && (
            <div className="compat-banner" role="status">
              <span>
                <strong>
                  {fallbackHeadline("voice", voiceFallbackNotice.fallbackVoice, voiceFallbackNotice.code)}
                </strong>
                {": "}
                {voiceFallbackNotice.reason}
              </span>
              <button
                type="button"
                className="ghost-btn"
                aria-label="Dismiss voice fallback notice"
                onClick={() => setVoiceFallbackNotice(null)}
              >
                <CloseIcon />
              </button>
            </div>
          )}

          {error && (
            <div className="compat-banner is-error" role="alert">
              <span>{error}</span>
              <button
                type="button"
                className="ghost-btn"
                aria-label="Dismiss error"
                onClick={() => setError("")}
              >
                <CloseIcon />
              </button>
            </div>
          )}

          <CallDock
            studio={studio}
            consoleOpen={consoleOpen}
            onAvatarCompatNotice={() =>
              triggerFlash("3.8 Avatar runs on Gemini Live", "warn", 2200)
            }
            onAvatarLockedNotice={() =>
              triggerFlash("End call or use Settings to toggle Avatar", "warn", 2200)
            }
          />
        </div>

        <ObservabilityDrawer
          open={consoleOpen}
          onClose={() => {
            setConsoleOpen(false);
            requestAnimationFrame(() => document.getElementById("btn-console")?.focus());
          }}
          backendUrl={settings.backendUrl?.trim() || getDefaultBackendUrl()}
          engine={settings.engine}
          active={active}
          isMobileModal={mobileConsoleModal}
          inert={whatsNewOpen || settingsOpen || vobizOpen}
          persona={persona}
          settings={settings}
          messages={messages}
          sessionId={settings.sessionId}
          sessionTurnCount={turnCount}
          sessionTokens={tokenCount}
          sessionTokenSplit={tokenSplit}
          sessionCost={
            settings.engine === "cascade" ? Number(cascadeCost?.known_usd ?? 0) : sessionCostUSD
          }
          sessionCostBounds={sessionCostBounds}
          cascadeCost={cascadeCost}
          sessionInterrupts={interruptCount}
          visitCount={visitCount}
          liveEmotion={studio.liveEmotion}
          emotionStats={studio.emotionStats}
          gateStats={studio.gateStats}
          noiseLaneStatus={studio.noiseLaneStatus}
          subscribeNoiseLaneRms={studio.subscribeNoiseLaneRms}
          getNoiseLaneRmsSnapshot={studio.getNoiseLaneRmsSnapshot}
          muted={studio.muted}
        />
      </div>

      <SettingsDialog studio={studio} />

      <VobizCallDialog
        open={vobizOpen}
        onClose={closeVobiz}
        studio={studio}
      />

      <ContextCompressionToast
        event={studio.compressionEvent}
        onDismiss={studio.dismissCompressionToast}
      />

      <ToolInjectionToast
        event={studio.toolInjection}
        onDismiss={studio.dismissToolInjection}
      />

      <WhatsNewModal
        open={whatsNewOpen}
        onClose={closeWhatsNew}
      />
    </>
  );
}
