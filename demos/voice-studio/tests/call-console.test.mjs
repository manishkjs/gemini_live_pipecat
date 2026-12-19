import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

function loadLib(relPath) {
  const root = fileURLToPath(new URL('../src/', import.meta.url));
  const cache = new Map();

  function compile(rel) {
    const full = path.resolve(root, rel);
    if (cache.has(full)) return cache.get(full);
    const source = fs.readFileSync(full, 'utf8');
    const js = ts.transpileModule(source, {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    }).outputText;
    const mod = { exports: {} };
    cache.set(full, mod.exports);
    vm.runInNewContext(
      js,
      {
        module: mod,
        exports: mod.exports,
        require: (specifier) => {
          const resolved = specifier.startsWith('@/')
            ? specifier.slice(2)
            : path.relative(root, path.resolve(path.dirname(full), specifier));
          const withExt = resolved.endsWith('.ts') ? resolved : `${resolved}.ts`;
          return compile(withExt);
        },
        URL,
        URLSearchParams,
        window: {
          location: {
            origin: 'https://voice-studio.example.com',
            protocol: 'https:',
            host: 'voice-studio.example.com',
          },
        },
      },
      { filename: full },
    );
    cache.set(full, mod.exports);
    return mod.exports;
  }

  return compile(relPath);
}

test('formatCents and formatSessionCents express all costs strictly in cents (¢)', () => {
  const cc = loadLib('lib/call-console.ts');

  assert.equal(cc.formatCents(0), '0.00¢');
  assert.equal(cc.formatCents(-1), '0.00¢');
  assert.equal(cc.formatCents(0.00004), '<0.01¢');
  assert.equal(cc.formatCents(0.0009), '0.09¢');
  assert.equal(cc.formatCents(0.0255), '2.55¢');
  assert.equal(cc.formatCents(0.124), '12.40¢');

  assert.equal(
    cc.formatSessionCents({
      engine: 'live',
      model: 'gemini-3.8-live',
      sessionCostUSD: 0.0021,
      cascadeCost: null,
      incomplete: false,
      estimated: false,
    }),
    '0.21¢',
  );
  assert.equal(
    cc.formatSessionCents({
      engine: 'live',
      model: 'gemini-3.8-live',
      sessionCostUSD: 0.0021,
      cascadeCost: null,
      incomplete: false,
      estimated: true,
    }),
    '~0.21¢',
  );
  assert.equal(
    cc.formatSessionCents({
      engine: 'cascade',
      model: 'gemini-3.8-live',
      sessionCostUSD: 0,
      cascadeCost: { known_usd: '0.0032', complete: true, stages: [] },
      incomplete: false,
      estimated: false,
    }),
    '0.32¢',
  );
});

