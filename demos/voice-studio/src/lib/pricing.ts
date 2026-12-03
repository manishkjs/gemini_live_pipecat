/**
 * Gemini Live Pricing & Rate Cards Module
 * Official Google Gemini API Pricing:
 * - Gemini 2.5 Flash Native Audio: https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash-native-audio
 * - Gemini 3.1 Flash Live Preview: https://ai.google.dev/gemini-api/docs/pricing#gemini-3.1-flash-live-preview
 *
 * This module contains rates for Gemini 2.5 Native Audio and Gemini 3.1 Live Preview.
 * Unsupported Live models show an unavailable rate; Cascade uses cascade-cost.ts.
 */

export type LivePricingTier = "gemini-2.5" | "gemini-3.1" | "gemini-3.8" | "gemini-4";

export interface LiveRateCard {
  tier: LivePricingTier;
  displayName: string;
  badge: string;
  audioInPerMillion: number;
  audioOutPerMillion: number;
  textInPerMillion: number;
  textOutPerMillion: number;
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
};

/**
 * Resolves the rate card for a given Gemini Live model identifier.
 * Returns null if the model is 3.5 or any unsupported Live model.
 */
export function getLiveRateCard(model: string): LiveRateCard | null {
  if (!model) return null;
  const clean = model.toLowerCase().replace(/-aistudio$/, "");

  // No verified 3.5 Live rate card is configured here.
  if (clean.includes("3.5")) {
    return null;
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

export interface UsageTokenData {
  prompt_token_count?: number | null;
  response_token_count?: number | null;
  thoughts_token_count?: number | null;
  cached_content_token_count?: number | null;
  total_token_count?: number | null;
  prompt_details?: { text?: number; audio?: number; video?: number; image?: number };
  response_details?: { text?: number; audio?: number; video?: number; image?: number };
}

export interface LiveCostBreakdown {
  audioInUSD: number;
  textInUSD: number;
  cachedInUSD: number;
  audioOutUSD: number;
  thoughtsUSD: number;
  textOutUSD: number;
  residualUSD: number;
  knownUSD: number;
}

/**
 * Single source of truth for Live token-to-USD breakdown, shared by both
 * `calculateTurnCost` (session header / turn chips) and the Observability Drawer.
 * Implicit prefix caching discounts leading text tokens first (at 10%), then any
 * overflow against audio tokens (at 10%). When `cachedIn === 0`, all input tokens
 * bill at full rate.
 */
export function computeLiveCostBreakdown(card: LiveRateCard, split: TokenSplit): LiveCostBreakdown {
  const hasExplicitCacheSplit =
    (split.cachedTextIn ?? 0) > 0 || (split.cachedAudioIn ?? 0) > 0 || split.cachedIn === 0;
  const cachedTextIn = hasExplicitCacheSplit
    ? Math.min(split.cachedTextIn ?? 0, split.textIn)
    : Math.min(split.cachedIn, split.textIn);
  const cachedAudioIn = hasExplicitCacheSplit
    ? Math.min(split.cachedAudioIn ?? 0, split.audioIn)
    : Math.min(Math.max(0, split.cachedIn - cachedTextIn), split.audioIn);
  const cachedResidualIn = Math.min(Math.max(0, split.cachedIn - cachedTextIn - cachedAudioIn), split.residualIn);
  const uncachedTextIn = Math.max(0, split.textIn - cachedTextIn);
  const uncachedAudioIn = Math.max(0, split.audioIn - cachedAudioIn);
  const uncachedResidualIn = Math.max(0, split.residualIn - cachedResidualIn);
  const audioInUSD = (uncachedAudioIn * card.audioInPerMillion) / 1_000_000;
  const textInUSD = (uncachedTextIn * card.textInPerMillion) / 1_000_000;
  const cachedInUSD =
    ((cachedTextIn + cachedResidualIn) * (card.textInPerMillion * 0.1) +
      cachedAudioIn * (card.audioInPerMillion * 0.1)) / 1_000_000;
  const audioOutUSD = (split.audioOut * card.audioOutPerMillion) / 1_000_000;
  const thoughtsUSD = (split.thoughtsOut * card.textOutPerMillion) / 1_000_000;
  const textOutUSD = (split.textOut * card.textOutPerMillion) / 1_000_000;
  const residualUSD = (uncachedResidualIn * card.textInPerMillion) / 1_000_000;
  const knownUSD = audioInUSD + textInUSD + cachedInUSD + audioOutUSD + textOutUSD;
  return { audioInUSD, textInUSD, cachedInUSD, audioOutUSD, thoughtsUSD, textOutUSD, residualUSD, knownUSD };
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
    usage.response_token_count,
    usage.thoughts_token_count,
    usage.cached_content_token_count,
    usage.total_token_count,
  ];
  const details = [...Object.values(usage.prompt_details ?? {}), ...Object.values(usage.response_details ?? {})];
  if ([...counters, ...details].some(n => n != null && (!Number.isSafeInteger(n) || n < 0))) return null;
  const split = accumulateSplit(EMPTY_TOKEN_SPLIT, usage);
  const attributedIn = split.audioIn + split.textIn + split.videoIn;
  const attributedOut = split.audioOut + (split.textOut - split.thoughtsOut) + split.videoOut;
  if ((usage.prompt_token_count != null && attributedIn > usage.prompt_token_count) ||
      (usage.cached_content_token_count != null && usage.prompt_token_count != null &&
       usage.cached_content_token_count > usage.prompt_token_count) ||
      (usage.response_token_count != null && attributedOut > usage.response_token_count)) return null;
  const {
    audioInUSD,
    textInUSD,
    cachedInUSD,
    audioOutUSD,
    thoughtsUSD,
    textOutUSD,
    residualUSD,
    knownUSD,
  } = computeLiveCostBreakdown(card, split);
  const incomplete = split.videoIn > 0 || split.videoOut > 0;
  // Unknown modalities have a range when all present modalities are priced.
  // When unpriced modalities (video/image) are present, the total is incomplete
  // and must never be presented as a finite min/max range.
  const cachedResidualIn = Math.min(
    Math.max(0, split.cachedIn - (split.cachedTextIn ?? 0) - (split.cachedAudioIn ?? 0)),
    split.residualIn,
  );
  const uncachedResidualIn = Math.max(0, split.residualIn - cachedResidualIn);
  const minInRate = Math.min(card.textInPerMillion, card.audioInPerMillion);
  const maxInRate = Math.max(card.textInPerMillion, card.audioInPerMillion);
  const minUSD = incomplete ? null : knownUSD
    + (cachedResidualIn * (minInRate - card.textInPerMillion) * 0.1
      + uncachedResidualIn * minInRate
      + split.residualOut * Math.min(card.textOutPerMillion, card.audioOutPerMillion)) / 1_000_000;
  const maxUSD = incomplete ? null : knownUSD
    + (cachedResidualIn * (maxInRate - card.textInPerMillion) * 0.1
      + uncachedResidualIn * maxInRate
      + split.residualOut * Math.max(card.textOutPerMillion, card.audioOutPerMillion)) / 1_000_000;
  return {
    totalUSD: knownUSD + residualUSD + split.residualOut * card.audioOutPerMillion / 1_000_000,
    minUSD, maxUSD, audioInUSD, textInUSD, cachedInUSD, audioOutUSD, textOutUSD,
    thoughtsTokens: split.thoughtsOut, thoughtsUSD,
    residualTokens: split.residualIn, residualOutputTokens: split.residualOut, residualUSD,
    unpricedTokens: { videoIn: split.videoIn, videoOut: split.videoOut },
    incomplete,
    estimated: split.residualIn > 0 || split.residualOut > 0 ||
      usage.prompt_token_count == null || usage.response_token_count == null,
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
  /** Per-turn accumulated cached text tokens so session drawer equals sum of turn costs. */
  cachedTextIn?: number;
  /** Per-turn accumulated cached audio tokens so session drawer equals sum of turn costs. */
  cachedAudioIn?: number;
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
  cachedTextIn: 0,
  cachedAudioIn: 0,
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
  const rd = (usage.response_details || {}) as Record<string, number>;

  const modality = (details: Record<string, number>, name: string) => Object.entries(details)
    .filter(([key]) => key.toLowerCase().replace(/^modality\./, "") === name)
    .reduce((sum, [, value]) => sum + num(value), 0);
  const textIn = modality(pd, "text");
  const audioIn = modality(pd, "audio");
  const videoIn = modality(pd, "video") + modality(pd, "image");
  const textOut = modality(rd, "text");
  const audioOut = modality(rd, "audio");
  const videoOut = modality(rd, "video") + modality(rd, "image");
  const thoughtsOut = num(usage.thoughts_token_count);

  const promptTotal = num(usage.prompt_token_count);
  const responseTotal = num(usage.response_token_count);
  const cachedIn = Math.min(promptTotal || Number.MAX_SAFE_INTEGER, num(usage.cached_content_token_count));
  const cachedTextIn = Math.min(cachedIn, textIn);
  const cachedAudioIn = Math.min(Math.max(0, cachedIn - cachedTextIn), audioIn);

  return {
    textIn: acc.textIn + textIn,
    audioIn: acc.audioIn + audioIn,
    cachedIn: acc.cachedIn + cachedIn,
    cachedTextIn: (acc.cachedTextIn ?? 0) + cachedTextIn,
    cachedAudioIn: (acc.cachedAudioIn ?? 0) + cachedAudioIn,
    videoIn: acc.videoIn + videoIn,
    residualIn: acc.residualIn + Math.max(0, promptTotal - textIn - audioIn - videoIn),
    // Per Google Gemini pricing, thoughts_token_count is billed at the Output Text rate ($4.50/1M)
    textOut: acc.textOut + textOut + thoughtsOut,
    audioOut: acc.audioOut + audioOut,
    videoOut: acc.videoOut + videoOut,
    thoughtsOut: acc.thoughtsOut + thoughtsOut,
    residualOut: acc.residualOut + Math.max(0, responseTotal - textOut - audioOut - videoOut),
  };
}

/** Compact token count for dense UI: 847, 1.2k, 16.6k. */
export function formatTokens(n: number): string {
  if (n < 1000) return String(n);
  return `${(n / 1000).toFixed(1)}k`;
}
