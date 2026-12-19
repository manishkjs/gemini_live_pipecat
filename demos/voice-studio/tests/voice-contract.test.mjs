import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  buildConnectRequest,
  buildConnectUrl,
  buildBackendPageUrl,
  clampContextCompressionTokens,
  resolveThinkingLevel,
  supportsLiveThinkingLevel,
  validateSocketUrl,
  THINKING_LEVELS,
  DEFAULT_SETTINGS,
  MIN_CONTEXT_COMPRESSION_TOKENS,
  MAX_CONTEXT_COMPRESSION_TOKENS,
  DEFAULT_CONTEXT_COMPRESSION_TOKENS,
} from '../src/lib/voice-session.ts';
import { PERSONAS } from '../src/lib/personas.ts';
const settings = { ...DEFAULT_SETTINGS, backendUrl: 'https://voice.example.com', language: 'hi-IN' };

for (const persona of PERSONAS) {
  for (const engine of ['live', 'cascade']) {
    test(`${persona.name} routes to ${engine} with the intended instructions`, () => {
      const { url, body } = buildConnectRequest({ ...settings, engine, personaId: persona.id });
      assert.equal(url.pathname, '/connect');
      assert.equal(url.searchParams.get('bot_type'), engine === 'live' ? 'gemini-live' : 'tts-llm-stt');
      if (persona.id === 'custom') assert.deepEqual(body, {});
      else {
        assert.equal(body.system_instruction, `${persona.prompt} Start in Hindi. If the caller speaks a whole turn in another language, or asks for one, switch to it from your next sentence without announcing it, and stay there until they switch again.`);
        assert.ok(body.system_instruction.length < 4500, 'Existing backend must accept the complete preset');
      }
      if (engine === 'live') {
        assert.equal(url.searchParams.get('model'), settings.model);
        assert.equal(url.searchParams.get('voice'), settings.voice);
        assert.equal(url.searchParams.get('language'), 'hi-IN');
        assert.equal(url.searchParams.get('tts'), 'false');
        assert.equal(url.searchParams.has('llm_model'), false);
        assert.equal(url.searchParams.has('avatar_enabled'), false, 'Avatar must be off by default');
      } else {
        assert.equal(url.searchParams.get('stt_model'), settings.sttModel);
        assert.equal(url.searchParams.get('llm_model'), settings.llmModel);
        assert.equal(url.searchParams.get('tts_model'), settings.ttsModel);
        assert.equal(url.searchParams.get('tts_voice'), settings.voice);
        assert.equal(url.searchParams.get('stt_language'), 'hi-IN');
        assert.equal(url.searchParams.get('skip_stt'), 'false');
        assert.equal(url.searchParams.has('model'), false);
      }
    });
  }
}

test('Gemini 3.8 Live Avatar passes avatar_enabled, avatar_name, and avatar_custom_image only when enabled', () => {
  const { url: urlOff, body: bodyOff } = buildConnectRequest({
    ...settings,
    engine: 'live',
    avatarEnabled: false,
    avatarName: 'Ben',
    avatarCustomImage: 'data:image/png;base64,iVBORw0KGgo=',
  });
  assert.equal(urlOff.searchParams.has('avatar_enabled'), false);
  assert.equal(bodyOff.avatar_custom_image, undefined);

  const { url: urlPrebuilt, body: bodyPrebuilt } = buildConnectRequest({
    ...settings,
    engine: 'live',
    avatarEnabled: true,
    avatarName: 'Ben',
  });
  assert.equal(urlPrebuilt.searchParams.get('avatar_enabled'), 'true');
  assert.equal(urlPrebuilt.searchParams.get('avatar_name'), 'Ben');
  assert.equal(bodyPrebuilt.avatar_custom_image, undefined);

  const { url: urlCustom, body: bodyCustom } = buildConnectRequest({
    ...settings,
    engine: 'live',
    avatarEnabled: true,
    avatarName: 'custom',
    avatarCustomImage: 'data:image/png;base64,iVBORw0KGgo=',
  });
  assert.equal(urlCustom.searchParams.get('avatar_enabled'), 'true');
  assert.equal(urlCustom.searchParams.get('avatar_name'), 'custom');
  assert.equal(bodyCustom.avatar_custom_image, 'data:image/png;base64,iVBORw0KGgo=');
});

test('Live Avatar is Live-only: Cascade never carries avatar state even if the stored toggle is on', async () => {
  const { isAvatarActive } = await import('../src/lib/voice-session.ts');
  const stale = { ...settings, engine: 'cascade', avatarEnabled: true, avatarName: 'custom', avatarCustomImage: 'data:image/png;base64,iVBORw0KGgo=' };
  assert.equal(isAvatarActive(stale), false);
  assert.equal(isAvatarActive({ ...stale, engine: 'live' }), true);
  const { url, body } = buildConnectRequest(stale);
  assert.equal(url.searchParams.has('avatar_enabled'), false);
  assert.equal(url.searchParams.has('avatar_name'), false);
  assert.equal(body.avatar_custom_image, undefined, 'Cascade must never upload the avatar portrait');
});

