import { useEffect, useRef } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { GlassButton, GlassCard } from "@/components/liquid-glass";
import { CloseIcon } from "./console-icons";
import { OBSIDIAN_MODAL_OPTICS } from "./glass-optics";

export const WHATS_NEW_STORAGE_KEY = "voice_studio_whats_new_dismissed_v3";

export interface WhatsNewHighlight {
  readonly id: string;
  readonly title: string;
  readonly summary: string;
  readonly tone: "accent" | "live" | "warn";
}

export interface WhatsNewRelease {
  readonly date: string;
  readonly label: string;
  readonly isLatest?: boolean;
  readonly items: readonly WhatsNewHighlight[];
}

export const WHATS_NEW_TIMELINE: readonly WhatsNewRelease[] = [
  {
    date: "2026-12-22",
    label: "Dec 22, 2026",
    isLatest: true,
    items: [
      {
        id: "expressive-mode",
        title: "Expressive Mode for Gemini Live and Cascade",
        summary:
          "On by default. The voice reacts to the caller's mood with changes in pitch, pace, and loudness, and each persona has its own performance direction.",
        tone: "live",
      },
      {
        id: "faster-call-path",
        title: "Faster call path",
        summary:
          "Calls open with half the session-store round trips, Cascade starts speaking at the first clause of a long sentence, and the server no longer pauses audio for memory cleanup.",
        tone: "accent",
      },
    ],
  },
  {
    date: "2026-12-17",
    label: "Dec 17, 2026",
    items: [
      {
        id: "gemini-live-1",
        title: "Gemini Live 1 (GA) with 95% implicit caching & voice cloning",
        summary:
          "Added models/gemini-live-1 over Pipecat BidiGenerateContent with 95% implicit cache-read discounts ($0.0375 text / $0.15 audio / $0.05 video per 1M), live cache badges in the dock and transcript, and native AI Studio voicekey cloning.",
        tone: "live",
      },
      {
        id: "gemini-live-duplex-1",
        title: "Gemini Live Duplex 1 over direct browser WebRTC",
        summary:
          "Added full-duplex gemini-live-duplex-1 via the Live Interactions API: our server mints an ephemeral, owner-scoped auth token and the browser connects directly over WebRTC RTP with native AEC, live transcripts, server tool dispatch, and per-second duration billing ($0.09/min audio).",
        tone: "accent",
      },
    ],
  },
  {
    date: "2026-12-16",
    label: "Dec 16, 2026",
    items: [
      {
        id: "vertex-bidi-tts",
        title: "Vertex AI Bidi WebSocket TTS (3.8 Flash Lite)",
        summary:
          "Opt-in pre-warmed 2-slot WebSocket pool (1 session per turn) for fast first audio on prebuilt and Voice Library voices, with strict provider separation and no silent fallback to AI Studio.",
        tone: "accent",
      },
      {
        id: "decisions-api-2",
        title: "Gemini Decision 2 & single-pass evaluation",
        summary:
          "Upgraded Caller Emotion Perception and Ignore Background Speech to gemini-decision-2 ($0.10 / 1M input). When both toggles are on, both questions run in a single Decisions API pass.",
        tone: "live",
      },
      {
        id: "tts-runaway-guard",
        title: "TTS runaway-silence guard & greeting cache",
        summary:
          "Real-time 20 ms hold-back guard trims exact-zero silence tails with zero added TTFA, digit weighting for phone numbers, CJK-aware sizing, and hashed short-greeting caching.",
        tone: "accent",
      },
      {
        id: "cascade-defaults",
        title: "Faster Cascade defaults & Vertex clone guard",
        summary:
          "All personas now default to gemini-transcribe-live-1 (STT) and gemini-3.8-flash-lite-tts (TTS). Cloned voices are visibly disabled on Vertex models because current keys are AI Studio project-bound.",
        tone: "warn",
      },
    ],
  },
  {
    date: "2026-12-15",
    label: "Dec 15, 2026",
    items: [
      {
        id: "split-lane-ui",
        title: "Split-Lane Audio denoising & Liquid Glass UI",
        summary:
          "Bundled Apache-2.0 DPDFNet ONNX denoiser with a live RMS waveform and refreshed glassmorphic Voice Studio interface.",
        tone: "live",
      },
      {
        id: "vobiz-telephony",
        title: "India phone calls via Vobiz telephony",
        summary:
          "Place live outbound phone calls directly from Voice Studio with persona voices, ambient room tone, and signed webhook authentication.",
        tone: "accent",
      },
      {
        id: "cloud-run-hardening",
        title: "Cloud Run IAP & session hardening",
        summary:
          "Enforced IAP JWT verification, 10-session concurrency cap, pooled Firestore HTTP, and a 120 s join window for slow first-time microphone prompts.",
        tone: "warn",
      },
    ],
  },
  {
    date: "2026-12-04",
    label: "Dec 4, 2026",
    items: [
      {
        id: "gender-clone-defaults",
        title: "Gender-matched cloned voice defaults",
        summary:
          "Each persona automatically pairs with a matching female or male Gemini 3.8 cloned voice out of the box.",
        tone: "accent",
      },
      {
        id: "cost-ledger",
        title: "Live cost & caching comparison",
        summary:
          "Real-time spend in cents (¢) showing 90%-cached Cascade LLMs versus full-rate Gemini Live.",
        tone: "accent",
      },
    ],
  },
  {
    date: "2026-12-03",
    label: "Dec 3, 2026",
    items: [
      {
        id: "ambient-realism",
        title: "Realistic background noise & typing",
        summary:
          "Subtle 10% office room tone plus live keyboard sounds while the agent checks tools.",
        tone: "accent",
      },
      {
        id: "gemini-4-live",
        title: "Gemini 4 Live (AI Studio)",
        summary:
          "Merged Live voice model with built-in custom voice cloning and natural delivery.",
        tone: "accent",
      },
      {
        id: "skip-stt",
        title: "Skip STT & open-source Gemma 4",
        summary:
          "Send voice straight to the LLM with 90% caching, or run open-weight Gemma 4 inside the Cascade pipeline.",
        tone: "live",
      },
    ],
  },
];

