import test from 'node:test';
import assert from 'node:assert/strict';
import {
  getLiveRateCard,
  isLivePricingEligible,
  calculateTurnCost,
  computeLiveCostBreakdown,
  accumulateSplit,
  EMPTY_TOKEN_SPLIT,
  formatCost,
  LIVE_RATE_CARDS,
} from '../src/lib/pricing.ts';
import { getGemini38TtsRateLabel } from '../src/lib/voice-session.ts';

test('rate card resolution matches 2.5 models correctly with official pricing', () => {
  const models = [
    'gemini-live-2.5-flash-native-audio',
    'gemini-live-2.5-flash',
    'gemini-2.5-flash-native-audio-latest',
  ];
  for (const model of models) {
    const card = getLiveRateCard(model);
    assert.ok(card, `Should find rate card for ${model}`);
    assert.equal(card.tier, 'gemini-2.5');
    assert.equal(card.audioInPerMillion, 3.00);
    assert.equal(card.audioOutPerMillion, 12.00);
    assert.equal(card.textInPerMillion, 0.50);
    assert.equal(card.textOutPerMillion, 2.00);
  }
});

test('rate card resolution matches 3.1 and 3.8 Live models (AI Studio & Vertex AI) with official pricing', () => {
  const models31 = [
    'gemini-3.1-flash-live-preview',
  ];
  for (const model of models31) {
    const card = getLiveRateCard(model);
    assert.ok(card, `Should find rate card for ${model}`);
    assert.equal(card.tier, 'gemini-3.1');
    assert.equal(card.audioInPerMillion, 3.00);
    assert.equal(card.audioOutPerMillion, 12.00);
    assert.equal(card.textInPerMillion, 0.75);
    assert.equal(card.textOutPerMillion, 4.50);
  }

  const models38 = [
    'gemini-3.8-live',
    'gemini-3.8-live-extended-thinking',
    'gemini-3.8-live-preview',
    'gemini-3.8-live-extended-thinking-preview',
  ];
  for (const model of models38) {
    const card = getLiveRateCard(model);
    assert.ok(card, `Should find rate card for ${model}`);
    assert.equal(card.tier, 'gemini-3.8');
    assert.equal(card.audioInPerMillion, 3.00);
    assert.equal(card.audioOutPerMillion, 12.00);
    assert.equal(card.textInPerMillion, 0.75);
    assert.equal(card.textOutPerMillion, 4.50);
  }

  const card4 = getLiveRateCard('gemini-4-live');
  assert.ok(card4, 'Should find rate card for gemini-4-live');
  assert.equal(card4.tier, 'gemini-4');
  assert.equal(card4.audioInPerMillion, 3.00);
  assert.equal(card4.audioOutPerMillion, 12.00);
  assert.equal(card4.textInPerMillion, 0.75);
  assert.equal(card4.textOutPerMillion, 4.50);
  assert.equal(isLivePricingEligible('live', 'gemini-4-live'), true);
});

test('strictly NO pricing data for 3.5 models per user requirement', () => {
  const models35 = [
    'gemini-3.5-flash-live-preview',
    'gemini-3.5-flash-lite-live-preview',
    'gemini-3.5-live-preview',
    'gemini-3.5-live-extended-thinking-preview',
  ];
  for (const model of models35) {
    assert.equal(getLiveRateCard(model), null, `Rate card for ${model} must be null`);
    assert.equal(isLivePricingEligible('live', model), false, `Live pricing for ${model} must be false`);
  }
});

test('isLivePricingEligible enforces live-flow-only visibility', () => {
  // Live engine with supported 2.5 and 3.1 models
  assert.equal(isLivePricingEligible('live', 'gemini-live-2.5-flash-native-audio'), true);
  assert.equal(isLivePricingEligible('live', 'gemini-live-2.5-flash'), true);
  assert.equal(isLivePricingEligible('live', 'gemini-3.1-flash-live-preview'), true);

  // 3.5 models must NEVER be eligible
  assert.equal(isLivePricingEligible('live', 'gemini-3.5-flash-live-preview'), false);
  assert.equal(isLivePricingEligible('live', 'gemini-3.5-flash-lite-live-preview'), false);

  // Cascade engine must NEVER be eligible regardless of model name
  assert.equal(isLivePricingEligible('cascade', 'gemini-live-2.5-flash-native-audio'), false);
  assert.equal(isLivePricingEligible('cascade', 'gemini-2.5-flash'), false);
  assert.equal(isLivePricingEligible('cascade', 'gemini-3.1-flash-tts-preview'), false);

  // Unknown models
  assert.equal(isLivePricingEligible('live', 'unknown-model'), false);
  assert.equal(isLivePricingEligible('live', ''), false);
});

