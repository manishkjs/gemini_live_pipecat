# We Blamed the LLM. It Was the Plumbing.

> Published in the Gemini Live Engineering Blog (December 2026). Full index: [llms.txt](/gemini-live/llms.txt)
> How we cut 6.7 seconds of hidden setup wait down to 2 milliseconds, cured quiet phone calls that went deaf, and stopped a 5-second "Hello?" pickup loop.

When a voice agent pauses before answering, almost everyone blames the language model.

We did too. Then we put a stopwatch on our entire browser and phone stack, across both native speech-to-speech (Gemini Live) and our speech-to-text, LLM, text-to-speech pipeline (Cascade).

The model was fast. Gemini Live returned its first audio in roughly **300 ms**.

The real culprit was everything sitting in front of it: **6.7 seconds** of cold first-call setup, **739 to 1,158 ms** of warm work repeated on every call, **4.93 seconds** of phone-pickup restarts, and a filter bug that made quiet phone callers go unheard.

Press **Run real-time race** below to feel the actual stopwatch before and after all ten fixes.

Every fix followed one rule: **never unpack, re-authenticate, or mismatch audio while a human is holding a phone to their ear.**

Here are all ten fixes, told in plain English.

---

## 1. Stop unpacking the kitchen after the guest sits down

**Fix 1 of 10 · Non-blocking boot warmup**

Imagine ordering coffee and watching the barista open cardboard boxes to assemble the espresso machine in front of you.

That was Call #1 on every freshly started container. To keep server startup quick, we delayed importing 12 heavy Python modules, compiling neural audio models, and loading voice files until the first caller connected.

That unlucky first caller paid **4.78 seconds** for Python imports plus **1.9 seconds** for first-time model compilation and file reads (**6.7 seconds total**). Even worse, the first frame through our browser noise filter spent so long allocating memory that it blew past its 20 ms budget and turned noise cancellation off for five seconds.

Now our server opens its health port in under 2 seconds, then quietly warms the whole kitchen on a background thread while nobody is waiting.

Background warmup takes **9.6 seconds** on 4-vCPU Cloud Run (3.0 seconds locally). Any call arriving inside that boot window overlaps setup with waiting for the phone carrier's start event, and keeping one warm instance running ensures most production callers land straight on the **1.65 ms** path.

**Under the hood: startup warmup and pipeline lookup:**

- The ASGI `lifespan` hook binds the HTTP port immediately (passing startup probes in <2 s) and spawns a background warmup thread.
- That thread imports all 12 lazy modules, compiles the denoiser, Silero VAD, and Smart Turn v3 ONNX models with 1 dummy inference each (pre-allocating CPU memory arenas), pre-fetches Vertex OAuth and TLS contexts, decodes 4 ambient loops, loads voice WAVs into RAM, and pre-opens a telephony TLS socket.
- Resolved pipeline entry points stay cached in memory so warm WebSocket connections resolve in 0.00 ms with zero thread-pool hop.

---

## 2. One recipe book on the counter, separate mixing bowls

**Fix 2 of 10 · Process-shared ONNX pools with private call state**

Even on a warm server, every incoming call loaded its own copy of a 32 MB turn-detection model (Smart Turn v3) and voice detector (Silero VAD) from disk. That added **86 to 419 ms** to every Cascade call, and double for Silero whenever browser Shadow VAD ran two detectors side by side.