test('Gemini 3.8 cloned voices: Gemini-Clone-Male works in both Live 3.8 and Cascade 3.8 TTS; Custom-Live-Voice sends custom_voice_audio in body only', async () => {
  const {
    isGeminiClonedVoice,
    isLiveCustomVoice,
    supportsGemini38LibraryVoices,
    supportsGeminiClone,
    isClonedVoice,
    reconcileVoiceForEngine,
    reconcileVoiceForLiveModel,
    resolveLiveModelForVoiceSelection,
  } = await import('../src/lib/voice-session.ts');
  assert.equal(isGeminiClonedVoice('Gemini-Clone-Male'), true);
  assert.equal(
    resolveLiveModelForVoiceSelection('gemini-4-live', 'Gemini-Clone-Male'),
    'gemini-4-live',
    'Selecting Gemini-Clone-Male while on gemini-4-live must keep gemini-4-live',
  );
  assert.equal(
    resolveLiveModelForVoiceSelection('gemini-3.8-live', 'Gemini-Clone-Male'),
    'gemini-3.8-live',
  );
  assert.equal(
    resolveLiveModelForVoiceSelection('gemini-3.1-flash-live-preview', 'Gemini-Clone-Male'),
    'gemini-3.8-live',
    'Selecting Gemini-Clone-Male from an older Live model switches to gemini-3.8-live',
  );
  assert.equal(
    resolveLiveModelForVoiceSelection('gemini-4-live', 'Custom-Live-Voice'),
    'gemini-3.8-live',
    'Selecting Custom-Live-Voice (raw WAV upload) switches to gemini-3.8-live',
  );
  assert.equal(
    resolveLiveModelForVoiceSelection('gemini-4-live', 'Arlo'),
    'gemini-4-live',
  );

  // Switching Live models away from gemini-4-live / Vertex gemini-3.8-live reconciles clone voice
  // to Puck so the wire request honors the user-selected model with zero UI/wire mismatch.
  assert.equal(reconcileVoiceForLiveModel('gemini-4-live', 'Gemini-Clone-Male'), 'Gemini-Clone-Male');
  assert.equal(reconcileVoiceForLiveModel('gemini-3.8-live', 'Gemini-Clone-Male'), 'Gemini-Clone-Male');
  assert.equal(reconcileVoiceForLiveModel('gemini-3.8-live-aistudio', 'Gemini-Clone-Male'), 'Puck');
  assert.equal(reconcileVoiceForLiveModel('gemini-3.1-flash-live-preview', 'Gemini-Clone-Male'), 'Puck');
  assert.equal(reconcileVoiceForLiveModel('gemini-3.8-live-extended-thinking', 'Gemini-Clone-Male'), 'Puck');
  assert.equal(reconcileVoiceForLiveModel('gemini-4-live', 'Custom-Live-Voice'), 'Puck');
  assert.equal(reconcileVoiceForLiveModel('gemini-3.8-live', 'Custom-Live-Voice'), 'Custom-Live-Voice');
  assert.equal(reconcileVoiceForLiveModel('gemini-3.8-live', 'Arlo'), 'Aoede');
  const aistudioAfterSwitch = buildConnectRequest({
    ...settings,
    engine: 'live',
    personaId: 'car-negotiator',
    model: 'gemini-3.8-live-aistudio',
    voice: reconcileVoiceForLiveModel('gemini-3.8-live-aistudio', 'Gemini-Clone-Male'),
  });
  assert.equal(aistudioAfterSwitch.url.searchParams.get('model'), 'gemini-3.8-live-aistudio');
  assert.equal(aistudioAfterSwitch.url.searchParams.get('voice'), 'Puck');
  assert.equal(isLiveCustomVoice('Custom-Live-Voice'), true);
  assert.equal(isClonedVoice('Gemini-Clone-Male'), false, 'must not be treated as a Chirp clone (which forces google-tts)');
  assert.equal(isClonedVoice('Custom-Live-Voice'), false);
  for (const m of ['gemini-3.8-flash-tts', 'gemini-3.8-flash-lite-tts']) assert.equal(supportsGeminiClone(m), true, m);
  for (const m of ['gemini-3.8-flash-lite-tts-bidi', 'google-tts', 'gemini-2.5-flash-preview-tts', 'gemini-3.1-flash-tts-preview']) assert.equal(supportsGeminiClone(m), false, m);
  assert.equal(supportsGemini38LibraryVoices('gemini-3.8-flash-lite-tts-bidi'), true);
  assert.equal(supportsGemini38LibraryVoices('gemini-3.1-flash-tts-preview'), false);

  for (const ttsModel of ['gemini-3.8-flash-tts', 'gemini-3.8-flash-lite-tts']) {
    const { url, body } = buildConnectRequest({ ...settings, engine: 'cascade', ttsModel, voice: 'Gemini-Clone-Male' });
    assert.equal(url.searchParams.get('tts_voice'), 'Gemini-Clone-Male');
    assert.equal(url.searchParams.get('tts_model'), ttsModel);
    assert.equal(JSON.stringify(body).includes('voicekey_'), false);
    assert.equal(body.custom_voice_key, undefined);
  }
  assert.throws(() => buildConnectRequest({ ...settings, engine: 'cascade', ttsModel: 'google-tts', voice: 'Gemini-Clone-Male' }), /gemini-3\.8/);
  assert.throws(() => buildConnectRequest({ ...settings, engine: 'cascade', ttsModel: 'gemini-3.8-flash-lite-tts-bidi', voice: 'Gemini-Clone-Female' }), /Vertex AI/);
  assert.equal(reconcileVoiceForEngine({ personaId: 'debt-collector', voice: 'Gemini-Clone-Female', ttsModel: 'gemini-3.8-flash-lite-tts-bidi' }, 'cascade'), 'Aoede');
  assert.equal(reconcileVoiceForEngine({ personaId: 'car-negotiator', voice: 'Gemini-Clone-Male', ttsModel: 'gemini-3.8-flash-lite-tts-bidi' }, 'cascade'), 'Puck');
  assert.equal(reconcileVoiceForEngine({ personaId: 'debt-collector', voice: 'en-in-csagent-3', ttsModel: 'gemini-3.8-flash-lite-tts-bidi' }, 'cascade'), 'en-in-csagent-3');

  // Gemini-Clone-Male is also supported in Gemini Live 3.8 (via server-bundled manish_reference_24k.wav + ReplicatedVoiceConfig)
  const { url: liveCloneUrl, body: liveCloneBody } = buildConnectRequest({
    ...settings,
    engine: 'live',
    model: 'gemini-live-2.5-flash-native-audio',
    voice: 'Gemini-Clone-Male',
  });
  assert.equal(liveCloneUrl.searchParams.get('voice'), 'Gemini-Clone-Male');
  assert.equal(liveCloneUrl.searchParams.get('model'), 'gemini-3.8-live', 'Live voice clone forces gemini-3.8-live on legacy Live models');
  assert.equal(liveCloneBody.custom_voice_audio, undefined);

  // Gemini-Clone-Male stays natively on AI Studio gemini-4-live (via stateless voicekey in VoiceConfig.voice)
  const { url: g4CloneUrl, body: g4CloneBody } = buildConnectRequest({
    ...settings,
    engine: 'live',
    model: 'gemini-4-live',
    voice: 'Gemini-Clone-Male',
    thinkingLevel: 'medium',
    proactiveAudio: true,
    voiceStyle: 'Warm, calm conversational delivery',
  });
  assert.equal(g4CloneUrl.searchParams.get('model'), 'gemini-4-live');
  assert.equal(g4CloneUrl.searchParams.get('voice'), 'Gemini-Clone-Male');
  assert.equal(g4CloneUrl.searchParams.get('thinking_level'), 'medium');
  assert.equal(g4CloneUrl.searchParams.get('proactive_audio'), 'true');
  assert.equal(g4CloneBody.custom_voice_audio, undefined);

  // Custom-Live-Voice requires customVoiceAudio in Live mode and never leaks audio into the URL
  assert.throws(() => buildConnectRequest({ ...settings, engine: 'live', voice: 'Custom-Live-Voice', customVoiceAudio: '' }), /Record a 10/);
  assert.throws(() => buildConnectRequest({ ...settings, engine: 'cascade', voice: 'Custom-Live-Voice', customVoiceAudio: 'data:audio/wav;base64,UklGRg==' }), /Live/);
  const sampleDataUrl = 'data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YQAAAAA=';
  const { url: customLiveUrl, body: customLiveBody } = buildConnectRequest({
    ...settings,
    engine: 'live',
    voice: 'Custom-Live-Voice',
    customVoiceAudio: sampleDataUrl,
  });
  assert.equal(customLiveUrl.searchParams.get('voice'), 'Custom-Live-Voice');
  assert.equal(customLiveUrl.searchParams.get('model'), 'gemini-3.8-live');
  assert.equal(customLiveUrl.searchParams.has('custom_voice_audio'), false);
  assert.equal(customLiveBody.custom_voice_audio, sampleDataUrl);

  assert.equal(
    reconcileVoiceForEngine({ personaId: 'debt-collector', voice: 'Gemini-Clone-Male', ttsModel: 'gemini-3.8-flash-lite-tts' }, 'live'),
    'Gemini-Clone-Male',
    'switching from Cascade (Gemini-Clone-Male) to Live preserves Manish cloned voice for Gemini 3.8 Live',
  );
  assert.equal(
    reconcileVoiceForEngine({ personaId: 'debt-collector', voice: 'Gemini-Clone-Female', ttsModel: 'gemini-3.8-flash-tts' }, 'live'),
    'Gemini-Clone-Female',
    'switching from Cascade (Gemini-Clone-Female) to Live preserves female cloned voice',
  );
  assert.equal(
    reconcileVoiceForEngine({ personaId: 'debt-collector', voice: 'Custom-Live-Voice', ttsModel: 'gemini-3.8-flash-lite-tts' }, 'cascade'),
    'Gemini-Clone-Female',
    'switching from Live (Custom-Live-Voice) to Cascade on 3.8 TTS falls back to persona default female clone',
  );
  assert.equal(
    reconcileVoiceForEngine({ personaId: 'debt-collector', voice: 'Gemini-Clone-Male', ttsModel: 'gemini-3.1-flash-tts-preview' }, 'cascade'),
    'Aoede',
    'switching TTS model away from 3.8 falls back safely to a non-clone Gemini voice',
  );
  assert.equal(
    reconcileVoiceForEngine({ personaId: 'debt-collector', voice: 'Gemini-Clone-Female', ttsModel: 'gemini-3.1-flash-tts-preview' }, 'cascade'),
    'Aoede',
    'switching female clone away from 3.8 TTS falls back safely to Aoede',
  );
  assert.equal(
    reconcileVoiceForEngine({ personaId: 'debt-collector', voice: 'Gemini-Clone-Male', ttsModel: 'google-tts' }, 'cascade'),
    'hi-IN-Chirp3-HD-Sulafat',
    'switching TTS model to google-tts switches to Chirp default voice',
  );
  assert.equal(
    reconcileVoiceForEngine({ personaId: 'debt-collector', voice: 'Custom-Male', ttsModel: 'gemini-3.8-flash-lite-tts' }, 'cascade'),
    'Gemini-Clone-Female',
    'switching from Live (Chirp Custom-Male) to Cascade on Gemini 3.8 TTS falls back to persona default female clone',
  );
});
test('3.8 TTS performance markup is hidden from the transcript but words are kept', async () => {
  const { transcriptText } = await import('../src/lib/voice-session.ts');
  assert.equal(transcriptText('Arre wah! <laugh> Bahut  badhiya.'), 'Arre wah! Bahut badhiya.');
  assert.equal(transcriptText('Hmm... <short pause> theek hai, SACH mein.'), 'Hmm... theek hai, SACH mein.');
  assert.equal(transcriptText('Main |haan| sun raha hoon'), 'Main sun raha hoon');
  assert.equal(transcriptText('<sigh> theek hai'), 'theek hai');
  assert.equal(transcriptText('Suno <laugh>!'), 'Suno!');
  assert.equal(transcriptText('2 < 3 and 5 > 4'), '2 < 3 and 5 > 4', 'real comparisons are not tags');
  // Older servers stripped each streamed chunk on its own and left halves of a block behind.
  assert.equal(transcriptText('[[amused disbelief, hi gh pitch, fast]] Arre bhai!'), 'Arre bhai!');
  assert.equal(transcriptText('] Arre bhai!'), 'Arre bhai!');
  // A construct that is still open stays hidden until the next chunk decides it.
  assert.equal(transcriptText('Arre bhai! [[calm, lo'), 'Arre bhai!');
  assert.equal(transcriptText('Arre bhai! <la'), 'Arre bhai!');
});
test('custom instructions replace any persona preset and are sent in the body for both engines', () => {
  for (const persona of PERSONAS) for (const engine of ['live', 'cascade']) {
    const { url, body } = buildConnectRequest({ ...settings, personaId: persona.id, engine, instructions: '  Say नमस्ते & ask a question?  ' });
    assert.equal(body.system_instruction, 'Say नमस्ते & ask a question? Start in Hindi. If the caller speaks a whole turn in another language, or asks for one, switch to it from your next sentence without announcing it, and stay there until they switch again.');
    assert.equal(url.searchParams.has('system_instruction'), false);
    assert.equal(decodeURIComponent(url.href).includes('नमस्ते'), false);
  }
});
test('blank custom instructions omit the override and preserve the backend default', () => {
  assert.deepEqual(buildConnectRequest({ ...settings, personaId: 'custom', instructions: ' \n ' }).body, {});
});
test('en-US and en-IN produce distinct American vs Indian English instructions and language params', () => {
  const usReq = buildConnectRequest({ ...settings, personaId: 'car-negotiator', language: 'en-US', instructions: 'you are Abhay' });
  const inReq = buildConnectRequest({ ...settings, personaId: 'car-negotiator', language: 'en-IN', instructions: 'you are Abhay' });
  assert.equal(usReq.url.searchParams.get('language'), 'en-US');
  assert.equal(inReq.url.searchParams.get('language'), 'en-IN');
  assert.match(usReq.body.system_instruction, /Start in American English\./);
  assert.match(inReq.body.system_instruction, /Start in Indian English\./);
});
test('maximum custom instruction length remains under the backend limit with a language suffix', () => {
  const maxChars = Math.floor(4000 * 3.8);
  const { body } = buildConnectRequest({ ...settings, instructions: 'x'.repeat(maxChars) });
  assert.ok(body.system_instruction.length > 10000);
  assert.throws(() => buildConnectRequest({ ...settings, instructions: 'x'.repeat(maxChars + 50) }));
});
test('invalid persona, engine and language cannot silently start a different session', () => {
  for (const invalid of [{ personaId: 'missing' }, { engine: 'missing' }, { language: 'missing' }]) {
    assert.throws(() => buildConnectRequest({ ...settings, ...invalid }));
  }
});
test('path prefixes and trailing slashes are preserved correctly', () => {
  assert.equal(buildConnectUrl({ ...settings, backendUrl: 'https://voice.example.com/demo/' }).pathname, '/demo/connect');
});
test('rejects malformed, credentialed or unsupported backend addresses', () => {
  for (const backendUrl of ['not a URL', 'javascript:alert(1)', 'https://user:pass@example.com', 'https://voice.example.com?key=secret', 'https://voice.example.com/#fragment']) {
    assert.throws(() => buildConnectUrl({ ...settings, backendUrl }));
  }
});
test('accepts the backend WebSocket response and retains connection settings', () => {
  assert.equal(validateSocketUrl('wss://voice.example.com/ws?voice=Aoede', settings.backendUrl), 'wss://voice.example.com/ws?voice=Aoede');
});
test('rejects malformed, insecure, credentialed or unexpected WebSocket destinations', () => {
  for (const url of [undefined, 'https://voice.example.com/ws', 'wss://other.example.com/ws', 'ws://voice.example.com/ws', 'wss://user:pass@voice.example.com/ws']) {
    assert.throws(() => validateSocketUrl(url, settings.backendUrl));
  }
});
test('permits a local HTTP and WebSocket pair for local development', () => {
  assert.equal(validateSocketUrl('ws://localhost:7860/ws', 'http://localhost:7860'), 'ws://localhost:7860/ws');
  assert.equal(validateSocketUrl('ws://127.0.0.1:7860/ws', 'http://localhost:7860'), 'ws://127.0.0.1:7860/ws');
  assert.equal(validateSocketUrl('ws://localhost:7860/ws', 'http://127.0.0.1:7860'), 'ws://localhost:7860/ws');
});