test('getScenarioStages covers all 9 personas with complete Tara 8-stage SOP and Custom setup stages', () => {
  const cc = loadLib('lib/call-console.ts');
  const personasMod = loadLib('lib/personas.ts');

  assert.equal(personasMod.PERSONAS.length, 9);

  for (const persona of personasMod.PERSONAS) {
    const stages = cc.getScenarioStages(persona);
    assert.ok(stages.length >= 3, `${persona.id} must have at least 3 stages`);
    for (const st of stages) {
      assert.match(st.num, /^\d{2}$/);
      assert.ok(st.title.length > 0);
      assert.ok(st.detail.length > 0);
      assert.doesNotMatch(st.detail, /—/, `${persona.id} stage copy must not contain em-dashes`);
    }
    const accent = cc.getPersonaUiAccent(persona.id);
    assert.match(accent, /^#[0-9a-f]{6}$/i);
    assert.ok(cc.getPersonaCastRole(persona).length > 0);
  }

  const tara = personasMod.PERSONAS.find((p) => p.id === 'travel-concierge');
  assert.equal(cc.getScenarioStages(tara).length, 8);

  const custom = personasMod.PERSONAS.find((p) => p.id === 'custom');
  assert.equal(cc.getScenarioStages(custom).length, 3);
});

test('getPipelineNodes reflects Live, 3.8 Avatar, Cascade STT, and Skip STT configurations', () => {
  const cc = loadLib('lib/call-console.ts');
  const vs = loadLib('lib/voice-session.ts');

  const liveNodes = cc.getPipelineNodes({
    ...vs.DEFAULT_SETTINGS,
    engine: 'live',
    model: 'gemini-3.8-live',
    avatarEnabled: false,
  });
  assert.equal(liveNodes.length, 3);
  assert.equal(liveNodes[1].title, 'gemini-3.8-live');

  const avatarNodes = cc.getPipelineNodes({
    ...vs.DEFAULT_SETTINGS,
    engine: 'live',
    model: 'gemini-3.8-live',
    avatarEnabled: true,
  });
  assert.equal(avatarNodes[1].title, 'gemini-3.8-live + Avatar');

  const cascadeSkipNodes = cc.getPipelineNodes({
    ...vs.DEFAULT_SETTINGS,
    engine: 'cascade',
    skipStt: true,
    llmModel: 'gemini-3.8-flash',
    ttsModel: 'gemini-3.8-flash-tts',
  });
  assert.equal(cascadeSkipNodes[0].title, 'Direct audio to LLM');
  assert.equal(cascadeSkipNodes[1].title, 'gemini-3.8-flash');
  assert.equal(cascadeSkipNodes[2].title, 'gemini-3.8-flash-tts');
});

test('resolveVoiceBubbleState decouples speaker mute from transcript turns by pausing audio stretch animation', () => {
  const cc = loadLib('lib/call-console.ts');

  const idle = cc.resolveVoiceBubbleState({
    active: false,
    phase: 'idle',
    sound: true,
    muted: false,
    playingSample: false,
    agentName: 'Meera',
  });
  assert.equal(idle.isActive, false);
  assert.equal(idle.label, '');

  const sample = cc.resolveVoiceBubbleState({
    active: false,
    phase: 'idle',
    sound: true,
    muted: false,
    playingSample: true,
    agentName: 'Meera',
  });
  assert.equal(sample.isActive, true);
  assert.equal(sample.isSample, true);
  assert.equal(sample.label, 'Playing sample');

  const speakingAudible = cc.resolveVoiceBubbleState({
    active: true,
    phase: 'speaking',
    sound: true,
    muted: false,
    playingSample: false,
    agentName: 'Meera',
  });
  assert.equal(speakingAudible.isActive, true);
  assert.equal(speakingAudible.isSample, false);
  assert.equal(speakingAudible.label, 'Meera · speaking');

  const speakingSpeakerOff = cc.resolveVoiceBubbleState({
    active: true,
    phase: 'speaking',
    sound: false,
    muted: false,
    playingSample: false,
    agentName: 'Meera',
  });
  assert.equal(speakingSpeakerOff.isActive, false);
  assert.equal(speakingSpeakerOff.label, 'Meera · speaker off');

  const listeningMuted = cc.resolveVoiceBubbleState({
    active: true,
    phase: 'listening',
    sound: true,
    muted: true,
    playingSample: false,
    agentName: 'Meera',
  });
  assert.equal(listeningMuted.isActive, false);
  assert.equal(listeningMuted.isMuted, true);
  assert.equal(listeningMuted.label, 'Mic muted');
});

test('computeBubbleBarScale and computeBubblePillStretch scale monotonically with live audio RMS', () => {
  const cc = loadLib('lib/call-console.ts');

  assert.equal(cc.computeBubbleBarScale(0, 1.0), 0.26);
  assert.equal(cc.computeBubbleBarScale(0.005, 1.0), 0.26);
  const lowBar = cc.computeBubbleBarScale(0.25, 1.0);
  const highBar = cc.computeBubbleBarScale(0.85, 1.0);
  assert.ok(lowBar > 0.26, `expected lowBar > 0.26, got ${lowBar}`);
  assert.ok(highBar > lowBar, `expected highBar (${highBar}) > lowBar (${lowBar})`);
  assert.ok(cc.computeBubbleBarScale(4, 1.15) <= 1.22);

  assert.equal(cc.computeBubblePillStretch(0), 1);
  const lowStretch = cc.computeBubblePillStretch(0.25);
  const highStretch = cc.computeBubblePillStretch(0.85);
  assert.ok(lowStretch > 1);
  assert.ok(highStretch > lowStretch);
});

test('resolveStreamingAssistantState prevents Speaking now from attaching to stale assistant turns', () => {
  const cc = loadLib('lib/call-console.ts');

  assert.deepEqual({ ...cc.resolveStreamingAssistantState([], true, 'speaking') }, {
    streamingAssistantIndex: -1,
    showPendingAssistantTurn: true,
  });

  assert.deepEqual(
    {
      ...cc.resolveStreamingAssistantState(
        [{ role: 'assistant' }, { role: 'user' }],
        true,
        'speaking',
      ),
    },
    {
      streamingAssistantIndex: -1,
      showPendingAssistantTurn: true,
    },
  );

  assert.deepEqual(
    {
      ...cc.resolveStreamingAssistantState(
        [{ role: 'assistant' }, { role: 'user' }, { role: 'assistant' }],
        true,
        'speaking',
      ),
    },
    {
      streamingAssistantIndex: 2,
      showPendingAssistantTurn: false,
    },
  );

  assert.deepEqual(
    {
      ...cc.resolveStreamingAssistantState(
        [{ role: 'assistant' }, { role: 'user' }, { role: 'assistant' }],
        true,
        'listening',
      ),
    },
    {
      streamingAssistantIndex: -1,
      showPendingAssistantTurn: false,
    },
  );
});

test('formatBackendUrlError and reconcileCustomDetailsOpen keep disclosure open across typo repair', () => {
  const cc = loadLib('lib/call-console.ts');

  const rawTypeError = new TypeError("Failed to construct 'URL': Invalid URL");
  const cleanCopy = cc.formatBackendUrlError(rawTypeError);
  assert.ok(!cleanCopy.toLowerCase().includes('failed to construct'));
  assert.ok(cleanCopy.includes('http://'));
  assert.equal(
    cc.formatBackendUrlError(new Error('Backend URL cannot contain query parameters or fragments')),
    'Backend URL cannot contain query parameters or fragments',
  );

  // Closed stays closed when no error; error forces open; fixing error (null) keeps open!
  assert.equal(cc.hasCustomBackendOrigin('', 'http://127.0.0.1:7860'), false);
  assert.equal(cc.hasCustomBackendOrigin('http://127.0.0.1:7860/', 'http://127.0.0.1:7860'), false);
  assert.equal(cc.hasCustomBackendOrigin('https://custom.example.com', 'http://127.0.0.1:7860'), true);
  assert.equal(cc.reconcileCustomDetailsOpen(false, null), false);
  const afterTypo = cc.reconcileCustomDetailsOpen(false, cleanCopy);
  assert.equal(afterTypo, true);
  const afterBackspace = cc.reconcileCustomDetailsOpen(afterTypo, null);
  assert.equal(afterBackspace, true);
});

test('computeTurnTtfbSeconds sums STT + LLM + TTS in Cascade and formats TTFB in seconds (e.g. 1.8s)', () => {
  const cc = loadLib('lib/call-console.ts');

  // Cascade sums all active stages (STT + LLM + TTS) and formats in seconds
  const cascadeExact = cc.computeTurnTtfbSeconds(
    { sttLatency: 0.1, llmLatency: 0.7, ttsLatency: 1.0 },
    'cascade',
  );
  assert.ok(Math.abs(cascadeExact - 1.8) < 1e-9);
  assert.equal(cc.formatLatencySeconds(cascadeExact), '1.8s');

  // Screenshot scenario: STT 102ms + LLM 758ms + TTS 1028ms = 1.888s -> 1.9s
  const cascadeScreenshot = cc.computeTurnTtfbSeconds(
    { sttLatency: 0.102, llmLatency: 0.758, ttsLatency: 1.028 },
    'cascade',
  );
  assert.ok(Math.abs(cascadeScreenshot - 1.888) < 1e-9);
  assert.equal(cc.formatLatencySeconds(cascadeScreenshot), '1.9s');
  assert.equal(cc.isFastTtfbSeconds(cascadeScreenshot, 'cascade'), false);
  assert.equal(cc.isFastTtfbSeconds(1.32, 'cascade'), true);

  // STT-only or partial STT+LLM before TTS emits first audio byte does not flash early TTFB
  assert.equal(cc.computeTurnTtfbSeconds({ sttLatency: 0.102 }, 'cascade'), null);
  assert.equal(
    cc.computeTurnTtfbSeconds({ sttLatency: 0.102, llmLatency: 0.758 }, 'cascade'),
    null,
  );
  // Interrupted Cascade turn before TTS still records partial TTFB
  assert.equal(
    cc.formatLatencySeconds(
      cc.computeTurnTtfbSeconds(
        { sttLatency: 0.102, llmLatency: 0.758, interruptedMs: 920 },
        'cascade',
      ),
    ),
    '0.9s',
  );

  // Cascade Turn-0 greeting or skipStt sums LLM + TTS cleanly
  const skipSttSec = cc.computeTurnTtfbSeconds({ llmLatency: 0.75, ttsLatency: 1.05 }, 'cascade');
  assert.equal(cc.formatLatencySeconds(skipSttSec), '1.8s');

  // Server-measured end-to-end turnTtfb takes precedence in Cascade (includes VAD, SmartTurn, and text aggregation)
  const measuredE2E = cc.computeTurnTtfbSeconds(
    { sttLatency: 0.42, llmLatency: 0.59, ttsLatency: 0.46, turnTtfb: 1.84 },
    'cascade',
  );
  assert.ok(Math.abs(measuredE2E - 1.84) < 1e-9);
  assert.equal(cc.formatLatencySeconds(measuredE2E), '1.8s');

  // Non-positive turnTtfb (0 or negative) is ignored and falls back to stage sum
  const zeroIgnored = cc.computeTurnTtfbSeconds(
    { sttLatency: 0.42, llmLatency: 0.59, ttsLatency: 0.46, turnTtfb: 0 },
    'cascade',
  );
  assert.ok(Math.abs(zeroIgnored - 1.47) < 1e-9);

  // Gemini Live ignores Cascade turnTtfb and stays on single-hop llmLatency
  assert.equal(
    cc.computeTurnTtfbSeconds({ llmLatency: 0.28, turnTtfb: 1.9 }, 'live'),
    0.28,
  );

  // Gemini Live single-hop TTFB uses llmLatency in seconds
  const liveSec = cc.computeTurnTtfbSeconds(
    { sttLatency: 0.5, llmLatency: 0.268, ttsLatency: 0.9 },
    'live',
  );
  assert.equal(liveSec, 0.268);
  assert.equal(cc.formatLatencySeconds(liveSec), '0.3s');
  assert.equal(cc.isFastTtfbSeconds(liveSec, 'live'), true);
  assert.equal(cc.isFastTtfbSeconds(0.46, 'live'), false);
  assert.equal(cc.formatLatencySeconds(0.46), '0.5s');
  assert.equal(cc.isFastTtfbSeconds(0.62, 'live'), false);

  // Sub-100ms boundary and invalid edge cases
  assert.equal(cc.formatLatencySeconds(0.096), '0.1s');
  assert.equal(cc.formatLatencySeconds(0.045), '0.05s');
  assert.equal(cc.formatLatencySeconds(0.002), '0.002s');
  assert.equal(cc.formatLatencySeconds(0), '0.0s');
  assert.equal(cc.formatLatencySeconds(null), '--');
  assert.equal(cc.formatLatencySeconds(undefined), '--');
  assert.equal(cc.formatLatencySeconds(-1), '--');
});

test('getPipelineNodes reflects Gemini 4 Live merged thinking and voice library options', () => {
  const cc = loadLib('lib/call-console.ts');
  const vs = loadLib('lib/voice-session.ts');

  const live4Off = cc.getPipelineNodes({
    ...vs.DEFAULTS,
    engine: 'live',
    model: 'gemini-4-live',
    thinkingLevel: 'off',
  });
  assert.equal(live4Off[1].title, 'gemini-4-live');
  assert.equal(live4Off[1].meta, 'Talker-only (thinking optional)');

  const live4Med = cc.getPipelineNodes({
    ...vs.DEFAULTS,
    engine: 'live',
    model: 'gemini-4-live',
    thinkingLevel: 'medium',
  });
  assert.equal(live4Med[1].title, 'gemini-4-live');
  assert.equal(live4Med[1].meta, 'Thinking: medium');

  const live1Min = cc.getPipelineNodes({
    ...vs.DEFAULTS,
    engine: 'live',
    model: 'gemini-live-1',
    thinkingLevel: 'minimal',
  });
  assert.equal(live1Min[1].meta, 'Talker-only (thinking minimal)');

  const live25 = cc.getPipelineNodes({
    ...vs.DEFAULTS,
    engine: 'live',
    model: 'gemini-2.5-flash-native-audio-latest',
    thinkingLevel: 'minimal',
  });
  assert.equal(live25[1].meta, 'Duplex native audio');

  // Wire === console parity when avatar or 3.8-only clone voice forces base gemini-3.8-live.
  const extAvatar = cc.getPipelineNodes({
    ...vs.DEFAULTS,
    engine: 'live',
    model: 'gemini-3.8-live-extended-thinking',
    voice: 'Aoede',
    avatarEnabled: true,
    thinkingLevel: 'high',
  });
  assert.equal(extAvatar[1].title, 'gemini-3.8-live + Avatar');
  assert.equal(extAvatar[1].meta, 'Duplex native audio');

  const extClone = cc.getPipelineNodes({
    ...vs.DEFAULTS,
    engine: 'live',
    model: 'gemini-3.8-live-extended-thinking-preview',
    voice: 'Gemini-Clone-Female',
    thinkingLevel: 'high',
    proactiveAudio: true,
  });
  assert.equal(extClone[1].title, 'gemini-3.8-live');
  assert.equal(extClone[1].meta, 'Duplex native audio');
  assert.equal(extClone[2].meta.includes('Proactive'), false);

  const extOff = cc.getPipelineNodes({
    ...vs.DEFAULTS,
    engine: 'live',
    model: 'gemini-3.8-live-extended-thinking',
    voice: 'Aoede',
    thinkingLevel: 'off',
  });
  assert.equal(extOff[1].meta, 'Thinking: medium');

  // Gemini 4 Live voice library & style options
  assert.equal(vs.GEMINI_4_DAIKON_VOICES.length, 40);
  assert.equal(vs.isGemini4DaikonVoice('Fola'), true);
  assert.equal(vs.isGemini4DaikonVoice('Aoede'), false);
  assert.equal(vs.isLibraryVoice('hi-in-advisor-1'), true);
  assert.equal(vs.isLibraryVoice('en-in-csagent-4'), true);

  const styledG4Url = vs.buildConnectUrl({
    ...vs.DEFAULT_SETTINGS,
    backendUrl: 'https://voice.example.com',
    engine: 'live',
    model: 'gemini-4-live',
    voice: 'Fola',
    voiceStyle: 'Warm and neutral delivery',
    proactiveAudio: true,
  });
  const styledParams = new URL(styledG4Url).searchParams;
  assert.equal(styledParams.get('voice'), 'Fola');
  assert.equal(styledParams.get('voice_style'), 'Warm and neutral delivery');
  assert.equal(styledParams.get('proactive_audio'), 'true');

  const live38Url = vs.buildConnectUrl({
    ...vs.DEFAULT_SETTINGS,
    backendUrl: 'https://voice.example.com',
    engine: 'live',
    model: 'gemini-3.8-live',
    voice: 'Aoede',
    proactiveAudio: true,
  });
  assert.equal(new URL(live38Url).searchParams.get('proactive_audio'), null);

  const styledNodes = cc.getPipelineNodes({
    ...vs.DEFAULT_SETTINGS,
    engine: 'live',
    model: 'gemini-4-live',
    voice: 'Fola',
    voiceStyle: 'Warm and neutral delivery',
  });
  assert.equal(styledNodes[2].title, 'Fola');
  assert.ok(styledNodes[2].meta.includes('Styled'));
});

test('shouldShowDockSessionStats keeps Tokens, Cost, and Last TTFB visible post-call', () => {
  const cc = loadLib('lib/call-console.ts');

  assert.equal(cc.shouldShowDockSessionStats(false, false, false), false);
  assert.equal(cc.shouldShowDockSessionStats(true, false, false), true);
  assert.equal(cc.shouldShowDockSessionStats(false, true, false), true);
  assert.equal(cc.shouldShowDockSessionStats(true, false, true), false);
  assert.equal(cc.shouldShowDockSessionStats(false, true, true), false);
});

test('buildPostCallSummary formats final cost, tokens, duration, median TTFB, and gate stats', () => {
  const cc = loadLib('lib/call-console.ts');
  const pricing = loadLib('lib/pricing.ts');

  const liveSummary = cc.buildPostCallSummary({
    engine: 'live',
    engineLabel: 'gemini-3.8-live',
    duration: '00:24',
    turnCount: 2,
    messages: [
      { role: 'assistant', metrics: { llmLatency: 0.5 } },
      { role: 'user', metrics: {} },
      { role: 'assistant', metrics: { llmLatency: 0.3 } },
    ],
    tokenCount: 641,
    tokenSplit: {
      ...pricing.EMPTY_TOKEN_SPLIT,
      audioIn: 300,
      textIn: 200,
      audioOut: 100,
      textOut: 41,
    },
    sessionCostUSD: 0.0014,
    sessionCostBounds: { estimated: false, incomplete: false },
    cascadeCost: null,
    lastTTFB: 300,
    interruptCount: 2,
    gateStats: { count: 3, ignoredCount: 2 },
  });

  assert.equal(liveSummary.engineLabel, 'gemini-3.8-live');
  assert.equal(liveSummary.costLabel, '0.14¢');
  assert.equal(liveSummary.tokensLabel, '641');
  assert.equal(liveSummary.tokensDetail, '500 in · 141 out');
  assert.equal(liveSummary.durationLabel, '00:24');
  assert.equal(liveSummary.turnsLabel, '2 turns');
  assert.equal(liveSummary.ttfbTitle, 'Median TTFB');
  assert.equal(liveSummary.ttfbLabel, '0.4s');
  assert.equal(liveSummary.ttfbTone, 'fast');
  assert.equal(liveSummary.interruptCount, 2);
  assert.equal(liveSummary.gateLabel, '2 / 3 ignored');

  const cascadeSummary = cc.buildPostCallSummary({
    engine: 'cascade',
    engineLabel: 'Cascade · chirp_3',
    duration: '00:11',
    turnCount: 1,
    messages: [{ role: 'assistant', metrics: {} }],
    tokenCount: 0,
    tokenSplit: pricing.EMPTY_TOKEN_SPLIT,
    sessionCostUSD: 0,
    sessionCostBounds: { estimated: false, incomplete: false },
    cascadeCost: { known_usd: '0.0042', complete: false, stages: {} },
    lastTTFB: 1800,
    interruptCount: 0,
    gateStats: { count: 0, ignoredCount: 0 },
  });

  assert.equal(cascadeSummary.costLabel, '~0.42¢');
  assert.equal(cascadeSummary.tokensDetail, null);
  assert.equal(cascadeSummary.turnsLabel, '1 turn');
  assert.equal(cascadeSummary.ttfbTitle, 'Last TTFB');
  assert.equal(cascadeSummary.ttfbLabel, '1.8s');
  assert.equal(cascadeSummary.ttfbTone, 'warn');
  assert.equal(cascadeSummary.gateLabel, null);

  const cachedCascadeSummary = cc.buildPostCallSummary({
    engine: 'cascade',
    engineLabel: 'gemini-3.8-flash-tts',
    duration: '05:00',
    turnCount: 10,
    messages: [{ role: 'assistant', metrics: { llmLatency: 0.25, ttsLatency: 0.2 } }],
    tokenCount: 43875,
    tokenSplit: { ...pricing.EMPTY_TOKEN_SPLIT, audioIn: 43425, cachedIn: 25875, textOut: 450 },
    sessionCostUSD: 0,
    sessionCostBounds: { estimated: false, incomplete: false },
    cascadeCost: {
      known_usd: '0.04114125',
      complete: true,
      stages: [
        { stage: 'stt', known_usd: '0', complete: true, disabled: true, requests: 0, issues: [], rates: [] },
        { stage: 'llm', known_usd: '0.00716625', complete: true, disabled: false, requests: 10, issues: [], rates: [], prompt_tokens: 43425, cached_tokens: 25875, cache_hit_rate: 0.5959 },
        { stage: 'tts', known_usd: '0.033975', complete: true, disabled: false, requests: 10, issues: [], rates: [] },
      ],
    },
    lastTTFB: 450,
    interruptCount: 0,
    gateStats: { count: 0, ignoredCount: 0 },
  });
  assert.equal(cachedCascadeSummary.costLabel, '4.11¢');
  assert.equal(cachedCascadeSummary.tokensDetail, '43,425 in · 450 out · 60% cache');

  // Gemini Live does not get caching discounts, so Live summaries must never show "% cache".
  const liveSummaryWithCachedField = cc.buildPostCallSummary({
    engine: 'live',
    engineLabel: 'gemini-3.8-live',
    duration: '05:00',
    turnCount: 3,
    messages: [{ role: 'assistant', metrics: { liveLatency: 0.4 } }],
    tokenCount: 10000,
    tokenSplit: { ...pricing.EMPTY_TOKEN_SPLIT, audioIn: 6000, textIn: 3000, cachedIn: 4000, audioOut: 1000 },
    sessionCostUSD: 0.03225,
    sessionCostBounds: { estimated: false, incomplete: false },
    cascadeCost: null,
    lastTTFB: 400,
    interruptCount: 0,
    gateStats: { count: 0, ignoredCount: 0 },
  });
  assert.equal(liveSummaryWithCachedField.tokensDetail, '9,000 in · 1,000 out');

  assert.equal(cc.formatVoiceShortLabel('Gemini-Clone-Female'), 'Female · Gemini Clone');
  assert.equal(cc.formatVoiceShortLabel('Gemini-Clone-Male'), 'Manish · Gemini Clone');
});
