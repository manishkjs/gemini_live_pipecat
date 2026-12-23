/**
 * Gemini Live Pricing & Rate Cards Module
 * Official Google Gemini API Pricing:
 * - Gemini 2.5 Flash Native Audio: https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-native-audio
 * - Gemini 3.1 Flash Live Preview: https://ai.google.dev/gemini-api/docs/pricing#gemini-3.1-flash-live-preview
 *
 * This module contains rates for Gemini 2.5 Native Audio and Gemini 3.1 Live Preview.
 * Unsupported Live models show an unavailable rate; Cascade uses cascade-cost.ts.
 */

export type LivePricingTier =
  | "gemini-2.5"
  | "gemini-3.1"
  | "gemini-3.8"
  | "gemini-4"
  | "gemini-live-1"
  | "gemini-live-duplex-1";

export interface LiveRateCard {
  tier: LivePricingTier;
  displayName: string;
  badge: string;
  audioInPerMillion: number;
  audioOutPerMillion: number;
  textInPerMillion: number;
  textOutPerMillion: number;
  /** Implicit context-cache read rate per 1M text tokens (when discounted caching is supported). */
  cachedTextInPerMillion?: number;
  /** Implicit context-cache read rate per 1M audio tokens (when discounted caching is supported). */
  cachedAudioInPerMillion?: number;
  /** Implicit context-cache read rate per 1M image/video tokens (when discounted caching is supported). */
  cachedVideoInPerMillion?: number;
  /** Input image/video rate per 1M tokens (when priced). */
  videoInPerMillion?: number;
  /** Billing meter: token-billed (default) or duration + thinking tokens (`gemini-live-duplex-1`). */
  billingMode?: "token" | "duration";
  /** Audio-only session rate in USD per minute (duration-billed models). */
  audioPerMinuteUSD?: number;
  /** Audio + 1 FPS video session rate in USD per minute (duration-billed models). */
  audioVideoPerMinuteUSD?: number;
  estHourlyUSD: string;
  description: string;
}

export const LIVE_RATE_CARDS: Record<LivePricingTier, LiveRateCard> = {
  "gemini-2.5": {
    tier: "gemini-2.5",
    displayName: "Gemini 2.5 Flash Native Audio",
    badge: "2.5 Native Audio",
    audioInPerMillion: 3.00,
    audioOutPerMillion: 12.00,
    textInPerMillion: 0.50,
    textOutPerMillion: 2.00,
    estHourlyUSD: "$3.00/1M audio in · $12.00/1M audio out",
    description: "Paid Tier: $3.00/1M audio in, $12.00/1M audio out · $0.50/1M text in, $2.00/1M text out",
  },
  "gemini-3.1": {
    tier: "gemini-3.1",
    displayName: "Gemini 3.1 Flash Live Preview",
    badge: "3.1 Live Preview",
    audioInPerMillion: 3.00,
    audioOutPerMillion: 12.00,
    textInPerMillion: 0.75,
    textOutPerMillion: 4.50,
    estHourlyUSD: "$3.00/1M audio in · $12.00/1M audio out",
    description: "Paid Tier: $3.00/1M audio in ($0.005/min), $12.00/1M audio out ($0.018/min) · $0.75/1M text in, $4.50/1M text out",
  },
  "gemini-3.8": {
    tier: "gemini-3.8",
    displayName: "Gemini 3.8 Live",
    badge: "3.8 Live",
    audioInPerMillion: 3.00,
    audioOutPerMillion: 12.00,
    textInPerMillion: 0.75,
    textOutPerMillion: 4.50,
    estHourlyUSD: "$3.00/1M audio in · $12.00/1M audio out",
    description: "Paid Tier: $3.00/1M audio in ($0.005/min), $12.00/1M audio out ($0.018/min) · $0.75/1M text in, $4.50/1M text out",
  },
  "gemini-4": {
    tier: "gemini-4",
    displayName: "Gemini 4 Live",
    badge: "4 Live",
    audioInPerMillion: 3.00,
    audioOutPerMillion: 12.00,
    textInPerMillion: 0.75,
    textOutPerMillion: 4.50,
    estHourlyUSD: "$3.00/1M audio in · $12.00/1M audio out",
    description: "Paid Tier: $3.00/1M audio in ($0.005/min), $12.00/1M audio out ($0.018/min) · $0.75/1M text in, $4.50/1M text out",
  },
  "gemini-live-1": {
    tier: "gemini-live-1",
    displayName: "Gemini Live 1",
    badge: "Live 1 · 95% cache",
    audioInPerMillion: 3.00,
    audioOutPerMillion: 12.00,
    textInPerMillion: 0.75,
    textOutPerMillion: 4.50,
    videoInPerMillion: 1.00,
    cachedTextInPerMillion: 0.0375,
    cachedAudioInPerMillion: 0.15,
    cachedVideoInPerMillion: 0.05,
    billingMode: "token",
    estHourlyUSD: "$3.00/1M audio in ($0.15 cached) · $12.00/1M audio out",
    description: "Paid Tier: $0.75/$3.00/$1.00 in, $4.50/$12.00 out · 95% implicit cache ($0.0375 text, $0.15 audio, $0.05 video)",
  },
  "gemini-live-duplex-1": {
    tier: "gemini-live-duplex-1",
    displayName: "Gemini Live Duplex 1",
    badge: "Duplex 1 · WebRTC",
    audioInPerMillion: 0,
    audioOutPerMillion: 0,
    textInPerMillion: 1.50,
    textOutPerMillion: 7.50,
    cachedTextInPerMillion: 0.075,
    billingMode: "duration",
    audioPerMinuteUSD: 0.09,
    audioVideoPerMinuteUSD: 0.105,
    estHourlyUSD: "$0.09/min audio ($0.105/min + video) + thinking tokens",
    description: "Paid Tier (v1beta): $0.09/min audio, $0.105/min audio+video · Thinking: $1.50/1M in ($0.075 cached), $7.50/1M out",
  },
};