/**
 * validateSocketUrl branches on `typeof window`, and every test above runs in
 * Node where that is undefined. These stub a window so the branch the browser
 * actually executes is covered too.
 */
function withBrowser(location, run) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'window');
  globalThis.window = { location };
  try {
    return run();
  } finally {
    if (previous) Object.defineProperty(globalThis, 'window', previous);
    else delete globalThis.window;
  }
}

// A real window.location always defines `port` ("" when the URL uses the
// protocol default), so the stub must too.
const cloudtop = { hostname: 'studio.example.com', host: 'studio.example.com', port: '', protocol: 'https:' };

test('in a browser, a loopback ws_url is rewritten onto the page host for proxying', () => {
  withBrowser(cloudtop, () => {
    // The backend's :7860 must not survive; the proxy listens on the page host.
    assert.equal(
      validateSocketUrl('ws://127.0.0.1:7860/ws?voice=Aoede', 'https://studio.example.com'),
      'wss://studio.example.com/ws?voice=Aoede',
    );
  });
});

test('in a browser on localhost, a loopback ws_url on the backend port is accepted', () => {
  // Regression: Vite serves the page on :5173 while /connect reports the
  // backend's own ws://127.0.0.1:7860/ws. Both are loopback, so this is the
  // ordinary local development pairing and must not be rejected.
  const localPage = { hostname: 'localhost', host: 'localhost:5173', port: '5173', protocol: 'http:' };
  withBrowser(localPage, () => {
    assert.equal(
      validateSocketUrl('ws://127.0.0.1:7860/ws?bot_type=gemini-live', 'http://localhost:5173'),
      'ws://127.0.0.1:7860/ws?bot_type=gemini-live',
    );
    assert.equal(
      validateSocketUrl('ws://localhost:7860/ws', 'http://localhost:5173'),
      'ws://localhost:7860/ws',
    );
  });
});

