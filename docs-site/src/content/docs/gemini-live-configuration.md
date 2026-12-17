---
title: Configuration reference
description: The wire envelopes, the setup frame, prompting rules for native audio, and every session option in one reference guide.
---

<aside class="one-minute" aria-label="In one minute">
  <div class="one-minute-head">
    <span class="badge badge-blue">In one minute</span>
    <span class="one-minute-audience">For product managers and solution architects</span>
  </div>
  <dl class="one-minute-grid">
    <div class="one-minute-cell"><dt>What this page covers</dt><dd>Every message type and every setting you can send when a call starts, in one reference table.</dd></div>
    <div class="one-minute-cell"><dt>Why it matters</dt><dd>Two of these settings (the instructions and the tool list) can be changed mid-call. Everything else is fixed for the life of the connection, so it has to be right at the start.</dd></div>
    <div class="one-minute-cell one-minute-number"><dt>The number to remember</dt><dd>One frame, called setup, must go first and alone. Everything else waits for the server's acknowledgment.</dd></div>
    <div class="one-minute-cell"><dt>The decision you own</dt><dd>Which settings are standard across your product and which vary per call (voice, language, speech-detection sensitivity, compression).</dd></div>
  </dl>
</aside>

This is the **reference page** for every WebSocket frame, `setup` field, and
session option in one place. For the tutorial walkthrough, see
[Getting started](/gemini-live/getting-started/); for the state machine
behind these frames, see [Architecture](/gemini-live/architecture/).

## The message envelopes

Every frame carries one typed JSON object. `setup` is the only frame sent
before the handshake completes; all other frames follow `setupComplete`.

### Client -> server

| Frame | When you send it | Enters history? |
| --- | --- | --- |
| `setup` | **First frame only**, alone, before anything else | N/A |
| `clientContent` | Explicit turn-based input or context injection; interrupts active output when `turnComplete: true` | Yes |
| `realtimeInput` | Continuous audio, video, activity signals, or `audioStreamEnd: true` when muting/pausing the mic | Yes (user turns) |
| `toolResponse` | The result of a function the model requested via `toolCall` | Yes |
| `contextUpdate` | Mid-call replacement of `systemInstruction`, the declared `tools`, or both via `session.send_context_update()` (`google-genai >= 2.32.0`; also accepts `context_update` on the wire) | No. It overwrites the setup values in place |

### Server -> client

| Frame | What it tells you | Act on it by |
| --- | --- | --- |
| `setupComplete` | Handshake acknowledged (`sessionId` assigned) | Start sending input and log `sessionId` |
| `serverContent` | Streamed output + turn signals (`generationComplete`, `turnComplete`, `interrupted`, and `interactionStatus` on `gemini-3.8-live-extended-thinking`) | Play audio; on `interrupted`, flush the playout queue. Advance the turn on `turnComplete` (and wait for `interactionStatus: "IDLE"` on extended-thinking sessions; see below) |
| `toolCall` | The model wants to invoke one or more functions | Execute functions and reply with `toolResponse` |
| `toolCallCancellation` | Cancel in-flight tool calls after user barge-in | Abort matching tool IDs and do not send their responses |
| `usageMetadata` | Token accounting for the turn (`promptTokenCount`, `responseTokenCount`, modality details) | Record once on `turnComplete` for cost and context tracking |
| `goAway` | The connection will close soon (`timeLeft`) | Prepare to reconnect using your latest resumption handle |
| `sessionResumptionUpdate` | A fresh resumption `newHandle` + `lastConsumedClientMessageIndex` | Store the handle; drop buffered messages up to that index |

