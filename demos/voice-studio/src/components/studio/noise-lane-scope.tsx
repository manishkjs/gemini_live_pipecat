import { useEffect, useRef, useState } from "react";
import { GlassCard } from "@/components/liquid-glass";
import type {
  NoiseLaneMode,
  NoiseLaneRmsSample,
  NoiseLaneRmsSnapshot,
  NoiseLaneStatus,
} from "@/lib/voice-session";
import { rmsToDisplayLevel } from "@/lib/voice-session";
import { OBSIDIAN_SCOPE_OPTICS } from "./glass-optics";

interface NoiseLaneScopeProps {
  readonly variant: "stage" | "drawer";
  readonly noiseLane: NoiseLaneMode;
  readonly active: boolean;
  readonly muted?: boolean;
  readonly noiseLaneStatus: NoiseLaneStatus | null;
  readonly subscribeNoiseLaneRms: (listener: () => void) => () => void;
  readonly getNoiseLaneRmsSnapshot: () => NoiseLaneRmsSnapshot;
  readonly onOpenObservability?: () => void;
}

type VisualState = "waiting" | "muted" | "quiet" | "filtering" | "voice" | "passthrough" | "bypass";

interface ScopeReadout {
  readonly state: VisualState;
  readonly label: string;
  readonly noiseCutDb: number;
  readonly ignoredCount: number;
}

const WINDOW_POINTS = 150; // ~4.8 s of 32 ms frames scrolling smoothly
const STEP_MS = 32;

function toRgba(hexOrRgb: string, alpha: number): string {
  const trimmed = hexOrRgb.trim();
  if (trimmed.startsWith("#")) {
    const hex = trimmed.slice(1);
    const full =
      hex.length === 3
        ? hex
            .split("")
            .map((c) => c + c)
            .join("")
        : hex;
    if (full.length === 6) {
      const r = parseInt(full.slice(0, 2), 16);
      const g = parseInt(full.slice(2, 4), 16);
      const b = parseInt(full.slice(4, 6), 16);
      return `rgba(${r}, ${g}, ${b}, ${alpha})`;
    }
  }
  const match = trimmed.match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)/);
  if (match) {
    return `rgba(${match[1]}, ${match[2]}, ${match[3]}, ${alpha})`;
  }
  return trimmed;
}

function drawSmoothWave(
  ctx: CanvasRenderingContext2D,
  xs: readonly number[],
  ys: readonly number[],
  baseY: number,
  strokeStyle: string,
  fillStyle: string | CanvasGradient,
  lineWidth: number,
) {
  const n = xs.length;
  if (n < 2) return;

  ctx.beginPath();
  ctx.moveTo(xs[0], baseY);
  ctx.lineTo(xs[0], ys[0]);
  for (let i = 1; i < n - 1; i++) {
    const midX = (xs[i] + xs[i + 1]) * 0.5;
    const midY = (ys[i] + ys[i + 1]) * 0.5;
    ctx.quadraticCurveTo(xs[i], ys[i], midX, midY);
  }
  ctx.lineTo(xs[n - 1], ys[n - 1]);
  ctx.lineTo(xs[n - 1], baseY);
  ctx.closePath();
  ctx.fillStyle = fillStyle;
  ctx.fill();

  ctx.beginPath();
  ctx.moveTo(xs[0], ys[0]);
  for (let i = 1; i < n - 1; i++) {
    const midX = (xs[i] + xs[i + 1]) * 0.5;
    const midY = (ys[i] + ys[i + 1]) * 0.5;
    ctx.quadraticCurveTo(xs[i], ys[i], midX, midY);
  }
  ctx.lineTo(xs[n - 1], ys[n - 1]);
  ctx.strokeStyle = strokeStyle;
  ctx.lineWidth = lineWidth;
  ctx.lineJoin = "round";
  ctx.lineCap = "round";
  ctx.stroke();
}

