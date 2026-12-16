import type { GlassOptics } from "@/components/liquid-glass";

/**
 * Shared dark-obsidian Liquid Glass optics tuned for Voice Studio's #060911
 * Ambient Light Field. Keepsspecular white-blue rim highlights crisp while
 * preserving WCAG AA contrast for white/slate typography over refracted light.
 */
export const OBSIDIAN_CARD_OPTICS: GlassOptics = {
  bendMode: "radial",
  refraction: 1.15,
  bendDepth: 0.72,
  bendCurve: 10,
  saturation: 1.65,
  frostMix: 0.92,
  frostEdge: 1.15,
  borderWidth: 1,
  outlineWidth: 0.5,
  dark: {
    tintColor: "#0c1424",
    tint: 0.58,
    borderColor: "#dbeeff",
    borderAlpha: 0.24,
    outlineColor: "#000000",
    outlineAlpha: 0.36,
  },
};

/** Slightly denser frosted glass for live telemetry scopes so waveforms pop cleanly. */
export const OBSIDIAN_SCOPE_OPTICS: GlassOptics = {
  bendMode: "radial",
  refraction: 1.05,
  bendDepth: 0.65,
  bendCurve: 12,
  saturation: 1.55,
  frostMix: 0.95,
  frostEdge: 1.1,
  borderWidth: 1,
  outlineWidth: 0.5,
  dark: {
    tintColor: "#0a111f",
    tint: 0.66,
    borderColor: "#d6eeff",
    borderAlpha: 0.22,
    outlineColor: "#000000",
    outlineAlpha: 0.4,
  },
};

/** Deeper frosted glass for modal dialogs so multi-row controls remain crisp over the stage. */
export const OBSIDIAN_MODAL_OPTICS: GlassOptics = {
  bendMode: "radial",
  refraction: 1.1,
  bendDepth: 0.68,
  bendCurve: 11,
  saturation: 1.5,
  frostMix: 0.94,
  frostEdge: 1.15,
  borderWidth: 1,
  outlineWidth: 0.5,
  dark: {
    tintColor: "#0a101d",
    tint: 0.74,
    borderColor: "#e2f1ff",
    borderAlpha: 0.28,
    outlineColor: "#000000",
    outlineAlpha: 0.42,
  },
};
