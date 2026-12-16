import type { CSSProperties } from "react";

interface AmbientBackdropProps {
  readonly personaAccent: string;
  readonly isLiveCall?: boolean;
}

/**
 * Refined dark Ambient Light Field behind Voice Studio.
 * Uses real DOM elements with radial gradients and subtle SVG optical arcs (no
 * pseudo-elements) so Liquid Glass's dom-snapshot renderer faithfully refracts
 * both light blooms and curved architectural lines through every GlassCard rim.
 */
export default function AmbientBackdrop({
  personaAccent,
  isLiveCall = false,
}: AmbientBackdropProps) {
  const style = {
    "--ambient-persona": personaAccent,
  } as CSSProperties;

  return (
    <div
      className={`ambient-field${isLiveCall ? " is-live" : ""}`}
      style={style}
      aria-hidden="true"
    >
      <div className="ambient-orb ambient-orb--persona" />
      <div className="ambient-orb ambient-orb--cyan" />
      <div className="ambient-orb ambient-orb--emerald" />
      <div className="ambient-orb ambient-orb--top-rim" />
      <svg
        className="ambient-arcs"
        viewBox="0 0 1440 900"
        preserveAspectRatio="xMidYMid slice"
        fill="none"
      >
        <circle
          cx="720"
          cy="420"
          r="330"
          stroke="rgba(219, 238, 255, 0.095)"
          strokeWidth="1.25"
        />
        <circle
          cx="720"
          cy="420"
          r="510"
          stroke="rgba(56, 189, 248, 0.085)"
          strokeWidth="1.15"
        />
        <circle
          cx="1160"
          cy="760"
          r="340"
          stroke="rgba(16, 185, 129, 0.08)"
          strokeWidth="1.1"
        />
        <ellipse
          cx="320"
          cy="180"
          rx="420"
          ry="210"
          stroke="rgba(226, 241, 255, 0.075)"
          strokeWidth="1.1"
        />
      </svg>
    </div>
  );
}