export function deriveScopeReadout(
  snap: NoiseLaneRmsSnapshot,
  status: NoiseLaneStatus | null,
  active: boolean,
  muted: boolean,
): ScopeReadout {
  const ignoredCount = Math.max(snap.rawOnlyStarts, status?.rawOnlyStarts ?? 0);
  const rawCut = snap.samples.length > 0 ? snap.rmsDropDb : (status?.rmsDropDb ?? 0);
  const noiseCutDb = Math.max(0, Math.round(rawCut));

  if (!active) {
    return {
      state: "waiting",
      label: snap.samples.length > 0 ? "Call ended" : "Ready",
      noiseCutDb: snap.samples.length > 0 ? noiseCutDb : 0,
      ignoredCount,
    };
  }
  if (muted) {
    return { state: "muted", label: "Mic muted", noiseCutDb: 0, ignoredCount };
  }
  if (snap.overcap || snap.breakerOpen || status?.splitLaneOvercap || status?.breakerOpen) {
    return { state: "bypass", label: "Bypassed", noiseCutDb: 0, ignoredCount };
  }
  const hasTelemetry = snap.samples.length > 0 || status !== null;
  const denoiserActive =
    snap.samples.length > 0 ? snap.active : (status?.active ?? true);
  if (hasTelemetry && !denoiserActive) {
    return { state: "passthrough", label: "Passthrough", noiseCutDb: 0, ignoredCount };
  }
  if (snap.samples.length === 0) {
    return { state: "waiting", label: "Listening", noiseCutDb, ignoredCount };
  }

  const tail = snap.samples.slice(-6);
  let avgRaw = 0;
  let avgClean = 0;
  let anyCleanVad = false;
  let anyRawVad = false;
  for (const s of tail) {
    avgRaw += rmsToDisplayLevel(s.raw);
    avgClean += rmsToDisplayLevel(s.clean);
    if (s.cleanVad) anyCleanVad = true;
    if (s.rawVad) anyRawVad = true;
  }
  avgRaw /= tail.length;
  avgClean /= tail.length;

  if (anyCleanVad || avgClean >= 0.44) {
    return { state: "voice", label: "Voice", noiseCutDb, ignoredCount };
  }
  if ((anyRawVad && !anyCleanVad) || (avgRaw - avgClean >= 0.14 && avgRaw >= 0.22)) {
    return { state: "filtering", label: "Cleaning noise", noiseCutDb, ignoredCount };
  }
  return { state: "quiet", label: "Quiet", noiseCutDb, ignoredCount };
}

function makeEmptyBuffer(): NoiseLaneRmsSample[] {
  const buf: NoiseLaneRmsSample[] = [];
  for (let i = 0; i < WINDOW_POINTS; i++) {
    buf.push({ raw: 0, clean: 0, rawVad: false, cleanVad: false });
  }
  return buf;
}