:::tip[realtimeInput vs clientContent]
Send continuous microphone audio on `realtimeInput`. Reserve `clientContent` for explicit text turns or silent context updates (`turnComplete: false`). Sending microphone audio on `clientContent` interrupts the model on every packet. See [Architecture -> Two input channels](/gemini-live/architecture/#two-input-channels).
:::

## The `setup` frame

Sent once at session start. Most fields last for the life of the socket. Two can change mid-call: `systemInstruction` and `tools`.

| Field | Sets | Notes |
| --- | --- | --- |
| `model` | The Live model identifier | `gemini-4-live` (AI Studio merged Talker-Only + optional `low`/`medium`/`high` Thinker-Talker, extended voice library), `gemini-3.8-live` (default low-latency GA), or `gemini-3.8-live-extended-thinking` (background reasoning). Vertex requires `projects/.../locations/.../publishers/google/models/...` |
| `systemInstruction` | The agent's persona and base rules | Replaceable mid-call: `session.send_context_update(system_instruction="...")` (`google-genai >= 2.32.0`) or `clientContent` with `role="system"` (Vertex AI). Each update makes the server process the session again from the top and can slow the next reply, so update at stage transitions rather than on every turn. See [Pillar 2: Dynamic prompt cards](/gemini-live/optimization/prompt-cards/) |
| `generationConfig.responseModalities` | `["AUDIO"]` **or** `["TEXT"]` | Never pass both (`["AUDIO","TEXT"]` closes with code `1007`) |
| `generationConfig.speechConfig` | Prebuilt or replicated voice + BCP-47 language | Voice names are **case-sensitive** (`Aoede`, not `aoede`). Always set `languageCode` explicitly (omitting it on Vertex AI falls back to `en-US`). See [Voices and language](#voices-and-language) |
| `generationConfig.temperature` | Sampling temperature | Leave unset (`1.0`) or keep `0.7` to `1.0` for audio output. Leave `topK` and `topP` unset. See [Sampling](#sampling-for-audio-output) |
| `generationConfig.thinkingConfig` | Reasoning level | Omit on `gemini-3.8-live`; configurable on `gemini-3.8-live-extended-thinking`. See [Thinking config by model](#thinking-config-by-model) |
| `generationConfig.enableAffectiveDialog` | Emotion-aware vocal delivery | Supported on `gemini-3.8-live`, `gemini-3.8-live-extended-thinking`, and legacy `2.5` |
| `proactivity` | `{ "proactiveAudio": true }` | Lets the model stay quiet on unaddressed background remarks. Supported on `gemini-3.8-live`, `gemini-3.8-live-extended-thinking`, and legacy `2.5` |
| `tools` | Function declarations | Set `behavior: "NON_BLOCKING"` for async tools on `3.8` (mandatory for all custom tools on `gemini-3.8-live-extended-thinking`). Replaceable mid-call with `session.send_context_update(tools=[...])` (or `tools=[]` to clear all tools) in `google-genai >= 2.32.0`. See [Tools & function calling](/gemini-live/tools/) |
| `realtimeInputConfig.automaticActivityDetection` | Server VAD thresholds | Sensitivity, `silenceDurationMs`, `prefixPaddingMs` |
| `realtimeInputConfig.turnCoverage` | Which media segments enter the turn | Default is `TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO` on `3.8` (and `TURN_INCLUDES_ONLY_ACTIVITY` on legacy `2.5`). Avoid `TURN_INCLUDES_ALL_INPUT` (forwards silent inactivity and inflates audio token billing) |
| `outputAudioTranscription` | Text transcript of model speech | `{}` to enable. On Vertex AI, add `languageCodes` (see [Response modalities and transcription](#response-modalities-and-transcription)) |
| `inputAudioTranscription` | Text transcript of user speech | `{}` to enable. On Vertex AI, add `languageCodes` |
| `sessionResumption` | Transparent reconnect across 10 to 15 min rotations | `{}` to enable, or `{"handle": "..."}` when reconnecting |
| `contextWindowCompression` | Sliding-window FIFO token eviction | Set `triggerTokens: 5000`, `slidingWindow.targetTokens: 3500`; see [Optimization patterns](/gemini-live/optimization/) |

For a complete `setup` payload with production values, see [Getting started -> What the raw protocol looks like](/gemini-live/getting-started/#4-what-the-raw-protocol-looks-like).

## Voices and language

- **Prebuilt voice (`voiceName`)**: Pass a prebuilt voice name in `speechConfig.voiceConfig.prebuiltVoiceConfig.voiceName`. Names are **case-sensitive**; an invalid casing closes the connection with `1007` during setup. On 8 kHz telephony trunks (`mulaw`), higher-pitched female voices such as `Aoede` are more prone to dropping into a deeper chest register after nasal fillers or low-energy words; steadier voices such as `Kore` or `Despina` hold their timbre better across 8 kHz downsampling.
- **Why `speechConfig.languageCode` governs the Turn-1 accent**: In tests on Vertex AI (`gemini-3.8-live`), `(voiceName, speechConfig.languageCode)` sets the Turn-1 accent baseline: omitting `speechConfig.languageCode`, passing a bare language code without a region (`"en"`, `"hi"`), or passing a regional Indic code that has no dedicated prebuilt studio voice preset (`bn-IN`, `gu-IN`, `kn-IN`, `ml-IN`, `or-IN`, `pa-IN`, `as-IN`, `ur-IN`) produced an `en-US` accent on Turn 1 even when `systemInstruction` requested Indian English.
- **Anchoring Indian and multilingual voices from Turn 1**: Set `speechConfig.languageCode` explicitly to `"en-IN"` (or `"hi-IN"`, `"mr-IN"`, `"ta-IN"`, `"te-IN"`). Setting `"en-IN"` establishes an Indian-accented voice from the first word of Turn 1 while still allowing the model to switch fluidly into Hindi, Hinglish, or regional languages mid-call when the caller speaks them.
- **Custom voice cloning (`replicatedVoiceConfig` / `voicekey_`)**: When a prebuilt voice does not match your regional accent or brand speaker target, record a 10 to 25 second clean 24 kHz mono 16-bit PCM (`audio/pcm;rate=24000`) reference clip in a quiet room by a single speaker **speaking in a lively, natural conversational tone** (avoid flat script reading — the model copies cadence as well as timbre). Pass `speechConfig.voiceConfig.replicatedVoiceConfig` on Vertex AI `gemini-3.8-live`, or pass a stateless `voicekey_...` (minted with `VoicesService.CreateVoice`, `store=False`) inside `speechConfig.voiceConfig.voice` on AI Studio `gemini-4-live`.
- **Single-speaker**: Native audio output uses a single voice per session.

### Expressive prompting for cloned voices

Cloned voices often sound flat or robotic if the reference recording was read aloud from a script, and `enable_affective_dialog=True` is rejected (`1007`) on Gemini 4 Live and Gemini 3.8 Live. Pair a lively conversational reference clip with this four-part prompt block in `systemInstruction` whenever a cloned voice runs on Live without a custom style override:

```text
# Default Style
By default, when asked to speak, focus on clear articulation, engaging intonation, positive energy, and a warm, approachable tone. Avoid any robotic or monotone qualities, and prioritize human-like prosody and pacing. In addition, speak as if you are improvising the response instead of reading from a script.
Before you respond, identify the emotional expression apparent in the user input. Then predict an appropriate emotional style to respond with and speak in that style.
Use the voice timbre from the voice prompt while ignoring any flat read-aloud cadence in it — adapt your pitch rises, warmth, tempo shifts, and natural micro-pauses to the live conversation.
Align both your spoken text and the generated audio waveforms with all requested styles and prosody.
```

If your caller passes an explicit custom delivery style on a cloned voice, strip any square brackets (`[`, `]`) and append the style-decoupling line:

```text
VOICE DELIVERY STYLE: Deliver your speech with this vocal style: <cleaned_style>. Use the voice timbre from the voice prompt while ignoring any flat read-aloud cadence in it, and align both your spoken text and the generated audio waveforms with this style.
```

For **cascaded Gemini 3.8 TTS** (`gemini-3.8-flash-tts` and `gemini-3.8-flash-lite-tts`) using a cloned `voicekey_...`, send a **session-constant** natural phone-call baseline via `SpeechMetadata(style=...)` on every turn (never varying style sentence-by-sentence, which causes multi-turn speaker drift):

```text
Warm, natural everyday human conversation on a phone call — close-mic, spontaneous, lively natural pitch inflection, subtle organic phrasing pauses, genuine human warmth, never flat or announcer-like.
```

## Voice-activity detection (VAD)

Automatic server VAD is enabled by default and configurable under `realtimeInputConfig.automaticActivityDetection`. Unset sensitivity defaults differ by API surface (`START_SENSITIVITY_HIGH` on the Gemini Developer API vs. `START_SENSITIVITY_LOW` on Vertex AI), so pin all four fields explicitly in `setup`:

| Knob | Effect | Clean web / headset mic | Noisy telephony / PSTN |
| --- | --- | --- | --- |
| `startOfSpeechSensitivity` | How eagerly speech onset triggers | `START_SENSITIVITY_HIGH` | `START_SENSITIVITY_LOW` |
| `endOfSpeechSensitivity` | How eagerly a pause ends the user turn | `END_SENSITIVITY_LOW` | `END_SENSITIVITY_LOW` |
| `silenceDurationMs` | Silence required before the turn is considered complete | `500` (`350` to `400` on close-mic transactional bots) | `600` to `800` (`1200` when collecting long digit strings or addresses) |
| `prefixPaddingMs` | How much detected speech the server needs before it commits to start-of-speech. Lower values catch shorter sounds | `200` (keep `200` to `300`) | `200` to `300` |

If your client manages push-to-talk or custom local endpointing, set `automaticActivityDetection.disabled: true` and send explicit `activityStart` and `activityEnd` signals inside `realtimeInput`. When a caller mutes or pauses their microphone with automatic VAD enabled, send `realtimeInput: { "audioStreamEnd": true }` once so buffered server audio flushes cleanly without waiting for trailing silence frames.

:::caution[Spelled names and emails need a short `prefixPaddingMs`]
A spoken letter ("S", "A", "C") lasts roughly 250 to 450 ms. With `prefixPaddingMs: 600`, a single letter never reaches the start-of-speech threshold, so letters drop out of names and email addresses spelled one at a time. Keep `prefixPaddingMs` at `200` to `300` ms on any flow that collects spelled input.
:::

### Short backchannels after a barge-in

Callers often say a one- or two-word acknowledgment ("okay", "right", "haan", "ji") while the agent is talking. Server VAD treats that as a barge-in, and the model stops mid-sentence and waits for a real question that never comes. Watch the input transcript right after an `interrupted` event. If it holds one or two words, no digits, and no stop word ("no", "stop", "wait"), send a short user-role text turn that asks for a reply now and tells the model the caller only acknowledged it, so it should resume what it was saying. Anything longer is a real interruption and gets a normal reply.

## Prompting for native audio models

Native speech-to-speech models interpret your `systemInstruction` and `clientContent` directly in the acoustic domain:

1. **Never use square brackets**: Do not place stage directions or tags in square brackets inside `systemInstruction` or `clientContent`. Native audio models either speak bracketed words aloud or shift into exaggerated theatrical prosody. Write natural, unbracketed instructions instead.
2. **Enforce spoken brevity**: Instruct the model to keep replies to **1 to 2 short sentences per turn** (15 to 35 words) and pause to let the caller respond.
3. **Spell out digits and codes individually**: Instruct the model to read confirmation numbers, postal codes, and phone numbers one digit at a time (*"four, two, nine"* instead of *"four hundred twenty-nine"*).
4. **Never inject `clientContent` during active model speech**: Sending a `clientContent` frame while the model is speaking can cut off its current audio turn. Send phase updates inside a blocking tool handler, right before you return the `FunctionResponse`, or after `turnComplete`. See [Prompt engineering -> Steering mid-session](/gemini-live/prompt-engineering/#4-steering-mid-session-system-instruction-cards--short-tool-results).
5. **Keep sampling non-greedy**: See [Sampling for audio output](#sampling-for-audio-output).

For the full list of prompt patterns that break native audio (silence rules, XML tags around spoken lines, non-lexical fillers), see [Prompt engineering -> Acoustic traps](/gemini-live/prompt-engineering/#3-acoustic-traps-that-break-native-audio-sessions).

## Sampling for audio output

Audio tokens need sampling diversity. With greedy decoding (`temperature: 0` or `topK: 1`) or low-temperature sampling (`temperature <= 0.3`), a post-tool reply can get stuck in a ~20-second droning or buzzing loop on `gemini-3.8-live`:

1. **Text and audio finish at different times**: When a tool result contains a long formal string (for example, a person's name followed by a corporate title), the audio head finishes speaking the natural question in ~3 seconds with rising prosody, while the text stream (`outputTranscription`) keeps emitting the remaining title words.
2. **Trailing silence blocks end-of-turn**: While those remaining text tokens flush, the audio head outputs 4 to 5 seconds of near-silence. Because end-of-turn detection relies on joint text-and-audio prediction, the model fails to finish the turn when the text stream ends inside a silent audio window, so `turnComplete` never arrives.
3. **Greedy limit-cycle hum**: With no text tokens left to condition on and `temperature: 0` / `topK: 1` forcing the single highest-probability continuation token at every step, the audio head locks into a self-reinforcing nasal murmur (*"Mmmmm..."*) near the voice's fundamental pitch (~187 to 200 Hz in one measured cloned-voice session) that grows louder for ~20 seconds until the server's turn-length cap cuts it off.

Leave `temperature` unset (default `1.0`) or between `0.7` and `1.0`, and leave `topK` and `topP` unset so the model uses its native sampling distribution. Get consistent wording from your prompt and from concise, conversational `*_say` fields in tool results (without long titles or parenthetical codes), not from greedy sampling.

## Thinking config by model

| Model | What to send | Why |
| --- | --- | --- |
| `gemini-3.8-live` (GA default) | Omit `thinkingConfig` | Operates at minimal reasoning overhead by default for the fastest first audio byte; rejects `thinkingLevel` |
| `gemini-3.8-live-extended-thinking` (GA) | `thinkingConfig: { "thinkingLevel": "low" \| "medium" \| "high", "includeThoughts": false }` | Multi-step background reasoning while speaking (`includeThoughts: true` optional when inspecting thought summaries); defaults to `"high"` if omitted and requires `behavior: "NON_BLOCKING"` on all custom tools |
| `gemini-3.1-flash-live-preview` *(retiring Nov 17, 2026)* | `thinkingConfig: { "thinkingLevel": "minimal" }` | Legacy preview setting; migrate to `gemini-3.8-live` |
| `gemini-live-2.5-flash-native-audio` *(retiring Dec 13, 2026 on Vertex AI)* | `thinkingConfig: { "thinkingBudget": 0 }` to turn reasoning off | Legacy 2.5 uses a numeric token budget |

Never send the 2.5-style `thinkingBudget: 0` to a Gemini 3.x model. The API rejects a request that carries both fields, and on models that accept the budget alone, multi-step tool calls copy parameters less reliably.

## Turn signals: `generationComplete` vs `turnComplete`

The server generates audio faster than real time (about 4x) and sends `generationComplete` as soon as the last audio chunk is generated, while the caller is still hearing the reply. `turnComplete` arrives when the spoken turn is over. Advance your state machine, end the turn in your UI, and unmute the microphone on `turnComplete` rather than `generationComplete` (gating on `generationComplete` clips the end of the reply or lets speaker echo interrupt it).

On **`gemini-3.8-live-extended-thinking`**, background reasoning and `NON_BLOCKING` tool work can continue across spoken utterances. Inspect `serverContent.interactionStatus` (`"IN_PROGRESS"` vs. `"IDLE"`) in addition to `turnComplete`: do not treat an extended-thinking workflow as finished until `interactionStatus` returns `"IDLE"`.

## Response modalities and transcription

A Live session returns **either audio or text** in `generationConfig.responseModalities`, never both. To receive live text transcripts alongside spoken audio, enable `inputAudioTranscription: {}` and `outputAudioTranscription: {}` in `setup`. Transcripts stream incrementally; accumulate fragments until `finished: true` or `turnComplete`.

**Pin both speech voice locale and transcript languages on Vertex AI.** Keep `speechConfig.languageCode` set to a supported studio voice locale (`"en-IN"`, `"hi-IN"`, `"mr-IN"`, `"ta-IN"`, `"te-IN"`, using `"en-IN"` or `"hi-IN"` as the voice anchor when a caller speaks a regional Indic language without its own prebuilt studio sample), and list the expected spoken languages in `AudioTranscriptionConfig(language_codes=[...])` so transcripts render in the right script instead of drifting into Urdu, Arabic, or Cyrillic script:

```python
from google.genai import types

INDIC_FALLBACK_SPEECH_CODES = {
    "bn-IN", "gu-IN", "kn-IN", "ml-IN", "or-IN", "pa-IN", "as-IN", "ur-IN",
}
target_locale = "bn-IN"  # e.g., Bengali caller on an Indian voice agent
speech_locale = "en-IN" if target_locale in INDIC_FALLBACK_SPEECH_CODES else target_locale
transcript_locales = list(dict.fromkeys(["en-IN", target_locale]))

config = types.LiveConnectConfig(
    response_modalities=["AUDIO"],
    speech_config=types.SpeechConfig(
        language_code=speech_locale,
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Kore")
        ),
    ),
    input_audio_transcription=types.AudioTranscriptionConfig(language_codes=transcript_locales),
    output_audio_transcription=types.AudioTranscriptionConfig(language_codes=transcript_locales),
)
```

`language_codes` works only on Vertex AI. In Google AI Studio (API key) mode, send `AudioTranscriptionConfig()` with no arguments. Some `google-genai` releases raise `ValueError` for `language_codes` in that mode and newer ones pass it through, so do not rely on a client-side error.

:::caution[Never put single letters or digits in a custom vocabulary]
If your speech stack accepts a custom vocabulary or phrase hints, leave out single letters (`A` to `Z`) and single digits (`0` to `9`). They bias recognition toward one-character tokens, so short words get transcribed as letters (the Hindi "जी", *ji*, comes out as "G"). Add whole words and names only.
:::

## Native options for cost and latency control

| Option | Why it matters |
| --- | --- |
| **Media resolution** | Lowering resolution for video or screenshare frames reduces input token consumption. |
| **Context window compression** | Firing sliding-window eviction at `5,000` tokens (`targetTokens: 3500`) flushes stale carried audio (`$3.00/1M` tokens for caller + played model speech) before it compounds across turns. |
| **Thinking configuration** | Base `gemini-3.8-live` runs at minimal reasoning overhead with `thinkingConfig` omitted. When using `gemini-3.8-live-extended-thinking`, set `thinkingConfig.thinkingLevel: "low"` if you want bounded reasoning token spend (`$4.50/1M`) rather than the server default `"high"` (see [Thinking config by model](#thinking-config-by-model)). |

:::note
Wire protocol fields use `camelCase` (`responseModalities`, `thinkingConfig`), whereas the Python `google-genai` SDK accepts `snake_case` equivalents (`response_modalities`, `thinking_config`).
:::