test('calculateTurnCost computes exact costs with modality breakdown', () => {
  // Gemini 2.5 Live:
  // Prompt: 10,000 audio in ($3.00/1M = $0.03), 1,000 text in ($0.50/1M = $0.0005)
  // Response: 5,000 audio out ($12.00/1M = $0.06), 200 text out ($2.00/1M = $0.0004)
  const usage25 = {
    prompt_token_count: 11000,
    response_token_count: 5200,
    total_token_count: 16200,
    prompt_details: { audio: 10000, text: 1000 },
    response_details: { audio: 5000, text: 200 },
  };

  const cost25 = calculateTurnCost('gemini-live-2.5-flash-native-audio', usage25);
  assert.ok(cost25, 'Cost result should be returned');
  const expectedAudioIn25 = (10000 / 1_000_000) * 3.00;
  const expectedTextIn25 = (1000 / 1_000_000) * 0.50;
  const expectedAudioOut25 = (5000 / 1_000_000) * 12.00;
  const expectedTextOut25 = (200 / 1_000_000) * 2.00;
  const expectedTotal25 = expectedAudioIn25 + expectedTextIn25 + expectedAudioOut25 + expectedTextOut25;

  assert.ok(Math.abs(cost25.totalUSD - expectedTotal25) < 0.000001);
  assert.equal(cost25.tier, 'gemini-2.5');

  // Gemini 3.1 Live with the exact same usage:
  // Audio in rate is $3.00/1M, Audio out rate is $12.00/1M, Text in is $0.75/1M, Text out is $4.50/1M
  const cost31 = calculateTurnCost('gemini-3.1-flash-live-preview', usage25);
  assert.ok(cost31);
  const expectedAudioIn31 = (10000 / 1_000_000) * 3.00;
  const expectedTextIn31 = (1000 / 1_000_000) * 0.75;
  const expectedAudioOut31 = (5000 / 1_000_000) * 12.00;
  const expectedTextOut31 = (200 / 1_000_000) * 4.50;
  const expectedTotal31 = expectedAudioIn31 + expectedTextIn31 + expectedAudioOut31 + expectedTextOut31;
  assert.ok(Math.abs(cost31.totalUSD - expectedTotal31) < 0.000001);
  assert.equal(cost31.tier, 'gemini-3.1');

  // 3.5 model returns null cost
  assert.equal(calculateTurnCost('gemini-3.5-flash-live-preview', usage25), null);
});

test('calculateTurnCost handles fallback when modality details are missing', () => {
  const usageFallback = {
    prompt_token_count: 5000,
    response_token_count: 2000,
    total_token_count: 7000,
  };

  const cost25 = calculateTurnCost('gemini-live-2.5-flash-native-audio', usageFallback);
  assert.ok(cost25);
  // Uses text in ($0.50/1M) for static prompt tokens and audio out ($12.00/1M) for response
  const expected = (5000 / 1_000_000) * 0.50 + (2000 / 1_000_000) * 12.00;
  assert.ok(Math.abs(cost25.totalUSD - expected) < 0.000001);
});

test('formatCost formats fractional cents with elegance', () => {
  assert.equal(formatCost(0), '$0.0000');
  assert.equal(formatCost(0.00004), '<$0.0001');
  assert.equal(formatCost(0.00142), '$0.0014');
  assert.equal(formatCost(0.0245), '$0.0245');
  assert.equal(formatCost(1.23456), '$1.23');
});

