import assert from "node:assert/strict";
import test from "node:test";

import {
  DEFAULT_SETTINGS,
  buildConnectUrl,
  parseNoiseLaneRmsPayload,
  parseNoiseLaneStatusPayload,
  resolveEffectiveVadMode,
  resolveNoiseLane,
  rmsToDisplayLevel,
} from "../src/lib/voice-session.ts";
import { getPipelineNodes } from "../src/lib/call-console.ts";

test("DEFAULT_SETTINGS enables Split-Lane with Auto denoiser by default on both Live and Cascade", () => {
  assert.equal(DEFAULT_SETTINGS.noiseLane, "split");
  assert.equal(DEFAULT_SETTINGS.denoiser, "auto");
  assert.equal(resolveEffectiveVadMode(DEFAULT_SETTINGS), "silero");
  const liveUrl = buildConnectUrl(DEFAULT_SETTINGS);
  assert.equal(liveUrl.searchParams.get("noise_lane"), "split");
  assert.equal(liveUrl.searchParams.get("denoiser"), "auto");
  assert.equal(liveUrl.searchParams.get("vad_mode"), "silero");

  const cascadeSettings = { ...DEFAULT_SETTINGS, engine: "cascade" };
  assert.equal(resolveEffectiveVadMode(cascadeSettings), "silero");
  const cascadeUrl = buildConnectUrl(cascadeSettings);
  assert.equal(cascadeUrl.searchParams.get("noise_lane"), "split");
  assert.equal(cascadeUrl.searchParams.get("denoiser"), "auto");
  assert.equal(cascadeUrl.searchParams.get("vad_mode"), "silero");
  const cascadeNodes = getPipelineNodes(cascadeSettings);
  assert.match(cascadeNodes[0].meta, /Split-Lane Silero VAD/);
});

test("missing or legacy noiseLane resolves consistently to Split-Lane across VAD, URL, and pipeline nodes", () => {
  const legacySettings = { ...DEFAULT_SETTINGS, vad: false, vadMode: "gemini" };
  delete legacySettings.noiseLane;
  assert.equal(resolveNoiseLane(legacySettings), "split");
  assert.equal(resolveEffectiveVadMode(legacySettings), "silero");
  const url = buildConnectUrl(legacySettings);
  assert.equal(url.searchParams.get("noise_lane"), "split");
  assert.equal(url.searchParams.get("vad_mode"), "silero");
  const nodes = getPipelineNodes(legacySettings);
  assert.match(nodes[2].meta, /Split-Lane Silero VAD/);
});

test("split noise lane forces effective Silero VAD and appends connect query params", () => {
  const settings = {
    ...DEFAULT_SETTINGS,
    engine: "live",
    vad: false,
    vadMode: "gemini",
    noiseLane: "split",
    denoiser: "dpdfnet",
  };

  assert.equal(resolveEffectiveVadMode(settings), "silero");

  const url = buildConnectUrl(settings);
  assert.equal(url.searchParams.get("vad"), "true");
  assert.equal(url.searchParams.get("vad_mode"), "silero");
  assert.equal(url.searchParams.get("noise_lane"), "split");
  assert.equal(url.searchParams.get("denoiser"), "dpdfnet");

  const nodes = getPipelineNodes(settings);
  assert.match(nodes[2].meta, /Split-Lane Silero VAD/);
});

test("off noise lane omits noise_lane and denoiser params and preserves chosen VAD", () => {
  const settings = {
    ...DEFAULT_SETTINGS,
    engine: "live",
    vad: false,
    vadMode: "gemini",
    noiseLane: "off",
    denoiser: "auto",
  };

  assert.equal(resolveEffectiveVadMode(settings), "gemini");

  const url = buildConnectUrl(settings);
  assert.equal(url.searchParams.get("vad_mode"), "gemini");
  assert.equal(url.searchParams.get("noise_lane"), null);
  assert.equal(url.searchParams.get("denoiser"), null);
});