/** Continuously scrolling dual-lane RMS waveform (Room Mic vs Clean Voice). */
export default function NoiseLaneScope({
  variant,
  noiseLane,
  active,
  muted = false,
  noiseLaneStatus,
  subscribeNoiseLaneRms,
  getNoiseLaneRmsSnapshot,
  onOpenObservability,
}: NoiseLaneScopeProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const smoothBufferRef = useRef<NoiseLaneRmsSample[]>([]);
  const pendingQueueRef = useRef<NoiseLaneRmsSample[]>([]);
  const seenSeqRef = useRef<number>(-1);
  const lastUiSyncRef = useRef<number>(0);

  // Latest props kept in refs so 2s noiseLaneStatus updates never re-seed or glitch the canvas.
  const activeRef = useRef(active);
  const mutedRef = useRef(muted);
  const statusRef = useRef(noiseLaneStatus);
  activeRef.current = active;
  mutedRef.current = muted;
  statusRef.current = noiseLaneStatus;

  const [readout, setReadout] = useState<ScopeReadout>(() =>
    deriveScopeReadout(getNoiseLaneRmsSnapshot(), noiseLaneStatus, active, muted),
  );

  // 1. Mount-only RMS stream subscription + one-time history seed.
  useEffect(() => {
    const snap = getNoiseLaneRmsSnapshot();
    seenSeqRef.current = snap.seq;
    pendingQueueRef.current = [];
    if (snap.samples.length > 0) {
      const seeded: NoiseLaneRmsSample[] = [];
      const pad = Math.max(0, WINDOW_POINTS - snap.samples.length);
      for (let i = 0; i < pad; i++) {
        seeded.push({ raw: 0, clean: 0, rawVad: false, cleanVad: false });
      }
      seeded.push(...snap.samples.slice(-WINDOW_POINTS));
      smoothBufferRef.current = seeded;
    } else if (smoothBufferRef.current.length === 0) {
      smoothBufferRef.current = makeEmptyBuffer();
    }

    const syncFromStream = () => {
      const current = getNoiseLaneRmsSnapshot();
      let isReset = false;
      if (current.seq !== seenSeqRef.current) {
        if (current.seq === 0) {
          isReset = true;
          pendingQueueRef.current = [];
          smoothBufferRef.current = makeEmptyBuffer();
        } else if (current.lastBatch.length > 0 && !mutedRef.current && activeRef.current) {
          pendingQueueRef.current.push(...current.lastBatch);
          if (pendingQueueRef.current.length > 24) {
            pendingQueueRef.current.splice(0, pendingQueueRef.current.length - 24);
          }
        }
        seenSeqRef.current = current.seq;
      }

      const now = performance.now();
      if (!isReset && now - lastUiSyncRef.current < 180) return;
      lastUiSyncRef.current = now;
      const next = deriveScopeReadout(current, statusRef.current, activeRef.current, mutedRef.current);
      setReadout((prev) =>
        prev.state === next.state &&
        prev.label === next.label &&
        prev.noiseCutDb === next.noiseCutDb &&
        prev.ignoredCount === next.ignoredCount
          ? prev
          : next,
      );
    };

    const unsubscribe = subscribeNoiseLaneRms(syncFromStream);
    setReadout(deriveScopeReadout(snap, statusRef.current, activeRef.current, mutedRef.current));
    return unsubscribe;
  }, [getNoiseLaneRmsSnapshot, subscribeNoiseLaneRms]);

  // 2a. Clear buffered samples strictly on mute/unmute/hangup (never on 2s status ticks).
  useEffect(() => {
    pendingQueueRef.current = [];
  }, [active, muted]);

  // 2b. Lightweight readout sync whenever active, muted, or status changes.
  useEffect(() => {
    const next = deriveScopeReadout(getNoiseLaneRmsSnapshot(), noiseLaneStatus, active, muted);
    setReadout((prev) =>
      prev.state === next.state &&
      prev.label === next.label &&
      prev.noiseCutDb === next.noiseCutDb &&
      prev.ignoredCount === next.ignoredCount
        ? prev
        : next,
    );
  }, [active, getNoiseLaneRmsSnapshot, muted, noiseLaneStatus]);

  // 3. Canvas renderer: 60 fps while active, single static frame when idle/ended (zero idle rAF).
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const styles = getComputedStyle(canvas);
    const warnColor = styles.getPropertyValue("--warn").trim() || "#f59e0b";
    const liveColor = styles.getPropertyValue("--live-ink").trim() || "#34d399";
    const liveBase = styles.getPropertyValue("--live").trim() || "#10b981";
    const lineColor = styles.getPropertyValue("--line").trim() || "rgba(255, 255, 255, 0.08)";
    const mutedInk = styles.getPropertyValue("--ink-3").trim() || "#8a97ab";

    if (smoothBufferRef.current.length === 0) {
      smoothBufferRef.current = makeEmptyBuffer();
    }

    let rafId = 0;
    let lastFrameAt = performance.now();
    let scrollCarryMs = 0;

    const paintCanvas = (subShiftFrac: number) => {
      const buf = smoothBufferRef.current;
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      const rect = canvas.getBoundingClientRect();
      const cssW = Math.max(120, Math.round(rect.width));
      const cssH = Math.max(48, Math.round(rect.height));
      if (canvas.width !== Math.round(cssW * dpr) || canvas.height !== Math.round(cssH * dpr)) {
        canvas.width = Math.round(cssW * dpr);
        canvas.height = Math.round(cssH * dpr);
      }

      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, cssW, cssH);

      const padTop = 6;
      const padBottom = 6;
      const usableH = cssH - padTop - padBottom;
      const baseY = cssH - padBottom;

      ctx.strokeStyle = lineColor;
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 4]);
      for (const frac of [0.33, 0.66]) {
        const y = Math.round(padTop + usableH * frac) + 0.5;
        ctx.beginPath();
        ctx.moveTo(0, y);
        ctx.lineTo(cssW, y);
        ctx.stroke();
      }
      ctx.setLineDash([]);

      const stepPx = cssW / (WINDOW_POINTS - 2);
      const subShift = subShiftFrac * stepPx;

      const xs: number[] = [];
      const rawYs: number[] = [];
      const cleanYs: number[] = [];

      for (let i = 0; i < buf.length; i++) {
        const sample = buf[i];
        const x = i * stepPx - subShift;
        const rawLv = rmsToDisplayLevel(sample.raw);
        const cleanLv = rmsToDisplayLevel(sample.clean);
        const idleFloor = active && !muted ? 0.025 : 0.012;
        const rawY = baseY - Math.max(idleFloor, rawLv) * usableH;
        const cleanY = baseY - Math.max(idleFloor, cleanLv) * usableH;
        xs.push(x);
        rawYs.push(rawY);
        cleanYs.push(cleanY);
      }

      // Layer 0: Smooth continuous shaded ribbon between Room Mic and Clean Voice
      if (xs.length >= 2) {
        ctx.beginPath();
        ctx.moveTo(xs[0], rawYs[0]);
        for (let i = 1; i < xs.length - 1; i++) {
          const midX = (xs[i] + xs[i + 1]) * 0.5;
          const midY = (rawYs[i] + rawYs[i + 1]) * 0.5;
          ctx.quadraticCurveTo(xs[i], rawYs[i], midX, midY);
        }
        ctx.lineTo(xs[xs.length - 1], rawYs[xs.length - 1]);
        ctx.lineTo(xs[xs.length - 1], cleanYs[xs.length - 1]);
        for (let i = xs.length - 2; i >= 1; i--) {
          const midX = (xs[i] + xs[i - 1]) * 0.5;
          const midY = (cleanYs[i] + cleanYs[i - 1]) * 0.5;
          ctx.quadraticCurveTo(xs[i], cleanYs[i], midX, midY);
        }
        ctx.lineTo(xs[0], cleanYs[0]);
        ctx.closePath();
        const stripGrad = ctx.createLinearGradient(0, padTop, 0, baseY);
        stripGrad.addColorStop(0, toRgba(warnColor, 0.24));
        stripGrad.addColorStop(1, toRgba(warnColor, 0.05));
        ctx.fillStyle = stripGrad;
        ctx.fill();
      }

      // Layer 1: Room mic (raw) crisp top stroke
      const rawGrad = ctx.createLinearGradient(0, padTop, 0, baseY);
      rawGrad.addColorStop(0, toRgba(warnColor, 0.08));
      rawGrad.addColorStop(1, toRgba(warnColor, 0.0));
      drawSmoothWave(
        ctx,
        xs,
        rawYs,
        baseY,
        toRgba(warnColor, muted || !active ? 0.35 : 0.82),
        rawGrad,
        1.5,
      );

      // Layer 2: Clean voice (denoised) crisp emerald curve
      const cleanGrad = ctx.createLinearGradient(0, padTop, 0, baseY);
      cleanGrad.addColorStop(0, toRgba(liveBase, 0.32));
      cleanGrad.addColorStop(1, toRgba(liveBase, 0.03));
      drawSmoothWave(
        ctx,
        xs,
        cleanYs,
        baseY,
        muted || !active ? toRgba(mutedInk, 0.55) : liveColor,
        cleanGrad,
        2,
      );

      const lastIdx = xs.length - 1;
      if (lastIdx >= 0 && active && !muted) {
        const edgeX = Math.min(cssW - 3, xs[lastIdx]);
        ctx.beginPath();
        ctx.arc(edgeX, rawYs[lastIdx], 2.5, 0, Math.PI * 2);
        ctx.fillStyle = warnColor;
        ctx.fill();

        ctx.beginPath();
        ctx.arc(edgeX, cleanYs[lastIdx], 3.2, 0, Math.PI * 2);
        ctx.fillStyle = liveColor;
        ctx.fill();
      }

      ctx.restore();
    };

    if (!active) {
      // Static post-call or idle snapshot — no continuous 60 fps loop.
      paintCanvas(0);
      const observer =
        typeof ResizeObserver !== "undefined" ? new ResizeObserver(() => paintCanvas(0)) : null;
      observer?.observe(canvas);
      return () => observer?.disconnect();
    }

    const render = (now: number) => {
      const dt = Math.min(100, Math.max(0, now - lastFrameAt));
      lastFrameAt = now;

      const snap = getNoiseLaneRmsSnapshot();
      const buf = smoothBufferRef.current;
      const queue = pendingQueueRef.current;

      const staleMs = snap.lastReceivedAt > 0 ? now - snap.lastReceivedAt : 9999;
      scrollCarryMs += dt;
      while (scrollCarryMs >= STEP_MS) {
        scrollCarryMs -= STEP_MS;
        const prev = buf[buf.length - 1];
        if (!muted && queue.length > 0) {
          const nextSample = queue.shift()!;
          buf.push({
            raw: prev.raw * 0.18 + nextSample.raw * 0.82,
            clean: prev.clean * 0.18 + nextSample.clean * 0.82,
            rawVad: nextSample.rawVad,
            cleanVad: nextSample.cleanVad,
          });
        } else if (!muted && staleMs < 350 && snap.samples.length > 0) {
          const newest = snap.samples[snap.samples.length - 1];
          buf.push({
            raw: prev.raw * 0.45 + newest.raw * 0.55,
            clean: prev.clean * 0.45 + newest.clean * 0.55,
            rawVad: newest.rawVad,
            cleanVad: newest.cleanVad,
          });
        } else {
          buf.push({
            raw: prev.raw * 0.72,
            clean: prev.clean * 0.72,
            rawVad: false,
            cleanVad: false,
          });
        }
        if (buf.length > WINDOW_POINTS) {
          buf.shift();
        }
      }

      paintCanvas(scrollCarryMs / STEP_MS);
      rafId = requestAnimationFrame(render);
    };

    rafId = requestAnimationFrame(render);
    return () => cancelAnimationFrame(rafId);
  }, [active, getNoiseLaneRmsSnapshot, muted]);

  const title = noiseLane === "inline" ? "Noise Filter" : "Split-Lane Audio";
  const showNoiseCut =
    readout.noiseCutDb >= 2 &&
    readout.state !== "bypass" &&
    readout.state !== "passthrough" &&
    readout.state !== "muted";

  const scopeInner = (
    <>
      <div className="nl-scope-head">
        <div className="nl-scope-left">
          {variant === "stage" && <span className="nl-scope-title">{title}</span>}
          <span className={`nl-state-pill is-${readout.state}`}>
            <span className="nl-state-dot" aria-hidden="true" />
            {readout.label}
          </span>
        </div>

        <div className="nl-scope-right">
          {variant === "stage" && (
            <>
              <span className="nl-legend">
                <span className="nl-swatch is-raw" aria-hidden="true" />
                Noise filtered
              </span>
              <span className="nl-legend">
                <span className="nl-swatch is-clean" aria-hidden="true" />
                Voice lane
              </span>
            </>
          )}
          {showNoiseCut && (
            <span className="nl-metric-pill" title="Live background noise reduction">
              −{readout.noiseCutDb} dB
            </span>
          )}
          {noiseLane === "split" && readout.ignoredCount > 0 && (
            <span
              className="nl-metric-pill is-calm"
              title="Background noise bursts ignored instead of interrupting"
            >
              {variant === "stage"
                ? `${readout.ignoredCount} noise bursts ignored`
                : `${readout.ignoredCount} ignored`}
            </span>
          )}
          {variant === "stage" && onOpenObservability && (
            <button
              type="button"
              className="nl-details-btn"
              onClick={onOpenObservability}
              title="Open audio diagnostics"
            >
              Details
            </button>
          )}
        </div>
      </div>

      <div className="nl-canvas-wrap">
        <canvas
          ref={canvasRef}
          className="nl-canvas"
          role="img"
          aria-label="Live room microphone versus denoised clean voice waveform"
        />
      </div>

      {variant === "drawer" && (
        <div className="nl-drawer-legend">
          <span className="nl-legend">
            <span className="nl-swatch is-raw" aria-hidden="true" />
            Noise filtered
          </span>
          <span className="nl-legend">
            <span className="nl-swatch is-clean" aria-hidden="true" />
            Voice lane
          </span>
        </div>
      )}

      {variant === "drawer" && noiseLaneStatus && (
        <details className="nl-tech-details">
          <summary>Technical metrics</summary>
          <div className="nl-tech-grid">
            <div className="kv">
              <span className="k">Engine</span>
              <span className="v">
                {noiseLaneStatus.denoiser} ·{" "}
                {noiseLaneStatus.active ? "active" : noiseLaneStatus.reason || "passthrough"}
              </span>
            </div>
            <div className="kv">
              <span className="k">Latency / Pre-roll</span>
              <span className="v">
                p50 {noiseLaneStatus.denoiseMsP50.toFixed(1)}ms · p99{" "}
                {noiseLaneStatus.denoiseMsP99.toFixed(1)}ms ·{" "}
                {Math.round(noiseLaneStatus.prerollMs)}ms
              </span>
            </div>
            <div className="kv">
              <span className="k">Fail-open frames</span>
              <span className="v">{noiseLaneStatus.failOpenFrames.toLocaleString()}</span>
            </div>
            {noiseLaneStatus.noiseLane === "split" && (
              <div className="kv">
                <span className="k">Shadow VAD</span>
                <span className="v">
                  {noiseLaneStatus.rawOnlyStarts} raw suppressed ·{" "}
                  {noiseLaneStatus.controlOnlyStarts} rescued
                </span>
              </div>
            )}
          </div>
        </details>
      )}
    </>
  );

  if (variant === "stage") {
    return (
      <GlassCard
        blur={12}
        tint={0.66}
        optics={OBSIDIAN_SCOPE_OPTICS}
        className={`nl-scope nl-scope--stage is-${readout.state} rounded-[16px]`}
        data-testid="noise-lane-scope-stage"
      >
        {scopeInner}
      </GlassCard>
    );
  }

  return (
    <div
      className={`nl-scope nl-scope--drawer is-${readout.state}`}
      data-testid="noise-lane-scope-drawer"
    >
      {scopeInner}
    </div>
  );
}