export const WHATS_NEW_HIGHLIGHTS: readonly WhatsNewHighlight[] = WHATS_NEW_TIMELINE.flatMap(
  (release) => release.items,
);

function HighlightIcon({ id }: { readonly id: string }) {
  const common = {
    width: 15,
    height: 15,
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.75,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true,
  };
  switch (id) {
    case "vertex-bidi-tts":
    case "skip-stt":
      return (
        <svg {...common}>
          <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2" />
        </svg>
      );
    case "decisions-api-2":
    case "cloud-run-hardening":
    case "cascade-defaults":
      return (
        <svg {...common}>
          <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />
          <path d="m9 12 2 2 4-4" />
        </svg>
      );
    case "tts-runaway-guard":
    case "ambient-realism":
    case "split-lane-ui":
      return (
        <svg {...common}>
          <path d="M2 10v3M6 6v11M10 3v18M14 8v7M18 5v13M22 10v3" />
        </svg>
      );
    case "vobiz-telephony":
      return (
        <svg {...common}>
          <path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z" />
        </svg>
      );
    case "gemini-4-live":
    case "gender-clone-defaults":
      return (
        <svg {...common}>
          <path d="M12 3l2.2 6.8L21 12l-6.8 2.2L12 21l-2.2-6.8L3 12l6.8-2.2L12 3z" />
        </svg>
      );
    default:
      return (
        <svg {...common}>
          <path d="M3 12h4l2-5 3 10 2-5h7" />
        </svg>
      );
  }
}

