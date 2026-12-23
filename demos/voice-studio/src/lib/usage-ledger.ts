import {
  accumulateSplit,
  calculateTurnCost,
  EMPTY_TOKEN_SPLIT,
  getLiveRateCard,
  type TokenSplit,
  type UsageTokenData,
} from "./pricing.ts";

export type UsageRecord = UsageTokenData & {
  event_id?: string;
  session_id?: string;
  response_id?: string;
  service?: string;
  model?: string;
  revision?: number;
  phase?: "interim" | "final";
};

/** One finalized provider request per entry. Equal counts are not identities. */
export class UsageLedger {
  private records = new Map<string, UsageRecord>();
  private seen = new Set<string>();
  private legacySequence = 0;

  ingest(record: UsageRecord): boolean {
    if (record.phase === "interim") return false;
    for (const value of [
      record.prompt_token_count,
      record.tool_use_prompt_token_count,
      record.response_token_count,
      record.total_token_count,
      record.duplex_audio_seconds,
      record.duplex_audio_video_seconds,
    ]) {
      if (value != null && (!Number.isSafeInteger(value) || value < 0)) return false;
    }
    if (record.event_id && this.seen.has(record.event_id)) return false;
    const key = record.response_id
      ? `${record.session_id ?? ""}:${record.service ?? "llm"}:${record.response_id}`
      : record.event_id ?? `legacy:${++this.legacySequence}`;
    const previous = this.records.get(key);
    if (previous && (record.revision ?? 0) <= (previous.revision ?? 0)) return false;
    if (record.event_id) this.seen.add(record.event_id);
    this.records.set(key, record);
    return true;
  }

  snapshot(engine: string, model: string) {
    let tokens = 0, costUSD = 0, minUSD: number | null = 0, maxUSD: number | null = 0;
    let estimated = false, complete = true, incomplete = false;
    let split: TokenSplit = { ...EMPTY_TOKEN_SPLIT };
    for (const record of this.records.values()) {
      const toolDetailSum = Object.values(record.tool_use_prompt_details ?? {}).reduce(
        (sum, val) => sum + (typeof val === "number" && Number.isSafeInteger(val) && val >= 0 ? val : 0),
        0,
      );
      const recordTokens = record.total_token_count ?? (
        (record.prompt_token_count ?? 0)
        + (record.tool_use_prompt_token_count ?? toolDetailSum)
        + (record.response_token_count ?? 0)
      );
      if (engine === "live") {
        const effectiveModel = record.model ?? model;
        const cost = calculateTurnCost(effectiveModel, record);
        if (cost) {
          tokens += recordTokens;
          split = accumulateSplit(split, record);
          costUSD += cost.totalUSD;
          estimated ||= cost.estimated;
          if (cost.incomplete) {
            incomplete = true;
            complete = false;
            minUSD = null;
            maxUSD = null;
          } else if (!incomplete && minUSD !== null && maxUSD !== null && cost.minUSD !== null && cost.maxUSD !== null) {
            minUSD += cost.minUSD;
            maxUSD += cost.maxUSD;
          }
        } else {
          // Only fold unpriced models into split/tokens; skip records rejected as malformed
          // so header cost and observability drawer split stay in exact parity.
          if (getLiveRateCard(effectiveModel) === null) {
            tokens += recordTokens;
            split = accumulateSplit(split, record);
          }
          estimated = true;
          complete = false;
          minUSD = null;
          maxUSD = null;
        }
      } else {
        tokens += recordTokens;
        split = accumulateSplit(split, record);
      }
    }
    return { tokens, split, costUSD, minUSD, maxUSD, estimated, complete, incomplete };
  }
}