test('in a browser, the same host on a different port is accepted', () => {
  // The page and the WebSocket routinely differ only by port.
  withBrowser(cloudtop, () => {
    assert.equal(
      validateSocketUrl('wss://studio.example.com:7860/ws', 'https://studio.example.com'),
      'wss://studio.example.com:7860/ws',
    );
  });
});

test('in a browser, the page port is preserved when the page is served on one', () => {
  const tunnelled = { hostname: 'studio.example.com', host: 'studio.example.com:5173', port: '5173', protocol: 'http:' };
  withBrowser(tunnelled, () => {
    assert.equal(
      validateSocketUrl('ws://127.0.0.1:7860/ws', 'http://studio.example.com:5173'),
      'ws://studio.example.com:5173/ws',
    );
  });
});

test('in a browser, a foreign WebSocket host is still rejected', () => {
  withBrowser(cloudtop, () => {
    for (const url of ['wss://attacker.example.com/ws', 'ws://attacker.example.com/ws', 'wss://evil.test:443/ws']) {
      assert.throws(() => validateSocketUrl(url, 'https://studio.example.com'), /must match your configured server host/);
    }
  });
});

test('in a browser, the configured backend host and the page host are both allowed', () => {
  withBrowser(cloudtop, () => {
    assert.equal(
      validateSocketUrl('wss://voice.example.com/ws', 'https://voice.example.com'),
      'wss://voice.example.com/ws',
    );
    assert.equal(
      validateSocketUrl('ws://studio.example.com/ws', 'https://voice.example.com'),
      'wss://studio.example.com/ws',
    );
  });
});

