import test from 'node:test';
import assert from 'node:assert/strict';

import {
  EMPTY_TOKEN_SPLIT,
  accumulateSplit,
  calculateTurnCost,
  computeLiveCostBreakdown,
  getLiveRateCard,
  supportsLiveCacheDiscount,
} from '../src/lib/pricing.ts';
import { UsageLedger } from '../src/lib/usage-ledger.ts';
import { parseDuplexUsagePayload } from '../src/lib/live-interactions-webrtc.ts';
import { buildPostCallSummary, getPipelineNodes } from '../src/lib/call-console.ts';
import {
  DEFAULT_SETTINGS,
  buildConnectUrl,
  isAvatarActive,
  isGeminiLive1Model,
  isGeminiLiveDuplexModel,
  reconcileVoiceForLiveModel,
  resolveLiveModelForVoiceSelection,
  supportsAiStudioLiveVoiceKey,
} from '../src/lib/voice-session.ts';

test('gemini-live-1 and gemini-live-duplex-1 rate cards and 95% implicit cache parity', () => {
  const c1 = getLiveRateCard('gemini-live-1');
  const cd = getLiveRateCard('gemini-live-duplex-1');
  assert.ok(c1 && cd);
  assert.equal(c1.cachedTextInPerMillion, 0.0375);
  assert.equal(c1.cachedAudioInPerMillion, 0.15);
  assert.equal(c1.cachedVideoInPerMillion, 0.05);
  assert.equal(supportsLiveCacheDiscount('gemini-live-1'), true);
  assert.equal(supportsLiveCacheDiscount('gemini-live-duplex-1'), true);
  assert.equal(supportsLiveCacheDiscount('gemini-4-live'), false);
  assert.equal(supportsLiveCacheDiscount('gemini-3.8-live'), false);

  assert.equal(cd.billingMode, 'duration');
  assert.equal(cd.audioPerMinuteUSD, 0.09);
  assert.equal(cd.audioVideoPerMinuteUSD, 0.105);

  // Real 3-turn probe shape from gemini-live-1 (cached subset of prompt).
  const turns = [
    {
      prompt_token_count: 6688,
      response_token_count: 72,
      thoughts_token_count: 224,
      cached_content_token_count: null,
      prompt_details: { text: 6688 },
      response_details: { audio: 72 },
      cache_details: {},
    },
    {
      prompt_token_count: 6790,
      response_token_count: 64,
      thoughts_token_count: 224,
      cached_content_token_count: 2116,
      prompt_details: { text: 6718, audio: 72 },
      response_details: { audio: 64 },
      cache_details: { text: 2094, audio: 22 },
    },
    {
      prompt_token_count: 6884,
      response_token_count: 46,
      thoughts_token_count: 32,
      cached_content_token_count: 2116,
      prompt_details: { text: 6748, audio: 136 },
      response_details: { audio: 46 },
      cache_details: { text: 2075, audio: 41 },
    },
  ];

  let headerSum = 0;
  let split = EMPTY_TOKEN_SPLIT;
  for (const u of turns) {
    const t = calculateTurnCost('gemini-live-1', u);
    assert.ok(t);
    assert.equal(t.estimated, false);
    headerSum += t.totalUSD;
    split = accumulateSplit(split, u);
  }
  const drawer = computeLiveCostBreakdown(c1, split);
  assert.ok(Math.abs(headerSum - (drawer.knownUSD + drawer.residualUSD + drawer.residualOutUSD)) < 1e-12);
  assert.equal(split.cachedIn, 4232);
  assert.ok(drawer.cachedInUSD > 0);
  assert.ok(drawer.cacheSavingsUSD > 0);

  // Exact Turn 2 check: (4624*0.75 + 50*3.00 + 2094*0.0375 + 22*0.15 + 64*12 + 224*4.5) / 1e6
  const t2 = calculateTurnCost('gemini-live-1', turns[1]);
  const expectedT2 = (4624 * 0.75 + 50 * 3.0 + 2094 * 0.0375 + 22 * 0.15 + 64 * 12.0 + 224 * 4.5) / 1_000_000;
  assert.ok(t2 && Math.abs(t2.totalUSD - expectedT2) < 1e-12);

  // Missing cache_details on mixed-modality input marks estimated=true.
  const noDet = calculateTurnCost('gemini-live-1', {
    prompt_token_count: 1000,
    response_token_count: 100,
    cached_content_token_count: 500,
    prompt_details: { text: 600, audio: 400 },
    response_details: { audio: 100 },
  });
  assert.ok(noDet && noDet.estimated === true);

  // Legacy models must remain unaffected by cached_content_token_count.
  for (const legacy of ['gemini-4-live', 'gemini-3.8-live']) {
    const l = calculateTurnCost(legacy, turns[1]);
    assert.ok(l && l.cachedInUSD === 0);
  }
});