test('Gemini 3.8 Live Avatar VIDEO tokens are tracked in videoOut, marked incomplete with unpricedTokens, and never produce a finite min/max range', async () => {
  const { accumulateSplit, EMPTY_TOKEN_SPLIT, totalIn, totalOut } = await import('../src/lib/pricing.ts');
  const avatarUsage = {
    prompt_token_count: 132,
    response_token_count: 16569,
    total_token_count: 16701,
    prompt_details: { text: 132 },
    response_details: { audio: 51, text: 6, video: 16512 },
  };
  const split = accumulateSplit(EMPTY_TOKEN_SPLIT, avatarUsage);
  assert.equal(split.videoOut, 16512);
  assert.equal(split.audioOut, 51);
  assert.equal(split.textOut, 6);
  assert.equal(split.residualOut, 0, 'VIDEO tokens must not leak into residualOut');
  assert.equal(totalOut(split), 16569, 'totalOut must include videoOut so Call tokens reconciles with in + out');

  const cost = calculateTurnCost('gemini-3.8-live', avatarUsage);
  assert.ok(cost);
  assert.equal(cost.residualOutputTokens, 0);
  assert.equal(cost.incomplete, true, 'Presence of unpriced VIDEO tokens must mark cost incomplete');
  assert.deepEqual(cost.unpricedTokens, { videoIn: 0, videoOut: 16512 });
  assert.equal(cost.minUSD, null, 'Incomplete cost must not report a finite minUSD');
  assert.equal(cost.maxUSD, null, 'Incomplete cost must not report a finite maxUSD');
  assert.equal(cost.estimated, false);

  // Video-only output turn
  const videoOnly = calculateTurnCost('gemini-3.8-live', {
    prompt_token_count: 0,
    response_token_count: 4000,
    total_token_count: 4000,
    prompt_details: {},
    response_details: { video: 4000 },
  });
  assert.ok(videoOnly);
  assert.equal(videoOnly.incomplete, true);
  assert.equal(videoOnly.totalUSD, 0);
  assert.deepEqual(videoOnly.unpricedTokens, { videoIn: 0, videoOut: 4000 });
  assert.equal(videoOnly.minUSD, null);
  assert.equal(videoOnly.maxUSD, null);

  // Video + image input turn
  const videoImageInUsage = {
    prompt_token_count: 850,
    response_token_count: 100,
    total_token_count: 950,
    prompt_details: { text: 100, video: 500, image: 250 },
    response_details: { audio: 100 },
  };
  const splitIn = accumulateSplit(EMPTY_TOKEN_SPLIT, videoImageInUsage);
  assert.equal(splitIn.videoIn, 750);
  assert.equal(splitIn.residualIn, 0);
  assert.equal(totalIn(splitIn), 850);
  const costIn = calculateTurnCost('gemini-3.8-live', videoImageInUsage);
  assert.ok(costIn);
  assert.equal(costIn.incomplete, true);
  assert.deepEqual(costIn.unpricedTokens, { videoIn: 750, videoOut: 0 });
  assert.equal(costIn.minUSD, null);
  assert.equal(costIn.maxUSD, null);
});

test('logged journalctl Live Avatar Turn 1 and Turn 2 fixtures reconcile token splits and report incomplete partial subtotals', async () => {
  const { accumulateSplit, EMPTY_TOKEN_SPLIT, totalIn, totalOut } = await import('../src/lib/pricing.ts');

  // Turn 1 from journalctl: 60113 = AUDIO 223 + TEXT 34 + VIDEO 59856
  const turn1 = {
    prompt_token_count: 1417,
    response_token_count: 60113,
    thoughts_token_count: 141,
    total_token_count: 61671,
    prompt_details: { text: 1417 },
    response_details: { audio: 223, text: 34, video: 59856 },
  };
  const split1 = accumulateSplit(EMPTY_TOKEN_SPLIT, turn1);
  assert.equal(totalIn(split1), 1417);
  assert.equal(split1.videoOut, 59856);
  assert.equal(split1.audioOut, 223);
  assert.equal(split1.textOut, 34 + 141);
  assert.equal(split1.residualOut, 0);
  assert.equal(totalOut(split1), 60113 + 141);
  const cost1 = calculateTurnCost('gemini-3.8-live', turn1);
  assert.ok(cost1);
  assert.equal(cost1.incomplete, true);
  assert.deepEqual(cost1.unpricedTokens, { videoIn: 0, videoOut: 59856 });
  assert.equal(cost1.minUSD, null);
  assert.equal(cost1.maxUSD, null);
  const expected1 = (1417 * 0.75 + 223 * 12.0 + (34 + 141) * 4.5) / 1_000_000;
  assert.ok(Math.abs(cost1.totalUSD - expected1) < 1e-12);

  // Turn 2 from journalctl: VIDEO 61920, AUDIO 233, TEXT 42
  const turn2 = {
    prompt_token_count: 1713,
    response_token_count: 62195,
    thoughts_token_count: 85,
    total_token_count: 63993,
    prompt_details: { audio: 259, text: 1454 },
    response_details: { video: 61920, audio: 233, text: 42 },
  };
  const split2 = accumulateSplit(split1, turn2);
  assert.equal(split2.videoOut, 59856 + 61920);
  assert.equal(split2.residualIn, 0);
  assert.equal(split2.residualOut, 0);
  const cost2 = calculateTurnCost('gemini-3.8-live', turn2);
  assert.ok(cost2);
  assert.equal(cost2.incomplete, true);
  assert.deepEqual(cost2.unpricedTokens, { videoIn: 0, videoOut: 61920 });
  assert.equal(cost2.minUSD, null);
  assert.equal(cost2.maxUSD, null);
  const expected2 = (259 * 3.0 + 1454 * 0.75 + 233 * 12.0 + (42 + 85) * 4.5) / 1_000_000;
  assert.ok(Math.abs(cost2.totalUSD - expected2) < 1e-12);
});