test('every prepared persona defines a gender-matched Gemini clone default voice', () => {
  assert.equal(DEFAULT_SETTINGS.voice, 'Gemini-Clone-Female');
  const maleIds = new Set(['storyteller', 'car-negotiator']);
  for (const persona of PERSONAS) {
    const expected = maleIds.has(persona.id) ? 'Gemini-Clone-Male' : 'Gemini-Clone-Female';
    assert.equal(
      persona.defaultVoice,
      expected,
      `${persona.id} should default to ${expected}`,
    );
  }
});

// Public asset references must survive a fresh clone without external image hosting.
test('every prepared persona ships a compact WebP portrait', () => {
  for (const persona of PERSONAS.filter(item => item.id !== 'custom')) {
    assert.match(persona.portrait, /^\/personas\/[a-z]+\.webp$/);
    const bytes = readFileSync(new URL(`../public${persona.portrait}`, import.meta.url));
    assert.equal(bytes.toString('ascii', 0, 4), 'RIFF');
    assert.equal(bytes.toString('ascii', 8, 12), 'WEBP');
    assert.ok(bytes.length < 60000, 'Portrait should stay below its delivery budget');
  }
  assert.equal(PERSONAS.find(item => item.id === 'custom').portrait, null);
});

test('observability and original UI shortcuts target the existing backend pages', () => {
  assert.equal(buildBackendPageUrl('https://voice.example.com', 'diagnostics'), 'https://voice.example.com/diagnostics');
  assert.equal(buildBackendPageUrl('https://voice.example.com', 'original'), 'https://voice.example.com/');
  assert.equal(buildBackendPageUrl('https://voice.example.com/demo/', 'diagnostics'), 'https://voice.example.com/demo/diagnostics');
  assert.equal(buildBackendPageUrl('https://voice.example.com/demo/', 'original'), 'https://voice.example.com/demo/');
  assert.equal(buildBackendPageUrl('http://localhost:7860', 'diagnostics'), 'http://localhost:7860/diagnostics');
});
test('backend page shortcuts reject unsafe or credential-bearing navigation targets', () => {
  for (const value of ['', 'javascript:alert(1)', 'https://user:pass@example.com', 'https://voice.example.com/?key=secret']) {
    assert.throws(() => buildBackendPageUrl(value, 'diagnostics'));
    assert.throws(() => buildBackendPageUrl(value, 'original'));
  }
});

test('thinking level serializes correctly for Gemini Live', () => {
  const { url } = buildConnectRequest({
    ...settings,
    engine: 'live',
    model: 'gemini-live-1',
    thinkingLevel: 'medium',
  });
  assert.equal(url.searchParams.get('thinking'), 'true');
  assert.equal(url.searchParams.get('thinking_level'), 'medium');
});