Think of an audio model like baking. The **recipe book** (the neural network weights) never changes while you cook. The **mixing bowl** (each caller's short-term speech memory) belongs strictly to one person.

We pinned **one read-only recipe book** in server memory and gave every call its own tiny mixing bowl.

Silero VAD startup dropped from 50-176 ms to **0.31 ms** (up to **568x** faster). Smart Turn v3 dropped from 36-243 ms to **0.11 ms** (up to **2,209x** faster). Browser DPDFNet dropped from 47-374 ms to **0.77 ms** (up to **486x** faster).

Across 6 to 12 concurrent threads and repeated garbage-collection cycles, concurrent outputs matched solo runs to **0.000000** difference (bit-exact, zero audio bleed).

**Under the hood: ONNX thread pinning and state isolation:**

- Shared `onnxruntime.InferenceSession` instances run with `intra_op_num_threads=1` and `inter_op_num_threads=1` so concurrent calls never thrash native thread pools.
- Each session allocates its own private RNN state tensor, rolling context window, and PCM ring buffer, passing them into the read-only shared session on every frame.

---

## 3. Eight callers at the gate, twenty-four ID checks

**Fix 3 of 10 · Single-flight OAuth caching and reusable TLS contexts**

Picture eight concertgoers arriving at the same door. Instead of checking one master guest list, security walked back to headquarters for every single person, freezing the entire line for nearly **600 ms** per caller (OAuth token fetch plus TLS setup).

That was our cloud authentication path. Every new Vertex AI call ran a synchronous OAuth token refresh right on the async event loop.

Once we cached that token, profiling revealed a second surprise. Creating a single GenAI SDK client re-parsed the operating system's entire TLS certificate bundle **three times** (once each for sync HTTP, async HTTP, and WebSocket transports), adding ~43 ms per call.

Click **Fire 8 callers** below to compare the stampede against a single gatekeeper lock.

One per-key lock coalesces simultaneous callers onto **1** token refresh, triggered 120 seconds before expiry. A 10-minute TLS certificate cache then skips re-parsing the OS bundle three times per client. Vertex AI LLM startup fell from **596.9 ms to 0.68 ms** (**878x** faster), and Vertex AI Live fell from **580.3 ms to 0.67 ms** (**866x** faster).

One critical safety rule: **never share the SDK client object itself across calls.** When Caller #1 hangs up, closing that shared client tears down sockets out from under Callers #2 through #8. Share only read-only tokens and certificate contexts; create an isolated client per call in under a millisecond.

**Under the hood: safe credential and TLS reuse:**

- Key the OAuth credential cache by credential identity plus file modified timestamp, with a per-key lock and a 120-second pre-expiry refresh window.
- Reuse a 10-minute TTL-cached `ssl.SSLContext` wherever your HTTP or WebSocket client accepts a custom SSL context (such as `aiohttp` or `httpx` connectors), and prefer SDK releases that cache default trust stores rather than reparsing system CA bundles per client. Avoid monkey-patching private SDK internals in production.

---

## 4. The half-second walk for a single audio file

**Fix 4 of 10 · RAM-cached voice files and multi-rate ambient audio**

Custom voice cloning sends a 664 KB reference WAV clip when starting a Vertex AI Gemini Live session. Reading that one file over a cloud network mount (GCSFuse) took **475 ms** on every single call.

Meanwhile, our ambient background loops took **56 ms** to decode from disk on every session and went silent whenever a call ran at 8 kHz (phone) or 16 kHz (browser) instead of 24 kHz.

Click **Race file read** to compare a network walk against RAM.

Validating the RAM cache by file size and modified time dropped voice file reads from **475 ms to 0.01 ms** (**>40,000x** faster) while still hot-reloading edits with zero restart. Caching decoded ambient loops per target sample rate with automatic resampling cut ambient startup from **56 ms to 0.97 ms** (**58x** faster) across 24, 16, and 8 kHz.

---

## 5. Why a studio mic filter made our phone bot go deaf

**Fix 5 of 10 · Automatic narrowband PSTN bypass**

On a laptop microphone, our neural background-noise filter (DPDFNet) worked great. You could play cafe chatter right behind you and the AI heard only your voice.

On real phone calls, quiet callers simply vanished. People spoke clearly, and Gemini Live sat in total silence.

A traditional phone line acts like **talking through a cardboard tube**. Carrier lines cut off everything below 300 Hz and above 3,400 Hz, and speech often arrives whisper-quiet at **-45 to -58 dBFS**. A studio noise filter trained on rich 16 kHz laptop mics mistakes that thin, quiet voice for static and suppresses it to zero.

To reproduce this reliably offline, we took clean narrowband speech and attenuated it by **-20 dB**, **-24 dB**, and **-28 dB** below reference level (placing test speech right into that -45 to -58 dBFS quiet-caller band). Through the studio filter, voice detection scored **0 out of 156** speech frames.

Our first attempted fix made it worse. Boosting volume on every 32 ms chunk before the filter acted like jerking a stereo knob up and down 30 times a second, scrambling the denoiser's internal memory and collapsing even -12 dB speech from **129/156 down to 6/156**.

Click the four tabs below and watch what happens to the actual voice wave.

The real fix was getting out of the way: **keep the studio filter on laptop mics, and bypass it automatically on phone calls.**

- **Gemini Live phone calls:** stream raw phone audio straight to Gemini Live's **native server-side voice detection**. Zero local filter lag, native interruption, and quiet callers are heard immediately.
- **Cascade phone calls:** feed raw phone audio directly to Silero VAD with a brisk 0.25 s end-of-turn pause. Quiet -20 dB speech jumped from **0 to 126/156**, -24 dB reached **99/156**, and -28 dB recovered from **0 to 73-116/156**, while narrowband office, call-center, and cafe noise stayed at **0/156 false triggers**. Bypassing the filter also shaved **200 ms** per turn (50 ms of denoiser lag plus 150 ms of silence wait).

### Skip unused emotion checks on audio-only phone calls

**Fix 6 of 10 · Skip unused phone emotion checks**

We also turned off our browser-only per-turn audio emotion classifier on phone calls. There is no screen on a phone line to display an emotion badge, so skipping it saved **257 to 813 ms per turn** with zero downside.

**Under the hood: public Gemini Live VAD and telephony routing:**

- On narrowband telephony sessions, bypass wideband 16 kHz denoisers automatically.
- For Gemini Live telephony, keep server-side activity detection enabled via the public Live API config (`realtimeInputConfig.automaticActivityDetection` with `disabled: false`).
- For Cascade telephony, pass raw PCM into Silero VAD with a 0.25 s end-of-speech stop threshold and 0.25 minimum volume threshold.

---

## 6. The polite caller who cancelled our bot twice

**Fix 7 of 10 · Opening-greeting pickup shield**

Answer a phone call right now and notice what leaves your mouth in the first 200 milliseconds: *"Hello?"*

On our Cascade phone pipeline, the bot was synthesizing its opening greeting at that exact same moment. The caller's polite *"Hello?"* triggered voice interruption and aborted Greeting #1 at **0.5 s**. Hearing dead air, the caller said *"Hello?"* again, aborting Greeting #2 at **2.1 s**.

By the time Greeting #3 started playing, **4.93 seconds** of awkward silence had passed.

Click **Play pickup** below to watch our opening-greeting shield cut pickup wait down to **~1.0 second** (model generation only, zero restarts).

While the opening greeting is preparing, the pickup shield holds inbound audio at the door. The exact millisecond the bot's first spoken audio starts playing on the line, the door swings open so real-time barge-in works immediately. If TTS ever stalls, a hard **2.5-second safety timer** forces the door open so the caller is never stuck on mute.

### Shut down the full call worker on hangup

**Fix 8 of 10 · Clean upstream hangup teardown**

When a caller hangs up, sending a normal downstream stop event closes downstream services while risking a zombie background worker if the phone carrier keeps the TCP socket open. Sending an **upstream worker-shutdown signal** instead tears down the entire session cleanly in under **250 ms**.

**Under the hood: pickup audio gate and upstream teardown:**

- Buffer or drop inbound pickup PCM frames at the telephony ingress gate until the pipeline emits its first bot-speaking signal upstream, guarded by a hard 2.5 s watchdog timer.
- On carrier `stop` or `hangup` WebSocket events, emit an upstream worker-shutdown control signal from the telephony serializer so the root session task exits cleanly in <250 ms.

---

## 7. Crossing the ocean twice per call (and a stopwatch that starts at zero)

**Fix 9 of 10 · Persistent telephony keep-alive pool**

Every time a user clicked **Dial**, our server opened a brand-new HTTPS connection to the phone carrier. That single call paid a cross-region DNS lookup, TCP handshake, and TLS negotiation (**911 to 1,880 ms**), then threw the socket away so **Hangup** paid another **806 ms** later.

Keeping a small pool of persistent keep-alive connections open cut local dial/hangup from **240 ms to 64 ms** (**3.75x**) and cross-region calls down to **~220 ms** (up to **8x** faster). We warm that tunnel at boot and again whenever a user *opens* the Call Phone dialog. Because a human takes ~3 seconds to confirm a number before clicking Dial, the encrypted tunnel is already hot when the click lands.

That warmup code also taught us a memorable cloud lesson. Imagine a stopwatch that resets to `0.0` every time a fresh server boots. We rate-limited dialog warmups to once every 20 seconds by initializing "last warmed" to zero. On a laptop running for days, that stopwatch reads huge numbers, so every check passed. On a freshly booted cloud container, the stopwatch starts near zero, so the first 20 seconds silently skipped startup warmup. Initializing "last warmed" to negative infinity fixed it permanently.

**Under the hood: keep-alive pool sizing and monotonic clock init:**

- Maintain one pooled `httpx.AsyncClient` per event loop (`max_connections=16`, `max_keepalive_connections=8`, `keepalive_expiry=120`).
- Trigger lazy warmup (rate-limited to 1 per 20 s) from the call-dialog status endpoint, and initialize the monotonic timestamp sentinel to `float("-inf")` rather than `0.0`.

---

## 8. Packing your bag before the taxi arrives

**Fix 10 of 10 · Parallel browser connect + Cloud Run audio sizing**

Even with a 1.65 ms server, our browser client burned **2.28 seconds** from clicking "Start Call" to opening the audio stream. It ran five steps in single file: download the voice SDK (~1.03 s), signal the server, warm cross-origin TLS, ask for microphone access, and open the WebSocket.

Press **Click "Start Call"** below to feel the 7x jump in real time.

Now the browser quietly prefetches the voice code while you read the page, then asks for microphone access and signals the server **at the exact same time**, landing at **~300 ms**. If you cancel mid-click, every async step checks an abort flag so no microphone stays open. Outbound phone status checks poll every **600 ms** while ringing and relax to **2,000 ms** once connected.

Finally, real-time audio containers need lane dividers on the highway so background math threads never crowd out live audio frames. Moving Cloud Run from 2 vCPU / 2 GiB to **4 vCPU / 4 GiB** with one always-warm instance, continuous CPU, sticky WebSocket sessions, and single-threaded native math kept every call smooth under load.

**Under the hood: browser guards and Cloud Run flags:**

- Prefetch voice modules with `requestIdleCallback` (using retry-on-failure memoization), run server signaling and `getUserMedia` + `AudioWorklet` via `Promise.all`, skip same-origin prompt/SNI round-trips, and guard status polls with `AbortController`, in-flight deduplication, and terminal-state checks.
- Production deploy flags: `gcloud run deploy voice-agent --cpu=4 --memory=4Gi --min-instances=1 --no-cpu-throttling --cpu-boost --session-affinity --set-env-vars="OPENBLAS_NUM_THREADS=1"`.

---

## The Full Scorecard

Every row below was measured directly before and after the ten fixes:

| Layer | Before | After | Result |
|---|---|---|---|
| Warm Gemini Live setup (cold #1) | 1,158 ms (6,702 ms cold) | 1.65 ms | 702x (4,062x) |
| Warm Cascade setup | 739 ms | 2.07 ms | 357x |
| Vertex AI LLM client startup | 596.9 ms | 0.68 ms | 878x |
| Vertex AI Live client startup | 580.3 ms | 0.67 ms | 866x |
| Silero VAD analyzer init | 50 - 176 ms | 0.31 ms | 161x - 568x |
| Local Smart Turn v3 init (32 MB) | 36 - 243 ms | 0.11 ms | 327x - 2,209x |
| Browser denoiser init (DPDFNet) | 47 - 374 ms | 0.77 ms | 61x - 486x |
| Reference voice WAV read (664 KB) | 475 ms | 0.01 ms | >40,000x |
| Ambient background audio startup | 56 ms | 0.97 ms | 58x |
| Quiet phone speech detected (-20 dB) | 0 / 156 frames | 126 / 156 (-200 ms) | Recovered |
| Phone emotion classifier (unused) | 257 - 813 ms / turn | 0 ms (skipped) | Removed |
| Cascade phone pickup wait | 4.93 s (2 restarts) | ~1.0 s (0 restarts) | ~5x |
| Carrier hangup worker teardown | Zombie until timeout | <250 ms clean stop | Clean exit |
| Telephony REST dial & hangup | 240 ms / 911-1,880 ms | 64 ms / ~220 ms | 3.75x - 8x |
| Browser click to WebSocket open | ~2,280 ms | ~300 ms | ~7x |

## Five rules worth stealing for your own voice stack

1. **Unpack on boot, never on Call #1.** Pass health checks in under 2 seconds, then warm imports, ONNX memory arenas, auth tokens, and TLS sockets in the background.
2. **Share immutable weights and tokens; isolate mutable state.** Pool read-only ONNX graphs, OAuth tokens, and TLS contexts, but give every caller their own speech memory and SDK client.
3. **Never put a studio denoiser on a phone line.** Narrowband 300-3,400 Hz phone audio gets mistaken for noise; route phone calls straight to Gemini Live native server VAD or raw Silero.
4. **Expect phone callers to say "Hello?" immediately.** Hold Cascade pickup audio until the first spoken word plays (with a 2.5 s safety timer), then open the gate for instant barge-in.
5. **Prefetch on idle and connect in parallel.** Download browser voice code before the click, overlap server setup with mic access, and keep a persistent TLS tunnel to your phone carrier.

Want to go deeper on pre-warming Gemini Live WebSocket sessions or building voice evaluations? Explore [Latency & pre-warming](/gemini-live/latency-and-telemetry/) or [Evaluating Gemini Live](/gemini-live/evaluation/).