/**
 * Resolves the rate card for a given Gemini Live model identifier.
 * Returns null if the model is 3.5 or any unsupported Live model.
 */
export function getLiveRateCard(model: string): LiveRateCard | null {
  if (!model) return null;
  const clean = model
    .trim()
    .toLowerCase()
    .replace(/^models\//, "")
    .replace(/^google\//, "")
    .replace(/-aistudio$/, "");

  // No verified 3.5 Live rate card is configured here.
  if (clean.includes("3.5")) {
    return null;
  }

  // Gemini Live 1 (GA · BidiGenerateContent & Live Interactions · 95% implicit caching)
  if (clean === "gemini-live-1") {
    return LIVE_RATE_CARDS["gemini-live-1"];
  }

  // Gemini Live Duplex 1 (v1beta · Live Interactions WebRTC · duration + thinking tokens)
  if (clean === "gemini-live-duplex-1") {
    return LIVE_RATE_CARDS["gemini-live-duplex-1"];
  }

  // Gemini 4 Live (AI Studio merged Talker-Only + Thinker-Talker)
  if (clean === "gemini-4-live") {
    return LIVE_RATE_CARDS["gemini-4"];
  }

  // Gemini 3.8 Live (AI Studio & Vertex AI mirror)
  if (
    clean === "gemini-3.8-live" ||
    clean === "gemini-3.8-live-extended-thinking" ||
    clean === "gemini-3.8-live-preview" ||
    clean === "gemini-3.8-live-extended-thinking-preview" ||
    clean === "gemini-3.8-flash-live-preview"
  ) {
    return LIVE_RATE_CARDS["gemini-3.8"];
  }

  // Gemini 2.5 Flash Native Audio / Live (Vertex AI & AI Studio)
  if (/^(gemini-live-2\.5-flash(?:-native-audio)?|gemini-2\.5-flash-native-audio(?:-latest|-preview(?:-\d{2}-\d{4})?)?)$/.test(clean)) {
    return LIVE_RATE_CARDS["gemini-2.5"];
  }

  // Gemini 3.1 Flash Live Preview
  if (clean === "gemini-3.1-flash-live-preview") {
    return LIVE_RATE_CARDS["gemini-3.1"];
  }

  return null;
}

/**
 * Whether a numeric Live cost can be calculated from a configured rate card.
 * Unsupported Live models still display an unavailable-rate state in the UI.
 * Cascade uses its own provider request ledger and cost display.
 */
export function isLivePricingEligible(engine: string, model: string): boolean {
  if (engine !== "live") return false;
  return getLiveRateCard(model) !== null;
}

/** True when a Live model applies discounted implicit context-cache billing. */
export function supportsLiveCacheDiscount(model: string): boolean {
  const card = getLiveRateCard(model);
  return card?.cachedTextInPerMillion != null;
}

export interface UsageTokenData {
  prompt_token_count?: number | null;
  tool_use_prompt_token_count?: number | null;
  response_token_count?: number | null;
  thoughts_token_count?: number | null;
  cached_content_token_count?: number | null;
  total_token_count?: number | null;
  prompt_details?: { text?: number; audio?: number; video?: number; image?: number };
  tool_use_prompt_details?: { text?: number; audio?: number; video?: number; image?: number };
  response_details?: { text?: number; audio?: number; video?: number; image?: number };
  cache_details?: { text?: number; audio?: number; video?: number; image?: number };
  duplex_audio_seconds?: number | null;
  duplex_audio_video_seconds?: number | null;
  /** True while Duplex duration reflects a local live clock tick awaiting Google's final usage. */
  duplex_duration_estimated?: boolean | null;
}

export interface LiveCostBreakdown {
  audioInUSD: number;
  textInUSD: number;
  videoInUSD: number;
  /** Discounted cached input read cost (non-zero on `gemini-live-1` / `gemini-live-duplex-1` when cached hits occur). */
  cachedInUSD: number;
  /** Savings relative to uncached input rates for the cached tokens billed at the discounted rate. */
  cacheSavingsUSD: number;
  /** Session-time billing cost in USD for duration-billed models (`gemini-live-duplex-1`). */
  durationUSD: number;
  audioOutUSD: number;
  thoughtsUSD: number;
  textOutUSD: number;
  residualUSD: number;
  residualOutUSD: number;
  knownUSD: number;
  /** True when `cachedIn > 0` on a cache-discounted model lacked per-modality `cache_details` on mixed-modality input. */
  cacheSplitEstimated: boolean;
}

/**
 * Single source of truth for Gemini Live token-to-USD breakdown, shared by both
 * `calculateTurnCost` (session header / turn chips) and the Observability Drawer.
 *
 * Legacy Live models (`2.5`, `3.1`, `3.8`, `4`) do not offer context caching
 * discounts (`cachedTextInPerMillion` omitted -> `cachedInUSD === 0`).
 * `gemini-live-1` applies the 95% implicit cache read discount (`$0.0375` text,
 * `$0.15` audio, `$0.05` image/video per 1M tokens).
 * `gemini-live-duplex-1` bills session duration (`$0.09/min` audio, `$0.105/min`
 * audio+video) plus background thinking tokens (`$1.50` in / `$0.075` cached / `$7.50` out).
 */
export function computeLiveCostBreakdown(card: LiveRateCard, split: TokenSplit): LiveCostBreakdown {
  let cText = 0;
  let cAudio = 0;
  let cVideo = 0;
  let cacheSplitEstimated = false;

  if (card.cachedTextInPerMillion != null && split.cachedIn > 0) {
    const rawCText = split.cachedTextIn ?? 0;
    const rawCAudio = split.cachedAudioIn ?? 0;
    const rawCVideo = split.cachedVideoIn ?? 0;
    cText = Math.min(split.textIn, rawCText);
    cAudio = Math.min(split.audioIn, rawCAudio);
    cVideo = Math.min(split.videoIn, rawCVideo);
    cacheSplitEstimated = Boolean(split.cacheSplitEstimated);
    // If a caller constructed a TokenSplit manually with scalar cachedIn and no per-modality fields,
    // waterfall only the non-unattributed remainder so residual-only turns never steal later turns' textIn.
    let rem = Math.max(0, split.cachedIn - (cText + cAudio + cVideo) - (split.cachedUnattributedIn ?? 0));
    if (rem > 0) {
      const remText = Math.max(0, split.textIn - cText);
      const remAudio = Math.max(0, split.audioIn - cAudio);
      const remVideo = Math.max(0, split.videoIn - cVideo);
      const mixed = (remText > 0 ? 1 : 0) + (remAudio > 0 ? 1 : 0) + (remVideo > 0 ? 1 : 0) > 1;
      const addText = Math.min(remText, rem);
      cText += addText;
      rem -= addText;
      const addAudio = Math.min(remAudio, rem);
      cAudio += addAudio;
      rem -= addAudio;
      const addVideo = Math.min(remVideo, rem);
      cVideo += addVideo;
      if (mixed) cacheSplitEstimated = true;
    }
  }

  const uncachedText = Math.max(0, split.textIn - cText);
  const uncachedAudio = Math.max(0, split.audioIn - cAudio);
  const uncachedVideo = Math.max(0, split.videoIn - cVideo);

  const audioInUSD = (uncachedAudio * card.audioInPerMillion) / 1_000_000;
  const textInUSD = (uncachedText * card.textInPerMillion) / 1_000_000;
  const videoInUSD = card.videoInPerMillion != null ? (uncachedVideo * card.videoInPerMillion) / 1_000_000 : 0;

  let cachedInUSD = 0;
  let cacheSavingsUSD = 0;
  if (card.cachedTextInPerMillion != null && (cText > 0 || cAudio > 0 || cVideo > 0)) {
    const cTextRate = card.cachedTextInPerMillion;
    const cAudioRate = card.cachedAudioInPerMillion ?? card.cachedTextInPerMillion;
    const cVideoRate = card.cachedVideoInPerMillion ?? card.cachedTextInPerMillion;
    cachedInUSD = (cText * cTextRate + cAudio * cAudioRate + cVideo * cVideoRate) / 1_000_000;
    cacheSavingsUSD = (
      cText * Math.max(0, card.textInPerMillion - cTextRate) +
      cAudio * Math.max(0, card.audioInPerMillion - cAudioRate) +
      cVideo * Math.max(0, (card.videoInPerMillion ?? 0) - cVideoRate)
    ) / 1_000_000;
  }

  const durationUSD = card.billingMode === "duration"
    ? (
      ((split.duplexAudioSeconds ?? 0) * (card.audioPerMinuteUSD ?? 0)) +
      ((split.duplexAudioVideoSeconds ?? 0) * (card.audioVideoPerMinuteUSD ?? 0))
    ) / 60
    : 0;

  const audioOutUSD = (split.audioOut * card.audioOutPerMillion) / 1_000_000;
  const thoughtsUSD = (split.thoughtsOut * card.textOutPerMillion) / 1_000_000;
  const textOutUSD = (split.textOut * card.textOutPerMillion) / 1_000_000;
  const residualUSD = (split.residualIn * card.textInPerMillion) / 1_000_000;
  const residualOutUSD = (split.residualOut * (card.billingMode === "duration" ? card.textOutPerMillion : card.audioOutPerMillion)) / 1_000_000;
  const knownUSD = audioInUSD + textInUSD + videoInUSD + cachedInUSD + durationUSD + audioOutUSD + textOutUSD;
  return {
    audioInUSD,
    textInUSD,
    videoInUSD,
    cachedInUSD,
    cacheSavingsUSD,
    durationUSD,
    audioOutUSD,
    thoughtsUSD,
    textOutUSD,
    residualUSD,
    residualOutUSD,
    knownUSD,
    cacheSplitEstimated,
  };
}

export interface TurnCostResult {
  totalUSD: number;
  minUSD: number | null;
  maxUSD: number | null;
  residualOutputTokens: number;
  audioInUSD: number;
  audioOutUSD: number;
  textInUSD: number;
  cachedInUSD: number;
  textOutUSD: number;
  thoughtsTokens: number;
  thoughtsUSD: number;
  /**
   * Prompt tokens that `prompt_token_count` bills but `prompt_tokens_details`
   * never attributes to a modality. Non-zero on `gemini-3.1-flash-live-preview`
   * on every turn (b/560037988); zero on 2.5 and 3.5, which reconcile exactly.
   */
  residualTokens: number;
  residualUSD: number;
  /**
   * Unpriced modality token counts (e.g. Live Avatar video output or image/video input)
   * for which no verified per-token rate card exists.
   */
  unpricedTokens: {
    videoIn: number;
    videoOut: number;
  };
  /**
   * True when unpriced modalities (video/image input or output) are present,
   * making `totalUSD` a partial audio/text subtotal while the full total is unavailable.
   */
  incomplete: boolean;
  /**
   * True when any part of this figure rests on an assumption rather than on
   * reported modality detail — either because details were absent entirely, or
   * because they did not sum to the reported token count.
   */
  estimated: boolean;
  tier: LivePricingTier;
  rateCard: LiveRateCard;
}

/**
 * Estimates model cost, preserving uncertainty when modality detail is incomplete.
 */
export function calculateTurnCost(model: string, usage?: UsageTokenData | null): TurnCostResult | null {
  if (!usage) return null;
  const card = getLiveRateCard(model);
  if (!card) return null;

  const counters = [
    usage.prompt_token_count,
    usage.tool_use_prompt_token_count,
    usage.response_token_count,
    usage.thoughts_token_count,
    usage.total_token_count,
    usage.duplex_audio_seconds,
    usage.duplex_audio_video_seconds,
  ];
  const details = [
    ...Object.values(usage.prompt_details ?? {}),
    ...Object.values(usage.tool_use_prompt_details ?? {}),
    ...Object.values(usage.response_details ?? {}),
    ...Object.values(usage.cache_details ?? {}),
  ];
  if ([...counters, ...details].some(n => n != null && (!Number.isSafeInteger(n) || n < 0))) return null;
  const split = accumulateSplit(EMPTY_TOKEN_SPLIT, usage);
  const pdSum = Object.values(usage.prompt_details ?? {}).reduce((s, v) => s + (v ?? 0), 0);
  const tpdSum = Object.values(usage.tool_use_prompt_details ?? {}).reduce((s, v) => s + (v ?? 0), 0);
  const attributedIn = split.audioIn + split.textIn + split.videoIn;
  const attributedOut = split.audioOut + (split.textOut - split.thoughtsOut) + split.videoOut;
  const hasInputTotal = usage.prompt_token_count != null || usage.tool_use_prompt_token_count != null;
  const inputTotal = (usage.prompt_token_count ?? 0) + (usage.tool_use_prompt_token_count ?? 0);
  if ((usage.prompt_token_count != null && pdSum > usage.prompt_token_count) ||
      (usage.tool_use_prompt_token_count != null && tpdSum > usage.tool_use_prompt_token_count) ||
      (hasInputTotal && attributedIn > inputTotal) ||
      (usage.response_token_count != null && attributedOut > usage.response_token_count)) return null;
  const {
    audioInUSD,
    textInUSD,
    cachedInUSD,
    audioOutUSD,
    thoughtsUSD,
    textOutUSD,
    residualUSD,
    residualOutUSD,
    knownUSD,
    cacheSplitEstimated,
  } = computeLiveCostBreakdown(card, split);
  const incomplete = (split.videoIn > 0 && card.videoInPerMillion == null && card.billingMode !== "duration") || split.videoOut > 0;
  // Unknown modalities have a range when all present modalities are priced.
  // When unpriced modalities (video/image) are present, the total is incomplete
  // and must never be presented as a finite min/max range.
  const minInRate = card.billingMode === "duration" ? card.textInPerMillion : Math.min(card.textInPerMillion, card.audioInPerMillion);
  const maxInRate = card.billingMode === "duration" ? card.textInPerMillion : Math.max(card.textInPerMillion, card.audioInPerMillion);
  const minOutRate = card.billingMode === "duration" ? card.textOutPerMillion : Math.min(card.textOutPerMillion, card.audioOutPerMillion);
  const maxOutRate = card.billingMode === "duration" ? card.textOutPerMillion : Math.max(card.textOutPerMillion, card.audioOutPerMillion);
  const minUSD = incomplete ? null : knownUSD
    + (split.residualIn * minInRate + split.residualOut * minOutRate) / 1_000_000;
  const maxUSD = incomplete ? null : knownUSD
    + (split.residualIn * maxInRate + split.residualOut * maxOutRate) / 1_000_000;
  const isDuration = card.billingMode === "duration";
  return {
    totalUSD: knownUSD + residualUSD + residualOutUSD,
    minUSD, maxUSD, audioInUSD, textInUSD, cachedInUSD, audioOutUSD, textOutUSD,
    thoughtsTokens: split.thoughtsOut, thoughtsUSD,
    residualTokens: split.residualIn, residualOutputTokens: split.residualOut, residualUSD,
    unpricedTokens: { videoIn: card.videoInPerMillion != null || isDuration ? 0 : split.videoIn, videoOut: split.videoOut },
    incomplete,
    estimated: Boolean(usage.duplex_duration_estimated) || cacheSplitEstimated || split.residualIn > 0 || split.residualOut > 0 ||
      (!isDuration && (usage.prompt_token_count == null || usage.response_token_count == null)),
    tier: card.tier, rateCard: card,
  };
}

/**
 * Formats a fractional USD value into human-friendly currency.
 * Handles sub-cent amounts gracefully (e.g., $0.0014, <$0.0001, $1.23).
 */
export function formatCost(usd: number): string {
  if (!usd || usd <= 0) return "$0.0000";
  if (usd < 0.0001) return "<$0.0001";
  if (usd < 0.01) return `$${usd.toFixed(4)}`;
  if (usd < 1.0) return `$${usd.toFixed(4)}`;
  return `$${usd.toFixed(2)}`;
}

/**
 * Estimates LLM token count for a text string.
 *
 * Script-aware, and mirrors `estimate_tokens()` in `server/agent_live.py` so
 * the two halves of the app never disagree about the size of a prompt. Latin
 * text runs ~3.8 characters per token; Devanagari runs closer to ~1.8, so a
 * single divisor would let a Hindi instruction blow the budget while the
 * counter still read comfortably under it.
 */
export function estimateTokens(text: string): number {
  const t = text?.trim();
  if (!t) return 0;
  let nonAscii = 0;
  for (const ch of t) {
    const c = ch.codePointAt(0)!;
    if (c > 0x007f) nonAscii++;
  }
  return Math.max(1, Math.round(nonAscii / 1.8 + (t.length - nonAscii) / 3.8));
}

/* ==========================================================================
   SESSION TOKEN SPLIT
   --------------------------------------------------------------------------
   A single "Tokens: 16,562" figure is close to meaningless for a duplex voice
   call, because the four buckets it merges are priced 24x apart end to end
   ($0.50/M text-in vs $12.00/M audio-out). A session that is 80% audio costs
   roughly six times one of the same token count that is 80% text.

   These helpers keep the split honest in two ways the flat counter cannot:
     - `residualIn` carries prompt tokens that `prompt_token_count` bills but
       `prompt_tokens_details` never attributes (b/560037988). They are real
       money and must not silently vanish into the text bucket.
     - Accumulation is pure, so it can only ever be driven by the discrete
       per-turn `usage` event, never by a streaming chunk callback.
   ========================================================================== */

export interface TokenSplit {
  textIn: number;
  audioIn: number;
  /** Cached prompt tokens (`cached_content_token_count`), subset of `totalIn`. */
  cachedIn: number;
  /** Per-modality cached prompt tokens (includes per-turn fallback allocation for exact header/drawer parity). */
  cachedTextIn?: number;
  cachedAudioIn?: number;
  cachedVideoIn?: number;
  /** Cached tokens on turns whose prompt had unattributed residual input (never reallocated onto other turns). */
  cachedUnattributedIn?: number;
  /** True when at least one turn lacked complete `cache_details` on mixed-modality input. */
  cacheSplitEstimated?: boolean;
  /** Cumulative billed session seconds for duration-billed models (`gemini-live-duplex-1`). */
  duplexAudioSeconds?: number;
  duplexAudioVideoSeconds?: number;
  /** Input video/image tokens (`prompt_tokens_details[VIDEO|IMAGE]`). */
  videoIn: number;
  /** Billed on input but unattributed to any modality by the server. */
  residualIn: number;
  textOut: number;
  audioOut: number;
  /** Live Avatar video/image tokens (`response_tokens_details[VIDEO]`). */
  videoOut: number;
  /** Thinking tokens (`thoughts_token_count`), also included in `textOut` at $4.50/1M. */
  thoughtsOut: number;
  /** Output tokens the server billed but left unattributed. */
  residualOut: number;
}

export const EMPTY_TOKEN_SPLIT: TokenSplit = {
  textIn: 0,
  audioIn: 0,
  cachedIn: 0,
  videoIn: 0,
  residualIn: 0,
  textOut: 0,
  audioOut: 0,
  videoOut: 0,
  thoughtsOut: 0,
  residualOut: 0,
};

export function totalIn(s: TokenSplit): number {
  return s.textIn + s.audioIn + s.videoIn + s.residualIn;
}

export function totalOut(s: TokenSplit): number {
  return s.textOut + s.audioOut + s.videoOut + s.residualOut;
}

/**
 * Folds one turn's `usage` payload into the running session split.
 *
 * Pure and total: an absent or malformed payload returns the accumulator
 * untouched rather than poisoning the session counters with NaN.
 */
export function accumulateSplit(acc: TokenSplit, usage?: UsageTokenData | null): TokenSplit {
  if (!usage) return acc;

  const num = (v: unknown) => (typeof v === "number" && Number.isSafeInteger(v) && v >= 0 ? v : 0);

  const pd = (usage.prompt_details || {}) as Record<string, number>;
  const tpd = (usage.tool_use_prompt_details || {}) as Record<string, number>;
  const rd = (usage.response_details || {}) as Record<string, number>;
  const cd = (usage.cache_details || {}) as Record<string, number>;

  const modality = (details: Record<string, number>, name: string) => Object.entries(details)
    .filter(([key]) => key.toLowerCase().replace(/^modality\./, "") === name)
    .reduce((sum, [, value]) => sum + num(value), 0);
  const promptTextIn = modality(pd, "text");
  const promptAudioIn = modality(pd, "audio");
  const promptVideoIn = modality(pd, "video") + modality(pd, "image");
  const toolTextIn = modality(tpd, "text");
  const toolAudioIn = modality(tpd, "audio");
  const toolVideoIn = modality(tpd, "video") + modality(tpd, "image");
  const textIn = promptTextIn + toolTextIn;
  const audioIn = promptAudioIn + toolAudioIn;
  const videoIn = promptVideoIn + toolVideoIn;
  const textOut = modality(rd, "text");
  const audioOut = modality(rd, "audio");
  const videoOut = modality(rd, "video") + modality(rd, "image");
  const thoughtsOut = num(usage.thoughts_token_count);

  const promptTotal = num(usage.prompt_token_count);
  const toolPromptTotal = num(usage.tool_use_prompt_token_count);
  const responseTotal = num(usage.response_token_count);
  let cachedTextIn = Math.min(textIn, modality(cd, "text"));
  let cachedAudioIn = Math.min(audioIn, modality(cd, "audio"));
  let cachedVideoIn = Math.min(videoIn, modality(cd, "video") + modality(cd, "image"));
  const cachedFromDetails = cachedTextIn + cachedAudioIn + cachedVideoIn;
  const hasInputTotal = usage.prompt_token_count != null || usage.tool_use_prompt_token_count != null;
  const promptCap = hasInputTotal ? (promptTotal + toolPromptTotal) : (textIn + audioIn + videoIn);
  const cachedIn = promptCap > 0
    ? Math.min(promptCap, Math.max(num(usage.cached_content_token_count), cachedFromDetails))
    : 0;
  // Allocate any scalar cachedIn remainder on this turn so summing per-turn costs always equals
  // computeLiveCostBreakdown(accumulatedSplit) even when some turns omit cache_tokens_details.
  let turnCacheEstimated = false;
  let remCached = Math.max(0, cachedIn - cachedFromDetails);
  if (remCached > 0) {
    const remText = Math.max(0, textIn - cachedTextIn);
    const remAudio = Math.max(0, audioIn - cachedAudioIn);
    const remVideo = Math.max(0, videoIn - cachedVideoIn);
    const mixed = (remText > 0 ? 1 : 0) + (remAudio > 0 ? 1 : 0) + (remVideo > 0 ? 1 : 0) > 1;
    const addText = Math.min(remText, remCached);
    cachedTextIn += addText;
    remCached -= addText;
    const addAudio = Math.min(remAudio, remCached);
    cachedAudioIn += addAudio;
    remCached -= addAudio;
    const addVideo = Math.min(remVideo, remCached);
    cachedVideoIn += addVideo;
    remCached -= addVideo;
    turnCacheEstimated = mixed;
  }
  const cachedUnattributedIn = remCached;
  const duplexAudioSeconds = num(usage.duplex_audio_seconds);
  const duplexAudioVideoSeconds = num(usage.duplex_audio_video_seconds);
  const promptResidualIn = Math.max(0, promptTotal - promptTextIn - promptAudioIn - promptVideoIn);
  const toolResidualIn = Math.max(0, toolPromptTotal - toolTextIn - toolAudioIn - toolVideoIn);

  const next: TokenSplit = {
    textIn: acc.textIn + textIn,
    audioIn: acc.audioIn + audioIn,
    cachedIn: acc.cachedIn + cachedIn,
    videoIn: acc.videoIn + videoIn,
    residualIn: acc.residualIn + promptResidualIn + toolResidualIn,
    // Per Google Gemini pricing, thoughts_token_count is billed at the Output Text rate ($4.50/1M)
    textOut: acc.textOut + textOut + thoughtsOut,
    audioOut: acc.audioOut + audioOut,
    videoOut: acc.videoOut + videoOut,
    thoughtsOut: acc.thoughtsOut + thoughtsOut,
    residualOut: acc.residualOut + Math.max(0, responseTotal - textOut - audioOut - videoOut),
  };
  const nextCText = (acc.cachedTextIn ?? 0) + cachedTextIn;
  const nextCAudio = (acc.cachedAudioIn ?? 0) + cachedAudioIn;
  const nextCVideo = (acc.cachedVideoIn ?? 0) + cachedVideoIn;
  const nextCUnattr = (acc.cachedUnattributedIn ?? 0) + cachedUnattributedIn;
  const nextDurAudio = (acc.duplexAudioSeconds ?? 0) + duplexAudioSeconds;
  const nextDurAv = (acc.duplexAudioVideoSeconds ?? 0) + duplexAudioVideoSeconds;
  if (nextCText > 0 || acc.cachedTextIn !== undefined) next.cachedTextIn = nextCText;
  if (nextCAudio > 0 || acc.cachedAudioIn !== undefined) next.cachedAudioIn = nextCAudio;
  if (nextCVideo > 0 || acc.cachedVideoIn !== undefined) next.cachedVideoIn = nextCVideo;
  if (nextCUnattr > 0 || acc.cachedUnattributedIn !== undefined) next.cachedUnattributedIn = nextCUnattr;
  if (turnCacheEstimated || acc.cacheSplitEstimated) next.cacheSplitEstimated = true;
  if (nextDurAudio > 0 || acc.duplexAudioSeconds !== undefined) next.duplexAudioSeconds = nextDurAudio;
  if (nextDurAv > 0 || acc.duplexAudioVideoSeconds !== undefined) next.duplexAudioVideoSeconds = nextDurAv;
  return next;
}

/** Compact token count for dense UI: 847, 1.2k, 16.6k. */
export function formatTokens(n: number): string {
  if (n < 1000) return String(n);
  return `${(n / 1000).toFixed(1)}k`;
}
