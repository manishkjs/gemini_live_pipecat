import { useEffect, useRef } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { GlassButton, GlassCard } from "@/components/liquid-glass";
import { CloseIcon } from "./console-icons";
import { OBSIDIAN_MODAL_OPTICS } from "./glass-optics";

export const WHATS_NEW_STORAGE_KEY = "voice_studio_whats_new_dismissed_v1";

export interface WhatsNewHighlight {
  readonly id: string;
  readonly title: string;
  readonly summary: string;
  readonly tone: "accent" | "live" | "warn";
}

export const WHATS_NEW_HIGHLIGHTS: readonly WhatsNewHighlight[] = [
  {
    id: "decisions-api",
    title: "Ignores background chatter",
    summary: "Uses Gemini Decisions API so side-talk and noise don't trigger false interruptions.",
    tone: "live",
  },
  {
    id: "ambient-realism",
    title: "Realistic background noise & typing",
    summary: "Subtle 10% office room tone plus live keyboard sounds while the agent checks tools.",
    tone: "accent",
  },
  {
    id: "gemini-4-live",
    title: "Latest Gemini 4 Live model (AI Studio)",
    summary: "Newer merged Live voice model with built-in custom voice cloning and natural delivery.",
    tone: "accent",
  },
  {
    id: "skip-stt",
    title: "Skip STT to cut cost & latency",
    summary: "Sends your voice straight to the LLM with 90% caching — no separate speech-to-text step.",
    tone: "live",
  },
  {
    id: "open-source-gemma",
    title: "Open-source Gemma 4 as the LLM",
    summary: "Run open-weight Gemma 4 inside the Cascade pipeline with automatic failover.",
    tone: "warn",
  },
  {
    id: "cost-ledger",
    title: "Live cost & caching comparison",
    summary: "Real-time spend in cents (¢) showing 90%-cached Cascade LLMs vs. full-rate Gemini Live.",
    tone: "accent",
  },
];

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
    case "decisions-api":
      return (
        <svg {...common}>
          <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />
          <path d="m9 12 2 2 4-4" />
        </svg>
      );
    case "ambient-realism":
      return (
        <svg {...common}>
          <path d="M2 10v3M6 6v11M10 3v18M14 8v7M18 5v13M22 10v3" />
        </svg>
      );
    case "gemini-4-live":
      return (
        <svg {...common}>
          <path d="M12 3l2.2 6.8L21 12l-6.8 2.2L12 21l-2.2-6.8L3 12l6.8-2.2L12 3z" />
        </svg>
      );
    case "skip-stt":
      return (
        <svg {...common}>
          <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2" />
        </svg>
      );
    case "open-source-gemma":
      return (
        <svg {...common}>
          <rect x="4" y="4" width="16" height="16" rx="2" />
          <rect x="9" y="9" width="6" height="6" />
          <path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3" />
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

/** Clean line-by-line release highlights modal shown when opening Voice Studio. */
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
                  Recently added to Voice Studio
                </h2>
                <p className="wn-subtitle" id="whats-new-subtitle">
                  Six quick upgrades ready to try right now.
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

            <ul className="wn-list">
              {WHATS_NEW_HIGHLIGHTS.map((item, idx) => (
                <motion.li
                  key={item.id}
                  className="wn-row"
                  initial={reduceMotion ? false : { opacity: 0, x: -6 }}
                  animate={{ opacity: 1, x: 0 }}
                  transition={
                    reduceMotion
                      ? { duration: 0.01 }
                      : {
                          delay: 0.04 + idx * 0.03,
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

            <footer className="wn-footer">
              <span className="wn-foot-hint">
                Press <kbd className="wn-kbd">Esc</kbd> to close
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