export function readWhatsNewDismissed(): boolean {
  try {
    if (typeof window === "undefined" || !window.sessionStorage) return false;
    return window.sessionStorage.getItem(WHATS_NEW_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

export function persistWhatsNewDismissed(): void {
  try {
    if (typeof window !== "undefined" && window.sessionStorage) {
      window.sessionStorage.setItem(WHATS_NEW_STORAGE_KEY, "1");
    }
  } catch {
    // Ignore storage quota or private-mode restrictions.
  }
}

interface WhatsNewModalProps {
  readonly open: boolean;
  readonly onClose: () => void;
}

/** Scrollable reverse-chronological release timeline modal shown when opening Voice Studio. */
export default function WhatsNewModal({ open, onClose }: WhatsNewModalProps) {
  const reduceMotion = useReducedMotion();
  const dialogRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const frame = requestAnimationFrame(() => dialogRef.current?.focus({ preventScroll: true }));
    return () => cancelAnimationFrame(frame);
  }, [open]);

  return (
    <AnimatePresence>
      {open && (
        <motion.div
          className="wn-backdrop"
          id="whats-new-backdrop"
          role="presentation"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: reduceMotion ? 0.01 : 0.2, ease: [0.22, 1, 0.36, 1] }}
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) {
              onClose();
            }
          }}
        >
          <motion.div
            ref={dialogRef as React.RefObject<HTMLDivElement>}
            tabIndex={-1}
            className="wn-dialog-shell"
            id="whats-new-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="whats-new-title"
            aria-describedby="whats-new-subtitle"
            initial={reduceMotion ? { opacity: 0 } : { opacity: 0, scale: 0.95, y: 16 }}
            animate={
              reduceMotion
                ? { opacity: 1 }
                : {
                    opacity: 1,
                    scale: 1,
                    y: 0,
                    transition: { type: "spring", stiffness: 340, damping: 30, mass: 0.85 },
                  }
            }
            exit={
              reduceMotion
                ? { opacity: 0, transition: { duration: 0.01 } }
                : { opacity: 0, scale: 0.97, y: 8, transition: { duration: 0.15, ease: [0.22, 1, 0.36, 1] } }
            }
          >
            <GlassCard
              blur={16}
              tint={0.76}
              optics={OBSIDIAN_MODAL_OPTICS}
              className="wn-dialog rounded-[22px]"
            >
              <header className="wn-head">
                <div className="wn-head-copy">
                  <span className="wn-badge">What&apos;s New</span>
                  <h2 className="wn-title" id="whats-new-title">
                    Voice Studio release timeline
                  </h2>
                  <p className="wn-subtitle" id="whats-new-subtitle">
                    Scroll through recent launches and upgrades, newest first.
                  </p>
                </div>
                <button
                  type="button"
                  className="wn-close-btn"
                  id="btn-close-whats-new"
                  aria-label="Close What's New"
                  onClick={onClose}
                >
                  <CloseIcon />
                </button>
              </header>

              <div className="wn-timeline" role="region" aria-label="Release timeline" tabIndex={0}>
                {WHATS_NEW_TIMELINE.map((release, releaseIdx) => (
                  <section key={release.date} className="wn-release" aria-label={release.label}>
                    <div className="wn-release-head">
                      <span className={`wn-release-dot${release.isLatest ? " is-latest" : ""}`} aria-hidden="true" />
                      <time className="wn-release-date" dateTime={release.date}>
                        {release.label}
                      </time>
                      {release.isLatest && <span className="wn-release-tag">Latest</span>}
                    </div>
                    <ul className="wn-list">
                      {release.items.map((item, idx) => (
                        <motion.li
                          key={item.id}
                          className="wn-row"
                          initial={reduceMotion ? false : { opacity: 0, x: -6 }}
                          animate={{ opacity: 1, x: 0 }}
                          transition={
                            reduceMotion
                              ? { duration: 0.01 }
                              : {
                                  delay: Math.min(0.28, 0.03 + (releaseIdx * 2 + idx) * 0.025),
                                  duration: 0.22,
                                  ease: [0.22, 1, 0.36, 1],
                                }
                          }
                        >
                          <span className={`wn-icon is-${item.tone}`}>
                            <HighlightIcon id={item.id} />
                          </span>
                          <div className="wn-row-copy">
                            <span className="wn-row-title">{item.title}</span>
                            <span className="wn-row-summary">{item.summary}</span>
                          </div>
                        </motion.li>
                      ))}
                    </ul>
                  </section>
                ))}
              </div>

              <footer className="wn-footer">
                <span className="wn-foot-hint">
                  Scroll to browse · Press <kbd className="wn-kbd">Esc</kbd> to close
                </span>
                <GlassButton
                  material="tinted"
                  size="md"
                  pull={false}
                  className="bg-[#38bdf8] text-[#05121d]"
                  id="btn-continue-whats-new"
                  onClick={onClose}
                >
                  Continue to Demo
                </GlassButton>
              </footer>
            </GlassCard>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
