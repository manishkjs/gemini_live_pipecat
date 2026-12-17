import { useSyncExternalStore, type CSSProperties } from "react";
import {
  GlassButton,
  GlassButtonGroup,
  GlassButtonGroupItem,
  GlassButtonGroupSeparator,
} from "@/components/liquid-glass";
import type { VoiceStudio } from "@/hooks/use-voice-session";
import {
  computeBubbleBarScale,
  computeBubblePillStretch,
  formatLatencySeconds,
  formatSessionCents,
  isFastTtfbSeconds,
  resolveVoiceBubbleState,
  shouldShowDockSessionStats,
} from "@/lib/call-console";
import { formatTokens, supportsLiveCacheDiscount, totalIn } from "@/lib/pricing";
import { isAvatarActive, isGeminiLiveDuplexModel } from "@/lib/voice-session";
import {
  ArrowLeftIcon,
  MicOffIcon,
  MicOnIcon,
  PhoneEndIcon,
  SpeakerOffIcon,
  SpeakerOnIcon,
  VideoOffIcon,
  VideoOnIcon,
} from "./console-icons";

interface CallDockProps {
  readonly studio: VoiceStudio;
  readonly consoleOpen: boolean;
  readonly onAvatarCompatNotice: () => void;
  readonly onAvatarLockedNotice: () => void;
}

const BAR_FACTORS = [0.55, 0.8, 1.0, 0.72, 1.15, 0.82, 1.0, 0.68, 0.5] as const;
const SERVER_AUDIO_LEVEL = () => 0;

interface VoiceBubbleProps {
  readonly active: boolean;
  readonly sound: boolean;
  readonly bubble: ReturnType<typeof resolveVoiceBubbleState>;
  readonly subscribeAudioLevel: VoiceStudio["subscribeAudioLevel"];
  readonly getAudioLevel: VoiceStudio["getAudioLevel"];
  readonly liveEmotion: VoiceStudio["liveEmotion"];
  readonly emotionEnabled: boolean;
}

/** Isolated 14 Hz audio-level subscriber so live speech envelopes never re-render the rest of the studio. */
function VoiceBubble({
  active,
  sound,
  bubble,
  subscribeAudioLevel,
  getAudioLevel,
  liveEmotion,
  emotionEnabled,
}: VoiceBubbleProps) {
  const audioLevel = useSyncExternalStore(subscribeAudioLevel, getAudioLevel, SERVER_AUDIO_LEVEL);
  const bubbleClasses = [
    "voice-bubble",
    bubble.isActive ? "is-active" : "",
    bubble.isSample ? "is-sample" : "",
    bubble.isListening ? "is-listening" : "",
    bubble.isMuted ? "is-muted" : "",
  ]
    .filter(Boolean)
    .join(" ");

  const liveAudioReactive =
    active && ((bubble.isActive && sound) || (bubble.isListening && !bubble.isMuted));
  const clampedLevel = liveAudioReactive ? Math.max(0, Math.min(1, audioLevel)) : 0;
  const pillStretch = liveAudioReactive ? computeBubblePillStretch(clampedLevel) : 1;
  const bubbleStyle: CSSProperties = {
    "--vb-level": clampedLevel.toFixed(3),
    "--vb-stretch": pillStretch.toFixed(3),
  } as CSSProperties;

  return (
    <div
      className={bubbleClasses}
      id="voice-bubble"
      role="status"
      aria-label={bubble.ariaLabel}
      style={bubbleStyle}
    >
      <span className="vb-orb" aria-hidden="true" />
      <span className="vb-bars" aria-hidden="true">
        {BAR_FACTORS.map((factor, index) => {
          const dynamicScale = liveAudioReactive
            ? computeBubbleBarScale(clampedLevel, factor)
            : undefined;
          return (
            <i
              key={index}
              style={
                dynamicScale !== undefined
                  ? { transform: `scaleY(${dynamicScale.toFixed(3)})` }
                  : undefined
              }
            />
          );
        })}
      </span>
      <span className="vb-label" id="vb-label">
        {bubble.label}
      </span>
      {active && emotionEnabled && liveEmotion && !bubble.isMuted && (
        <span
          key={`${liveEmotion.emotion}-${liveEmotion.interim ? "interim" : "final"}`}
          className={`vb-emotion${liveEmotion.interim ? " is-interim" : ""}`}
          id="vb-emotion"
          title={`Caller tone: ${liveEmotion.title} (${Math.round(liveEmotion.confidence * 100)}%, ${liveEmotion.latencyMs}ms · ${liveEmotion.model})`}
          aria-label={`Caller emotion: ${liveEmotion.title}`}
        >
          <span className="vb-emotion-emoji" aria-hidden="true">
            {liveEmotion.emoji}
          </span>
          <span className="vb-emotion-title">
            {bubble.isActive ? `You · ${liveEmotion.title}` : liveEmotion.title}
          </span>
        </span>
      )}
    </div>
  );
}