test('thinking level "off" sends no reasoning config at all', () => {
  for (const thinkingLevel of ['off', undefined]) {
    const { url, body } = buildConnectRequest({ ...settings, engine: 'live', model: 'gemini-live-1', thinkingLevel });
    assert.equal(url.searchParams.get('thinking'), null);
    assert.equal(url.searchParams.get('thinking_level'), null);
    assert.equal(body.thinking_level, undefined);
  }
});

test('the deprecated thinking_budget is never sent for any level', () => {
  // Gemini 3 rejects requests carrying both thinking_budget and thinking_level.
  for (const thinkingLevel of ['off', 'minimal', 'low', 'medium', 'high']) {
    const { url, body } = buildConnectRequest({ ...settings, engine: 'live', model: 'gemini-live-1', thinkingLevel });
    assert.equal(url.searchParams.get('thinking_budget'), null);
    assert.equal(body.thinking_budget, undefined);
  }
});

test('every advertised thinking level is accepted and round-trips', () => {
  for (const [value] of THINKING_LEVELS) {
    const { url } = buildConnectRequest({ ...settings, engine: 'live', model: 'gemini-live-1', thinkingLevel: value });
    assert.equal(url.searchParams.get('thinking_level'), value === 'off' ? null : value);
  }
});

test('defaults pin context compression to 16000 and thinking level to minimal', () => {
  assert.equal(settings.contextCompressionTokens, 16000);
  assert.equal(settings.thinkingLevel, 'minimal');
  assert.equal(MIN_CONTEXT_COMPRESSION_TOKENS, 5000);
  assert.equal(MAX_CONTEXT_COMPRESSION_TOKENS, 128000);
  assert.equal(DEFAULT_CONTEXT_COMPRESSION_TOKENS, 16000);
});

test('default thinkingLevel does not leak to 2.5 or base 3.8 and never downgrades extended thinking', () => {
  const neutral = { ...settings, engine: 'live', voice: 'Aoede' };
  for (const model of [
    'gemini-3.8-live',
    'gemini-3.8-live-aistudio',
    'gemini-live-2.5-flash-native-audio',
    'gemini-live-2.5-flash',
    'gemini-2.5-flash-native-audio-latest',
  ]) {
    assert.equal(supportsLiveThinkingLevel(model), false, model);
    const { url } = buildConnectRequest({ ...neutral, model });
    assert.equal(url.searchParams.get('thinking'), null, `${model} must omit thinking`);
    assert.equal(url.searchParams.get('thinking_level'), null, `${model} must omit thinking_level`);
  }

  for (const model of ['gemini-3.8-live-extended-thinking', 'gemini-3.8-live-extended-thinking-preview']) {
    for (const thinkingLevel of ['minimal', 'off']) {
      const { url } = buildConnectRequest({ ...neutral, model, thinkingLevel });
      assert.equal(url.searchParams.get('thinking_level'), 'medium', `${model}/${thinkingLevel} must promote to medium`);
    }
  }

  for (const model of ['gemini-live-1', 'gemini-4-live']) {
    const { url } = buildConnectRequest({ ...neutral, model });
    assert.equal(url.searchParams.get('thinking'), 'true', model);
    assert.equal(url.searchParams.get('thinking_level'), 'minimal', model);
  }

  // Duplex resolves to medium without mutating stored thinkingLevel across round-trip switches.
  const stored = { model: 'gemini-live-1', thinkingLevel: 'minimal' };
  assert.equal(resolveThinkingLevel(stored), 'minimal');
  assert.equal(resolveThinkingLevel({ ...stored, model: 'gemini-live-duplex-1' }), 'medium');
  assert.equal(stored.thinkingLevel, 'minimal');
  assert.equal(resolveThinkingLevel(stored), 'minimal');
});

test('clampContextCompressionTokens clamps finite values to [5000, 128000] and defaults invalid values to 16000', () => {
  const cases = [
    [3000, 5000],
    [0, 5000],
    [-100, 5000],
    ['3000', 5000],
    [5000, 5000],
    [16000.7, 16001],
    [128000, 128000],
    [999999, 128000],
    ['', 16000],
    ['   ', 16000],
    ['abc', 16000],
    [NaN, 16000],
    [Infinity, 16000],
    [-Infinity, 16000],
    [null, 16000],
    [undefined, 16000],
    [true, 16000],
    [false, 16000],
    [[], 16000],
    [{}, 16000],
  ];
  for (const [input, expected] of cases) {
    assert.equal(clampContextCompressionTokens(input), expected, `input=${String(input)}`);
  }
  const { body } = buildConnectRequest({ ...settings, contextCompression: true, contextCompressionTokens: 999999 });
  assert.equal(body.context_compression_trigger_tokens, 128000);
});

test('custom voices serialize by name and the cloning key never enters the URL', () => {
  const { url: urlMale } = buildConnectRequest({ ...settings, engine: 'live', voice: 'Custom-Male' });
  assert.equal(urlMale.searchParams.get('voice'), 'Custom-Male');

  const key = 'my-replicated-voice-id-123';
  const { url: urlKey, body } = buildConnectRequest({
    ...settings,
    engine: 'live',
    voice: 'Custom-Key',
    customVoiceKey: key,
  });
  // The selection is a voice *name*; the credential behind it stays in the body
  // so it never reaches browser history, access logs or the diagnostics buffer.
  assert.equal(urlKey.searchParams.get('voice'), 'Custom-Key');
  assert.equal(urlKey.searchParams.get('custom_voice_key'), null);
  assert.equal(decodeURIComponent(urlKey.href).includes(key), false);
  assert.equal(body.custom_voice_key, key);
});

