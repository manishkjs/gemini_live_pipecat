import { useCallback, useEffect, useRef, useState } from "react";
import { GlassButton, GlassCard } from "@/components/liquid-glass";
import type { VoiceStudio } from "@/hooks/use-voice-session";
import {
  buildPostCallSummary,
  computeTurnTtfbSeconds,
  formatCents,
  formatLatencySeconds,
  formatVoiceShortLabel,
  getPersonaCastRole,
  isFastTtfbSeconds,
  resolveStreamingAssistantState,
} from "@/lib/call-console";
import { accumulateSplit, EMPTY_TOKEN_SPLIT, supportsLiveCacheDiscount, totalIn, totalOut } from "@/lib/pricing";
import type { Message } from "@/lib/studio-types";
import { isAvatarActive, isGeminiLiveDuplexModel, resolveNoiseLane } from "@/lib/voice-session";
import AvatarStagePanel from "./avatar-stage-panel";
import { ArrowLeftIcon, SlidersIcon } from "./console-icons";
import { OBSIDIAN_CARD_OPTICS } from "./glass-optics";
import NoiseLaneScope from "./noise-lane-scope";

interface LiveCallStageProps {
  readonly studio: VoiceStudio;
  readonly onOpenObservability?: () => void;
}

function TurnMetricChips({
  message,
  isStreamingAssistant,
  isCascade,
  model,
}: {
  readonly message: Message;
  readonly isStreamingAssistant: boolean;
  readonly isCascade: boolean;
  readonly model: string;
}) {
  const metrics = message.metrics;
  if (message.role === "user") {
    const rawSttMs = metrics?.sttLatency !== undefined ? Math.round(metrics.sttLatency * 1000) : null;
    const sttMs = rawSttMs !== null && rawSttMs > 0 ? rawSttMs : null;
    const hasStt = sttMs !== null;
    const emotion = metrics?.userEmotion;
    const gate = metrics?.backgroundGate;
    const showGateChip = Boolean(gate && !gate.continuation);
    const showEmotionChip = Boolean(emotion && gate?.decision !== "ignore");
    if (!hasStt && !showEmotionChip && !showGateChip) return null;
    const addressedPct = gate ? Math.round(gate.addressedProbability * 100) : null;
    return (
      <div className="chips">
        {gate && showGateChip && (
          <>
            <span
              className={`chip bg-gate ${gate.decision === "respond" ? "respond" : "quiet"}`}
              title={
                gate.decision === "respond"
                  ? `Addressed to assistant (${addressedPct}% confidence, ${gate.latencyMs}ms via gemini-decision-2)`
                  : `Ignored background speech / side-talk (${addressedPct}% addressed, ${Math.round(gate.backgroundProbability * 100)}% background, ${gate.latencyMs}ms)`
              }
            >
              <span className="bg-gate-dot" aria-hidden="true" />
              {gate.decision === "respond"
                ? `RESPONDING · ${addressedPct}% ADDRESSED`
                : `STAYED QUIET · ${addressedPct}%`}
            </span>
            <span className="chip bg-gate-ms">Decisions {gate.latencyMs} ms</span>
          </>
        )}
        {emotion && gate?.decision !== "ignore" && (
          <span
            className="chip emotion"
            title={`Caller vocal tone (${emotion.model}): ${emotion.title} · ${Math.round(emotion.confidence * 100)}% (${emotion.latencyMs}ms)`}
          >
            <span aria-hidden="true">{emotion.emoji}</span> {emotion.title}
          </span>
        )}
        {sttMs !== null && (
          <span className={`chip ${sttMs < 500 ? "fast" : "warn"}`}>STT {sttMs}ms</span>
        )}
      </div>
    );
  }

  const engineMode = isCascade ? "cascade" : "live";
  const totalTtfbSec = computeTurnTtfbSeconds(metrics, engineMode);
  const llmMs = metrics?.llmLatency !== undefined ? Math.round(metrics.llmLatency * 1000) : null;
  const rawAssistantSttMs = metrics?.sttLatency !== undefined ? Math.round(metrics.sttLatency * 1000) : null;
  const sttMs = rawAssistantSttMs !== null && rawAssistantSttMs > 0 ? rawAssistantSttMs : null;
  const ttsMs = metrics?.ttsLatency !== undefined ? Math.round(metrics.ttsLatency * 1000) : null;
  const split = metrics?.usage ? accumulateSplit(EMPTY_TOKEN_SPLIT, metrics.usage) : null;
  const inTok = split ? totalIn(split) : 0;
  const outTok = split ? totalOut(split) : 0;
  const showCacheZero = !isCascade && supportsLiveCacheDiscount(model) && !isGeminiLiveDuplexModel(model);
  const cacheTok = (isCascade || supportsLiveCacheDiscount(model)) && split ? split.cachedIn : 0;
  const hasCost = typeof metrics?.turnCostUSD === "number" && metrics.turnCostUSD > 0;
  const hasCascadeStage = isCascade && (sttMs !== null || llmMs !== null || ttsMs !== null);

  if (
    !isStreamingAssistant &&
    totalTtfbSec === null &&
    !hasCascadeStage &&
    !split &&
    !hasCost &&
    metrics?.interruptedMs === undefined
  ) {
    return null;
  }

  return (
    <div className="chips">
      {isStreamingAssistant && <span className="chip status">Speaking now</span>}
      {totalTtfbSec !== null && (
        <span
          className={`chip ${isFastTtfbSeconds(totalTtfbSec, engineMode) ? "fast" : "warn"}`}
          title={
            isCascade && typeof metrics?.turnTtfb === "number" && metrics.turnTtfb > 0
              ? "Measured speech-end to first audio (VAD + STT final + turn check + LLM + TTS)"
              : undefined
          }
        >
          TTFB {formatLatencySeconds(totalTtfbSec)}
        </span>
      )}
      {hasCascadeStage && (
        <span className="chip">
          STT {sttMs ?? "--"}ms · LLM {llmMs ?? "--"}ms · TTS {ttsMs ?? "--"}ms
        </span>
      )}
      {split && (inTok > 0 || outTok > 0) && (
        <span className="chip">
          in {inTok.toLocaleString()} · out {outTok.toLocaleString()}
          {cacheTok > 0 || showCacheZero ? ` · cache ${cacheTok.toLocaleString()}` : ""} tok
        </span>
      )}
      {hasCost && metrics?.turnCostUSD !== undefined && (
        <span className="chip">
          {metrics.costEstimated ? "~" : ""}
          {formatCents(metrics.turnCostUSD)}
          {metrics.costIncomplete ? "+" : ""}
        </span>
      )}
      {metrics?.interruptedMs !== undefined && (
        <span className="chip barge">
          Interrupted at {Math.round(metrics.interruptedMs).toLocaleString()}ms
        </span>
      )}
    </div>
  );
}