/** Bottom call dock with Mic/Speaker/Avatar controls, organic audio-stretch bubble, primary CTA, and live stats. */
export default function CallDock({
  studio,
  consoleOpen,
  onAvatarCompatNotice,
  onAvatarLockedNotice,
}: CallDockProps) {
  const {
    active,
    phase,
    muted,
    sound,
    playingSample,
    subscribeAudioLevel,
    getAudioLevel,
    messages,
    persona,
    settings,
    tokenCount,
    tokenSplit,
    sessionCostUSD,
    sessionCostBounds,
    cascadeCost,
    lastTTFB,
    dockEmotion,
    liveEmotion,
    session,
    setMuted,
    toggleSound,
    updateBool,
    startBackend,
    endSession,
    resetToSetup,
  } = studio;

  const isCascade = settings.engine === "cascade";
  const isPostCall = !active && messages.length > 0;
  const avatarEnabled = Boolean(settings.avatarEnabled);
  const avatarCompatPaused = avatarEnabled && isCascade;
  const avatarLiveActive = isAvatarActive(settings);

  const bubble = resolveVoiceBubbleState({
    active,
    phase,
    sound,
    muted,
    playingSample,
    agentName: persona.agentName,
  });

  const handleToggleMic = () => {
    const nextMuted = !muted;
    setMuted(nextMuted);
    session.current?.setMic(!nextMuted);
  };

  const handleToggleAvatar = () => {
    if (active) {
      onAvatarLockedNotice();
      return;
    }
    const next = !avatarEnabled;
    updateBool("avatarEnabled", next);
    if (next && isCascade) {
      onAvatarCompatNotice();
    }
  };

  const isDuplex = !isCascade && isGeminiLiveDuplexModel(settings.model);
  const showLiveCacheStat = !isCascade && supportsLiveCacheDiscount(settings.model);
  const liveInTok = tokenSplit ? totalIn(tokenSplit) : 0;
  const liveCachedTok = tokenSplit ? tokenSplit.cachedIn : 0;
  const liveCachePct = liveInTok > 0 && liveCachedTok > 0
    ? Math.round((Math.min(liveCachedTok, liveInTok) / liveInTok) * 100)
    : 0;
  const duplexBilledSec = (tokenSplit?.duplexAudioSeconds ?? 0) + (tokenSplit?.duplexAudioVideoSeconds ?? 0);

  const startLabel = isCascade
    ? "Start Cascade call"
    : isDuplex
      ? "Start Duplex WebRTC"
      : avatarLiveActive
        ? "Start Live Avatar"
        : "Start Gemini Live";

  const sessionCostLabel = formatSessionCents({
    engine: settings.engine,
    model: settings.model,
    sessionCostUSD,
    cascadeCost,
    incomplete: sessionCostBounds.incomplete,
    estimated: sessionCostBounds.estimated,
  });

  const engineDisplay = isCascade
    ? settings.ttsModel === "google-tts"
      ? "cascade-chirp3"
      : settings.ttsModel
    : settings.model.replace(/-aistudio$/, "");

  const avatarAriaLabel = avatarCompatPaused
    ? "3.8 Live Avatar video (enabled, paused in Cascade mode)"
    : isCascade
      ? "3.8 Live Avatar video (Live mode only)"
      : "3.8 Live Avatar video";

  return (
    <footer className="call-dock" role="region" aria-label="Call controls">
      <div className="dock-left">
        <GlassButtonGroup
          material="clear"
          size="lg"
          aria-label="Audio and video controls"
          className="dock-glass-group"
        >
          <GlassButtonGroupItem
            id="btn-mic"
            aria-pressed={muted}
            aria-label="Mute microphone"
            className={`dock-group-btn${muted ? " is-danger" : ""}`}
            onClick={handleToggleMic}
          >
            {muted ? <MicOffIcon size={17} /> : <MicOnIcon size={17} />}
            <span className="dock-group-lbl">{muted ? "Muted" : "Mic"}</span>
          </GlassButtonGroupItem>

          <GlassButtonGroupSeparator />

          <GlassButtonGroupItem
            id="btn-spk"
            aria-pressed={!sound}
            aria-label="Mute speaker"
            className={`dock-group-btn${!sound ? " is-danger" : ""}`}
            onClick={toggleSound}
          >
            {sound ? <SpeakerOnIcon size={17} /> : <SpeakerOffIcon size={17} />}
            <span className="dock-group-lbl">{sound ? "Speaker" : "Spk off"}</span>
          </GlassButtonGroupItem>

          <GlassButtonGroupSeparator />

          <GlassButtonGroupItem
            id="btn-avatar"
            role="switch"
            aria-checked={avatarEnabled}
            aria-disabled={active ? true : undefined}
            title={active ? "End session or use Settings to toggle 3.8 Live Avatar" : undefined}
            aria-label={avatarAriaLabel}
            className={`dock-group-btn${
              avatarCompatPaused ? " is-warn" : avatarEnabled ? " is-accent" : ""
            }`}
            onClick={handleToggleAvatar}
          >
            {avatarEnabled ? <VideoOnIcon size={17} /> : <VideoOffIcon size={17} />}
            <span className="dock-group-lbl">{avatarCompatPaused ? "Paused" : "Avatar"}</span>
          </GlassButtonGroupItem>
        </GlassButtonGroup>
      </div>

      <div className="dock-center">
        {(!isPostCall || muted || playingSample) && (
          <VoiceBubble
            active={active}
            sound={sound}
            bubble={bubble}
            subscribeAudioLevel={subscribeAudioLevel}
            getAudioLevel={getAudioLevel}
            liveEmotion={dockEmotion}
            emotionEnabled={Boolean(settings.emotionPerception)}
          />
        )}

        {isPostCall && (
          <GlassButton
            size="md"
            pull={false}
            id="btn-dock-personas"
            icon={<ArrowLeftIcon />}
            iconPosition="start"
            onClick={resetToSetup}
          >
            All personas
          </GlassButton>
        )}

        {active ? (
          <GlassButton
            material="tinted"
            size="lg"
            id="btn-cta"
            className="bg-[#f43f5e] text-white dock-cta-end"
            icon={<PhoneEndIcon />}
            iconPosition="start"
            onClick={() => void endSession()}
          >
            End call
          </GlassButton>
        ) : (
          <GlassButton
            material="tinted"
            size="lg"
            id="btn-cta"
            className="bg-[#38bdf8] text-[#05121d] dock-cta-start"
            icon={<MicOnIcon />}
            iconPosition="start"
            onClick={() => void startBackend()}
          >
            {startLabel}
          </GlassButton>
        )}
      </div>

      <div className="dock-right" id="dock-right">
        {shouldShowDockSessionStats(active, isPostCall, consoleOpen) ? (
          <>
            <div className="dock-stat">
              <span className="k">{isDuplex ? "Billed" : "Tokens"}</span>
              <span className="v">
                {isDuplex
                  ? duplexBilledSec > 0
                    ? `${duplexBilledSec}s`
                    : "WebRTC"
                  : formatTokens(tokenCount)}
              </span>
            </div>
            {showLiveCacheStat && (!isDuplex || liveCachedTok > 0) && (
              <div
                className="dock-stat"
                title={
                  liveCachedTok > 0
                    ? `${liveCachedTok.toLocaleString()} cached input tokens out of ${liveInTok.toLocaleString()} (${liveCachePct}%, 95% discount)`
                    : liveInTok > 0
                      ? `0 cached tokens so far (${liveInTok.toLocaleString()} cumulative input). Gemini Live 1 enables implicit caching automatically on repeated session prefixes (no fixed published minimum; typically starts above ~4k tokens).`
                      : "Implicit context caching (95% discount when repeated session prefix warms up)"
                }
              >
                <span className="k">Cache</span>
                <span className={`v${liveCachedTok > 0 ? " fast" : ""}`}>
                  {liveCachedTok > 0
                    ? `${formatTokens(liveCachedTok)} · ${liveCachePct}%`
                    : liveInTok > 0
                      ? "0 · 0%"
                      : "0"}
                </span>
              </div>
            )}
            <div className="dock-stat">
              <span className="k">Cost</span>
              <span className="v">{sessionCostLabel}</span>
            </div>
            <div className="dock-stat">
              <span className="k">Last TTFB</span>
              <span
                className={`v${
                  lastTTFB !== null
                    ? isFastTtfbSeconds(lastTTFB / 1000, settings.engine)
                      ? " fast"
                      : " warn"
                    : ""
                }`}
              >
                {lastTTFB !== null ? formatLatencySeconds(lastTTFB / 1000) : "--"}
              </span>
            </div>
          </>
        ) : (
          <>
            <div className="dock-stat">
              <span className="k">Engine</span>
              <span className="v">{engineDisplay}</span>
            </div>
            <div className="dock-stat">
              <span className="k">Audio</span>
              <span className="v">24 kHz</span>
            </div>
          </>
        )}
      </div>
    </footer>
  );
}