test('gemini-live-duplex-1 duration + thinking billing and UsageLedger revision replacement', () => {
  const ledger = new UsageLedger();
  assert.equal(
    ledger.ingest({
      session_id: 's1',
      response_id: 'duplex:abc',
      service: 'live-duplex',
      model: 'gemini-live-duplex-1',
      revision: 1,
      phase: 'final',
      prompt_token_count: 0,
      response_token_count: 0,
      total_token_count: 0,
      duplex_audio_seconds: 60,
      duplex_audio_video_seconds: 0,
    }),
    true,
  );
  const snap1 = ledger.snapshot('live', 'gemini-live-duplex-1');
  assert.ok(Math.abs(snap1.costUSD - 0.09) < 1e-12);
  assert.equal(snap1.split.duplexAudioSeconds, 60);

  // Revision 2 replaces revision 1 (no double-counting).
  assert.equal(
    ledger.ingest({
      session_id: 's1',
      response_id: 'duplex:abc',
      service: 'live-duplex',
      model: 'gemini-live-duplex-1',
      revision: 2,
      phase: 'final',
      prompt_token_count: 1_000_000,
      response_token_count: 1_000_000,
      cached_content_token_count: 500_000,
      total_token_count: 2_000_000,
      prompt_details: { text: 1_000_000 },
      response_details: { text: 1_000_000 },
      cache_details: { text: 500_000 },
      duplex_audio_seconds: 60,
      duplex_audio_video_seconds: 60,
    }),
    true,
  );
  // Stale revision 1 is ignored.
  assert.equal(
    ledger.ingest({
      session_id: 's1',
      response_id: 'duplex:abc',
      service: 'live-duplex',
      model: 'gemini-live-duplex-1',
      revision: 1,
      phase: 'final',
      duplex_audio_seconds: 999,
    }),
    false,
  );
  const snap2 = ledger.snapshot('live', 'gemini-live-duplex-1');
  const expected = 0.09 + 0.105 + 0.5 * 1.5 + 0.5 * 0.075 + 1.0 * 7.5;
  assert.ok(Math.abs(snap2.costUSD - expected) < 1e-12);
  assert.equal(snap2.split.duplexAudioSeconds, 60);
  assert.equal(snap2.split.duplexAudioVideoSeconds, 60);

  // Negative duration rejected.
  assert.equal(ledger.ingest({ response_id: 'duplex:bad', duplex_audio_seconds: -5 }), false);
});

test('parseDuplexUsagePayload handles valid, empty, and malformed inputs', () => {
  assert.equal(parseDuplexUsagePayload(null), null);
  assert.equal(parseDuplexUsagePayload({}), null);
  assert.equal(parseDuplexUsagePayload({ total_audio_seconds: 0 }), null);
  assert.deepEqual(parseDuplexUsagePayload({ total_audio_seconds: 12, total_input_tokens: 100, total_cached_input_tokens: 150 }), {
    audioSeconds: 12,
    audioVideoSeconds: 0,
    inputTokens: 100,
    cachedInputTokens: 100,
    outputTokens: 0,
    thoughtTokens: 0,
  });
});

test('voice-session and call-console helpers handle Live 1 and Duplex 1 accurately', () => {
  assert.equal(isGeminiLive1Model('gemini-live-1'), true);
  assert.equal(isGeminiLiveDuplexModel('gemini-live-duplex-1'), true);
  assert.equal(supportsAiStudioLiveVoiceKey('gemini-live-1'), true);
  assert.equal(supportsAiStudioLiveVoiceKey('gemini-live-duplex-1'), false);

  assert.equal(resolveLiveModelForVoiceSelection('gemini-live-1', 'Gemini-Clone-Male'), 'gemini-live-1');
  assert.equal(resolveLiveModelForVoiceSelection('gemini-live-1', 'Gemini-Clone-Female'), 'gemini-live-1');
  assert.equal(reconcileVoiceForLiveModel('gemini-live-1', 'Gemini-Clone-Female'), 'Gemini-Clone-Female');
  assert.equal(reconcileVoiceForLiveModel('gemini-live-duplex-1', 'Gemini-Clone-Male'), 'Puck');
  assert.equal(reconcileVoiceForLiveModel('gemini-live-duplex-1', 'Gemini-Clone-Female'), 'Aoede');
  assert.equal(reconcileVoiceForLiveModel('gemini-live-duplex-1', 'Fola'), 'Fola');

  assert.equal(isAvatarActive({ engine: 'live', avatarEnabled: true, model: 'gemini-live-1' }), false);
  assert.equal(isAvatarActive({ engine: 'live', avatarEnabled: true, model: 'gemini-live-duplex-1' }), false);

  const live1Url = buildConnectUrl({
    ...DEFAULT_SETTINGS,
    engine: 'live',
    model: 'gemini-live-1',
    voice: 'Gemini-Clone-Male',
    proactiveAudio: true,
    backendUrl: 'https://example.com',
  });
  assert.equal(live1Url.searchParams.get('model'), 'gemini-live-1');
  assert.equal(live1Url.searchParams.get('proactive_audio'), 'true');

  const duplexNodes = getPipelineNodes({ ...DEFAULT_SETTINGS, engine: 'live', model: 'gemini-live-duplex-1' });
  assert.equal(duplexNodes[0].title, 'Live Interactions WebRTC');

  const summary = buildPostCallSummary({
    engine: 'live',
    engineLabel: 'gemini-live-1',
    duration: '01:00',
    turnCount: 2,
    messages: [],
    tokenCount: 10000,
    tokenSplit: { ...EMPTY_TOKEN_SPLIT, textIn: 8000, audioIn: 2000, cachedIn: 3000, audioOut: 500 },
    sessionCostUSD: 0.01,
    sessionCostBounds: { estimated: false, incomplete: false },
    cascadeCost: null,
    lastTTFB: 300,
    interruptCount: 0,
    gateStats: { count: 0, ignoredCount: 0 },
  });
  assert.equal(summary.tokensDetail, '10,000 in · 500 out · 30% cache');
});