test("inline noise lane preserves chosen VAD while sending noise_lane and denoiser", () => {
  const settings = {
    ...DEFAULT_SETTINGS,
    engine: "live",
    vad: true,
    vadMode: "both",
    noiseLane: "inline",
    denoiser: "auto",
  };

  assert.equal(resolveEffectiveVadMode(settings), "both");
  const url = buildConnectUrl(settings);
  assert.equal(url.searchParams.get("noise_lane"), "inline");
  assert.equal(url.searchParams.get("denoiser"), "auto");
});

test("parseNoiseLaneStatusPayload safely parses telemetry and rejects invalid input", () => {
  assert.equal(parseNoiseLaneStatusPayload(null), null);
  assert.equal(parseNoiseLaneStatusPayload("bad"), null);
  assert.equal(parseNoiseLaneStatusPayload([]), null);
  assert.equal(parseNoiseLaneStatusPayload({}), null);
  assert.equal(parseNoiseLaneStatusPayload({ noise_lane: "bogus" }), null);

  const parsed = parseNoiseLaneStatusPayload({
    noise_lane: "split",
    denoiser: "dpdfnet",
    requested_denoiser: "krisp",
    fallback_from: "krisp",
    active: true,
    reason: "fallback from krisp",
    delay_ms: 20,
    denoise_ms_p50: 1.45,
    denoise_ms_p99: 2.8,
    frames_processed: 150,
    fail_open_frames: 2,
    breaker_tripped: false,
    breaker_open: false,
    split_lane_overcap: true,
    active_sessions: 12,
    max_sessions: 12,
    rms_drop_db: 11.4,
    preroll_ms: 520,
    raw_only_starts: 4,
    control_only_starts: 2,
  });

  assert.ok(parsed !== null);
  assert.equal(parsed.noiseLane, "split");
  assert.equal(parsed.denoiser, "dpdfnet");
  assert.equal(parsed.fallbackFrom, "krisp");
  assert.equal(parsed.splitLaneOvercap, true);
  assert.equal(parsed.prerollMs, 520);
  assert.equal(parsed.rawOnlyStarts, 4);
  assert.equal(parsed.controlOnlyStarts, 2);
});

test("parseNoiseLaneRmsPayload parses 10 Hz dual-lane RMS batches and rmsToDisplayLevel scales dBFS", () => {
  assert.equal(parseNoiseLaneRmsPayload(null), null);
  assert.equal(parseNoiseLaneRmsPayload([]), null);
  assert.equal(parseNoiseLaneRmsPayload({}), null);
  assert.equal(parseNoiseLaneRmsPayload({ noise_lane: "split" }), null);

  const frame = parseNoiseLaneRmsPayload({
    noise_lane: "split",
    denoiser: "dpdfnet",
    active: true,
    overcap: false,
    breaker_open: false,
    rms_drop_db: 18.4,
    raw_only_starts: 2,
    samples: [
      [0.18, 0.012, 1, 0],
      [0.24, 0.19, 1, 1],
      ["bad", 0.1],
    ],
  });
  assert.ok(frame !== null);
  assert.equal(frame.noiseLane, "split");
  assert.equal(frame.rmsDropDb, 18.4);
  assert.equal(frame.rawOnlyStarts, 2);
  assert.equal(frame.samples.length, 2);
  assert.deepEqual(frame.samples[0], { raw: 0.18, clean: 0.012, rawVad: true, cleanVad: false });
  assert.deepEqual(frame.samples[1], { raw: 0.24, clean: 0.19, rawVad: true, cleanVad: true });

  assert.equal(rmsToDisplayLevel(0), 0);
  assert.ok(rmsToDisplayLevel(0.012) > 0.3 && rmsToDisplayLevel(0.012) < 0.5);
  assert.ok(rmsToDisplayLevel(0.25) > rmsToDisplayLevel(0.012));
  assert.equal(rmsToDisplayLevel(1.0), 1);
});