/**
 * gemini-3.1-flash-live-preview returns prompt_tokens_details that are present
 * but do not sum to prompt_token_count. Measured over a 4-turn session the
 * shortfall was 620 tokens — 12.6% of prompt volume — while 2.5 and 3.5
 * reconciled exactly. See b/560037988.
 *
 * The old fallback only fired when BOTH modality buckets were zero, so this
 * residual was silently priced at $0: the studio told the user a turn was free
 * when Google was billing for it.
 */
test('unattributed prompt tokens are surfaced rather than silently dropped', () => {
  // Turn 3 of the measured 3.1 session, verbatim.
  const usage = {
    prompt_token_count: 1692,
    response_token_count: 175,
    prompt_details: { text: 633, audio: 838 },
    response_details: { audio: 175 },
  };
  const result = calculateTurnCost('gemini-3.1-flash-live-preview', usage);
  assert.equal(result.residualTokens, 221, '1692 - (633 + 838) = 221 unattributed tokens');
  assert.ok(result.residualUSD > 0, 'Unattributed tokens must be billed, not ignored');
  assert.equal(result.estimated, true, 'A turn we cannot fully attribute is an estimate');
  assert.ok(
    result.totalUSD > result.audioInUSD + result.textInUSD + result.audioOutUSD + result.textOutUSD,
    'The residual must be part of the total',
  );
});

test('models whose usage reconciles exactly report no residual and no estimate', () => {
  // Turn 3 of the measured 2.5 session: 628 + 429 === 1057.
  const usage = {
    prompt_token_count: 1057,
    response_token_count: 194,
    prompt_details: { audio: 628, text: 429 },
    response_details: { audio: 146, text: 48 },
  };
  const result = calculateTurnCost('gemini-live-2.5-flash-native-audio', usage);
  assert.equal(result.residualTokens, 0);
  assert.equal(result.residualUSD, 0);
  assert.equal(result.estimated, false);
});

test('a response with no modality detail at all is still flagged as estimated', () => {
  const usage = { prompt_token_count: 500, response_token_count: 100 };
  const result = calculateTurnCost('gemini-live-2.5-flash-native-audio', usage);
  assert.equal(result.estimated, true, 'Assuming prompt=text and response=audio is a guess, and must say so');
  assert.ok(result.totalUSD > 0);
});

