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
import { createDuplexWebRtcSession, parseDuplexUsagePayload } from '../src/lib/live-interactions-webrtc.ts';
import { buildPostCallSummary, getPipelineNodes } from '../src/lib/call-console.ts';
import {
  DEFAULT_SETTINGS,
  arePersonaToolsEditable,
  buildConnectUrl,
  fallbackHeadline,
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

  // Residual-input + cached Turn 1 followed by normal Turn 2 must keep header and drawer 100% aligned.
  const mixedTurns = [
    {
      prompt_token_count: 1000,
      response_token_count: 100,
      cached_content_token_count: 800,
      prompt_details: {},
      response_details: { audio: 100 },
      cache_details: {},
    },
    {
      prompt_token_count: 2000,
      response_token_count: 50,
      cached_content_token_count: 0,
      prompt_details: { text: 2000 },
      response_details: { audio: 50 },
      cache_details: {},
    },
  ];
  let mixedHeader = 0;
  let mixedSplit = EMPTY_TOKEN_SPLIT;
  for (const u of mixedTurns) {
    const tc = calculateTurnCost('gemini-live-1', u);
    assert.ok(tc);
    mixedHeader += tc.totalUSD;
    mixedSplit = accumulateSplit(mixedSplit, u);
  }
  const mixedDrawer = computeLiveCostBreakdown(c1, mixedSplit);
  assert.equal(mixedSplit.cachedUnattributedIn, 800);
  assert.ok(
    Math.abs(mixedHeader - (mixedDrawer.knownUSD + mixedDrawer.residualUSD + mixedDrawer.residualOutUSD)) < 1e-12,
  );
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

  // Live elapsed-second estimate marks estimated=true; authoritative update clears estimated=false.
  const estCost = calculateTurnCost('gemini-live-duplex-1', {
    duplex_audio_seconds: 10,
    duplex_duration_estimated: true,
  });
  assert.ok(estCost && Math.abs(estCost.totalUSD - 0.015) < 1e-12 && estCost.estimated === true);
  const authCost = calculateTurnCost('gemini-live-duplex-1', {
    duplex_audio_seconds: 10,
    duplex_duration_estimated: false,
  });
  assert.ok(authCost && Math.abs(authCost.totalUSD - 0.015) < 1e-12 && authCost.estimated === false);

  // AI Studio voice key fallback headline must name AI Studio (never Vertex AI).
  const keyHeadline = fallbackHeadline('voice', 'Aoede', 'rejected_voice_key');
  assert.match(keyHeadline, /AI Studio rejected the cloned voice key/);
  assert.doesNotMatch(keyHeadline, /Vertex AI/);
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
  // Huge unsafe duration string clamps to 0 instead of tainting UsageLedger.ingest.
  assert.deepEqual(
    parseDuplexUsagePayload({ total_audio_seconds: '99999999999999999999s', total_input_tokens: 42 }),
    {
      audioSeconds: 0,
      audioVideoSeconds: 0,
      inputTokens: 42,
      cachedInputTokens: 0,
      outputTokens: 0,
      thoughtTokens: 0,
    },
  );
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
  assert.equal(arePersonaToolsEditable({ ...DEFAULT_SETTINGS, engine: 'live', model: 'gemini-live-duplex-1' }), false);
  assert.ok(getLiveRateCard('models/gemini-live-1'));
  assert.ok(getLiveRateCard(' google/GEMINI-LIVE-DUPLEX-1 '));
});

test('header/drawer parity holds when only some turns include cache_details and prompt=0 clamps cachedIn', () => {
  const card = getLiveRateCard('gemini-live-1');
  assert.ok(card);
  const t1 = {
    prompt_token_count: 10000,
    response_token_count: 100,
    cached_content_token_count: 6000,
    prompt_details: { text: 6000, audio: 4000 },
    response_details: { audio: 100 },
    cache_details: { text: 4000, audio: 2000 },
  };
  const t2 = {
    prompt_token_count: 10000,
    response_token_count: 100,
    cached_content_token_count: 6000,
    prompt_details: { text: 6000, audio: 4000 },
    response_details: { audio: 100 },
  };
  const c1 = calculateTurnCost('gemini-live-1', t1);
  const c2 = calculateTurnCost('gemini-live-1', t2);
  assert.ok(c1 && c2);
  const split = accumulateSplit(accumulateSplit(EMPTY_TOKEN_SPLIT, t1), t2);
  const drawer = computeLiveCostBreakdown(card, split);
  assert.ok(Math.abs((c1.totalUSD + c2.totalUSD) - (drawer.knownUSD + drawer.residualUSD + drawer.residualOutUSD)) < 1e-12);
  assert.equal(drawer.cacheSplitEstimated, true);

  // prompt=0 must clamp cachedIn to 0 in both accumulateSplit and parseDuplexUsagePayload.
  const zeroPrompt = accumulateSplit(EMPTY_TOKEN_SPLIT, { prompt_token_count: 0, cached_content_token_count: 500 });
  assert.equal(zeroPrompt.cachedIn, 0);
  const parsedStr = parseDuplexUsagePayload({ total_audio_seconds: '120s', total_input_tokens: 0, total_cached_input_tokens: 500 });
  assert.deepEqual(parsedStr, {
    audioSeconds: 120,
    audioVideoSeconds: 0,
    inputTokens: 0,
    cachedInputTokens: 0,
    outputTokens: 0,
    thoughtTokens: 0,
  });
});

