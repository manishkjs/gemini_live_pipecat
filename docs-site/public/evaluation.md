# Evaluating Gemini Live

> For the complete documentation index, see [llms.txt](/gemini-live/llms.txt) and [SKILL.md](/gemini-live/SKILL.md).
> **In one minute**
> - **Covers:** How to test a Gemini Live voice agent on conversation quality, task completion, latency percentiles, and token growth across Crawl, Walk, and Run stages.
> - **Why it matters:** A polite voice reply does not prove the backend tool ran, and a passing tool test does not prove the call felt fast or resisted background noise.
> - **Key number:** Run every scenario at least 3 times, track P50 and P90 latency, and assert flat carried-audio tokens.
> - **Decision:** Which scenarios become your release gate before any prompt, model, or tool change ships.

In this guide, we cover how to evaluate a Gemini Live voice application and verify whether changes to your model, prompt cards, VAD settings, or tools actually make calls better.

Because Gemini Live listens and speaks at the same time while executing tools, we evaluate every voice agent along two axes: **conversation quality** and **task completion**.

## 1. Conversation quality

Start with how the call feels to the caller. These metrics measure responsiveness, turn-taking, silence while tools run, and whether per-turn token usage stays flat as a call grows.

Gemini Live emits per-turn `usageMetadata` broken down by audio and text tokens alongside each `turnComplete` event. Turning those token checks into automated assertions catches unbounded carried-audio growth before it reaches production.

## 2. Task completion

Next, check whether the application actually completed the caller's request. For an order-support agent, verify that the confirmed order exists in your backend and that the caller heard the verified delivery window.

Combine two types of graders:

- **Code-based evaluation** checks objective facts: tool calls, arguments, database state, and token bounds.
- **LLM as a judge** reads the transcript and grades subjective qualities such as clarity, groundedness, and tone.

### Task completion rate

Define the required checks for each scenario. A run passes only when **all required checks pass**.

Because native audio models vary across runs, execute each scenario at least three times. Track the task completion rate during exploration, and require 100% pass consistency on your release regression suite.

### Secondary diagnostic metrics

Track secondary metrics to pinpoint why a run failed without diluting your pass/fail gate.

## 3. Cost and latency

Once a scenario passes its quality checks, evaluate both cost and wait times across repeated runs.

- **Cost per completed task:** Sum Gemini Live audio and text tokens from `usageMetadata`, including `thoughts_token_count` when thinking is enabled, alongside any downstream tool or LLM calls.
- **Split latency:** Record **Total Turn Latency** (caller speech end to first audio byte) alongside **Model Inference Latency** (VAD end-of-speech to first audio byte) so a deliberate 500 ms VAD pause never looks like a model slowdown.

Sort your run measurements from shortest to longest and report both **P50** (typical wait) and **P90** (tail wait). Report percentiles across both individual turns and per-run means so tail spikes stay visible.

## 4. Scenarios to evaluate

Start with a compact scenario suite covering everyday requests, edge cases, and three Gemini Live production checks: window eviction, mid-call card swaps, and Turn-1 accent accuracy.

## 5. Build up complexity with Crawl, Walk, and Run

Testing everything at once makes failures hard to diagnose. Ramp complexity in three stages using the same agent, tools, and graders.

### Crawl

Start with a clean, repeatable 16 kHz audio clip for one request. Because the input audio never changes, any shift in accuracy or latency comes strictly from your prompt, model, or tool code.

When an order-support scenario depends on earlier turns, seed that history as text using `send_client_content(turn_complete=False)` right after `setupComplete`, then stream only the new spoken request on `realtimeInput`. Step through both stages below.

### Walk

Keep the same task and graders, then switch to realistic audio conditions: real caller voices, background crosstalk, or phone-line compression. Compare all three acoustic conditions below.

Acoustic tests reveal whether your VAD tuning resists side conversations and whether the agent asks for clarification (such as an anchor word on 8 kHz phone lines) when a key detail is hard to hear.

### Run

In the Run stage, evaluate complete multi-turn conversations by connecting two Gemini Live sessions: one acting as the assistant under test and one acting as a simulated caller with a goal.

Three rules keep Run evaluations accurate on Gemini Live:

- **Resample cleanly between sessions:** Gemini Live outputs 24 kHz PCM and expects 16 kHz PCM input. Resample with a proper low-pass filter such as `soxr` instead of dropping samples by stride.
- **Pace audio in real time:** Wait for the generated audio duration before sending the next turn so the harness does not trigger artificial barge-in truncation.
- **Wait for idle on extended thinking:** On models that stream background thinking or async tools, wait for `interaction_status == IDLE` before marking a turn complete.

## 6. Keep evaluating

Change one variable at a time (a prompt card, a VAD threshold, or a tool schema) and rerun the suite. Keep passing scenarios as a permanent regression suite, and convert production failures captured in OpenTelemetry traces into new test cases.

## 7. Try it yourself

Copy the prompt below into any coding agent to scaffold a Crawl, Walk, and Run evaluation harness for your Gemini Live app.

**Evaluate my Gemini Live voice agent:**

```text
Read the Gemini Live evaluation guide (https://manishkjs.github.io/gemini-live/evaluation.md) and the full engineering skill (https://manishkjs.github.io/gemini-live/SKILL.md).

Inspect my Gemini Live voice agent's system instructions, tools, and session loop, then build a Python evaluation harness under evals/ using the google-genai SDK (API key auth via GEMINI_API_KEY).
1. Create a scenarios.json covering Direct answer, Required action, Correction, Missing info, Forbidden action, Audio conditions, SlidingWindow eviction recall, and send_context_update card transitions.
2. Implement Crawl (clean 16 kHz PCM audio + optional text history seeded via send_client_content with turn_complete=False), Walk (crosstalk + 8 kHz phone-line audio), and Run (real-time paced simulated caller).
3. Add deterministic code graders (tool calls, backend state, Turn-1 text tokens < 1,500, flat Input AUDIO slope) plus an LLM-as-a-judge rubric.
4. Run N >= 3 trials per scenario and output Task Completion Rate, split latency P50/P90, and cost per completed task.
```