/** Active and post-call conversation stage with SOP progress pills, optional 9:16 Avatar split, and smooth bubbles. */
export default function LiveCallStage({ studio, onOpenObservability }: LiveCallStageProps) {
  const {
    active,
    phase,
    muted,
    sound,
    persona,
    settings,
    messages,
    partialUser,
    copied,
    turnCount,
    duration,
    tokenCount,
    tokenSplit,
    sessionCostUSD,
    sessionCostBounds,
    cascadeCost,
    lastTTFB,
    interruptCount,
    gateStats,
    noiseLaneStatus,
    subscribeNoiseLaneRms,
    getNoiseLaneRmsSnapshot,
    engineName,
    currentPhase,
    visitedPhases,
    confirmedBooking,
    transcript,
    followTranscript,
    copyTranscript,
    resetToSetup,
  } = studio;

  const [portraitFailed, setPortraitFailed] = useState(false);
  const [scrolledTop, setScrolledTop] = useState(false);
  const [flowOverflowing, setFlowOverflowing] = useState(false);
  const flowRef = useRef<HTMLOListElement | null>(null);

  const showAvatarSplit = isAvatarActive(settings);
  const isCascade = settings.engine === "cascade";
  const noiseLaneMode = resolveNoiseLane(settings);
  const showNoiseScope = noiseLaneMode !== "off" && !(!isCascade && isGeminiLiveDuplexModel(settings.model));
  const roleSubtitle = getPersonaCastRole(persona);

  const syncFlowOverflow = useCallback(() => {
    const el = flowRef.current;
    if (!el) return;
    setFlowOverflowing(el.scrollLeft + el.clientWidth < el.scrollWidth - 4);
  }, []);

  useEffect(() => {
    syncFlowOverflow();
    const el = flowRef.current;
    const observer =
      el && typeof ResizeObserver !== "undefined" ? new ResizeObserver(syncFlowOverflow) : null;
    if (el && observer) observer.observe(el);
    window.addEventListener("resize", syncFlowOverflow);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", syncFlowOverflow);
    };
  }, [persona.id, syncFlowOverflow]);

  let listenText = "Listening · barge-in ready";
  let listenTone = "";
  if (!active) {
    const endedTurns = turnCount || messages.length;
    listenText = `Call ended · ${endedTurns} ${endedTurns === 1 ? "turn" : "turns"}`;
    listenTone = "ended";
  } else if (phase === "connecting") {
    listenText = "Connecting…";
  } else if (phase === "speaking") {
    listenText = !sound
      ? "Speaking · speaker muted"
      : muted
        ? "Speaking · mic muted"
        : "Speaking · barge-in ready";
  } else if (phase === "thinking") {
    listenText = "Thinking…";
  } else if (muted) {
    listenText = "Mic muted · barge-in paused";
    listenTone = "muted";
  }

  const phaseIds = persona.phaseIds ?? [];
  const journey = persona.journey;
  const activePhaseIdx = currentPhase && phaseIds.length > 0 ? phaseIds.indexOf(currentPhase) : 0;

  const { streamingAssistantIndex, showPendingAssistantTurn } = resolveStreamingAssistantState(
    messages,
    active,
    phase,
  );

  const postCallSummary =
    !active && messages.length > 0
      ? buildPostCallSummary({
          engine: settings.engine,
          engineLabel: isCascade ? `Cascade · ${settings.sttModel}` : settings.model || engineName,
          duration,
          turnCount,
          messages,
          tokenCount,
          tokenSplit,
          sessionCostUSD,
          sessionCostBounds,
          cascadeCost,
          lastTTFB,
          interruptCount,
          gateStats,
        })
      : null;

  return (
    <div
      className={`live-wrap${showAvatarSplit ? " is-split" : ""}${showNoiseScope ? " has-noise-scope" : ""}`}
    >
      <header className="live-head">
        <div className="lh-left">
          <div className={`lh-ring${active && phase === "speaking" && sound ? " is-talking" : ""}`}>
            {persona.portrait && !portraitFailed ? (
              <img
                src={persona.portrait}
                alt=""
                width={44}
                height={44}
                onError={() => setPortraitFailed(true)}
              />
            ) : (
              <SlidersIcon size={18} />
            )}
          </div>
          <div>
            <h1 className="lh-name">
              {persona.id === "custom" ? persona.name : persona.agentName}{" "}
              <span className="lh-sub">
                · {roleSubtitle} · {formatVoiceShortLabel(settings.voice)}
              </span>
            </h1>
            <div className={`listen-pill${listenTone ? ` ${listenTone}` : ""}`}>{listenText}</div>
          </div>
        </div>

        <div className="lh-right">
          {journey.length > 0 && (
            <ol
              ref={flowRef}
              tabIndex={0}
              className={`flow-pills scroll-area${flowOverflowing ? " is-overflowing" : ""}`}
              aria-label="Scenario progress"
              onScroll={syncFlowOverflow}
            >
              {journey.map((stepTitle, idx) => {
                const phaseId = phaseIds[idx];
                const isNow = phaseIds.length > 0 ? idx === activePhaseIdx : idx === 0 && active;
                const isDone =
                  phaseIds.length > 0
                    ? (phaseId ? visitedPhases.includes(phaseId) && !isNow : idx < activePhaseIdx)
                    : false;
                return (
                  <li
                    key={`${stepTitle}-${idx}`}
                    className={`flow-pill${isNow ? " now" : isDone ? " done" : ""}`}
                    aria-current={isNow ? "step" : undefined}
                  >
                    <b>{idx + 1}</b>
                    <span>{stepTitle}</span>
                  </li>
                );
              })}
            </ol>
          )}

          {messages.length > 0 && (
            <GlassButton size="sm" pull={false} onClick={() => void copyTranscript()}>
              {copied ? "Copied" : "Copy"}
            </GlassButton>
          )}
          {!active && (
            <GlassButton
              size="sm"
              pull={false}
              id="btn-back-setup"
              icon={<ArrowLeftIcon />}
              iconPosition="start"
              onClick={resetToSetup}
            >
              All personas
            </GlassButton>
          )}
        </div>
      </header>

      {showNoiseScope && (
        <div className="noise-scope-bar">
          <NoiseLaneScope
            variant="stage"
            noiseLane={noiseLaneMode}
            active={active}
            muted={muted}
            noiseLaneStatus={noiseLaneStatus}
            subscribeNoiseLaneRms={subscribeNoiseLaneRms}
            getNoiseLaneRmsSnapshot={getNoiseLaneRmsSnapshot}
            onOpenObservability={onOpenObservability}
          />
        </div>
      )}

      {showAvatarSplit && <AvatarStagePanel studio={studio} />}

      <div
        ref={transcript}
        id="transcript"
        className={`transcript scroll-area${scrolledTop ? " is-scrolled-top" : ""}`}
        role="log"
        aria-live="polite"
        aria-label="Conversation transcript"
        onScroll={(e) => {
          const el = e.currentTarget;
          setScrolledTop(el.scrollTop > 6);
          const nearBottom = el.scrollHeight - el.clientHeight - el.scrollTop < 48;
          followTranscript.current = nearBottom;
        }}
      >
        <div className="transcript-inner">
          {messages.length === 0 && !partialUser && !showPendingAssistantTurn && (
            <div className="transcript-empty">
              {phase === "connecting"
                ? `Connecting to ${persona.agentName}…`
                : `Connected. Speak naturally or greet ${persona.agentName} to begin.`}
            </div>
          )}

          {messages.map((msg, idx) => {
            const isUser = msg.role === "user";
            const isIgnoredBg = isUser && msg.metrics?.backgroundGate?.decision === "ignore";
            const isStreamingAssistant = !isUser && idx === streamingAssistantIndex;
            return (
              <div
                key={msg.id}
                className={`turn${isUser ? " user" : ""}${isIgnoredBg ? " is-ignored-bg" : ""}`}
              >
                <div className="turn-who">
                  <b>{isUser ? "You" : persona.agentName}</b>
                  <span>{msg.offsetLabel ?? msg.time}</span>
                </div>
                <div className="bubble">{msg.text}</div>
                <TurnMetricChips
                  message={msg}
                  isStreamingAssistant={isStreamingAssistant}
                  isCascade={isCascade}
                  model={settings.model}
                />
              </div>
            );
          })}

          {partialUser && (
            <div className="turn user">
              <div className="turn-who">
                <b>You</b>
                <span>speaking…</span>
              </div>
              <div className="bubble is-partial">{partialUser}</div>
            </div>
          )}

          {showPendingAssistantTurn && (
            <div className="turn" data-pending-assistant="true">
              <div className="turn-who">
                <b>{persona.agentName}</b>
                <span>speaking…</span>
              </div>
              <div className="bubble is-partial">…</div>
              <div className="chips">
                <span className="chip status">Speaking now</span>
              </div>
            </div>
          )}

          {confirmedBooking && (
            <div className="booking-card" role="status">
              <div className="booking-card-title">Booking Confirmed</div>
              <div className="booking-card-meta">
                {[
                  confirmedBooking.booking_id ? `Ref ${confirmedBooking.booking_id}` : "",
                  confirmedBooking.center_name ?? "",
                  confirmedBooking.vehicle_variant ?? "",
                  confirmedBooking.date ?? "",
                  confirmedBooking.time ?? "",
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </div>
            </div>
          )}

          {postCallSummary && (
            <GlassCard
              blur={12}
              tint={0.62}
              optics={OBSIDIAN_CARD_OPTICS}
              className="post-call-summary rounded-[16px]"
              id="post-call-summary"
              role="region"
              aria-label="Post-call summary"
            >
              <div className="pcs-head">
                <div className="pcs-title-group">
                  <span className="pcs-title">Call summary</span>
                  <span className="pcs-engine">{postCallSummary.engineLabel}</span>
                </div>
                {onOpenObservability && (
                  <button
                    type="button"
                    className="ghost-btn"
                    onClick={onOpenObservability}
                  >
                    Inspect details
                  </button>
                )}
              </div>
              <div className="pcs-grid">
                <div className="pcs-stat">
                  <span className="k">Final cost</span>
                  <span className="v is-cost">{postCallSummary.costLabel}</span>
                </div>
                <div className="pcs-stat">
                  <span className="k">Tokens</span>
                  <span className="v">{postCallSummary.tokensLabel}</span>
                  {postCallSummary.tokensDetail && (
                    <span className="sub">{postCallSummary.tokensDetail}</span>
                  )}
                </div>
                <div className="pcs-stat">
                  <span className="k">Duration</span>
                  <span className="v">{postCallSummary.durationLabel}</span>
                  <span className="sub">{postCallSummary.turnsLabel}</span>
                </div>
                <div className="pcs-stat">
                  <span className="k">{postCallSummary.ttfbTitle}</span>
                  <span
                    className={`v${postCallSummary.ttfbTone ? ` ${postCallSummary.ttfbTone}` : ""}`}
                  >
                    {postCallSummary.ttfbLabel}
                  </span>
                </div>
                {postCallSummary.interruptCount > 0 && (
                  <div className="pcs-stat">
                    <span className="k">Barge-ins</span>
                    <span className="v">{postCallSummary.interruptCount}</span>
                  </div>
                )}
                {postCallSummary.gateLabel && (
                  <div className="pcs-stat">
                    <span className="k">Noise gate</span>
                    <span className="v">{postCallSummary.gateLabel}</span>
                  </div>
                )}
              </div>
            </GlassCard>
          )}
        </div>
      </div>
    </div>
  );
}