test('createDuplexWebRtcSession cleans up on disconnect mid-connect, early dc.onclose, and repeated ontrack', async () => {
  const origWindow = globalThis.window;
  const origNav = globalThis.navigator;
  const origDoc = globalThis.document;
  const origPC = globalThis.RTCPeerConnection;
  const origFetch = globalThis.fetch;
  const origMS = globalThis.MediaStream;

  const unhandled = [];
  const onUnhandled = (err) => unhandled.push(err);
  process.on('unhandledRejection', onUnhandled);

  const mkEvents = () => {
    const errors = [];
    let disconnectedCount = 0;
    return {
      errors,
      get disconnectedCount() { return disconnectedCount; },
      onPhase() {},
      onMessage() {},
      onPartialUser() {},
      onTrack() {},
      onLevel() {},
      onLatency() {},
      onError(t) { errors.push(t); },
      onDisconnected() { disconnectedCount += 1; },
    };
  };

  let revokeCalls = [];
  let audioCtxCreated = 0;
  let audioCtxClosed = 0;
  let lastDc = null;
  let lastPc = null;

  class FakeAudioContext {
    constructor() { audioCtxCreated += 1; }
    createMediaStreamSource() { return { connect() {} }; }
    createAnalyser() { return { fftSize: 4, getByteTimeDomainData(a) { a.fill(128); } }; }
    close() { audioCtxClosed += 1; return Promise.resolve(); }
  }
  class FakeMediaStream {
    constructor(tracks = []) { this._tracks = tracks; }
    getTracks() { return this._tracks; }
    getAudioTracks() { return this._tracks; }
  }
  class FakePC {
    constructor() {
      this.iceGatheringState = 'complete';
      this.connectionState = 'new';
      this.localDescription = null;
      this.closed = false;
      this._listeners = new Map();
      lastPc = this;
    }
    addEventListener(k, fn) { this._listeners.set(k, fn); }
    removeEventListener(k) { this._listeners.delete(k); }
    addTrack() {}
    createDataChannel() {
      const dc = {
        readyState: 'connecting',
        send() {},
        close() { this.readyState = 'closed'; if (this.onclose) this.onclose(); },
      };
      lastDc = dc;
      return dc;
    }
    async createOffer() { return { type: 'offer', sdp: 'v=0' }; }
    async setLocalDescription(d) { this.localDescription = d; }
    async setRemoteDescription() {}
    close() { this.closed = true; this.connectionState = 'closed'; }
  }

  try {
    globalThis.window = { AudioContext: FakeAudioContext };
    globalThis.MediaStream = FakeMediaStream;
    globalThis.document = { createElement: () => ({ setAttribute() {}, play: () => Promise.resolve(), pause() {} }) };
    globalThis.RTCPeerConnection = FakePC;

    // 1. Disconnect while getUserMedia is pending -> mic track stopped + revoke called.
    revokeCalls = [];
    let resolveGum;
    const track = { kind: 'audio', enabled: true, stopped: false, stop() { this.stopped = true; } };
    globalThis.fetch = async (url) => {
      if (String(url).includes('/revoke')) { revokeCalls.push(url); return { ok: true, status: 200, json: async () => ({}) }; }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          interaction_id: 'int_gum_12345678',
          auth_token: 'auth_tokens/abc123',
          expires_at: '2026-12-17T04:00:00Z',
          model: 'gemini-live-duplex-1',
          voice: 'Fola',
          language: 'en-US',
          thinking_level: 'medium',
          webrtc_url: 'https://generativelanguage.googleapis.com/v1beta/interactions/int_gum_12345678:webrtc',
        }),
      };
    };
    Object.defineProperty(globalThis, 'navigator', {
      configurable: true,
      value: { mediaDevices: { getUserMedia: () => new Promise((r) => { resolveGum = r; }) } },
    });
    const ev1 = mkEvents();
    const s1 = await createDuplexWebRtcSession({ ...DEFAULT_SETTINGS, engine: 'live', model: 'gemini-live-duplex-1', voice: 'Fola', backendUrl: 'https://example.com' }, ev1);
    const p1 = s1.connect();
    await new Promise((r) => setTimeout(r, 15));
    await s1.disconnect();
    resolveGum(new FakeMediaStream([track]));
    await p1;
    assert.equal(track.stopped, true);
    assert.equal(revokeCalls.length, 1);

    // 2. Disconnect while sessionResp.json() is pending -> minted interaction revoked once.
    revokeCalls = [];
    let resolveJson;
    globalThis.fetch = async (url) => {
      if (String(url).includes('/revoke')) { revokeCalls.push(url); return { ok: true, status: 200, json: async () => ({}) }; }
      return { ok: true, status: 200, json: () => new Promise((r) => { resolveJson = r; }) };
    };
    const s2 = await createDuplexWebRtcSession({ ...DEFAULT_SETTINGS, engine: 'live', model: 'gemini-live-duplex-1', voice: 'Fola', backendUrl: 'https://example.com' }, mkEvents());
    const p2 = s2.connect();
    await new Promise((r) => setTimeout(r, 10));
    await s2.disconnect();
    resolveJson({
      interaction_id: 'int_json_12345678',
      auth_token: 'auth_tokens/xyz123',
      webrtc_url: 'https://generativelanguage.googleapis.com/v1beta/interactions/int_json_12345678:webrtc',
    });
    await p2;
    assert.equal(revokeCalls.length, 1);

    // 3. SDP HTTP 500 + dc.onerror -> connect rejects cleanly with zero unhandled rejections.
    globalThis.fetch = async (url) => {
      if (String(url).includes('/revoke')) return { ok: true, status: 200, json: async () => ({}) };
      if (String(url).includes(':webrtc')) {
        if (lastDc?.onerror) lastDc.onerror(new Error('dc boom'));
        return { ok: false, status: 500, json: async () => ({ error: { message: 'SDP failed' } }) };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          interaction_id: 'int_sdp_12345678',
          auth_token: 'auth_tokens/sdp123',
          webrtc_url: 'https://generativelanguage.googleapis.com/v1beta/interactions/int_sdp_12345678:webrtc',
        }),
      };
    };
    Object.defineProperty(globalThis, 'navigator', {
      configurable: true,
      value: { mediaDevices: { getUserMedia: async () => new FakeMediaStream([{ kind: 'audio', enabled: true, stop() {} }]) } },
    });
    const s3 = await createDuplexWebRtcSession({ ...DEFAULT_SETTINGS, engine: 'live', model: 'gemini-live-duplex-1', voice: 'Fola', backendUrl: 'https://example.com' }, mkEvents());
    await assert.rejects(() => s3.connect(), /SDP failed/);

    // 4. Early dc.onclose before dc.onopen -> connect rejects and reports error (never hangs).
    globalThis.fetch = async (url) => {
      if (String(url).includes('/revoke')) return { ok: true, status: 200, json: async () => ({}) };
      if (String(url).includes(':webrtc')) {
        return { ok: true, status: 200, json: async () => ({ answer_sdp: 'v=0' }) };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          interaction_id: 'int_dc_12345678',
          auth_token: 'auth_tokens/dc123',
          webrtc_url: 'https://generativelanguage.googleapis.com/v1beta/interactions/int_dc_12345678:webrtc',
        }),
      };
    };
    const ev4 = mkEvents();
    const s4 = await createDuplexWebRtcSession({ ...DEFAULT_SETTINGS, engine: 'live', model: 'gemini-live-duplex-1', voice: 'Fola', backendUrl: 'https://example.com' }, ev4);
    const p4 = s4.connect();
    await new Promise((r) => setTimeout(r, 15));
    lastDc.close();
    await assert.rejects(() => p4, /closed before opening/);
    assert.ok(ev4.errors.some((e) => /closed before opening/.test(e)));

    // 5. Repeated ontrack closes previous AudioContext.
    audioCtxCreated = 0;
    audioCtxClosed = 0;
    const s5 = await createDuplexWebRtcSession({ ...DEFAULT_SETTINGS, engine: 'live', model: 'gemini-live-duplex-1', voice: 'Fola', backendUrl: 'https://example.com' }, mkEvents());
    const p5 = s5.connect();
    await new Promise((r) => setTimeout(r, 15));
    lastDc.readyState = 'open';
    lastDc.onopen();
    await p5;
    lastPc.ontrack({ track: { kind: 'audio' }, streams: [new FakeMediaStream()] });
    lastPc.ontrack({ track: { kind: 'audio' }, streams: [new FakeMediaStream()] });
    await s5.disconnect();
    assert.equal(audioCtxCreated, 2);
    assert.equal(audioCtxClosed, 2);

    // 6. Binary ArrayBuffer transcripts + live 1s ticker + immediate audioEl pause + interaction.completed usage.
    let disconnectedCount = 0;
    let audioPausedAt = null;
    const usageEvents = [];
    const transcriptMsgs = [];
    const revokeBodies = [];
    const enc = new TextEncoder();
    const toBuf = (obj) => {
      const u8 = enc.encode(JSON.stringify(obj));
      return u8.buffer.slice(u8.byteOffset, u8.byteOffset + u8.byteLength);
    };
    globalThis.document = {
      createElement: () => ({
        setAttribute() {},
        play: () => Promise.resolve(),
        pause() { audioPausedAt = performance.now(); },
      }),
    };
    const track6 = { kind: 'audio', enabled: true, stopped: false, stop() { this.stopped = true; } };
    Object.defineProperty(globalThis, 'navigator', {
      configurable: true,
      value: { mediaDevices: { getUserMedia: async () => new FakeMediaStream([track6]) } },
    });
    globalThis.fetch = async (url, init) => {
      if (String(url).includes('/revoke')) {
        revokeBodies.push(JSON.parse(String(init?.body || '{}')));
        return { ok: true, status: 200, json: async () => ({}) };
      }
      if (String(url).includes(':webrtc')) {
        return { ok: true, status: 200, json: async () => ({ answer_sdp: 'v=0' }) };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          interaction_id: 'int_dc_usage_12345678',
          auth_token: 'auth_tokens/dc123',
          session_token: 'sess_tok_proxy_ok',
          webrtc_url: 'https://generativelanguage.googleapis.com/v1beta/interactions/int_dc_usage_12345678:webrtc',
        }),
      };
    };
    const ev6 = {
      ...mkEvents(),
      onDisconnected: () => { disconnectedCount += 1; },
      onMessage: (role, text) => { transcriptMsgs.push({ role, text }); },
      onMetricUpdate: (type, val) => { if (type === 'usage') usageEvents.push(val); },
    };
    const s6 = await createDuplexWebRtcSession({ ...DEFAULT_SETTINGS, engine: 'live', model: 'gemini-live-duplex-1', voice: 'Fola', backendUrl: 'https://example.com' }, ev6);
    const p6 = s6.connect();
    await new Promise((r) => setTimeout(r, 15));
    lastDc.readyState = 'open';
    assert.equal(lastDc.binaryType, 'arraybuffer');
    lastDc.send = (payload) => {
      const parsed = JSON.parse(payload);
      if (parsed.event_type === 'interaction.complete') {
        setTimeout(() => {
          // Deliver interaction.completed as binary ArrayBuffer (matching real API framing).
          lastDc.onmessage?.({
            data: toBuf({
              event_type: 'interaction.completed',
              usage: { total_audio_seconds: 12, total_input_tokens: 400, total_output_tokens: 80 },
            }),
          });
        }, 40);
      }
    };
    lastDc.onopen();
    await p6;
    // Emit binary UTF-8 ArrayBuffer transcripts (user + model).
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.start', transcript_id: 'u1', source: 'user' }) });
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.delta', transcript_id: 'u1', text: 'Namaste', transcription_type: 'final' }) });
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.stop', transcript_id: 'u1' }) });
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.start', transcript_id: 'm1', source: 'model' }) });
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.delta', transcript_id: 'm1', text: 'Hello!', transcription_type: 'final' }) });
    assert.deepEqual(transcriptMsgs, [{ role: 'user', text: 'Namaste' }, { role: 'assistant', text: 'Hello!' }]);

    // Wait for 1s live duration ticker to emit a running estimated cost mid-call.
    await new Promise((r) => setTimeout(r, 1150));
    assert.ok(usageEvents.length >= 1, 'live duration ticker must emit mid-call estimated usage');
    assert.equal(usageEvents[0].duplex_duration_estimated, true);
    assert.ok(usageEvents[0].duplex_audio_seconds >= 1);

    const hangupAt = performance.now();
    const d1 = s6.disconnect();
    // Remote audio element must pause immediately at hang-up (before 40ms/1500ms completed wait).
    assert.ok(audioPausedAt !== null && audioPausedAt - hangupAt < 15);
    const d2 = s6.disconnect();
    await d2;
    assert.equal(track6.stopped, true);
    assert.equal(disconnectedCount, 1);
    await d1;
    assert.equal(disconnectedCount, 1);
    const finalEv = usageEvents[usageEvents.length - 1];
    assert.equal(finalEv.duplex_audio_seconds, 12);
    assert.equal(finalEv.duplex_duration_estimated, false);
    assert.equal(revokeBodies[0].session_token, 'sess_tok_proxy_ok');

    // 7. Overlapping full-duplex transcript: user delta arrives before assistant delta, user stop arrives AFTER assistant delta.
    // User bubble must stay ABOVE assistant bubble and update in place with stable duplex-u:<id>.
    // Also verify mid-call authoritative seconds are preserved when terminal usage is tokens-only.
    const u7 = [];
    const ordered7 = [];
    const s7 = await createDuplexWebRtcSession(
      { ...DEFAULT_SETTINGS, engine: 'live', model: 'gemini-live-duplex-1', voice: 'Fola', backendUrl: 'https://example.com' },
      {
        ...mkEvents(),
        onMessage: (role, text, _append, metrics) => {
          const rid = metrics?.responseId;
          const idx = rid ? ordered7.findIndex((m) => m.role === role && m.rid === rid) : -1;
          if (idx >= 0) {
            ordered7[idx].text = role === 'user' ? text : ordered7[idx].text + text;
          } else {
            ordered7.push({ role, text, rid });
          }
        },
        onMetricUpdate: (t, v) => { if (t === 'usage') u7.push(v); },
      },
    );
    const p7 = s7.connect();
    await new Promise((r) => setTimeout(r, 15));
    lastDc.readyState = 'open';
    lastDc.send = (payload) => {
      if (JSON.parse(payload).event_type === 'interaction.complete') {
        setTimeout(() => {
          lastDc.onmessage?.({ data: toBuf({ event_type: 'interaction.completed', usage: { total_input_tokens: 500 } }) });
        }, 15);
      }
    };
    lastDc.onopen();
    await p7;
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.start', transcript_id: 'u7', source: 'user' }) });
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.delta', transcript_id: 'u7', text: 'Tell a horror', transcription_type: 'final' }) });
    // Assistant starts replying BEFORE user output.transcript.stop arrives!
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.start', transcript_id: 'm7', source: 'model' }) });
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.delta', transcript_id: 'm7', text: 'Sure, listen!', transcription_type: 'final' }) });
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.delta', transcript_id: 'u7', text: ' story', transcription_type: 'final' }) });
    lastDc.onmessage?.({ data: toBuf({ event_type: 'output.transcript.stop', transcript_id: 'u7' }) });
    assert.deepEqual(
      ordered7.map(({ role, text }) => ({ role, text })),
      [
        { role: 'user', text: 'Tell a horror story' },
        { role: 'assistant', text: 'Sure, listen!' },
      ],
    );
    // Mid-call authoritative seconds followed by tokens-only terminal payload preserves 60s exact.
    lastDc.onmessage?.({ data: toBuf({ event_type: 'interaction.status_update', status: 'in_progress', usage: { total_audio_seconds: 60 } }) });
    await s7.disconnect();
    const last7 = u7[u7.length - 1];
    assert.ok(last7 && last7.duplex_audio_seconds === 60 && last7.prompt_token_count === 500 && last7.duplex_duration_estimated === false);

    await new Promise((r) => setTimeout(r, 10));
    assert.deepEqual(unhandled, []);
  } finally {
    process.off('unhandledRejection', onUnhandled);
    globalThis.window = origWindow;
    Object.defineProperty(globalThis, 'navigator', { configurable: true, value: origNav });
    globalThis.document = origDoc;
    globalThis.RTCPeerConnection = origPC;
    globalThis.fetch = origFetch;
    globalThis.MediaStream = origMS;
  }
});