test('Gemini Live bills 100% full input rates (no cache discount) and header/drawer reconcile exactly', () => {
  const model = 'gemini-4-live';
  const card = getLiveRateCard(model);
  const turns = [
    { prompt_token_count: 4500, response_token_count: 800, cached_content_token_count: 0, prompt_details: { text: 3000, audio: 1500 }, response_details: { text: 100, audio: 700 } },
    { prompt_token_count: 6800, response_token_count: 900, cached_content_token_count: 3800, prompt_details: { text: 3200, audio: 3600 }, response_details: { text: 120, audio: 780 } },
    { prompt_token_count: 10200, response_token_count: 950, cached_content_token_count: 7900, prompt_details: { text: 3400, audio: 6800 }, response_details: { text: 110, audio: 740 } },
  ];
  let headerTotal = 0;
  let split = EMPTY_TOKEN_SPLIT;
  for (const u of turns) {
    const turnCost = calculateTurnCost(model, u);
    const uncachedBaseline = calculateTurnCost(model, { ...u, cached_content_token_count: 0 });
    assert.ok(turnCost && uncachedBaseline);
    // Gemini Live gets ZERO context caching discount: cached_content_token_count must not lower USD.
    assert.equal(turnCost.cachedInUSD, 0);
    assert.equal(turnCost.totalUSD, uncachedBaseline.totalUSD);
    headerTotal += turnCost.totalUSD;
    split = accumulateSplit(split, u);
  }
  const drawer = computeLiveCostBreakdown(card, split);
  const drawerTotal = drawer.knownUSD + drawer.residualUSD + drawer.residualOutUSD;
  assert.equal(drawer.cachedInUSD, 0);
  // Turn 3 had 950 response tokens vs 850 attributed -> 100 residualOut tokens billed in both header and drawer.
  assert.ok(drawer.residualOutUSD > 0);
  // Exact zero-delta identity between multi-turn header total and session drawer sum:
  assert.ok(
    Math.abs(headerTotal - drawerTotal) < 1e-12,
    `Expected exact header/drawer parity, got header=${headerTotal} drawer=${drawerTotal}`,
  );
  // Gemini Live ignores cached_content_token_count completely (even if malformed) so header and drawer never diverge.
  const malformedCached = calculateTurnCost(model, { prompt_token_count: 500, response_token_count: 100, cached_content_token_count: 501 });
  const baseline = calculateTurnCost(model, { prompt_token_count: 500, response_token_count: 100 });
  assert.ok(malformedCached && baseline);
  assert.equal(malformedCached.totalUSD, baseline.totalUSD);
  assert.equal(malformedCached.cachedInUSD, 0);
});

test('getGemini38TtsRateLabel rolls over on 2027-01-01 (D3)', () => {
  assert.equal(getGemini38TtsRateLabel('gemini-3.8-flash-tts', '2026-12-31'), '$0.50 / 1M in · $9.00 / 1M audio out');
  assert.equal(getGemini38TtsRateLabel('gemini-3.8-flash-tts', '2027-01-01'), '$1.00 / 1M in · $18.00 / 1M audio out');
  assert.equal(getGemini38TtsRateLabel('gemini-3.8-flash-lite-tts', '2026-12-31'), '$0.50 / 1M in · $6.00 / 1M audio out');
  assert.equal(getGemini38TtsRateLabel('gemini-3.8-flash-lite-tts', '2027-01-01'), '$1.00 / 1M in · $12.00 / 1M audio out');
  assert.equal(getGemini38TtsRateLabel('gemini-3.1-flash-tts-preview', '2027-01-01'), null);
});