test('parameters are not duplicated across the query string and the body', () => {
  // The backend appends body fields onto the existing query string, so anything
  // sent twice ends up twice in the generated ws_url.
  const { url, body } = buildConnectRequest({
    ...settings,
    engine: 'live',
    thinkingLevel: 'high',
    voice: 'Custom-Key',
    customVoiceKey: 'voicekey_abc123',
  });
  for (const key of Object.keys(body)) {
    assert.equal(url.searchParams.has(key), false, `"${key}" is sent in both the query and the body`);
  }
});

test('every built-in persona has a tailored Voice Design entry and Abhay uses Expressive / Dramatic + Conversational', async () => {
  const { getPersonaVoiceDesign, PERSONA_VOICE_DESIGN_MAP, reconcileVoiceForPersona } = await import('../src/lib/voice-session.ts');
  for (const persona of PERSONAS) {
    if (persona.id === 'custom') continue;
    assert.ok(PERSONA_VOICE_DESIGN_MAP[persona.id], `missing PERSONA_VOICE_DESIGN_MAP entry for ${persona.id}`);
    const vd = getPersonaVoiceDesign(persona.id);
    assert.notEqual(vd.ttsVoicePrompt, 'Warm, natural conversational tone.', `${persona.id} should not fall back to generic voice prompt`);
  }

  const abhay = getPersonaVoiceDesign('car-negotiator');
  assert.equal(abhay.ttsStyle, 'Expressive / Dramatic');
  assert.equal(abhay.ttsPaceLabel, 'Conversational');
  assert.equal(abhay.ttsAccent, 'Indian');
  assert.match(abhay.ttsVoicePrompt, /dealer/i);

  // Switching personas keeps male clone on male personas (Kabir/Abhay) and female clone on female personas,
  // while preserving explicit overrides (e.g. choosing Manish on a female persona).
  assert.equal(reconcileVoiceForPersona('Gemini-Clone-Male', 'car-negotiator'), 'Gemini-Clone-Male');
  assert.equal(reconcileVoiceForPersona('Custom-Male', 'storyteller'), 'Custom-Male');
  assert.equal(reconcileVoiceForPersona('hi-IN-Chirp3-HD-Sulafat', 'car-negotiator'), 'hi-IN-Chirp3-HD-Sulafat');
  assert.equal(reconcileVoiceForPersona('Puck', 'car-negotiator'), 'Gemini-Clone-Male');
  assert.equal(reconcileVoiceForPersona('Fenrir', 'storyteller'), 'Gemini-Clone-Male');
  assert.equal(reconcileVoiceForPersona('Aoede', 'debt-collector'), 'Gemini-Clone-Female');
  assert.equal(
    reconcileVoiceForPersona('Gemini-Clone-Male', 'travel-concierge', 'car-negotiator'),
    'Gemini-Clone-Female',
    'Switching from male persona (default Manish clone) to female persona switches cleanly to Female clone',
  );
  assert.equal(
    reconcileVoiceForPersona('Gemini-Clone-Female', 'car-negotiator', 'debt-collector'),
    'Gemini-Clone-Male',
    'Switching from female persona (default Female clone) to male persona switches cleanly to Manish clone',
  );
  assert.equal(
    reconcileVoiceForPersona('Gemini-Clone-Male', 'travel-concierge', 'debt-collector'),
    'Gemini-Clone-Male',
    'Explicit Gemini-Clone-Male override chosen on a female persona stays active across persona switches',
  );

  // Male persona default clone falls back to Puck and female default falls back to Aoede on legacy non-3.8 TTS
  const { reconcileVoiceForEngine } = await import('../src/lib/voice-session.ts');
  assert.equal(
    reconcileVoiceForEngine({ personaId: 'car-negotiator', voice: 'Gemini-Clone-Male', ttsModel: 'gemini-3.1-flash-tts-preview' }, 'cascade'),
    'Puck',
  );
  assert.equal(
    reconcileVoiceForEngine({ personaId: 'storyteller', voice: 'Custom-Male', ttsModel: 'gemini-2.5-flash-preview-tts' }, 'cascade'),
    'Puck',
  );
  assert.equal(
    reconcileVoiceForEngine({ personaId: 'debt-collector', voice: 'Gemini-Clone-Female', ttsModel: 'gemini-3.1-flash-tts-preview' }, 'cascade'),
    'Aoede',
  );
  // Female clone reconciles safely to Aoede on non-clone Live models (e.g. 3.1 Live), and persona
  // switching on non-clone Live models keeps the model and picks Aoede/Puck instead of forcing 3.8 Live.
  const { reconcileVoiceForLiveModel, resolveLiveModelForVoiceSelection } = await import('../src/lib/voice-session.ts');
  assert.equal(resolveLiveModelForVoiceSelection('gemini-4-live', 'Gemini-Clone-Female'), 'gemini-4-live');
  assert.equal(reconcileVoiceForLiveModel('gemini-4-live', 'Gemini-Clone-Female'), 'Gemini-Clone-Female');
  assert.equal(reconcileVoiceForLiveModel('gemini-3.8-live', 'Gemini-Clone-Female'), 'Gemini-Clone-Female');
  assert.equal(reconcileVoiceForLiveModel('gemini-3.1-flash-live-preview', 'Gemini-Clone-Female'), 'Aoede');
  assert.equal(
    reconcileVoiceForLiveModel('gemini-3.8-live-aistudio', reconcileVoiceForPersona('Aoede', 'ai-companion', 'debt-collector')),
    'Aoede',
  );
  assert.equal(
    reconcileVoiceForLiveModel('gemini-3.8-live-aistudio', reconcileVoiceForPersona('Aoede', 'car-negotiator', 'debt-collector')),
    'Puck',
  );
});

test('visit counter targets /api/visits on configured backend and uses studio-appropriate label', async () => {
  const { buildVisitsUrl, VISIT_COUNTER_LABEL, CASCADE_TTS_MODELS } = await import('../src/lib/voice-session.ts');
  assert.equal(buildVisitsUrl('https://voice.example.com'), 'https://voice.example.com/api/visits');
  assert.equal(buildVisitsUrl('https://voice.example.com/demo/'), 'https://voice.example.com/demo/api/visits');
  assert.equal(VISIT_COUNTER_LABEL, 'live studio visits');
  assert.equal(VISIT_COUNTER_LABEL.includes('since 30 Jul'), false);
  assert.equal(DEFAULT_SETTINGS.sttModel, 'gemini-transcribe-live-1-aistudio');
  assert.equal(DEFAULT_SETTINGS.ttsModel, 'gemini-3.8-flash-lite-tts');
  assert.equal(CASCADE_TTS_MODELS[0][0], 'gemini-3.8-flash-lite-tts');
  assert.equal(CASCADE_TTS_MODELS[1][0], 'gemini-3.8-flash-tts');
});

test('ambient sound mixer settings default to office at 10% with tool typing and omit params when off', async () => {
  const { DEFAULT_AMBIENT_VOLUME, isAmbientMixerActive, normalizeAmbientVolume } = await import('../src/lib/voice-session.ts');

  assert.equal(DEFAULT_AMBIENT_VOLUME, 0.10);
  assert.equal(DEFAULT_SETTINGS.ambientSound, 'office');
  assert.equal(DEFAULT_SETTINGS.ambientVolume, 0.10);
  assert.equal(DEFAULT_SETTINGS.ambientTypingOnTools, true);

  assert.equal(isAmbientMixerActive({ ambientSound: 'off', ambientTypingOnTools: false }), false);
  assert.equal(isAmbientMixerActive({ ambientSound: 'callcenter', ambientTypingOnTools: false }), true);
  assert.equal(isAmbientMixerActive({ ambientSound: 'off', ambientTypingOnTools: true }), true);
  assert.equal(normalizeAmbientVolume(0.9), 0.5);
  assert.equal(normalizeAmbientVolume(-0.1), 0);

  for (const engine of ['live', 'cascade']) {
    const defaultReq = buildConnectRequest({
      ...DEFAULT_SETTINGS,
      backendUrl: 'https://voice.example.com',
      engine,
    });
    assert.equal(defaultReq.url.searchParams.get('ambient_sound'), 'office');
    assert.equal(defaultReq.url.searchParams.get('ambient_volume'), '0.10');
    assert.equal(defaultReq.url.searchParams.get('ambient_typing_on_tools'), 'true');

    const offReq = buildConnectRequest({
      ...DEFAULT_SETTINGS,
      backendUrl: 'https://voice.example.com',
      engine,
      ambientSound: 'off',
      ambientTypingOnTools: false,
    });
    assert.equal(offReq.url.searchParams.has('ambient_sound'), false);
    assert.equal(offReq.url.searchParams.has('ambient_volume'), false);
    assert.equal(offReq.url.searchParams.has('ambient_typing_on_tools'), false);

    const onReq = buildConnectRequest({
      ...DEFAULT_SETTINGS,
      backendUrl: 'https://voice.example.com',
      engine,
      ambientSound: 'callcenter',
      ambientVolume: 0.18,
      ambientTypingOnTools: true,
    });
    assert.equal(onReq.url.searchParams.get('ambient_sound'), 'callcenter');
    assert.equal(onReq.url.searchParams.get('ambient_volume'), '0.18');
    assert.equal(onReq.url.searchParams.get('ambient_typing_on_tools'), 'true');
  }
});

test('Gemini Transcribe Live 1 appears in both Vertex AI and AI Studio Cascade STT dropdown groups and serializes cleanly', async () => {
  const { CASCADE_STT_MODEL_GROUPS } = await import('../src/lib/voice-session.ts');

  const vertexGroup = CASCADE_STT_MODEL_GROUPS.find((g) => g.label.includes('Vertex AI'));
  const aiStudioGroup = CASCADE_STT_MODEL_GROUPS.find((g) => g.label.includes('AI Studio'));
  assert.ok(vertexGroup, 'Expected Vertex AI STT dropdown group');
  assert.ok(aiStudioGroup, 'Expected AI Studio STT dropdown group');

  assert.ok(
    vertexGroup.options.some(([val]) => val === 'gemini-transcribe-live-1'),
    'Expected gemini-transcribe-live-1 in Vertex AI STT group',
  );
  assert.ok(
    aiStudioGroup.options.some(([val]) => val === 'gemini-transcribe-live-1-aistudio'),
    'Expected gemini-transcribe-live-1-aistudio in AI Studio STT group',
  );

  for (const sttModel of ['gemini-transcribe-live-1', 'gemini-transcribe-live-1-aistudio']) {
    const req = buildConnectRequest({
      ...DEFAULT_SETTINGS,
      backendUrl: 'https://voice.example.com',
      engine: 'cascade',
      sttModel,
    });
    assert.equal(req.url.searchParams.get('bot_type'), 'tts-llm-stt');
    assert.equal(req.url.searchParams.get('stt_model'), sttModel);
  }
});