test('tool_use_prompt_token_count and details are priced with exact header/drawer parity', async () => {
  const { UsageLedger } = await import('../src/lib/usage-ledger.ts');
  const model = 'gemini-live-1';
  const card = getLiveRateCard(model);
  assert.ok(card);

  const turnWithDetails = {
    prompt_token_count: 1000,
    tool_use_prompt_token_count: 400,
    response_token_count: 200,
    total_token_count: 1600,
    prompt_details: { text: 1000 },
    tool_use_prompt_details: { text: 400 },
    response_details: { audio: 200 },
  };
  const costWithDetails = calculateTurnCost(model, turnWithDetails);
  assert.ok(costWithDetails);
  assert.equal(costWithDetails.estimated, false);
  assert.equal(costWithDetails.residualTokens, 0);
  const expectedDetailed = (1400 * card.textInPerMillion + 200 * card.audioOutPerMillion) / 1_000_000;
  assert.ok(Math.abs(costWithDetails.totalUSD - expectedDetailed) < 1e-12);

  // When tool_use_prompt_details is absent, tokens land in residualIn and stay priced honestly.
  const turnWithoutToolDetails = {
    prompt_token_count: 1000,
    tool_use_prompt_token_count: 300,
    response_token_count: 100,
    total_token_count: 1400,
    prompt_details: { text: 1000 },
    response_details: { audio: 100 },
  };
  const costNoToolDetails = calculateTurnCost(model, turnWithoutToolDetails);
  assert.ok(costNoToolDetails);
  assert.equal(costNoToolDetails.estimated, true);
  assert.equal(costNoToolDetails.residualTokens, 300);

  // Header/drawer parity across both turns (< 1e-12).
  let split = EMPTY_TOKEN_SPLIT;
  split = accumulateSplit(split, turnWithDetails);
  split = accumulateSplit(split, turnWithoutToolDetails);
  const drawer = computeLiveCostBreakdown(card, split);
  const drawerTotal = drawer.knownUSD + drawer.residualUSD + drawer.residualOutUSD;
  assert.ok(Math.abs(drawerTotal - (costWithDetails.totalUSD + costNoToolDetails.totalUSD)) < 1e-12);

  // UsageLedger validates and totals tool_use_prompt_token_count cleanly.
  const ledger = new UsageLedger();
  assert.equal(ledger.ingest({ event_id: 'bad-tool', prompt_token_count: 100, tool_use_prompt_token_count: -5 }), false);
  assert.equal(ledger.ingest({ event_id: 't1', ...turnWithDetails }), true);
  assert.equal(ledger.ingest({ event_id: 't2', ...turnWithoutToolDetails }), true);
  const snap = ledger.snapshot('live', model);
  assert.ok(Math.abs(snap.costUSD - drawerTotal) < 1e-12);

  // Negative / over-attributed tool_use_prompt payloads return null.
  assert.equal(calculateTurnCost(model, { ...turnWithDetails, tool_use_prompt_token_count: -1 }), null);
  assert.equal(
    calculateTurnCost(model, {
      ...turnWithDetails,
      tool_use_prompt_token_count: 100,
      tool_use_prompt_details: { text: 150 },
    }),
    null,
  );

  // Cache waterfall stays strictly inside prompt_token_count (never steals from tool_use_prompt text).
  const cachedAudioPlusToolText = {
    prompt_token_count: 1000,
    prompt_details: { audio: 1000 },
    cached_content_token_count: 1000,
    tool_use_prompt_token_count: 2000,
    tool_use_prompt_details: { text: 2000 },
    response_token_count: 100,
    response_details: { audio: 100 },
  };
  const cachedSplit = accumulateSplit(EMPTY_TOKEN_SPLIT, cachedAudioPlusToolText);
  assert.equal(cachedSplit.cachedAudioIn, 1000);
  assert.equal(cachedSplit.cachedTextIn ?? 0, 0);
  assert.equal(Boolean(cachedSplit.cacheSplitEstimated), false);
  const cachedCost = calculateTurnCost(model, cachedAudioPlusToolText);
  assert.ok(cachedCost);
  const expectedCachedAudioUSD = (
    1000 * card.cachedAudioInPerMillion
    + 2000 * card.textInPerMillion
    + 100 * card.audioOutPerMillion
  ) / 1_000_000;
  assert.ok(Math.abs(cachedCost.totalUSD - expectedCachedAudioUSD) < 1e-12);

  // tool_use_prompt_details without tool_use_prompt_token_count stays in header/drawer parity.
  const detailsWithoutCount = {
    event_id: 'tool-det-only',
    prompt_token_count: 1000,
    prompt_details: { text: 1000 },
    tool_use_prompt_token_count: null,
    tool_use_prompt_details: { text: 400 },
    response_token_count: 100,
    response_details: { audio: 100 },
  };
  const ledger2 = new UsageLedger();
  assert.equal(ledger2.ingest(detailsWithoutCount), true);
  const snap2 = ledger2.snapshot('live', model);
  const drawer2 = computeLiveCostBreakdown(card, snap2.split);
  const drawer2Total = drawer2.knownUSD + drawer2.residualUSD + drawer2.residualOutUSD;
  assert.equal(snap2.complete, true);
  assert.equal(snap2.tokens, 1500);
  assert.ok(Math.abs(snap2.costUSD - drawer2Total) < 1e-12);

  // Malformed over-attributed record must not poison drawer split or tokens while header is 0.
  const ledgerBad = new UsageLedger();
  ledgerBad.ingest({
    event_id: 'bad-over',
    prompt_token_count: 100,
    prompt_details: { text: 100 },
    tool_use_prompt_token_count: 100,
    tool_use_prompt_details: { text: 200 },
    response_token_count: 100,
    response_details: { audio: 100 },
  });
  const snapBad = ledgerBad.snapshot('live', model);
  assert.equal(snapBad.complete, false);
  assert.equal(snapBad.costUSD, 0);
  assert.equal(snapBad.tokens, 0);
  const drawerBad = computeLiveCostBreakdown(card, snapBad.split);
  assert.equal(drawerBad.knownUSD + drawerBad.residualUSD + drawerBad.residualOutUSD, 0);
});
